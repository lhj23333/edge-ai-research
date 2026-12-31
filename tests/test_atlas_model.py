import pytest

from researcher import atlas, db, station
from researcher.providers import Source


@pytest.fixture
def record():
    """为每条测试关系创建独立的文档版本，使用项目的事实保存和核对逻辑。"""
    number = 0

    def save(source, predicate, target, *, grade="人工核对", **details):
        nonlocal number
        number += 1
        quote = f"{source.name} {predicate} {target.name} {station.encode(details)}"
        _, version = station.save_document(
            Source("测试资料", f"https://example.invalid/atlas/{number}", quote, "网页原文"), None
        )
        with db.transaction() as c:
            station.save_document_chunk(c, version, 0, 0, None, "测试资料", quote)
            chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
            assertion = atlas.Assertion(source=source, predicate=predicate, target=target, chunk_id=chunk,
                                        quote=quote, details=atlas.Details(**details))
            return atlas.save(c, assertion, grade=grade)

    return save


def test_map_exposes_only_current_views_and_routes(client):
    for view in ("overview", "deployment", "market", "vendor", "software"):
        assert client.get("/map", params={"view": view}).status_code == 404
        assert client.get("/api/industry/search", params={"view": view}).status_code == 422
    for path in ("facets", "quality", "variants", "releases", "branch", "common", "graph", "paths",
                 "deployments", "vendors", "adoptions"):
        assert client.get(f"/api/industry/{path}").status_code == 404
    assert client.post("/api/industry/network", json={}).status_code == 404


def test_filters_reject_obsolete_parameters_instead_of_returning_all_results(client):
    for url in ("/map?center=1", "/map?view=compare&group=x", "/api/industry/atlas?hidden=x",
                "/api/industry/ecosystem?center=1", "/api/industry/search?facet=id:1",
                "/api/industry/search?group=x", "/api/industry/search?related_id=0"):
        assert client.get(url).status_code == 422, url


def test_map_and_api_share_filter_validation(client, record):
    chip = atlas.Node(kind="芯片", name="Test-A", category="独立 AI 加速器")
    record(chip, "规格", chip, field="算力", value="5 TOPS")
    params = {"chip_role": "all", "include_pending": "true", "evidence": "no_conflict"}
    page = client.get("/map", params=params)
    assert page.context["filters"]["include_pending"] is True
    assert page.context["filters"]["evidence"] == params["evidence"]
    assert client.get("/api/industry/atlas", params=page.context["filters"]).json()["chips"]
    for path in ("/map", "/api/industry/atlas"):
        assert client.get(path, params={"chip_role": "invalid"}).status_code == 422
    assert "canvas_degree" not in client.get("/api/industry/search").json()["items"][0]


def test_follow_from_map_uses_json_and_checks_current_revision(client, csrf):
    entity = station.entity("芯片", "测试芯片")
    item = client.get(f"/api/industry/entities/{entity}").json()
    path = "/api/industry/edits"
    form = dict(csrf=csrf, action="follow", id=entity, stamp=item["updated_at"])
    headers = {"Accept": "application/json"}
    result = client.post(path, data=form, headers=headers).json()
    assert result["followed"] and result["updated_at"] != form["stamp"]
    form["action"] = "unfollow"
    assert client.post(path, data=form, headers=headers).status_code == 409
    assert not client.post(path, data=dict(form, stamp=result["updated_at"]), headers=headers).json()["followed"]


def test_chip_scope_and_pending_switch_do_not_relax_filters(client, record):
    host = atlas.Node(kind="芯片", name="CPU-Z", category="主控处理器")
    board = atlas.Node(kind="单板计算机", name="Board Z")
    record(board, "搭载芯片", host)
    url = "/api/industry/atlas"
    assert not client.get(url).json()["chips"]
    assert client.get(url, params={"chip_role": "host"}).json()["devices"][0]["name"] == board.name
    npu = atlas.Node(kind="芯片", name="NPU-Z", category="独立 AI 加速器")
    record(npu, "规格", npu, field="算力", value="8 TOPS")
    assert not client.get(url).json()["chips"]
    data = client.get(url, params={"include_pending": True}).json()
    assert [(chip["name"], chip["is_pending"]) for chip in data["chips"]] == [("NPU-Z", True)]
    assert data["kpis"]["chips"] == 0
    assert data["kpis"]["chips_total"] == 1


def test_ecosystem_and_review_share_open_vendor_candidates(client, csrf):
    a = station.entity("厂商", "Alpha")
    b = station.entity("厂商", "Alpha AI, Inc.")
    record = client.get("/map?view=review").context["cases"][0]
    path = "/api/industry/ecosystem"
    eco = client.get(path).json()
    assert eco["kpis"]["duplicate_vendor_groups"] == 1
    assert {v["id"] for v in eco["vendors"]["items"]} == {a, b}
    assert {v["id"] for v in eco["gaps"]["unmerged_vendors"][0]["entities"]} == {a, b}
    client.post("/api/industry/edits", data=dict(
        csrf=csrf, id=a, case_key=record["key"], action="review_case",
        previous="open", decision="dismissed", reason="同名但不同主体",
    ))
    assert not client.get(path).json()["gaps"]["unmerged_vendors"]
    assert client.get(path).json()["kpis"]["vendor_count"] == 2


def test_topology_uses_one_evidence_list_for_all_specifications(client, record):
    chip = atlas.Node(kind="芯片", name="Z-Alpha", category="独立 AI 加速器")
    board = atlas.Node(kind="加速卡", name="Z-Board")
    mounted = record(board, "搭载芯片", chip)
    power = record(board, "规格", board, field="功耗", value="10 W")
    data = client.get(f"/api/industry/topology/{station.entity(board.kind, board.name)}").json()
    rows = [r for section in data["inspector"]["specifications"] for r in section["rows"]]
    assert {fid for row in rows for fid in row["facts"]} == {mounted, power}
    assert all("fact" not in row for row in rows)


