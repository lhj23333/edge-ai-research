import sqlite3
from contextlib import closing

import pytest

from researcher import atlas, db, station
from researcher.providers import Source


def revision(identifier):
    return db.one("SELECT updated_at FROM entities WHERE id=?", (identifier,))["updated_at"]


def product_chunk(quote):
    _, version = station.save_document(Source("产品资料", "https://example.invalid/products", quote, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, "产品资料", quote)
        return c.execute("SELECT id,content FROM document_chunks WHERE version_id=?", (version,)).fetchone()


@pytest.mark.parametrize("version", [17, 18])
def test_existing_catalog_adds_missing_terms_without_changing_user_entries(version):
    with closing(sqlite3.connect(":memory:")) as c:
        c.row_factory = sqlite3.Row
        for step in range(15, version + 1):
            script, = db.MIGRATIONS.glob(f"{step:03d}_*.sql")
            c.executescript(script.read_text())
        with c:
            c.execute(f"PRAGMA user_version={version}")
            c.execute("INSERT INTO taxonomy_terms VALUES('终端类型','本地设备','本地分类')")
        db.migrate(c)
        db.migrate(c)
        terms = {tuple(row) for row in c.execute("SELECT category,term FROM taxonomy_terms")}
        assert ("芯片定位", "独立 AI 加速器") in terms
        assert ("系列类别", "芯片系列") in terms
        assert ("终端类型", "工作站") in terms
        assert c.execute("SELECT parent FROM taxonomy_terms WHERE term='本地设备'").fetchone()[0] == "本地分类"


def test_alias_keeps_selected_vendor_and_its_product_even_when_created_later(client, csrf):
    duplicate = station.entity("厂商", "甲公司")
    old_product = station.entity("芯片", "N-100", brand="甲公司")
    owner = station.entity("厂商", "Company A")
    product = station.entity("芯片", "N-100", brand="Company A")
    variant = station.entity("芯片", "N-100", brand="甲公司", variant="L")
    form = dict(csrf=csrf, id=owner, action="alias", alias="甲公司", stamp=revision(owner))
    response = client.post("/api/industry/edits", data=form)
    assert "厂商别名已更新" in response.text
    assert station.entity("厂商", "甲公司") == station.entity("厂商", "Company A") == owner
    assert station.entity("芯片", "N-100", brand="甲公司") == product
    assert station.entity("芯片", "N-100", brand="Company A", variant="L") == variant
    for child, parent in ((duplicate, owner), (old_product, product)):
        assert db.one("SELECT canonical_entity_id FROM entities WHERE id=?", (child,))["canonical_entity_id"] == parent
    stamp = revision(duplicate)
    client.post("/api/industry/edits", data=dict(csrf=csrf, id=duplicate, action="separate", stamp=stamp))
    assert station.entity("厂商", "甲公司") == duplicate
    with db.open_database() as c:
        assert "甲公司" not in atlas.vendor_names(c)
    assert "已人工分离" in client.post("/api/industry/edits", data=dict(form, stamp=revision(owner))).text


def test_alias_rejects_conflicting_owners_and_missing_removal(client, csrf):
    first = station.entity("厂商", "甲")
    second = station.entity("厂商", "乙")
    form = dict(csrf=csrf, id=first, action="alias", alias="Shared", stamp=revision(first))
    path = "/api/industry/edits"
    assert "厂商别名已更新" in client.post(path, data=form).text
    other = dict(form, id=second, stamp=revision(second))
    assert "已属于其他厂商" in client.post(path, data=dict(other, alias="SHARED")).text
    assert station.entity("厂商", "Shared") == first
    assert "别名不存在" in client.post(path, data=dict(other, action="remove_alias")).text
    assert "厂商别名已更新" in client.post(path, data=dict(form, action="remove_alias", stamp=revision(first))).text
    assert station.entity("厂商", "Shared") not in (first, second)
    assert not db.query("PRAGMA foreign_key_check")


def test_inherited_vendor_alias_has_one_owner_after_separation(client, csrf):
    first = station.entity("厂商", "甲公司")
    second = station.entity("厂商", "Company A")

    def edit(identifier, action, alias=""):
        return client.post("/api/industry/edits", data=dict(
            csrf=csrf, id=identifier, action=action, alias=alias, stamp=revision(identifier),
        ))

    assert "厂商别名已更新" in edit(first, "alias", "Lab").text
    assert "厂商别名已更新" in edit(second, "alias", "甲公司").text
    assert station.entity("厂商", "Lab") == second
    assert "别名已登记" in edit(second, "alias", "LAB").text
    stamp = revision(second)
    edit(first, "separate")
    assert station.entity("厂商", "Lab") == first
    stale = dict(csrf=csrf, id=second, action="alias", alias="Other", stamp=stamp)
    response = client.post("/api/industry/edits", data=stale)
    assert "对象已更新" in response.text


@pytest.mark.parametrize("predicate", ["具有变体", "对应料号"])
def test_product_relations_use_registered_vendor_aliases(predicate):
    owner = station.entity("厂商", "Company A")
    stamp = revision(owner)
    quote = f"Company A Base {predicate} 甲公司 Base 16G"
    chunk = product_chunk(quote)
    with db.transaction() as c:
        atlas.edit_vendor_alias(c, owner, "甲公司", stamp=stamp)
        item = atlas.Assertion(
            source=atlas.Node(kind="加速模组", name="Base", brand="Company A"),
            target=atlas.Node(kind="加速模组", name="Base 16G", brand="甲公司"),
            predicate=predicate, chunk_id=chunk["id"], quote=quote,
        )
        fact = atlas.save(c, item)
    assert db.one("SELECT predicate FROM current_facts WHERE id=?", (fact,))["predicate"] == predicate
    terms = atlas.catalog()["terms"]
    atlas.validate(item, chunk, terms)
    item.target.brand = "Other"
    with pytest.raises(ValueError, match="品牌"):
        atlas.validate(item, chunk, terms)


@pytest.mark.parametrize("owner_name, alias", [("Δ Test", "星岚"), ("星岚", "Δ Test")])
def test_vendor_identity_is_consistent_across_review_search_and_compare(client, csrf, owner_name, alias):
    quote = "Δ Test 提供 Z-71 系列。星岚、Other 分别提供同名 Z-71 芯片。"
    chunk = product_chunk(quote)
    owner = station.entity("厂商", owner_name)
    duplicate = station.entity("厂商", alias)
    with db.transaction() as c:
        for maker, kind in (("Δ Test", "产品系列"), ("星岚", "芯片"), ("Other", "芯片")):
            atlas.save(c, atlas.Assertion(
                source=atlas.Node(kind="厂商", name=maker), predicate="提供产品",
                target=atlas.Node(kind=kind, name="Z-71", brand=maker), chunk_id=chunk["id"], quote=quote,
            ))
    form = dict(csrf=csrf, action="alias", id=owner, alias=alias, stamp=revision(owner))
    assert "厂商别名已更新" in client.post("/api/industry/edits", data=form).text
    series = station.entity("产品系列", "Z-71", brand=alias)
    chip = station.entity("芯片", "Z-71", brand=owner_name)
    variant = station.entity("芯片", "Z-71", brand="Δ Test", variant="L")
    review = client.get("/map?view=review").context
    assert {r["id"] for r in review["identities"]} == {chip, variant}
    case, = [r for r in review["cases"] if r["predicate"] == "属于系列"]
    assert (case["node"]["entity_id"], case["other"]["entity_id"]) == (series, chip)
    for name in (owner_name, alias):
        result = client.get("/api/industry/search", params={"q": name, "kind": "芯片"}).json()
        assert {r["id"] for r in result["items"]} == {chip, variant}
    other = station.entity("厂商", "Other")
    selected = {"id": [duplicate, chip, owner, other]}
    items = client.get("/api/industry/compare", params=selected).json()["items"]
    assert [r["id"] for r in items] == [owner, chip, other]
    assert client.get("/map", params=selected).context["basket"] == items
    assert client.get("/map", params=dict(selected, view="compare")).context["comparison"]["items"] == items


def test_alias_change_checks_revision_and_preserves_other_vendors(client, csrf):
    owner = station.entity("厂商", "Research Lab")
    form = dict(csrf=csrf, id=owner, action="alias", alias="研究实验室")
    path = "/api/industry/edits"
    assert "对象已更新" in client.post(path, data=form).text
    form["stamp"] = revision(owner)
    assert "厂商别名已更新" in client.post(path, data=form).text
    assert "对象已更新" in client.post(path, data=dict(form, alias="新名称")).text
    assert "对象已更新" in client.post(path, data=dict(form, action="remove_alias")).text
    assert station.entity("厂商", "研究实验室") == owner
    assert station.entity("厂商", "新名称") != owner


def test_vendor_suffix_is_a_word_and_review_does_not_merge(client):
    for name in ("Shanghai", "Shangh", "Alpha", "Alpha AI, Inc."):
        station.entity("厂商", name)
    cases = client.get("/map?view=review").context["cases"]
    assert [(c["node"]["name"], c["other"]["name"]) for c in cases] == [("Alpha", "Alpha AI, Inc.")]
    assert db.one("SELECT count(*) n FROM entities WHERE kind='厂商' AND canonical_entity_id IS NULL")["n"] == 4
