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


def test_trace_and_compare_real_board(client, csrf, rock):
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
    assert client.get("/api/industry/compare", params={"id": ids + [root]}).status_code == 200
    assert "厂商验证" in client.get("/map?view=compare", params={"view": "compare", "id": ids}).text
    assert "同平台可选组件" in client.get(f"/map/entity/{ids[0]}").text
    assert item.quote in client.get(f"/map/fact/{identifier}").text
    assert client.get(f"/api/industry/paths?center={root}").json()["items"] == []
    assert client.get("/api/industry/adoptions").json()["total"] == 0
    assert client.get("/api/industry/deployments?predicate=兼容设备").json()["total"] == 3
    panorama = client.post("/api/industry/network", json={}).json()
    assert next(n for n in panorama["nodes"] if n["kind"] == "加速模组")["count"] == 2
    board = next(n["id"] for n in graph["nodes"] if n["name"] == "ROCK 5B")
    radxa = station.entity("厂商", "Radxa")
    stamp = db.one("SELECT updated_at FROM entities WHERE id=?", (radxa,))["updated_at"]
    res_alias = client.post("/api/industry/edits", data={
        "csrf": csrf, "action": "alias", "id": radxa, "alias": "瑞莎", "stamp": stamp,
    })
    assert "厂商别名已更新" in res_alias.text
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
    assert all(edge["relations"] == edge["sources"] == 1 for edge in result["edges"])
    assert client.get("/map").context["view"] == "vendor"
    facets = client.get("/api/industry/facets", params={"q":"DX-M1"}).json()["items"]
    assert {f["value"] for f in facets} == {f"id:{i}" for i in ids}
    assert client.get("/api/industry/search", params={"facet": f"id:{root}"}).json()["items"][0]["id"] == board
    assert client.get("/api/industry/search", params={"since":"2020-01-01","date_kind":"business"}).json()["total"] == 0
    assert client.get("/api/industry/search", params={"since":"2020-01-01","date_kind":"recorded"}).json()["total"] == 4
    assert client.get("/api/industry/quality").json()["relations"] == 3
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


def test_completed_specs_reuse_task_for_current_rules(rock):
    _, _, item = rock
    version = db.one("SELECT version_id FROM document_chunks WHERE id=?", (item.chunk_id,))["version_id"]
    # 已完成的队列条目作为测试输入，重复提交必须在解析模型路由之前返回。
    with db.transaction() as c:
        task = c.execute("""INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at)
                            VALUES('industry','success','','','','',?)""", (db.now(),)).lastrowid
        c.execute("""INSERT INTO industry_queue(version_id,rules,status,task_id)
                     VALUES(?,?,'done',?)""", (version, atlas_jobs.SPEC_RULES, task))
    assert atlas_jobs.enqueue(version=version, specs_only=True) == task
    assert db.one("SELECT count(*) n FROM tasks")["n"] == 1
    assert not db.query("SELECT id FROM usage")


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
    assert result == {"nodes": [], "edges": []}
    center = db.one("SELECT subject FROM current_facts WHERE id=?", (identifier,))["subject"]
    item = client.get("/api/industry/branch", params={"center": center}).json()
    assert item["specifications"] == [{"name": "计算性能", "rows": [
        {"fact": identifier, "facts":[identifier], "sources":1, "conflict":0, "field":"芯片组", "value":"RK3588"}
    ]}]
    graph = client.get("/api/industry/graph", params={"center": center}).json()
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