def test_spec_groups_preserve_role_conditions_and_individual_evidence(client, record):
    board = atlas.Node(kind="单板计算机", name="Board Q")
    primary = record(board, "规格", board, field="内存", value="2 GB LPDDR4x", role="主控")
    speed = record(board, "规格", board, field="内存", value="2 GB LPDDR4x (4266 MT/s)", role="主控")
    other = record(board, "规格", board, field="内存", value="2 GB LPDDR4x", role="协处理器")
    external = record(board, "规格", board, field="算力", value="8 TOPS", conditions={"设备": "外接加速卡"})
    identifier = station.entity(board.kind, board.name)
    data = client.get(f"/api/industry/topology/{identifier}").json()
    specs = [r for section in data["inspector"]["specifications"] for r in section["rows"]]
    assert {fid for row in specs for fid in row["facts"]} == {primary, speed, other, external}
    assert data["inspector"]["kpi_cards"][0]["facts"] == []
    assert data["inspector"]["kpi_cards"][0]["value"] == "待核对"
    memory = [r for r in specs if r["field"] == "内存"]
    assert len(memory) == 2
    main = next(r for r in memory if r["role"] == "主控")
    assert main["facts"] == [primary, speed] and main["sources"] == 2
    assert main["attributes"] == [{"field": "内存速率", "value": "4266 MT/s", "facts": [speed]}]
    compared = client.get("/api/industry/compare", params={"id": identifier}).json()["matrix"]["内存"][0]
    assert {r["details"]["role"]: r["facts"] for r in compared} == {"主控": [primary, speed], "协处理器": [other]}


def test_entity_links_and_topology_respect_the_kind_of_record(client, record):
    maker = atlas.Node(kind="厂商", name="Atlas Labs")
    chip = atlas.Node(kind="芯片", name="X-A", brand=maker.name, category="独立 AI 加速器")
    record(maker, "提供产品", chip)
    vendor = station.entity(maker.kind, maker.name)
    software = station.entity("软件", "Tool A")
    product = station.entity(chip.kind, chip.name, brand=maker.name)
    for entry in (vendor, software):
        assert client.get(f"/api/industry/topology/{entry}").status_code == 422
        assert client.get(f"/map?view=topology&entity={entry}").status_code == 422
        assert client.get(f"/map?view=ecosystem&entity={entry}").is_success
    assert client.get(f"/map?view=ecosystem&entity={product}").status_code == 422
    assert client.get(f"/map?view=topology&entity={product}").is_success


def test_topology_returns_all_evidenced_downstream_products(client, record):
    chip = atlas.Node(kind="芯片", name="Chip Z", category="独立 AI 加速器")
    expected = {"modules": set(), "devices": set()}
    for i in range(8):
        for key, kind in (("modules", "加速卡"), ("devices", "整机")):
            device = atlas.Node(kind=kind, name=f"Product {i}")
            expected[key].add(record(device, "搭载芯片", chip))
    data = client.get(f"/api/industry/topology/{station.entity(chip.kind, chip.name)}").json()
    for key, facts in expected.items():
        rows = data["downstream"][key]
        assert len(rows) == len(facts)
        assert {fid for row in rows for fid in row["facts"]} == facts


def test_compare_recommendations_only_include_supported_entities_with_facts(client, record):
    board = atlas.Node(kind="主板", name="Board")
    model = atlas.Node(kind="模型", name="Detector")
    record(board, "支持模型", model)
    station.entity("芯片", "空白档案")
    params = {"view": "compare", "prefer_kind": "芯片"}
    result = client.get("/api/industry/search", params=params).json()
    assert [(r["kind"], r["name"]) for r in result["items"]] == [("主板", "Board")]
    assert client.get("/api/industry/compare", params={"id": result["items"][0]["id"]}).is_success


def test_empty_record_is_excluded_from_every_compare_entry_point(client):
    empty = station.entity("芯片", "待补充芯片")
    assert not client.get("/api/industry/search").json()["items"][0]["comparable"]
    assert not client.get(f"/api/industry/topology/{empty}").json()["entity"]["comparable"]
    assert not client.get(f"/api/industry/entities/{empty}").json()["comparable"]
    assert "加入对比" not in client.get(f"/map/entity/{empty}").text
    for url in (f"/api/industry/compare?id={empty}", f"/map?view=compare&id={empty}", f"/map?view=drilldown&id={empty}"):
        assert client.get(url).status_code == 422, url


def test_compare_and_atlas_share_selection_order_limit_and_fact_lists(client, record):
    chip = atlas.Node(kind="芯片", name="Chip Q", category="独立 AI 加速器")
    ids = []
    for i in range(4):
        board = atlas.Node(kind="整机", name=f"Box {i}")
        mounted = record(board, "搭载芯片", chip)
        power = record(board, "规格", board, field="功耗", value="12 W")
        ids.append(station.entity(board.kind, board.name))
        profile = client.get(f"/api/industry/entities/{ids[-1]}").json()
        assert profile["comparable"]
        assert {f["predicate"]: f["facts"] for f in profile["facts"]} == {"搭载芯片": [mounted], "规格": [power]}
    devices = client.get("/api/industry/atlas").json()["devices"]
    assert {d["id"] for d in devices if d["comparable"]} == set(ids)
    selected = [ids[2], ids[0], ids[2]]
    basket = client.get("/map", params={"id": selected}).context["basket"]
    comparison = client.get("/api/industry/compare", params={"id": selected}).json()
    assert basket == comparison["items"]
    assert [r["id"] for r in basket] == [ids[2], ids[0]]
    assert set(comparison["matrix"]) == {"搭载芯片", "功耗"}
    for cells in comparison["matrix"].values():
        for cell in cells:
            assert all(f["facts"] == [f["id"]] for f in cell)
    for url in ("/map", "/api/industry/compare"):
        assert client.get(url, params={"id": ids}).status_code == 422


