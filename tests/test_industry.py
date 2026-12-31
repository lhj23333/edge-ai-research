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
    board = client.get("/api/industry/search?q=ROCK 5B&kind=单板计算机").json()["items"][0]["id"]
    ids = [r["id"] for r in client.get("/api/industry/search?kind=加速模组").json()["items"]]
    assert len(ids) == 2
    assert (
        client.get("/api/industry/compare", params={"id": ids}).json()["matrix"]["兼容设备"][0][0]["source"]
        == "ROCK 5B"
    )
    assert client.get("/api/industry/compare", params={"id": ids + [root]}).status_code == 200
    assert "厂商验证" in client.get("/map?view=compare", params={"view": "compare", "id": ids}).text
    assert "同平台可选组件" in client.get(f"/map/entity/{ids[0]}").text
    assert item.quote in client.get(f"/map/fact/{identifier}").text
    radxa = station.entity("厂商", "Radxa")
    stamp = db.one("SELECT updated_at FROM entities WHERE id=?", (radxa,))["updated_at"]
    res_alias = client.post("/api/industry/edits", data={
        "csrf": csrf, "action": "alias", "id": radxa, "alias": "瑞莎", "stamp": stamp,
    })
    assert "厂商别名已更新" in res_alias.text
    assert station.entity("单板计算机", "ROCK 5B", brand="Radxa") == board
    assert station.entity("厂商", "Radxa") == station.entity("厂商", "瑞莎")
    assert client.get("/api/industry/search?q=瑞莎&kind=厂商").json()["total"] == 1
    assert client.get("/map").context["view"] == "sankey"
    ranked = client.get("/api/industry/search", params={"view": "compare", "prefer_kind": "加速模组"}).json()["items"]
    assert ranked[0]["kind"] == "加速模组"
    atlas_all = client.get("/api/industry/atlas", params={"chip_role": "all"}).json()
    assert atlas_all["kpis"]["chips"] >= 1
    assert any(c["name"] == "RK3588" for c in atlas_all["chips"])
    topo = client.get(f"/api/industry/topology/{board}").json()
    assert topo["entity"]["name"] == "ROCK 5B"
    assert topo["track_a"]["host"]["name"] == "RK3588"
    assert topo["track_b"]["module"]["kind"] == "加速模组"
    related = client.get("/api/industry/search", params={"related_id": root}).json()
    assert [r["id"] for r in related["items"]] == [board]
    assert not client.get("/api/industry/search", params={"related_id": root, "predicate": "兼容设备"}).json()["items"]
    assert client.get("/api/industry/search", params={"since":"2020-01-01","date_kind":"business"}).json()["total"] == 0
    assert client.get("/api/industry/search", params={"since":"2020-01-01","date_kind":"recorded"}).json()["total"] == 4
    assert db.query("PRAGMA foreign_key_check") == []


def test_revision_and_evidence_invalidation(client, csrf, rock):
    doc, identifier, item = rock
    path = f"/api/industry/reviews/{identifier}"
    form = {"csrf": csrf, "revision": 1, "action": "pending", "reason": "核对型号"}
    client.post(path, data=form)
    assert not db.query("SELECT id FROM current_facts")
    assert client.get("/api/industry/atlas").json()["chips"] == []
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
    kit_id = db.one("SELECT id FROM entities WHERE name='AIBOX QUA KIT'")["id"]
    topo = client.get(f"/api/industry/topology/{kit_id}").json()
    assert topo["track_b"]["module"]["name"] == "RM1828MC0"
    assert topo["track_b"]["module"]["quantity"] == 4
    assert topo["track_b"]["module"]["interface"] == "M.2"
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