def test_spec_rows_draft_and_resolution(client, csrf):
    quote = "DX-M1\nType: AI Accelerator\nAI Perf: 25 TOPS"
    _, chunk = source_chunk("DEEPX 产品目录", quote)
    version = db.one("SELECT version_id FROM document_chunks WHERE id=?", (chunk,))["version_id"]
    product = atlas.Node(name="DX-M1", kind="芯片", brand="DeepX")
    identifier = station.entity(product.kind, product.name, brand=product.brand)
    row = {"product": identifier, "field": "AI算力", "value": "25 TOPS", "line": 3}
    lines = [(chunk, text) for text in quote.splitlines()]
    entries, errors = atlas_jobs.specification_rows([dict(row, line=4), dict(row, product=0), row], lines, {identifier:product})
    assert len(entries) == 1 and len(errors) == 2
    assert errors[1]["original"] == [[3, chunk, "AI Perf: 25 TOPS"]]
    with db.transaction() as c:
        issue = c.execute("""INSERT INTO fact_revisions(action,snapshot,created_at,state)
            VALUES('提取异常',?,?,'open')""", (station.encode(dict(errors[0], version=version)), db.now())).lastrowid
        atlas_jobs.queue_version(c, version)
    _, other = source_chunk("Radxa ROCK 5B", "The ROCK 5B/5B+ is an elegant single-board computer (SBC) based on the RK3588 chipset.")
    with db.transaction() as c:
        atlas_jobs.queue_version(c, c.execute("SELECT version_id FROM document_chunks WHERE id=?", (other,)).fetchone()[0])
        c.execute("UPDATE industry_queue SET status='failed' WHERE version_id=?", (version,))
    assert [r["status"] for r in client.get("/map?view=sources").context["waiting"]] == ["failed", "ready"]
    form = {"csrf": csrf, "action": "fact", "predicate": "规格", "issue_id": issue, "chunk_id": chunk, "quote": quote,
            "reason": "核对产品目录", "details": station.encode(entries[0]["details"])}
    for side in ("source", "target"):
        form.update({f"{side}_{k}":v for k,v in product.model_dump().items()})
    draft = client.post("/api/industry/edits", data=dict(form, details="{"))
    assert draft.context["draft"]["quote"] == quote and draft.context["draft"]["details"] == "{"
    assert draft.template.name == "map.html" and "核对产品目录" in draft.text
    saved = client.post("/api/industry/edits", data=form)
    assert saved.template.name == "industry_fact.html"
    assert db.one("SELECT state,fact_id FROM fact_revisions WHERE id=?", (issue,)) == {
        "state":"resolved","fact_id":saved.context["fact"]["id"]}
    assert client.get("/map?view=review").context["open_count"] == 0
    client.post("/api/industry/edits", data={"csrf": csrf, "action": "issue", "issue_id": issue, "state": "open"})
    assert client.get("/map?view=review").context["open_count"] == 1


def test_measurement_conditions_and_multivalued_fields():
    from researcher.atlas_queries import comparison_reason

    assert {atlas.metric(x) for x in ("AI算力", "AI 算力", "AI処理性能", "算力")} == {"AI 算力"}
    assert atlas.metric("TDP") == atlas.metric("热设计功耗")
    assert atlas.metric("板面尺寸") == "尺寸"
    cells = [[{"details":{"value":v}, "conflict":[]}] for v in ("3 W", "5 W")]
    assert not comparison_reason("热设计功耗", cells)
    assert "精度" in comparison_reason("AI 算力", cells)
    quote = "对于 Linux(Ubuntu、Debian) 系统，你可以参考 DX-NPU-Driver 驱动安装 教程和 DX-RT 运行时安装 安装教程安装智核 DX-M1 / DX-M1M 所需的驱动和运行环境。"
    _, chunk = source_chunk("Radxa 兼容", quote)
    product = atlas.Node(name="DX-M1", kind="加速模组", brand="瑞莎")
    with db.transaction() as c:
        for value in ("Ubuntu", "Debian"):
            atlas.save(c, atlas.Assertion(source=product, target=product, predicate="规格", chunk_id=chunk, quote=quote,
                       details=atlas.Details(field="OS", value=value)))
    assert db.one("SELECT count(*) n FROM current_facts")["n"] == 2
    assert not db.query("SELECT * FROM active_conflicts")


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


def test_release_capabilities_and_classification(client, csrf):
    url = "https://github.com/hailo-ai/hailo_model_zoo/releases/tag/v2.20.0"
    quote = "v2.20.0\nModels-only update on top of v2.19.0 for Hailo-8 and Hailo-8L."
    _, version = station.save_document(Source("Hailo Model Zoo v2.20.0", url, quote, "网页原文"), None)
    software = atlas.Node(kind="软件", name="Hailo Model Zoo", category="模型库")
    release = atlas.Node(kind="软件版本", name="v2.20.0")
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, software.name, quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        atlas.save(c, atlas.Assertion(source=software, predicate="发布版本", target=release, chunk_id=chunk, quote=quote))
        for chip in ("Hailo-8", "Hailo-8L"):
            atlas.save(c, atlas.Assertion(
                source=atlas.Node(kind="软件版本", name="Hailo Model Zoo v2.20.0"),
                predicate="支持设备", target=atlas.Node(kind="芯片", name=chip, brand="Hailo"),
                chunk_id=chunk, quote=quote))
    owner = db.one("SELECT * FROM entities WHERE kind='软件'")
    versions = client.get("/api/industry/releases", params={"center":owner["id"]}).json()
    assert len(versions) == 1
    result = client.post("/api/industry/network", json={"view":"software","center":versions[0]["id"]}).json()
    assert len(result["edges"]) == 3
    assert {n["name"] for n in result["nodes"] if n["kind"]=="芯片"} == {"Hailo-8", "Hailo-8L"}
    assert client.get("/api/industry/search", params={"classification":"模型库"}).json()["total"] == 2
    form = {"csrf":csrf, "id":owner["id"], "stamp":owner["updated_at"], "action":"classify",
            "category":"模型库", "reason":"Hailo Model Zoo 发布说明"}
    assert "人工分类" in client.post("/api/industry/edits", data=form).text
    assert db.one("SELECT count(*) n FROM entity_classifications")["n"] == 1