def test_unrelated_brands_and_form_factors_stay_separate(client, record):
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    products = [
        # 已有明确品牌后，新提取的无品牌同名产品会进入待复核。
        atlas.Node(kind="整机", name="Box"),
        atlas.Node(kind="整机", name="Box", brand="A"),
        atlas.Node(kind="整机", name="Box", brand="B"),
        atlas.Node(kind="部署方案", name="Box", brand="A"),
    ]
    for product in products:
        record(product, "搭载芯片", chip)
    assert db.one("SELECT count(*) n FROM current_facts")["n"] == len(products)
    devices = client.get("/api/industry/atlas").json()["devices"]
    assert {(d["kind"], d["vendor"]) for d in devices} == {(p.kind, p.brand) for p in products}
    assert all(not d["folded_count"] for d in devices)
    archived = devices[0]["id"]
    db.execute("UPDATE entities SET state='archived' WHERE id=?", (archived,))
    assert client.get(f"/api/industry/topology/{archived}").status_code == 404
    assert client.get(f"/map/entity/{archived}").is_success


def test_version_specific_capabilities_and_counts_keep_their_evidence(client, record):
    sw = atlas.Node(kind="软件", name="Runtime")
    for version, chip_name in (("v1.0", "X100"), ("v2.0", "Y200")):
        record(sw, "发布版本", atlas.Node(kind="软件版本", name=version))
        node = atlas.Node(kind="软件版本", name=f"Runtime {version}")
        chip = atlas.Node(kind="芯片", name=chip_name, category="独立 AI 加速器")
        hw = record(node, "支持设备", chip)
        if version == "v1.0":
            first_hw = hw
            support = record(node, "支持模型", atlas.Node(kind="模型", name="Detector"))
    data = client.get("/api/industry/ecosystem").json()
    row = data["models"]["rows"][0]
    assert [c["name"] for c in data["models"]["chip_columns"]] == ["X100"]
    cell, = row["support"].values()
    assert {first_hw, support} <= set(cell["facts"])
    assert cell["via"] == ["Runtime v1.0"]
    software, = data["software"]["items"]
    assert software["fact_count"] == software["source_count"] == 5
    assert software["version_count"] == 2


@pytest.mark.parametrize("board_kind,predicate", [
    ("单板计算机", "搭载芯片"), ("单板计算机", "包含组件"), ("主板", "包含组件"), ("载板", "基于平台"),
])
def test_nested_board_chips_reach_the_device_and_its_case(client, record, board_kind, predicate):
    board = atlas.Node(kind=board_kind, name="Board X")
    box = atlas.Node(kind="整机", name="Box X")
    case = atlas.Node(kind="采用案例", name="Project X")
    record(box, "包含组件", board)
    record(case, "案例设备", box)
    record(board, predicate, atlas.Node(kind="芯片", name="NPU-X", category="独立 AI 加速器"), role="协处理器")
    record(board, "包含组件", atlas.Node(kind="芯片", name="CPU-X", category="主控处理器"), role="主控")
    record(board, "包含组件", atlas.Node(kind="芯片", name="Radio", category="外设与连接芯片"))
    for role, expected in (("discrete", "NPU-X"), ("host", "CPU-X")):
        data = client.get("/api/industry/atlas", params={"chip_role": role}).json()
        devices = {d["name"]: d for d in data["devices"]}
        assert set(devices) == {board.name, box.name}
        chip, = data["chips"]
        assert chip["name"] == expected and chip["case_count"] == 1
        assert devices[box.name]["integrated_chip_keys"] == [chip["key"]]
        assert devices[box.name]["host_chip"] == "CPU-X"
        project, = data["cases"]
        assert project["device_keys"] == [devices[box.name]["key"]]
        assert not data["gaps"]["unlinked_devices"] and not data["gaps"]["unlinked_cases"]

    topology = client.get(f"/api/industry/topology/{devices[box.name]['id']}").json()
    assert topology["track_a"]["host"]["name"] == "CPU-X"
    assert topology["track_b"]["chip"]["name"] == "NPU-X"


