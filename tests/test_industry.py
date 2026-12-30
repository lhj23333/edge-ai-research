import json

import pytest

from researcher import atlas, atlas_jobs, db, knowledge, station
from researcher.providers import Source


def source_chunk(name, passage):
    source = db.one("SELECT name,url FROM industry_sources WHERE name LIKE ?", (name + "%",))
    doc, version = station.save_document(Source(source["name"], source["url"], passage, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, source["name"], passage)
    return doc, db.one("SELECT id FROM document_chunks WHERE version_id=?", (version,))["id"]


@pytest.fixture
def rock():
    quote = "The ROCK 5B/5B+ is an elegant single-board computer (SBC) based on the RK3588 chipset."
    doc, chunk = source_chunk("Radxa ROCK 5B", quote)
    item = atlas.Assertion(
        source=atlas.Node(name="ROCK 5B", kind="单板计算机", brand="瑞莎"),
        predicate="搭载芯片",
        target=atlas.Node(name="RK3588", kind="芯片", brand="Rockchip"),
        chunk_id=chunk,
        quote=quote,
    )
    with db.transaction() as c:
        identifier = atlas.save(c, item, grade="厂商宣称")
    return doc, identifier, item


def test_trace_and_compare_real_board(client, rock):
    _, identifier, item = rock
    quote = "智核 DX-M1 / DX-M1M 产品目前实测可以搭配瑞莎多款单板计算机 (SBC) 使用。\n瑞莎兼容主板（实测）\n- ROCK 5A\n- ROCK 5B"
    _, chunk = source_chunk("Radxa 兼容", quote)
    with db.transaction() as c:
        assert atlas.save(c, item, grade="厂商宣称") == identifier
        for name in ("DX-M1", "DX-M1M"):
            atlas.save(
                c,
                atlas.Assertion(
                    source=atlas.Node(name="ROCK 5B", kind="单板计算机", brand="瑞莎"),
                    target=atlas.Node(name=name, kind="加速模组", brand="瑞莎"),
                    predicate="兼容设备",
                    details=atlas.Details(level="厂商验证"),
                    chunk_id=chunk,
                    quote=quote,
                ),
                grade="厂商宣称",
            )
    assert db.one("SELECT count(*) n FROM fact_evidence")["n"] == 3
    assert client.get("/api/industry/overview").json()["facts"] == 3
    root = client.get("/api/industry/search?q=RK3588&kind=芯片").json()["items"][0]["id"]
    graph = client.get(f"/api/industry/graph?center={root}&depth=2").json()
    assert {n["name"] for n in graph["nodes"]} == {"RK3588", "ROCK 5B", "DX-M1", "DX-M1M"}
    assert client.get(f"/api/industry/graph?center={root}&direction=out").json()["edges"] == []
    assert client.get(f"/api/industry/graph?center={root}&depth=2&limit=1").json()["remaining"] == 2
    ids = [n["id"] for n in graph["nodes"] if n["kind"] == "加速模组"]
    assert (
        client.get("/api/industry/compare", params={"id": ids}).json()["matrix"]["兼容设备"][0][0]["source"]
        == "ROCK 5B"
    )
    assert client.get("/api/industry/compare", params={"id": ids + [root]}).status_code == 422
    assert "厂商验证" in client.get("/map?view=compare", params={"view": "compare", "id": ids}).text
    assert "同平台可选组件" in client.get(f"/map/entity/{ids[0]}").text
    assert item.quote in client.get(f"/map/fact/{identifier}").text
    assert client.get(f"/api/industry/paths?center={root}").json()["items"] == []
    assert client.get("/api/industry/adoptions").json()["total"] == 0
    assert client.get("/api/industry/deployments?predicate=兼容设备").json()["total"] == 3
    panorama = client.post("/api/industry/network", json={}).json()
    assert next(n for n in panorama["nodes"] if n["kind"] == "加速模组")["count"] == 2
    board = next(n["id"] for n in graph["nodes"] if n["name"] == "ROCK 5B")
    assert station.entity("单板计算机", "ROCK 5B", brand="Radxa") == board
    assert station.entity("厂商", "Radxa") == station.entity("厂商", "瑞莎")
    assert client.get("/api/industry/search?q=瑞莎&kind=厂商").json()["total"] == 1
    assert client.get("/api/industry/branch", params={"center": board}).json()["facts"]
    assert client.post("/api/industry/network", json={"level": 4}).status_code == 422
    assert client.post("/api/industry/network", json={"grade": "客户确认"}).json()["nodes"] == []
    options = {"center": board, "branches": {str(board): {"兼容组件": True}}}
    result = client.post("/api/industry/network", json=options).json()
    assert {n["id"] for n in result["nodes"]} == {board, root, *ids}
    assert len(result["edges"]) == 3
    matches = client.get("/api/industry/common", params={"id": ids, "category": "兼容平台"}).json()
    assert len(matches["edges"]) == 2
    assert [m["id"] for m in matches["matches"] if m["scope"] == "共同"] == [board]
    assert client.get("/api/industry/common", params={"id": ids, "scope": "独有"}).json()["edges"] == []
    assert db.query("PRAGMA foreign_key_check") == []


def test_revision_and_evidence_invalidation(client, csrf, rock):
    doc, identifier, item = rock
    path = f"/api/industry/reviews/{identifier}"
    form = {"csrf": csrf, "revision": 1, "action": "pending", "reason": "核对型号"}
    client.post(path, data=form)
    assert not db.query("SELECT id FROM current_facts")
    assert client.post("/api/industry/network", json={}).json() == {"nodes": [], "edges": []}
    assert "版本已变化" in client.post(path, data=form).text
    client.post(path, data=dict(form, revision=2, action="published", chunk=item.chunk_id))
    assert db.one("SELECT manual FROM current_facts")["manual"]
    with db.transaction() as c:
        c.execute("UPDATE claims SET verification='人工核对发现不符' WHERE document_id=?", (doc,))
        knowledge.invalidate(doc, "人工核对发现不符", connection=c)
    assert not db.query("SELECT id FROM current_facts")
    assert db.one("SELECT revision FROM review_items")["revision"] == 4
    assert len(client.get(f"/api/industry/facts/{identifier}").json()["history"]) == 4
    assert (
        "没有有效" in client.post(path, data=dict(form, revision=4, action="published", chunk=item.chunk_id)).text
    )


def test_manual_entry_checks_source_and_quantity(client, csrf):
    quote = "4 x RK1828 AI Acceleration Cards (M.2, 4 x RM1828MC0 included)"
    _, chunk = source_chunk("Firefly", quote)
    form = {
        "csrf": csrf,
        "action": "fact",
        "source_kind": "开发套件",
        "source_name": "AIBOX QUA KIT",
        "predicate": "包含组件",
        "target_kind": "加速卡",
        "target_name": "RM1828MC0",
        "chunk_id": chunk,
        "details": json.dumps({"quantity": 4, "interface": "M.2"}),
        "quote": quote,
        "reason": "套件清单",
    }
    assert "引文与原文片段不符" in client.post("/api/industry/edits", data=dict(form, quote="AIBOX QUA KIT")).text
    assert "关系方向" in client.post("/api/industry/edits", data=dict(form, predicate="参与方")).text
    assert not db.query("SELECT id FROM facts")
    assert "已保存事实" in client.post("/api/industry/edits", data=form).text
    assert json.loads(db.one("SELECT details FROM current_facts WHERE predicate='包含组件'")["details"]) == {
        "quantity": 4,
        "interface": "M.2",
    }
    edge = client.post("/api/industry/network", json={"view": "deployment"}).json()["edges"][0]
    assert edge["details"] == {"quantity": 4, "interface": "M.2"}
    assert edge["grades"] == ["人工核对"]
    assert edge["target"] == db.one("SELECT id FROM entities WHERE name='AIBOX QUA KIT'")["id"]
    assert atlas_jobs.schedule(False) is None


def test_catalog_and_aliases(client, csrf, rock):
    _, identifier, _ = rock
    path = "/api/industry/edits"
    client.post(path, data={"csrf": csrf, "action": "term", "category": "终端类型", "term": "AI 摄像机"})
    assert "AI 摄像机" in atlas.catalog()["terms"]["终端类型"]
    previous = db.one("SELECT subject FROM current_facts")["subject"]
    target = station.entity("单板计算机", "Radxa ROCK 5B")
    stamp = db.one("SELECT updated_at FROM entities WHERE id=?", (previous,))["updated_at"]
    form = {"csrf": csrf, "id": previous, "stamp": stamp, "target": target, "action": "merge"}
    client.post(path, data=form)
    profile = client.get(f"/api/industry/entities/{target}").json()
    assert profile["facts"][0]["id"] == identifier
    alias = profile["aliases"][0]
    client.post(path, data=dict(form, action="separate", stamp=alias["updated_at"]))
    assert db.one("SELECT subject FROM current_facts")["subject"] == previous
    assert db.one("PRAGMA integrity_check")["integrity_check"] == "ok"


def test_paths_and_archive_restore(client, csrf):
    quote = "The core board CORE-3588L is equipped with Rockchip's octa-core 64-bit RK3588 processor"
    _, chunk = source_chunk("Firefly", quote)
    chip = atlas.Node(kind="芯片", name="RK3588")
    board = atlas.Node(kind="核心板", name="CORE-3588L")
    maker = atlas.Node(kind="厂商", name="Rockchip")
    with db.transaction() as c:
        for a, verb, b in [(maker, "提供产品", chip), (board, "搭载芯片", chip)]:
            atlas.save(
                c,
                atlas.Assertion(source=a, predicate=verb, target=b, chunk_id=chunk, quote=quote),
                manual=True,
                reason="核对 Firefly 核心板产品介绍",
            )
    identifier = db.one("SELECT id FROM entities WHERE kind='芯片'")["id"]
    url = f"/api/industry/paths?center={identifier}"
    paths = client.get(url).json()["items"]
    assert [n["name"] for n in paths[0]["nodes"]] == ["Rockchip", "RK3588", "CORE-3588L"]
    assert "搭载于" in client.get(f"/map?center={identifier}").text
    for action in ("archive", "restore"):
        stamp = db.one("SELECT updated_at FROM entities WHERE id=?", (identifier,))["updated_at"]
        client.post("/api/industry/edits", data={"id": identifier, "action": action, "stamp": stamp, "csrf": csrf})
        assert bool(client.get(url).json()["items"]) == (action == "restore")


def test_queue_only_accepts_current_original(rock):
    doc, identifier, item = rock
    version = db.one("SELECT version_id FROM document_chunks WHERE id=?", (item.chunk_id,))["version_id"]
    with db.transaction() as c:
        atlas_jobs.queue_version(c, version)
        atlas_jobs.queue_version(c, version)
    assert db.one("SELECT count(*) n FROM industry_queue")["n"] == 1
    with db.transaction() as c:
        atlas_jobs.queue_version(c, version, atlas_jobs.SPEC_RULES)
        atlas_jobs.queue_version(c, version)
        atlas_jobs.queue_version(c, version, atlas_jobs.SPEC_RULES)
    assert {r["rules"] for r in db.query("SELECT rules FROM industry_queue")} == {
        atlas_jobs.RULES, atlas_jobs.SPEC_RULES
    }
    source_chunk("Radxa ROCK 5B", "SoC | Rockchip RK3588")
    with pytest.raises(ValueError, match="当前版本"), db.transaction() as c:
        atlas_jobs.queue_version(c, version)
    assert db.one("SELECT status FROM facts WHERE id=?", (identifier,))["status"] == "pending"
    assert db.one("SELECT count(*) n FROM document_versions WHERE document_id=?", (doc,))["n"] == 2


def test_map_identity_and_versions(client, csrf):
    chip = station.entity("芯片", "DX-M1", brand="DeepX")
    module = station.entity("加速模组", "DX-M1", brand="瑞莎")
    product = station.entity("加速模组", "DX-M1 M.2 Module", brand="DeepX")
    variant = station.entity("加速模组", "DX-M1 M.2 Module", brand="DeepX", variant="LPDDR5x2")
    db.initialize()
    assert len({chip, module, product, variant}) == 4
    assert db.one("SELECT count(*) n FROM entities WHERE canonical_entity_id IS NULL")["n"] == 4
    assert "档案身份待复核" in client.get("/map?view=review").text
    for i in (product, variant):
        stamp = db.one("SELECT updated_at FROM entities WHERE id=?", (i,))["updated_at"]
        client.post("/api/industry/edits", data={"csrf": csrf, "action": "distinct", "id": i, "stamp": stamp})
    assert "档案身份待复核" not in client.get("/map?view=review").text


def test_specs_are_properties(client):
    quote = "The ROCK 5B/5B+ is an elegant single-board computer (SBC) based on the RK3588 chipset."
    _, chunk = source_chunk("Radxa ROCK 5B", quote)
    board = atlas.Node(kind="单板计算机", name="ROCK 5B", brand="Radxa")
    with db.transaction() as c:
        identifier = atlas.save(c, atlas.Assertion(
            source=board, target=board, predicate="规格", chunk_id=chunk, quote=quote,
            details=atlas.Details(field="芯片组", value="RK3588"),
        ), grade="厂商宣称")
    result = client.post("/api/industry/network", json={"level": 3}).json()
    assert not result["edges"]
    assert len(result["nodes"]) == 1
    assert result["nodes"][0]["specs"] == [
        {"id": identifier, "field": "芯片组", "value": "RK3588", "grades": ["厂商宣称"]}
    ]
    graph = client.get("/api/industry/graph", params={"center": result["nodes"][0]["id"]}).json()
    assert graph["edges"] == [] and graph["nodes"][0]["specs"][0]["id"] == identifier


def test_spec_evidence_and_manual_revisions():
    chip = atlas.Node(kind="芯片", name="RK3588", brand="Rockchip")
    firefly = ("The core board CORE-3588L is equipped with Rockchip's octa-core 64-bit RK3588 processor, "
               "featuring an ARM Mali-G610 MP4 quad-core GPU and a built-in NPU with 6 TOPS of computing power.")
    radxa = ("| SoC | Rockchip RK3588 |  | \n"
             "| CPU | Quad-core Cortex-A76 up to 2.4GHz Quad-small-core Cortex-A55 up to 1.8GHz |  | \n"
             "| GPU | Mali G610MP4 supports OpenGLES 1.1/2.0/3.2 OpenCL 1.1/1.2/2.2 Vulkan 1.1 and 1.2 |  | \n"
             "| NPU | NPU supports INT4/INT8/INT16/FP16/BF16 and TF32 acceleration with up to 6TOPs of computation power. |  |")
    _, first = source_chunk("Firefly", firefly)
    _, second = source_chunk("Radxa ROCK 5B", radxa)

    def spec(chunk, quote, field, value):
        return atlas.Assertion(source=chip, target=chip, predicate="规格", chunk_id=chunk, quote=quote,
                               details=atlas.Details(field=field, value=value))

    with db.transaction() as c:
        perf = atlas.save(c, spec(first, firefly, "NPU算力", "6 TOPS"), manual=True)
        cpu = atlas.save(c, spec(first, firefly, "CPU", "八核 64 位"), manual=True)
        for _ in range(2):
            assert atlas.save(c, spec(second, radxa, "NPU算力", "6TOPS"), grade="厂商宣称") == perf
        conflict = atlas.save(c, spec(second, radxa, "CPU", "四核 Cortex-A76 最高 2.4GHz，四核 Cortex-A55 最高 1.8GHz"),
                              grade="厂商宣称")
    assert db.one("SELECT count(*) n FROM fact_evidence WHERE fact_id=?", (perf,))["n"] == 2
    assert {r["id"] for r in db.query("SELECT id FROM current_facts WHERE manual AND revision=1")} == {cpu, perf}
    assert "冲突" in db.one("SELECT reason FROM review_items WHERE id=?", (conflict,))["reason"]
    assert {(r["fact"],r["peer"]) for r in db.query("SELECT * FROM active_conflicts")} == {(cpu,conflict),(conflict,cpu)}


def test_software_version_identity_and_brand_scope(rock):
    board = station.entity("单板计算机", "ROCK 5B")
    assert board != station.entity("单板计算机", "ROCK 5B", brand="瑞莎")
    owners = [station.entity("软件", name) for name in ("DX-AllSuite", "DX-COM", "DX-RT", "DX-APP")]
    releases = [station.entity("软件版本", "v2.5.0", software_id=i) for i in owners]
    assert len(set(releases)) == 4
    assert station.entity("软件版本", "v2.5.0", software_id=owners[1]) == releases[1]
    with pytest.raises(ValueError, match="所属软件"):
        station.entity("软件版本", "v2.5.0")
    assert "dx_com.__version__" in atlas.visible_text("print(dx_com.__version__)")


def test_preserve_evidence_on_counter_update():
    url = "https://www.hyundaimotorgroup.com/en/news/hyundai-motor-groups-robotics-lab-unveils-physical-ai-implementation-plan-with-deepx-at-ces-foundry-2026"
    title = "Hyundai Motor Group’s Robotics LAB Unveils Physical AI Implementation Plan with DEEPX at CES Foundry 2026"
    quote = "DAL-e Delivery, an advanced delivery robot currently in the demonstration and validation phase."

    def article(count):
        return Source(title, url, f"- January 9, 2026 (KST)\n- 분량9min\n- 조회수 {count}Views\n{quote}", "网页原文")

    doc, first = station.save_document(article("16,844"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, first, 0, 0, None, title, article("16,844").content)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (first,)).fetchone()[0]
        fact = atlas.save(c, atlas.Assertion(
            source=atlas.Node(kind="整机", name="DAL-e Delivery"), predicate="应用于",
            target=atlas.Node(kind="业务场景", name="配送"), chunk_id=chunk, quote=quote))
    _, latest = station.save_document(article("16,854"), None)
    assert db.one("SELECT id FROM current_facts WHERE id=?", (fact,))
    assert db.one("""SELECT e.fact_id FROM fact_evidence e JOIN document_chunks c ON e.chunk_id=c.id
        WHERE c.version_id=? AND e.fact_id=?""", (latest, fact))
    assert db.one("SELECT id FROM fact_revisions WHERE fact_id=? AND action LIKE '引文%'", (fact,))
    station.save_document(Source(title, url, title, "网页原文"), None)
    assert db.one("""SELECT count(*) n FROM entity_mentions WHERE fact_id=?""",(fact,))["n"] == 4
    assert knowledge.current_version(doc) != latest
    assert db.one("SELECT status FROM facts WHERE id=?", (fact,))["status"] == "pending"


def test_archive_rejects_interstitial_and_preserves_code_and_table():
    from lxml import html

    from researcher.document_text import html_table

    url = "https://www.aaeon.com/"
    denied = b"Please wait while your request is being verified..."
    with pytest.raises(knowledge.EmptyBody, match="验证"):
        knowledge.archive_resource(knowledge.Resource(url, 200, {"content-type":"text/plain"}, denied), url, None)
    assert not db.query("SELECT id FROM documents") and not db.query("SELECT * FROM industry_queue")
    table = html.fromstring("""<table><tr><th>Model</th><th>ROCK 5B</th><th>ROCK 5B+</th></tr>
        <tr><td>SoC</td><td colspan="2">Rockchip RK3588</td></tr>
        <tr><td rowspan="2">CPU</td><td colspan="2">Quad-core Cortex-A76 up to 2.4GHz</td></tr>
        <tr><td colspan="2">Quad-small-core Cortex-A55 up to 1.8GHz</td></tr></table>""")
    rows = html_table(table).splitlines()
    assert rows[1] == "SoC | ROCK 5B: Rockchip RK3588 | ROCK 5B+: Rockchip RK3588"
    assert rows[3].startswith("CPU | ROCK 5B: Quad-small-core")
    assert "dx_com.__version__" in atlas.visible_text("`dx_com.__version__`")


def test_conflicting_accessory_brands_are_reviewed():
    system = atlas.Node(kind="部署方案", name="Raspberry Pi 5 + AI HAT+")
    boards = [
        ("Sixfab AI HAT+", "Sixfab", "https://sixfab.com/", "Sixfab AI HAT+"),
        ("AI HAT+", "Raspberry Pi", "https://pip-assets.raspberrypi.com/categories/1081-raspberry-pi-ai-hat/documents/RP-008133-DS-1-raspberry-pi-ai-hat-plus-product-brief.pdf",
         "The AI HAT+ communicates using Raspberry Pi 5’s PCIe Gen 3 interface."),
    ]
    facts = []
    for name,brand,url,quote in boards:
        _, version = station.save_document(Source(name,url,quote,"公开摘录"),None)
        with db.transaction() as c:
            station.save_document_chunk(c,version,0,0,None,name,quote)
            chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
            facts.append(atlas.save(c,atlas.Assertion(source=system, predicate="包含组件",
                target=atlas.Node(kind="扩展板",name=name,brand=brand), quote=quote, chunk_id=chunk)))
    assert db.one("SELECT id FROM current_facts")["id"] == facts[0]
    assert db.one("SELECT id FROM review_items")["id"] == facts[1]
    assert db.one("SELECT peer FROM active_conflicts WHERE fact=?", (facts[0],))["peer"] == facts[1]