def test_variant_overlap_keeps_both_sources(client, csrf):
    url = "https://deepx.ai/shop_now/"
    quote = "LEX SYSTEM\nROCK – 2I130DW\nAI Accelerator: DEEPX® DX-M1 M.2 LPDDR5x2"
    _, version = station.save_document(Source("DEEPX", url, quote, "网页原文"), None)
    device = atlas.Node(kind="整机", name="ROCK-2I130DW", brand="LEX SYSTEM")
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, device.name, quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        for variant in ("", "LPDDR5x2"):
            module = atlas.Node(kind="加速模组", name="DX-M1 M.2 Module", brand="DeepX", variant=variant)
            atlas.save(c, atlas.Assertion(source=device, predicate="包含组件", target=module, chunk_id=chunk, quote=quote))
    center = db.one("SELECT id FROM entities WHERE kind='整机'")["id"]
    response = client.post("/api/industry/network", json={"view":"vendor","center":center}).json()
    assert len(response["edges"]) == 1 and len(response["edges"][0]["facts"]) == 2
    assert client.get("/api/industry/search", params={"facet":module.name}).status_code == 422
    case = client.get("/map?view=review").context["cases"][0]
    form = dict(csrf=csrf, action="review_case", case_key=case["key"], id=center)
    client.post("/api/industry/edits", data=dict(form,decision="confirmed",previous="open",reason="原文明确同一组件的内存配置"))
    assert client.get("/map?view=review").context["case_count"] == 0
    assert client.get("/map?view=review&issue=confirmed").context["cases"][0]["key"] == case["key"]
    result = client.post("/api/industry/network", json={"view":"deployment"}).json()
    assert len(result["edges"]) == 1
    edge = result["edges"][0]
    assert sorted(edge["facts"]) == sorted(case["facts"]) == sorted(edge["conditions"][0]["facts"])
    assert "待核对" not in edge["label"]
    client.post("/api/industry/edits", data=dict(form,decision="open",previous="confirmed",reason="再次核对原文"))
    client.post("/api/industry/edits", data=dict(form,decision="dismissed",previous="open",reason="保留两项独立关系供核查"))
    assert len(client.get("/api/industry/branch",params={"center":center}).json()["components"]) == 2
    assert len(db.query("SELECT id FROM current_facts")) == 2