@pytest.mark.parametrize("board_kind,module_kind,predicate", [
    ("主板", "加速卡", "包含组件"), ("单板计算机", "扩展板", "基于平台"), ("载板", "加速模组", "包含组件"),
])
def test_device_inherits_the_installed_module_on_its_board(client, record, board_kind, module_kind, predicate):
    box = atlas.Node(kind="整机", name="Box")
    board = atlas.Node(kind=board_kind, name="Board")
    card = atlas.Node(kind=module_kind, name="Card")
    project = atlas.Node(kind="采用案例", name="Project")
    board_link = record(box, "包含组件", board)
    card_link = record(board, predicate, card, interface="PCIe", grade="厂商宣称")
    chip_link = record(card, "搭载芯片", atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器"))
    record(project, "案例设备", box)
    record(atlas.Node(kind="软件", name="Driver"), "支持设备", card)
    for params in ({}, {"scope": "integrated", "software": "Driver"}):
        data = client.get("/api/industry/atlas", params=params).json()
        devices = {d["name"]: d for d in data["devices"]}
        assert set(devices) == {board.name, box.name}
        module, = data["modules"]
        assert module["name"] == card.name and module["device_count"] == 2
        assert devices[box.name]["module_keys"] == [module["key"]]
        assert devices[box.name]["integrated_chip_keys"] == ["x100"]
        case, = data["cases"]
        assert case["device_keys"] == [devices[box.name]["key"]]
        assert case["module_keys"] == [module["key"]] and case["chip_keys"] == ["x100"]
        assert data["chips"][0]["case_count"] == 1
        assert not data["gaps"]["unlinked_devices"] and not data["gaps"]["unlinked_cases"]

    topology = client.get(f"/api/industry/topology/{devices[box.name]['id']}").json()
    assert topology["track_b"]["module"]["name"] == card.name
    assert topology["track_b"]["chip"]["name"] == "X100"
    assert topology["track_b"]["edge_label"] == "经主板装入"
    assert topology["track_b"]["module"]["interface"] == "PCIe"
    assert {board_link, card_link, chip_link} <= set(topology["track_b"]["facts"])
    assert any(row["role"] == "中游加速模组（经主板装入）" for row in topology["inspector"]["structure"])
    assert [sw["name"] for sw in topology["dock"]["software"]] == ["Driver"]

    verified = client.get("/api/industry/atlas", params={"evidence": "verified"}).json()
    assert [m["name"] for m in verified["modules"]] == [card.name]
    assert not verified["devices"] and not verified["cases"]
    assert [d["name"] for d in verified["gaps"]["unlinked_devices"]] == [box.name]
    assert [c["name"] for c in verified["gaps"]["unlinked_cases"]] == [project.name]


def test_nested_boards_follow_installation_once_and_never_promote_compatibility(client, record):
    box = atlas.Node(kind="整机", name="Box")
    board = atlas.Node(kind="主板", name="Board")
    carrier = atlas.Node(kind="载板", name="Carrier")
    card = atlas.Node(kind="加速卡", name="Installed")
    optional = atlas.Node(kind="加速卡", name="Optional")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    record(box, "包含组件", board)
    record(board, "包含组件", carrier)
    record(carrier, "基于平台", board)
    record(carrier, "包含组件", card)
    record(carrier, "兼容设备", optional, level="厂商验证")
    record(optional, "搭载芯片", atlas.Node(kind="芯片", name="Y200", category="独立 AI 加速器"))
    record(card, "搭载芯片", chip)
    record(box, "搭载芯片", chip)
    record(atlas.Node(kind="采用案例", name="Project"), "案例设备", box)
    data = client.get("/api/industry/atlas").json()
    device = next(d for d in data["devices"] if d["name"] == box.name)
    module = next(m for m in data["modules"] if m["name"] == card.name)
    assert device["module_keys"] == [module["key"]]
    assert device["integrated_chip_keys"] == ["x100"] and not device["compat_module_keys"]
    assert not any(m["is_virtual_direct"] for m in data["modules"])
    assert {c["name"]: c["case_count"] for c in data["chips"]} == {"X100": 1, "Y200": 0}
    topology = client.get(f"/api/industry/topology/{device['id']}").json()
    assert topology["track_b"]["module"]["name"] == card.name
    assert topology["track_b"]["chip"]["name"] == chip.name


def test_board_and_card_referencing_one_chip_keep_the_physical_card_and_host(client, record):
    box = atlas.Node(kind="整机", name="Box")
    board = atlas.Node(kind="主板", name="Motherboard")
    card = atlas.Node(kind="加速卡", name="Card")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    record(box, "兼容设备", card, level="厂商验证")
    board_link = record(box, "包含组件", board)
    record(board, "包含组件", atlas.Node(kind="芯片", name="CPU", category="主控处理器"))
    record(board, "搭载芯片", chip)
    card_link = record(board, "包含组件", card)
    chip_link = record(card, "搭载芯片", chip)
    data = client.get("/api/industry/atlas").json()
    module, = data["modules"]
    device = next(d for d in data["devices"] if d["name"] == box.name)
    assert device["module_keys"] == [module["key"]] and not device["compat_module_keys"]
    topology = client.get(f"/api/industry/topology/{device['id']}").json()
    assert topology["track_b"]["module"]["name"] == card.name
    assert not topology["track_b"]["module"]["compat"]
    assert set(topology["track_b"]["facts"]) == {board_link, card_link, chip_link}
    assert topology["track_a"]["host"]["name"] == "CPU"


@pytest.mark.parametrize("params", [{"software": "Test Runtime"}, {"host": "ARM"}, {"task": "目标检测"}])
def test_case_keeps_only_the_selected_devices_and_their_installed_components(client, record, params):
    project = atlas.Node(kind="采用案例", name="Shared project")
    runtime = atlas.Node(kind="软件", name="Test Runtime")
    for name, chip, arch in (("A", "X100", "ARM"), ("B", "Y200", "x86"), ("C", "Y200", "ARM")):
        box = atlas.Node(kind="整机", name=f"Box {name}")
        card = atlas.Node(kind="加速卡", name=f"Card {name}")
        record(card, "搭载芯片", atlas.Node(kind="芯片", name=chip, category="独立 AI 加速器"))
        record(box, "包含组件", card)
        record(box, "规格", box, field="CPU", value=arch)
        if name in {"A", "B"}:
            record(project, "案例设备", box)
        if name in {"A", "C"}:
            record(runtime, "支持设备", card)
            record(box, "执行任务", atlas.Node(kind="AI任务", name="目标检测"))
    url = "/api/industry/atlas"
    before = client.get(url).json()
    assert {c["name"]: c["case_count"] for c in before["chips"]} == {"X100": 1, "Y200": 1}
    data = client.get(url, params=params).json()
    devices = {d["name"]: d for d in data["devices"]}
    assert set(devices) == {"Box A", "Box C"}
    assert {c["name"]: c["case_count"] for c in data["chips"]} == {"X100": 1, "Y200": 0}
    case, = data["cases"]
    assert case["device_keys"] == [devices["Box A"]["key"]]
    assert case["module_keys"] == devices["Box A"]["module_keys"]
    assert case["chip_keys"] == devices["Box A"]["integrated_chip_keys"]
    assert devices["Box A"]["case_ids"] == [case["id"]]
    assert not devices["Box C"]["case_ids"]


def test_case_excludes_unmatched_cards_and_compatible_only_paths(client, record):
    project = atlas.Node(kind="采用案例", name="Dual card project")
    first = atlas.Node(kind="整机", name="Installed")
    second = atlas.Node(kind="整机", name="Optional")
    card = atlas.Node(kind="加速卡", name="Card X")
    other = atlas.Node(kind="加速卡", name="Card Y")
    record(card, "搭载芯片", atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器"))
    record(other, "搭载芯片", atlas.Node(kind="芯片", name="Y200", category="独立 AI 加速器"))
    record(first, "包含组件", card)
    record(second, "兼容设备", card, level="厂商验证")
    for box in (first, second):
        record(box, "包含组件", other)
        record(project, "案例设备", box)
    record(atlas.Node(kind="软件", name="Driver"), "支持设备", card)
    data = client.get("/api/industry/atlas", params={"software": "Driver"}).json()
    devices = {d["name"]: d for d in data["devices"]}
    case, = data["cases"]
    assert case["chip_keys"] == ["x100"]
    assert case["module_keys"] == devices[first.name]["module_keys"]
    assert case["device_keys"] == [devices[first.name]["key"]]
    assert not devices[second.name]["case_ids"]
    assert not devices[second.name]["integrated_chip_keys"]
    assert [f["source"] for f in data["flows"]["device_to_industry"] if f["case_count"]] == ["general"]


def test_direct_adoptions_match_their_own_chip_or_module(client, record):
    project = atlas.Node(kind="采用案例", name="Direct project", category="技术验证")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    card = atlas.Node(kind="加速卡", name="Card Y")
    record(card, "搭载芯片", atlas.Node(kind="芯片", name="Y200", category="独立 AI 加速器"))
    record(project, "采用产品", card)
    record(project, "采用产品", chip)
    record(atlas.Node(kind="软件", name="Chip SDK"), "支持设备", chip)
    record(atlas.Node(kind="软件", name="Card SDK"), "支持设备", card)
    url = "/api/industry/atlas"
    for params in ({"stage": "技术验证"}, {"q": "Direct project"}):
        data = client.get(url, params=params).json()
        case, = data["cases"]
        assert not case["device_keys"]
        assert case["chip_keys"] == sorted(c["key"] for c in data["chips"]) == ["x100", "y200"]
        assert case["module_keys"] == [data["modules"][0]["key"]]
    case, = client.get(url, params={"software": "Chip SDK"}).json()["cases"]
    assert case["chip_keys"] == ["x100"] and not case["module_keys"]
    data = client.get(url, params={"software": "Card SDK"}).json()
    case, = data["cases"]
    assert case["chip_keys"] == ["y200"]
    assert case["module_keys"] == [data["modules"][0]["key"]]
    assert not client.get(url, params={"host": "ARM"}).json()["cases"]
    groups = client.get(url).json()["filter_options"]["software_groups"]
    assert {item["value"] for group in groups for item in group["items"]} == {"Chip SDK", "Card SDK"}


def test_case_filters_must_match_the_same_chip_on_a_shared_board(client, record):
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    other = atlas.Node(kind="芯片", name="Y200", category="独立 AI 加速器")
    board = atlas.Node(kind="核心板", name="Dual board")
    box = atlas.Node(kind="整机", name="Box")
    record(board, "包含组件", chip)
    record(board, "包含组件", other)
    record(box, "包含组件", board)
    record(atlas.Node(kind="采用案例", name="Box project"), "案例设备", box)
    record(atlas.Node(kind="采用案例", name="Board project"), "采用产品", board)
    record(atlas.Node(kind="软件", name="Chip SDK"), "支持设备", chip)
    record(other, "执行任务", atlas.Node(kind="AI任务", name="目标检测"))
    url = "/api/industry/atlas"
    data = client.get(url, params={"software": "Chip SDK"}).json()
    assert data["modules"][0]["chip_keys"] == data["devices"][0]["chip_keys"] == ["x100"]
    assert [cs["chip_keys"] for cs in data["cases"]] == [["x100"], ["x100"]]
    data = client.get(url, params={"software": "Chip SDK", "task": "目标检测"}).json()
    assert not data["cases"] and not data["chips"] and not data["devices"] and not data["modules"]


def test_case_specific_filters_do_not_transfer_between_projects_on_one_device(client, record):
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器"))
    for name, task in (("First project", "目标检测"), ("Second project", "语音处理")):
        case = atlas.Node(kind="采用案例", name=name)
        record(case, "案例设备", box)
        record(case, "执行任务", atlas.Node(kind="AI任务", name=task))
    for params in ({"q": "First project"}, {"task": "目标检测"}):
        data = client.get("/api/industry/atlas", params=params).json()
        project, = data["cases"]
        assert project["name"] == "First project"
        assert data["devices"][0]["case_ids"] == [project["id"]]
        assert data["chips"][0]["case_count"] == 1


def test_shared_device_keeps_the_case_matching_the_selected_stage(client, record):
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器"))
    for name, progress, industry, task in (
        ("Pilot", "技术验证", "工业制造", "目标检测"),
        ("Production", "批量量产", "视频安防", "语音处理"),
    ):
        project = atlas.Node(kind="采用案例", name=name)
        record(project, "案例设备", box)
        record(project, "商业进展", atlas.Node(kind="商业阶段", name=progress), date="2026-02-01")
        record(project, "所属行业", atlas.Node(kind="行业领域", name=industry))
        record(project, "执行任务", atlas.Node(kind="AI任务", name=task))

    url = "/api/industry/atlas"
    all_data = client.get(url).json()
    assert all_data["devices"][0]["stage"] == "商业采用"
    assert all_data["chips"][0]["case_count"] == 2
    assert set(all_data["filter_options"]["stages"]) == {"技术验证", "商业采用"}
    for stage, name, industry in (("技术验证", "Pilot", "industrial"), ("商业采用", "Production", "security")):
        data = client.get(url, params={"stage": stage}).json()
        project, = data["cases"]
        device, = data["devices"]
        assert project["name"] == name and project["stage"] == device["stage"] == stage
        assert project["device_keys"] == [device["key"]] and device["case_ids"] == [project["id"]]
        assert device["industry_ids"] == [industry]
        assert data["chips"][0]["case_count"] == 1
        flow, = data["flows"]["device_to_industry"]
        assert flow["target"] == industry and flow["case_count"] == 1
    for params in ({"stage": "技术验证", "task": "语音处理"}, {"stage": "商业采用", "q": "Pilot"}):
        data = client.get(url, params=params).json()
        assert not data["cases"] and not data["devices"]


def test_device_stage_and_case_stage_are_independent(client, record):
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器"))
    record(box, "商业进展", atlas.Node(kind="商业阶段", name="客户试点"))
    record(atlas.Node(kind="采用案例", name="Project", category="商业采用"), "案例设备", box)
    data = client.get("/api/industry/atlas", params={"stage": "技术验证"}).json()
    device, = data["devices"]
    assert device["stage"] == "技术验证"
    assert not device["case_ids"] and not data["cases"]
    assert set(data["filter_options"]["stages"]) == {"技术验证", "商业采用"}


def test_compatibility_does_not_prove_adoption_or_chip_support(client, record):
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    mod = atlas.Node(kind="加速模组", name="X-M")
    box = atlas.Node(kind="整机", name="Box")
    case = atlas.Node(kind="采用案例", name="示例项目")
    vendor = atlas.Node(kind="厂商", name="项目参与公司")
    record(mod, "搭载芯片", chip)
    record(box, "兼容设备", mod, level="厂商验证")
    record(case, "案例设备", box)
    record(case, "参与方", vendor, role="咨询")
    record(box, "支持模型", atlas.Node(kind="模型", name="Detector"))
    data = client.get("/api/industry/atlas").json()
    device, = data["devices"]
    assert device["bucket_id"] == "compat"
    assert not device["vendor"]
    assert not data["cases"] and not device["case_ids"]
    assert [c["name"] for c in data["gaps"]["unlinked_cases"]] == [case.name]
    eco = client.get("/api/industry/ecosystem").json()
    assert not eco["models"]["rows"][0]["support"]
    topo = client.get(f"/api/industry/topology/{device['id']}").json()
    assert not topo["entity"]["vendor"]
    assert topo["downstream"]["cases"][0]["stage"] == "待归类"


def test_mixed_paths_only_link_their_own_chip_and_module(client, record):
    host = atlas.Node(kind="芯片", name="CPU-A", category="主控处理器")
    npu = atlas.Node(kind="芯片", name="NPU-B", category="独立 AI 加速器")
    card = atlas.Node(kind="加速卡", name="Card")
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", host)
    record(card, "搭载芯片", npu)
    record(box, "包含组件", card)
    data = client.get("/api/industry/atlas", params={"chip_role": "all"}).json()
    flows = data["flows"]["chip_to_module"]
    assert {(f["source"], f["target"]) for f in flows} == {("cpu-a", "direct"), ("npu-b", "pcie")}
    assert all(f["device_count"] == 1 for f in flows)


def test_topology_separates_host_from_module_accelerator_and_ignores_unrelated_skus(client, record):
    processor = atlas.Node(kind="芯片", name="CPU-A", category="主控处理器")
    accel = atlas.Node(kind="芯片", name="NPU-B", category="独立 AI 加速器")
    mod = atlas.Node(kind="加速模组", name="M100")
    module = atlas.Node(kind="加速模组", name="M200")
    box = atlas.Node(kind="整机", name="Box")
    record(mod, "包含组件", processor)
    record(mod, "包含组件", accel)
    record(box, "包含组件", mod)
    record(module, "搭载芯片", atlas.Node(kind="芯片", name="AAA", category="独立 AI 加速器"))
    record(box, "兼容设备", module, level="第三方实测")
    dev_id = station.entity("整机", box.name)
    data = client.get(f"/api/industry/topology/{dev_id}").json()
    assert data["track_a"]["host"]["name"] == processor.name
    assert data["track_b"]["chip"]["name"] == accel.name
    assert data["track_b"]["module"]["name"] == mod.name
    assert not data["track_b"]["module"]["compat"]
    integrated = client.get("/api/industry/atlas", params={"scope": "integrated"}).json()
    assert [c["name"] for c in integrated["chips"]] == [accel.name]


def test_verified_variant_link_survives_a_second_unverified_record(client, record):
    first = atlas.Node(kind="整机", name="Box")
    second = atlas.Node(kind="整机", name="Other")
    chip = atlas.Node(kind="芯片", name="C100", category="独立 AI 加速器")
    for device in (first, second):
        record(device, "搭载芯片", chip)
    record(first, "具有变体", second, grade="客户确认", role="配备加速器")
    record(first, "具有变体", second, grade="厂商宣称", role="设备变体")
    for evidence in ("published", "verified"):
        device, = client.get("/api/industry/atlas", params={"evidence": evidence}).json()["devices"]
        assert device["folded_count"] == 1


def test_verified_classification_uses_only_matching_sources_on_a_shared_fact(client, record):
    board = atlas.Node(kind="单板计算机", name="Board")
    chip = atlas.Node(kind="芯片", name="C100")
    first = record(board, "搭载芯片", chip, grade="客户确认")
    chip.category = "独立 AI 加速器"
    assert record(board, "搭载芯片", chip, grade="厂商宣称") == first
    url = "/api/industry/atlas"
    published, = client.get(url, params={"chip_role": "all"}).json()["chips"]
    verified, = client.get(url, params={"chip_role": "all", "evidence": "verified"}).json()["chips"]
    assert (published["role_cls"], published["source_count"]) == ("discrete", 2)
    assert (verified["role_cls"], verified["source_count"]) == ("host", 1)


def test_evidence_filter_excludes_unverified_categories_and_empty_matrix_rows(client, record):
    chip = atlas.Node(kind="芯片", name="C100")
    board = atlas.Node(kind="单板计算机", name="Board Z")
    record(board, "搭载芯片", chip)
    chip.category = "独立 AI 加速器"
    record(chip, "规格", chip, grade="厂商宣称", field="算力", value="8 TOPS")
    sw = atlas.Node(kind="软件", name="Runtime")
    record(sw, "支持模型", atlas.Node(kind="模型", name="Detector"), grade="厂商宣称")
    assert client.get("/api/industry/atlas").json()["chips"][0]["role_cls"] == "discrete"
    data = client.get("/api/industry/atlas", params={"chip_role": "all", "evidence": "verified"}).json()
    assert data["chips"][0]["role_cls"] == "host"
    eco = client.get("/api/industry/ecosystem", params={"evidence": "verified"}).json()
    assert not eco["software"]["items"] and not eco["models"]["rows"]


def test_module_name_or_series_does_not_prove_chip_installation(client, record):
    chip = atlas.Node(kind="芯片", name="Alpha100", category="独立 AI 加速器")
    record(chip, "规格", chip, field="AI 算力", value="10 TOPS")
    for name in ("Alpha100 M.2", "其他模组"):
        module = atlas.Node(kind="加速模组", name=name)
        record(atlas.Node(kind="整机", name=name + "主机"), "包含组件", module)
        if name == "其他模组":
            record(module, "属于系列", atlas.Node(kind="产品系列", name="模组产品线"))
    data = client.get("/api/industry/atlas").json()
    assert not data["chips"] and not data["devices"]
    assert len(data["gaps"]["unlinked_devices"]) == 2


def test_modular_products_keep_distinct_chips_and_runtime_support(client, record):
    series = atlas.Node(kind="产品系列", name="Cards", category="模组与板卡系列")
    first = atlas.Node(kind="芯片", name="A100", category="独立 AI 加速器")
    second = atlas.Node(kind="芯片", name="B200", category="独立 AI 加速器")
    for number, chip in enumerate((first, second, first)):
        module = atlas.Node(kind="加速卡", name=f"Card {number}")
        record(module, "搭载芯片", chip)
        record(atlas.Node(kind="整机", name=f"Box {number}"), "包含组件", module)
        if number < 2:
            record(module, "属于系列", series)
        if number == 0:
            record(atlas.Node(kind="软件", name="Card Driver"), "支持设备", module)
    data = client.get("/api/industry/atlas").json()
    assert {m["name"]: m["chip_keys"] for m in data["modules"]} == {
        "Card 0": ["a100"], "Card 1": ["b200"], "Card 2": ["a100"],
    }
    groups = data["filter_options"]["software_groups"]
    assert [item["value"] for group in groups for item in group["items"]] == ["Card Driver"]
    data = client.get("/api/industry/atlas", params={"software": "Card Driver"}).json()
    assert [d["name"] for d in data["devices"]] == ["Box 0"]
    assert [m["name"] for m in data["modules"]] == ["Card 0"]


def test_combined_device_preserves_compatibility_per_chip(client, record):
    box = atlas.Node(kind="整机", name="Device")
    case = atlas.Node(kind="采用案例", name="Example")
    mounted = atlas.Node(kind="芯片", name="P20", category="独立 AI 加速器")
    compatible = atlas.Node(kind="芯片", name="A10", category="独立 AI 加速器")
    record(box, "搭载芯片", mounted)
    card = atlas.Node(kind="加速卡", name="Optional")
    record(card, "搭载芯片", compatible)
    record(box, "兼容设备", card, level="厂商验证")
    record(compatible, "规格", compatible, field="算力", value="30 TOPS")
    record(case, "案例设备", box)
    data = client.get("/api/industry/atlas").json()
    assert {c["key"]: c["integrated_device_count"] for c in data["chips"]} == {"p20": 1, "a10": 0}
    assert data["cases"][0]["chip_keys"] == ["p20"]
    dev, = data["devices"]
    assert dev["integrated_chip_keys"] == ["p20"]
    assert not dev["ai_compute"]
    assert next(m for m in data["modules"] if m["name"] == "Optional")["key"] in dev["compat_module_keys"]
    only_compat = client.get("/api/industry/atlas", params={"scope": "compat"}).json()
    assert not only_compat["devices"][0]["ai_compute"]
    assert not only_compat["cases"]
    assert {(f["source"], f["target"]) for f in data["flows"]["module_to_device"]} == {
        ("direct", "general"), ("pcie", "compat"),
    }


def test_commercial_scope_requires_stage_and_unknown_module_keeps_generic_label(client, record):
    chip = atlas.Node(kind="芯片", name="Accelerator Z", category="独立 AI 加速器")
    module = atlas.Node(kind="加速模组", name="Model XY")
    box = atlas.Node(kind="整机", name="System Z")
    record(module, "搭载芯片", chip)
    record(box, "包含组件", module)
    record(atlas.Node(kind="整机", name="Sample"), "搭载芯片", chip)
    sale = record(box, "商业进展", atlas.Node(kind="商业阶段", name="正式销售"), date="2026-01-01")
    assert db.one("SELECT id FROM current_facts WHERE id=?", (sale,))
    published = client.get("/api/industry/atlas").json()
    assert len(published["devices"]) == 2
    commercial = client.get("/api/industry/atlas", params={"scope": "commercial"}).json()
    assert [d["name"] for d in commercial["devices"]] == ["System Z"]
    assert commercial["modules"][0]["bucket_id"] == "other"


@pytest.mark.parametrize("reverse", [False, True])
def test_product_brand_takes_priority_over_manufacturers(client, record, reverse):
    chip = atlas.Node(kind="芯片", name="B-20", category="独立 AI 加速器")
    owner = atlas.Node(kind="厂商", name="Primary")
    maker = atlas.Node(kind="厂商", name="OEM")
    linked = atlas.Node(kind="整机", name="A")
    branded = atlas.Node(kind="整机", name="B", brand="Maker")
    unclear = atlas.Node(kind="整机", name="C")
    for product in (linked, branded, unclear):
        record(product, "搭载芯片", chip)
    relations = [
        (linked, "品牌归属", owner), (maker, "设计制造", linked),
        (maker, "设计制造", branded),
        (owner, "设计制造", unclear), (maker, "设计制造", unclear),
    ]
    for relation in reversed(relations) if reverse else relations:
        record(*relation)
    devices = client.get("/api/industry/atlas").json()["devices"]
    assert {d["name"]: d["vendor"] for d in devices} == {"A": owner.name, "B": branded.brand, "C": ""}


@pytest.mark.parametrize("reverse", [False, True])
def test_terminal_and_usage_follow_their_published_industries_and_tasks(client, record, reverse):
    chip = atlas.Node(kind="芯片", name="M-50", category="独立 AI 加速器")
    box = atlas.Node(kind="整机", name="Unit")
    other = atlas.Node(kind="整机", name="Other")
    terminal = atlas.Node(kind="终端类型", name="机房控制器")
    usage = atlas.Node(kind="业务场景", name="精密检测")
    record(box, "搭载芯片", chip)
    record(other, "搭载芯片", chip)
    relations = [
        (box, "设备类型", terminal),
        (terminal, "所属行业", atlas.Node(kind="行业领域", name="能源与基础设施")),
        (terminal, "应用于", usage),
        (usage, "所属行业", atlas.Node(kind="行业领域", name="工业制造")),
        (box, "应用于", atlas.Node(kind="行业领域", name="智慧零售")),
    ]
    for relation in reversed(relations) if reverse else relations:
        record(*relation)
    record(usage, "执行任务", atlas.Node(kind="AI任务", name="目标检测"), grade="厂商宣称")
    url = "/api/industry/atlas"
    device, = client.get(url, params={"task": "目标检测"}).json()["devices"]
    assert device["name"] == box.name
    assert set(device["industry_ids"]) == {"energy", "industrial", "retail"}
    verified = client.get(url, params={"evidence": "verified"}).json()
    assert "目标检测" not in verified["filter_options"]["tasks"]
    assert next(d for d in verified["devices"] if d["name"] == other.name)["industry_ids"] == ["unclassified"]


def test_stage_options_keep_unmapped_and_custom_stages(client, csrf, record):
    form = dict(csrf=csrf, action="term", category="商业阶段", term="试制")
    assert "术语已保存" in client.post("/api/industry/edits", data=form).text
    chip = atlas.Node(kind="芯片", name="Accelerator", category="独立 AI 加速器")
    for stage in ("停产", "试制", "技术验证"):
        box = atlas.Node(kind="整机", name=f"Unit {stage}")
        project = atlas.Node(kind="采用案例", name=f"Project {stage}")
        record(box, "搭载芯片", chip)
        record(project, "案例设备", box)
        record(project, "商业进展", atlas.Node(kind="商业阶段", name=stage))
    url = "/api/industry/atlas"
    data = client.get(url).json()
    assert data["filter_options"]["stages"] == ["技术验证", "停产", "试制"]
    for stage in data["filter_options"]["stages"]:
        assert f"{stage} 1" in data["kpis"]["cases_sub"]
        device, = client.get(url, params={"stage": stage}).json()["devices"]
        assert device["name"] == f"Unit {stage}"


def test_hardware_labels_match_complete_terms(client, record):
    chip = atlas.Node(kind="芯片", name="A-5", category="独立 AI 加速器")
    for mod_name, device_name in (
        ("ChatOrb", "Kitchen"), ("Awesome", "ReceipCore"), ("HAT-X", "Unit-IPC"),
        ("SOM-X", "Starter Kit"), ("M.2 PCIe", "Robot Lab"), ("PCIe", "NVR8"),
    ):
        module = atlas.Node(kind="加速模组", name=mod_name)
        record(module, "搭载芯片", chip)
        record(atlas.Node(kind="整机", name=device_name), "包含组件", module)
    record(atlas.Node(kind="整机", name="Robot Lab"), "设备类型", atlas.Node(kind="终端类型", name="工作站"))
    data = client.get("/api/industry/atlas").json()
    assert {m["name"]: m["bucket_id"] for m in data["modules"]} == {
        "ChatOrb": "other", "Awesome": "other", "HAT-X": "hat", "SOM-X": "som",
        "M.2 PCIe": "m2", "PCIe": "pcie",
    }
    assert {d["name"]: d["bucket_id"] for d in data["devices"]} == {
        "Kitchen": "general", "ReceipCore": "general", "Unit-IPC": "ipc", "Starter Kit": "kit",
        "Robot Lab": "server", "NVR8": "vision",
    }