def test_chip_topology_and_archive_restore(client, csrf):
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
    topo = client.get(f"/api/industry/topology/{identifier}").json()
    assert topo["entity"]["vendor"] == "Rockchip"
    assert [d["name"] for d in topo["downstream"]["devices"]] == ["CORE-3588L"]
    assert client.get(f"/map?view=topology&entity={identifier}").status_code == 200
    for action in ("archive", "restore"):
        stamp = db.one("SELECT updated_at FROM entities WHERE id=?", (identifier,))["updated_at"]
        client.post("/api/industry/edits", data={"id": identifier, "action": action, "stamp": stamp, "csrf": csrf})
        chips = client.get("/api/industry/atlas", params={"chip_role": "all"}).json()["chips"]
        assert any(c["id"] == identifier for c in chips) == (action == "restore")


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
    assert client.get("/api/industry/atlas").json()["chips"] == []
    center = db.one("SELECT subject FROM current_facts WHERE id=?", (identifier,))["subject"]
    topo = client.get(f"/api/industry/topology/{center}").json()
    assert topo["inspector"]["specifications"] == [{"name": "计算性能", "rows": [
        {"facts": [identifier], "sources": 1, "conflict": 0, "field": "芯片组", "value": "RK3588"}
    ]}]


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
    chip = db.one("SELECT id FROM entities WHERE name='Hailo-8'")["id"]
    topo = client.get(f"/api/industry/topology/{chip}").json()
    assert any(s["name"] == "Hailo Model Zoo" for s in topo["dock"]["software"])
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
    assert client.get("/api/industry/search", params={"related_id": module.name}).status_code == 422
    for row in db.query("SELECT id FROM entities WHERE kind='加速模组'"):
        records = client.get("/api/industry/search", params={"related_id": row["id"]}).json()
        assert [result["id"] for result in records["items"]] == [center]
    case = client.get("/map?view=review").context["cases"][0]
    form = dict(csrf=csrf, action="review_case", case_key=case["key"], id=center)
    client.post("/api/industry/edits", data=dict(form,decision="confirmed",previous="open",reason="原文明确同一组件的内存配置"))
    assert client.get("/map?view=review").context["case_count"] == 0
    assert client.get("/map?view=review&issue=confirmed").context["cases"][0]["key"] == case["key"]
    topo = client.get(f"/api/industry/topology/{center}").json()
    assert topo["track_b"]["module"]["name"] == "DX-M1 M.2 Module"
    relation, = topo["inspector"]["relations"]["upstream"]
    assert sorted(relation["facts"]) == sorted(case["facts"])
    assert "已确认" in relation["review"]
    client.post("/api/industry/edits", data=dict(form,decision="open",previous="confirmed",reason="再次核对原文"))
    client.post("/api/industry/edits", data=dict(form,decision="dismissed",previous="open",reason="保留两项独立关系供核查"))
    assert len(db.query("SELECT id FROM current_facts")) == 2
    relations = client.get(f"/api/industry/topology/{center}").json()["inspector"]["relations"]["upstream"]
    assert len(relations) == 2
    assert all(len(r["facts"]) == 1 and not r["review"] for r in relations)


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
    assert db.query("SELECT * FROM software_releases WHERE software_id=?", (owner,)) == []
    assert client.get("/map?view=review").context["case_count"] == 0
    assert client.get("/api/industry/search", params={"classification":"模型库"}).json()["total"] == 3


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