def test_confirm_release_from_review_keeps_original_version(client, csrf):
    url = "https://github.com/hailo-ai/hailo_model_zoo/releases/tag/v2.20.0"
    quote = "v2.20.0\nModels-only update on top of v2.19.0 for Hailo-8 and Hailo-8L."
    software = "Hailo Model Zoo"
    version_name = software + " v2.20.0"
    _, version = station.save_document(Source(version_name, url, quote, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, version_name, quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        fact = atlas.save(c, atlas.Assertion(
            source=atlas.Node(kind="软件版本", name=version_name), predicate="支持设备",
            target=atlas.Node(kind="芯片", name="Hailo-8", brand="Hailo"), chunk_id=chunk, quote=quote))
    release = db.one("SELECT subject FROM facts WHERE id=?", (fact,))["subject"]
    case = client.get("/map?view=review").context["cases"][0]
    form = client.get("/map", params={"view":"review", "candidate":case["key"]})
    assert form.context["draft"]["release_id"] == release
    assert 'name="release_id"' in form.text
    data = dict(form.context["draft"], csrf=csrf, action="fact", source_name=software, chunk_id=chunk,
                reason="核对 Hailo Model Zoo 发布说明", quote=quote)
    response = client.post("/api/industry/edits", data=data)
    assert response.template.name == "industry_fact.html"
    assert db.one("SELECT version_id FROM software_releases")["version_id"] == release
    assert client.get("/map?view=review").context["case_count"] == 0


def test_software_branch_is_not_a_public_release(client):
    url = "https://github.com/hailo-ai/hailo_model_zoo"
    quote = ("The Hailo-8 and Hailo-8L devices are supported on the Hailo Model Zoo v2.x branch, "
             "in combination with the Hailo Dataflow Compiler v3.x branch. "
             "The master branch is intended for Hailo-10 and Hailo-15 devices only.")
    _, version = station.save_document(Source("Hailo Model Zoo", url, quote, "网页原文"), None)
    software = atlas.Node(kind="软件", name="Hailo Model Zoo", category="模型库")
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, software.name, quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        for branch in ("v2.x", "master"):
            item = atlas.Assertion(source=software, predicate="关联版本",
                target=atlas.Node(kind="软件版本", name=branch), chunk_id=chunk, quote=quote)
            with pytest.raises(ValueError, match="版本用途"):
                atlas.save(c, item)
            item.details = atlas.Details(role="开发分支")
            atlas.save(c, item)
            assert station.entity("软件版本", f"{software.name} {branch}", connection=c) == c.execute(
                "SELECT id FROM entities WHERE name=?", (branch,)).fetchone()[0]
        with pytest.raises(ValueError, match="所属软件"):
            station.entity("软件版本", "master", connection=c)
    owner = db.one("SELECT id FROM entities WHERE kind='软件'")["id"]
    assert client.get("/api/industry/releases", params={"center":owner}).json() == []
    assert client.get("/map?view=review").context["case_count"] == 0
    assert client.get("/api/industry/search", params={"classification":"模型库"}).json()["total"] == 3
    options = {"view":"software", "predicate":"关联版本"}
    summary = client.post("/api/industry/network", json=options).json()
    assert len(summary["nodes"]) == 2 and len(summary["edges"][0]["facts"]) == 2
    expanded = client.post("/api/industry/network", json=dict(options,kinds={"软件版本":True})).json()
    assert {n["name"] for n in expanded["nodes"]} == {"Hailo Model Zoo","v2.x","master"}


def test_shared_accelerator_does_not_join_different_device_rows(client):
    rows = [("DFI", "EC710-ASL"), ("AAEON", "UP SQUARED 7100 EDGE")]
    quotes = [f"{brand}\n{device}\nAI Accelerator: DEEPX® DX-M1 M.2 LPDDR5x2" for brand,device in rows]
    text = "\n".join(quotes)
    _, version = station.save_document(Source("DEEPX", "https://deepx.ai/shop_now/", text, "网页原文"), None)
    module = atlas.Node(kind="加速模组", name="DX-M1 M.2 Module", brand="DeepX", variant="LPDDR5x2")
    with db.transaction() as c:
        station.save_document_chunk(c,version,0,0,None,"Industrial PCs",text)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        for (brand,device),quote in zip(rows,quotes):
            project = atlas.Node(kind="采用案例", name=f"{brand} {device}")
            system = atlas.Node(kind="整机", name=device, brand=brand)
            for node,verb in [(project,"采用产品"), (system,"包含组件")]:
                atlas.save(c,atlas.Assertion(source=node,predicate=verb,target=module,chunk_id=chunk,quote=quote))
    cases = client.get("/map?view=review").context["cases"]
    assert {(case["node"]["name"],case["other"]["name"]) for case in cases} == {
        (f"{brand} {device}", device) for brand,device in rows}


def test_software_overview_pages_only_show_related_objects(client):
    url = "https://github.com/hailo-ai/hailo_model_zoo/releases/tag/v2.20.0"
    models = ["SPAN","SPANF","DDRNet","PP-LiteSeg","BiSeNetV2","ByteTrack","ViT-GPT2","YOLO26-sem",
              "YOLO26-seg","YOLOv11-obb","PaddleOCR-v6","YamNet","MiVOLO","STARK-Lightning"]
    quote = ("v2.20.0\nModels-only update on top of v2.19.0 for Hailo-8 and Hailo-8L.\n"
             "Software stack unchanged: Dataflow Compiler v3.34.0 and HailoRT v4.24.0.\nNew Models:\n- "
             + "\n- ".join(models))
    library = atlas.Node(kind="软件", name="Hailo Model Zoo")
    release = atlas.Node(kind="软件版本", name="v2.20.0")
    _, version = station.save_document(Source(library.name, url, quote, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c,version,0,0,None,library.name,quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        atlas.save(c,atlas.Assertion(source=library,predicate="发布版本",target=release,chunk_id=chunk,quote=quote))
        source = atlas.Node(kind="软件版本",name="Hailo Model Zoo v2.20.0")
        for name in models:
            atlas.save(c,atlas.Assertion(source=source,predicate="支持模型",target=atlas.Node(kind="模型",name=name),
                                         chunk_id=chunk,quote=quote))
    network = "/api/industry/network"
    initial = client.post(network,json={"view":"software"}).json()
    assert len(initial["nodes"]) == 3 and len(initial["edges"]) == 2
    assert sum(len(e["facts"]) for e in initial["edges"]) == 15
    for index,names in enumerate([models[:12],models[12:]]):
        page = client.post(network,json={"view":"software","kinds":{"模型":True},"pages":{"分类:模型":index}}).json()
        assert {n["name"] for n in page["nodes"] if n["kind"]=="模型"} == set(names)
        assert [n["software_name"] for n in page["nodes"] if n["kind"]=="软件版本"] == [library.name]
        assert {e["predicate"] for e in page["edges"]} == {"支持模型"}
        assert len(page["edges"]) == len(names)