def test_atlas_normalization_and_dual_track_topology(client):
    quote = (
        "Advantech AIR-150 industrial PC pairs an Intel Core i5-1345UE host processor with "
        "Hailo-8 M.2 acceleration module powered by Hailo-8 (26 TOPS) and 8852BE Wi-Fi, "
        "running HailoRT and YOLOv8 for industrial visual inspection."
    )
    _, version = station.save_document(Source("Advantech AIR-150", "https://www.advantech.com/air-150", quote, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, "Advantech AIR-150", quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        hailo = atlas.Node(kind="厂商", name="Hailo")
        advantech = atlas.Node(kind="厂商", name="Advantech")
        chip = atlas.Node(kind="芯片", name="Hailo-8", brand="Hailo")
        cpu = atlas.Node(kind="芯片", name="Core i5-1345UE", brand="Intel")
        wifi = atlas.Node(kind="芯片", name="8852BE", brand="Realtek")
        mod = atlas.Node(kind="加速模组", name="Hailo-8 M.2", brand="Hailo")
        dev = atlas.Node(kind="整机", name="AIR-150", brand="Advantech")
        sub_sku = atlas.Node(kind="整机", name="AIR-150-S44A1", brand="Advantech")
        sw = atlas.Node(kind="软件", name="HailoRT")
        model = atlas.Node(kind="模型", name="YOLOv8")
        case = atlas.Node(kind="采用案例", name="AIR-150 产线视觉质检")
        ind = atlas.Node(kind="行业领域", name="工业制造")
        for a, verb, b, details in [
            (hailo, "承担角色", atlas.Node(kind="产业角色", name="加速器厂商"), {}),
            (hailo, "提供产品", chip, {}),
            (advantech, "提供产品", dev, {}),
            (mod, "搭载芯片", chip, {}),
            (dev, "包含组件", mod, {"interface": "M.2"}),
            (sub_sku, "包含组件", mod, {}),
            (sub_sku, "搭载芯片", cpu, {}),
            (dev, "包含组件", wifi, {"role": "板载WiFi"}),
            (sw, "支持设备", chip, {}),
            (sw, "支持模型", model, {}),
            (case, "案例设备", sub_sku, {}),
            (case, "所属行业", ind, {}),
            (chip, "规格", chip, {"field": "AI 算力", "value": "26 TOPS"}),
            (dev, "规格", dev, {"field": "AI 算力", "value": "26 TOPS"}),
            (dev, "规格", dev, {"field": "算力", "value": "26 TOPS"}),
        ]:
            atlas.save(c, atlas.Assertion(source=a, predicate=verb, target=b, details=atlas.Details(**details), chunk_id=chunk, quote=quote))

    data = client.get("/api/industry/atlas").json()
    # Discrete NPU filter keeps Hailo-8 and excludes host Intel CPU and Realtek Wi-Fi peripheral
    assert [c["name"] for c in data["chips"]] == ["Hailo-8"]
    assert data["kpis"]["devices"] == 1
    assert data["devices"][0]["name"] == "AIR-150"
    assert data["devices"][0]["folded_count"] == 1
    assert data["devices"][0]["has_explicit_industry"] is True
    assert data["flows"]["chip_to_module"] and data["flows"]["module_to_device"] and data["flows"]["device_to_industry"]

    # 主控筛选只保留具备该处理器安装依据的具体型号。
    host_data = client.get("/api/industry/atlas", params={"chip_role": "host"}).json()
    assert [c["name"] for c in host_data["chips"]] == ["Core i5-1345UE"]
    assert host_data["chips"][0]["device_count"] == 1
    assert host_data["devices"][0]["name"] == sub_sku.name

    # Evidence filter recognizes verified grades (default atlas.save grade='人工核对')
    verified_data = client.get("/api/industry/atlas", params={"evidence": "verified"}).json()
    assert verified_data["kpis"]["devices"] == 1

    dev_id = data["devices"][0]["id"]
    topo = client.get(f"/api/industry/topology/{dev_id}").json()
    assert topo["entity"]["vendor"] == "Advantech"
    assert topo["entity"]["subject_role"] == "device"
    # 主控与案例仅在具体型号上有依据，不能随卡片归并转移到通用型号。
    assert topo["track_a"]["host"] is None
    assert not topo["downstream"]["cases"]
    sku, = topo["inspector"]["variants"]
    assert sku["id"] == host_data["devices"][0]["id"]
    specific = client.get(f"/api/industry/topology/{sku['id']}").json()
    assert specific["track_a"]["host"]["name"] == "Core i5-1345UE"
    assert [item["name"] for item in specific["downstream"]["cases"]] == [case.name]
    assert topo["track_b"]["vendor"]["name"] == "Hailo"
    assert topo["track_b"]["chip"]["name"] == "Hailo-8"
    assert topo["track_b"]["module"]["name"] == "Hailo-8 M.2"
    assert [s["name"] for s in topo["dock"]["software"]] == ["HailoRT"]
    assert [m["name"] for m in topo["dock"]["models"]] == ["YOLOv8"]
    # Duplicate synonymous compute specs deduplicated
    compute_rows = [r for sec in topo["inspector"]["specifications"] for r in sec["rows"] if r.get("value") == "26 TOPS"]
    assert len(compute_rows) == 1
    assert [v["name"] for v in topo["inspector"]["variants"]] == ["AIR-150-S44A1"]

    # Mode 4 Ecosystem Matrix exposes software, models, and vendors cleanly
    eco = client.get("/api/industry/ecosystem").json()
    assert eco["kpis"]["software_count"] == 1
    assert eco["kpis"]["model_count"] == 1
    assert eco["kpis"]["vendor_count"] == 2
    assert eco["models"]["rows"][0]["name"] == "YOLOv8"
    assert eco["models"]["rows"][0]["chip_count"] == 1


def test_honest_industry_scope_and_series_platform_promotion(client):
    quote = (
        "HP Engage One Pro supports HP AI Accelerator M.2 Card based on Hailo-10H. "
        "Seeed reComputer Industrial J3011 is based on Orin Nano. "
        "Hyundai Robotics LAB and DeepX collaborate on DAL-e Delivery robot."
    )
    _, version = station.save_document(Source("Multi-platform brief", "https://example.com/brief", quote, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, "Multi-platform brief", quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        hailo10 = atlas.Node(kind="芯片", name="Hailo-10H", brand="Hailo")
        hp_mod = atlas.Node(kind="加速模组", name="AI Accelerator M.2 Card", brand="HP")
        hp_pos = atlas.Node(kind="整机", name="Engage One Pro", brand="HP")
        orin = atlas.Node(kind="产品系列", name="Orin Nano", brand="NVIDIA")
        seeed = atlas.Node(kind="整机", name="reComputer Industrial J3011", brand="Seeed Studio")
        deepx = atlas.Node(kind="厂商", name="DeepX")
        dale = atlas.Node(kind="采用案例", name="DAL-e Delivery")
        for a, verb, b, details, manual in [
            (hp_mod, "搭载芯片", hailo10, {}, True),
            (hp_pos, "兼容设备", hp_mod, {"level": "厂商声明"}, False),
            (seeed, "基于平台", orin, {}, True),
            (dale, "参与方", deepx, {"role": "芯片合作方"}, True),
        ]:
            atlas.save(
                c,
                atlas.Assertion(source=a, predicate=verb, target=b, details=atlas.Details(**details), chunk_id=chunk, quote=quote),
                grade="人工核对" if manual else "厂商宣称",
                manual=manual,
            )

    full = client.get("/api/industry/atlas").json()
    # Orin Nano promoted from 产品系列; HP Engage One Pro is in 'compat' and 'unclassified' (ZERO fake industrial classification!)
    chip_names = {c["name"] for c in full["chips"]}
    assert {"Hailo-10H", "Orin Nano"} <= chip_names
    pos_dev = next(d for d in full["devices"] if d["name"] == "Engage One Pro")
    assert pos_dev["bucket_id"] == "compat"
    assert pos_dev["industry_ids"] == ["unclassified"]
    assert pos_dev["has_explicit_industry"] is False
    # Scope=integrated excludes compat-only HP POS while keeping integrated Orin Nano IPC
    integrated = client.get("/api/industry/atlas", params={"scope": "integrated"}).json()
    assert [d["name"] for d in integrated["devices"]] == ["reComputer Industrial J3011"]
    # Evidence=verified filters out vendor-claimed HP compat edge while keeping manually confirmed Orin Nano link
    verified = client.get("/api/industry/atlas", params={"evidence": "verified"}).json()
    assert [d["name"] for d in verified["devices"]] == ["reComputer Industrial J3011"]
    # Unlinked vendor-only case DAL-e Delivery is transparently surfaced in gaps (NOT silently dropped!)
    assert [cs["name"] for cs in full["gaps"]["unlinked_cases"]] == ["DAL-e Delivery"]
    # Topology for HP Engage One Pro attributes NPU vendor to Hailo (NOT HP!) and module vendor to HP
    topo = client.get(f"/api/industry/topology/{pos_dev['id']}").json()
    assert topo["track_b"]["vendor"]["name"] == "Hailo"
    assert topo["track_b"]["module"]["vendor"] == "HP"


def test_zero_hardcode_unknown_vendor_end_to_end(client, csrf):
    """Verify a completely unseen vendor/chip/module/host/system/SDK/model works end-to-end with zero code/JSON edits."""
    quote = (
        "NovaSilicon (诺瓦芯) unveils NS-900 discrete NPU (48 TOPS INT8) on NS-900 M.2 module. "
        "Helios IPC NovaBox X1 integrates SkyCore S5 (RISC-V host CPU) with NS-900 M.2 and RF-9000 Wi-Fi, "
        "running NovaRT v1.0.0 (depends on NovaCompiler) and NovaDet for industrial defect inspection."
    )
    _, version = station.save_document(Source("NovaSilicon Launch", "https://example.invalid/novasilicon", quote, "网页原文"), None)
    with db.transaction() as c:
        station.save_document_chunk(c, version, 0, 0, None, "NovaSilicon Launch", quote)
        chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
        nova = atlas.Node(kind="厂商", name="NovaSilicon")
        nova_dup = atlas.Node(kind="厂商", name="NovaSilicon Ltd.")
        helios = atlas.Node(kind="厂商", name="Helios IPC")
        npu = atlas.Node(kind="芯片", name="NS-900", brand="NovaSilicon", category="独立 AI 加速器")
        npu_bin = atlas.Node(kind="芯片", name="NS-900L", brand="NovaSilicon", category="独立 AI 加速器")
        cpu = atlas.Node(kind="芯片", name="SkyCore S5", brand="SkyCore", category="主控处理器")
        wifi = atlas.Node(kind="芯片", name="RF-9000", brand="RadioCorp", category="外设与连接芯片")
        mod = atlas.Node(kind="加速模组", name="NS-900 M.2", brand="NovaSilicon")
        box = atlas.Node(kind="整机", name="NovaBox X1", brand="Helios IPC")
        sw = atlas.Node(kind="软件", name="NovaRT", category="运行时")
        sw_ver = atlas.Node(kind="软件版本", name="v1.0.0")
        compiler = atlas.Node(kind="软件", name="NovaCompiler", category="编译器")
        model = atlas.Node(kind="模型", name="NovaDet", category="目标检测")
        case = atlas.Node(kind="采用案例", name="NovaBox 光学质检产线")
        for a, verb, b, details in [
            (nova, "提供产品", npu, {}),
            (nova, "提供产品", npu_bin, {}),
            (helios, "提供产品", box, {}),
            (mod, "搭载芯片", npu, {}),
            (box, "包含组件", mod, {"interface": "M.2"}),
            (box, "搭载芯片", cpu, {}),
            (box, "包含组件", wifi, {"role": "板载WiFi"}),
            (box, "设备类型", atlas.Node(kind="终端类型", name="工业计算机"), {}),
            (cpu, "采用架构", atlas.Node(kind="计算架构", name="CPU"), {}),
            (cpu, "规格", cpu, {"field": "架构", "value": "RISC-V 64-bit"}),
            (npu, "规格", npu, {"field": "AI 算力", "value": "48 TOPS INT8"}),
            (sw, "发布版本", sw_ver, {}),
            (sw, "支持设备", npu, {}),
            (sw, "依赖软件", compiler, {}),
            (sw, "支持模型", model, {}),
            (case, "案例设备", box, {}),
            (case, "所属行业", atlas.Node(kind="行业领域", name="工业制造"), {}),
        ]:
            atlas.save(c, atlas.Assertion(source=a, predicate=verb, target=b, details=atlas.Details(**details), chunk_id=chunk, quote=quote))
        # Also create an unmerged legal-suffix duplicate vendor to verify zero-hardcode duplicate detection
        station.entity(nova_dup.kind, nova_dup.name, connection=c)

    # 1. Duplicate vendor detection automatically proposes merging NovaSilicon <-> NovaSilicon Ltd.
    review_cases = client.get("/map?view=review").context["cases"]
    assert any(cs["issue"] == "疑似重复厂商待核对合并" and {cs["node"]["name"], cs["other"]["name"]} == {"NovaSilicon", "NovaSilicon Ltd."} for cs in review_cases)

    # 2. Register bilingual + legal-suffix aliases dynamically via UI endpoint
    nova_id = db.one("SELECT id FROM entities WHERE kind='厂商' AND name='NovaSilicon'")["id"]
    for alias_txt in ("诺瓦芯", "NovaSilicon Ltd."):
        stamp = client.get(f"/api/industry/entities/{nova_id}").json()["updated_at"]
        resp = client.post("/api/industry/edits", data={
            "csrf": csrf, "action": "alias", "id": nova_id, "alias": alias_txt, "stamp": stamp,
        })
        assert "厂商别名已更新" in resp.text
    assert station.entity("厂商", "诺瓦芯") == nova_id
    assert station.entity("厂商", "NovaSilicon Ltd.") == nova_id
    assert "诺瓦芯" in client.get(f"/map/entity/{nova_id}").text

    # 3. Mode 1/2 Sankey & Drilldown: exact original casing, NS-900 / 900L folded, RF-9000 excluded, RISC-V host filter detected!
    atlas_disc = client.get("/api/industry/atlas").json()
    assert [c["name"] for c in atlas_disc["chips"]] == ["NS-900 / 900L"]
    assert atlas_disc["chips"][0]["vendor"] == "NovaSilicon"
    assert atlas_disc["devices"][0]["name"] == "NovaBox X1"
    assert atlas_disc["devices"][0]["vendor"] == "Helios IPC"
    assert atlas_disc["devices"][0]["bucket_id"] == "ipc"
    assert atlas_disc["devices"][0]["host_arch"] == "RISC-V"
    assert atlas_disc["filter_options"]["hosts"] == ["RISC-V"]
    assert any(g["group"] == "NovaSilicon 生态" for g in atlas_disc["filter_options"]["software_groups"])

    # 4. Host mode cleanly isolates SkyCore S5
    atlas_host = client.get("/api/industry/atlas", params={"chip_role": "host"}).json()
    assert [c["name"] for c in atlas_host["chips"]] == ["SkyCore S5"]
    assert atlas_host["chips"][0]["vendor"] == "Skycore" or atlas_host["chips"][0]["vendor"] == "SkyCore"

    # 5. Mode 3 Topology separates Track A (SkyCore S5) & Track B (NovaSilicon -> NS-900 -> NS-900 M.2) + Software Dock
    box_id = atlas_disc["devices"][0]["id"]
    topo = client.get(f"/api/industry/topology/{box_id}").json()
    assert topo["entity"]["vendor"] == "Helios IPC"
    assert topo["track_a"]["host"]["name"] == "SkyCore S5"
    assert topo["track_b"]["vendor"]["name"] == "NovaSilicon"
    assert topo["track_b"]["chip"]["name"] == "NS-900"
    assert topo["track_b"]["module"]["name"] == "NS-900 M.2"
    assert {"NovaRT", "NovaCompiler"} <= {s["name"] for s in topo["dock"]["software"]}
    assert [m["name"] for m in topo["dock"]["models"]] == ["NovaDet"]

    # 6. Mode 4 Ecosystem propagates BOTH NovaRT AND its dependency NovaCompiler into NovaSilicon ecosystem!
    eco = client.get("/api/industry/ecosystem").json()
    sw_ecos = {s["name"]: s["ecosystem"] for s in eco["software"]["items"]}
    assert sw_ecos["NovaRT"] == "NovaSilicon"
    assert sw_ecos["NovaCompiler"] == "NovaSilicon"
    assert eco["kpis"]["duplicate_vendor_groups"] == 0

    # 7. Removing an alias works cleanly
    stamp = client.get(f"/api/industry/entities/{nova_id}").json()["updated_at"]
    rm_resp = client.post("/api/industry/edits", data={
        "csrf": csrf, "action": "remove_alias", "id": nova_id, "alias": "诺瓦芯", "stamp": stamp,
    })
    assert "厂商别名已更新" in rm_resp.text


def test_no_open_world_hardcoding_guardrail():
    """Architectural guardrail: zero hardcoded vendor aliases, chip names, product names, or SDK prefixes in runtime code."""
    from pathlib import Path
    from researcher import atlas_catalog

    assert "vendor_aliases" not in atlas.CATALOG
    model_src = (Path(atlas.__file__).resolve().parent / "atlas_model.py").read_text(encoding="utf-8")
    low_src = model_src.lower()
    forbidden = (
        "brand_display_fix", "chip_brand_prefixes", "host_chip_patterns", "edge_soc_patterns",
        "discrete_npu_patterns", "non_chip_series_hints", "hailo", "deepx", "dx-m1",
        "rk3588", "automower", "poweredge", "nvidia", "broadcom", "advantech", "supermicro",
    )
    found = [tok for tok in forbidden if tok in low_src]
    assert found == [], f"atlas_model.py must not hardcode open-world instances: {found}"
    for path in ("static/atlas.js", "templates/atlas.html"):
        source = (Path(atlas.__file__).parent / path).read_text().lower()
        assert not any(token in source for token in ("air-150", "ax8850", "ara240"))

    sw_patterns = " ".join(pat.lower() for _, pat in atlas_catalog.SOFTWARE_RULES)
    for tok in ("hailort", "dx_com", "dx_engine", "allsuite", "boto3"):
        assert tok not in sw_patterns, f"atlas_catalog.SOFTWARE_RULES must not hardcode {tok}"
