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


def _software_id(name):
    row, = db.query("SELECT id FROM entities WHERE kind='软件' AND name=?", (name,))
    return row["id"]


def test_same_software_name_from_different_vendors_has_independent_filters(client, record):
    url = "/api/industry/atlas"
    for tag in ("A", "B"):
        software = atlas.Node(kind="软件", name="Runtime", brand=f"Vendor {tag}")
        chip = atlas.Node(kind="芯片", name=f"Chip {tag}", category="独立 AI 加速器")
        record(software, "支持设备", chip)
        record(atlas.Node(kind="整机", name=f"Device {tag}"), "搭载芯片", chip)
    options = client.get(url).json()["filter_options"]["software_groups"]
    assert {g["group"] for g in options} == {"Vendor A 生态", "Vendor B 生态"}
    for group in options:
        item, = group["items"]
        assert item["chip_count"] == item["direct_device_count"] == 1
        params = {"software_id": item["id"]}
        data = client.get(url, params=params).json()
        tag = group["group"].split()[1]
        assert [d["name"] for d in data["devices"]] == [f"Device {tag}"]
        assert client.get("/map", params=params).context["filters"]["software_id"] == item["id"]
    for path in ("/map", url):
        assert client.get(path, params={"software": "Runtime"}).status_code == 422
        assert client.get(path, params={"software_id": "Runtime"}).status_code == 422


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
    match = client.get(path, params={"q": "Inc."}).json()
    card, = match["vendors"]["items"]
    assert card["id"] == b and [v["id"] for v in card["review_candidates"]] == [a]
    assert match["gaps"]["unmerged_vendors"] == eco["gaps"]["unmerged_vendors"]
    assert not client.get(path, params={"q": "Inc.", "evidence": "verified"}).json()["gaps"]["unmerged_vendors"]
    client.post("/api/industry/edits", data=dict(
        csrf=csrf, id=a, case_key=record["key"], action="review_case",
        previous="open", decision="dismissed", reason="同名但不同主体",
    ))
    assert not client.get(path).json()["gaps"]["unmerged_vendors"]
    assert client.get(path).json()["kpis"]["vendor_count"] == 2


def test_ecosystem_gap_search_filters_records_and_counts_by_evidence(client, record):
    for project, device, grade in (("North", "Beacon", "厂商宣称"), ("South", "Compass", "人工核对")):
        record(atlas.Node(kind="采用案例", name=project), "案例设备",
               atlas.Node(kind="整机", name=device), grade=grade)
    url = "/api/industry/ecosystem"
    data = client.get(url, params={"q": " BEACON "}).json()
    assert [d["name"] for d in data["gaps"]["unlinked_devices"]] == ["Beacon"]
    assert [c["name"] for c in data["gaps"]["unlinked_cases"]] == ["North"]
    assert data["kpis"]["unlinked_device_count"] == data["kpis"]["unlinked_case_count"] == 1
    verified = client.get(url, params={"q": "Beacon", "evidence": "verified"}).json()
    assert not verified["gaps"]["unlinked_devices"] and not verified["gaps"]["unlinked_cases"]
    assert verified["kpis"]["unlinked_device_count"] == verified["kpis"]["unlinked_case_count"] == 0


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


@pytest.mark.parametrize("kind", ["主板", "载板", "整机", "单板计算机"])
def test_external_compute_stays_in_the_spec_table_only(client, record, kind):
    device = atlas.Node(kind=kind, name="Device")
    record(device, "搭载芯片", atlas.Node(kind="芯片", name="NPU", category="独立 AI 加速器"))
    external = record(device, "规格", device, field="算力", value="100 TOPS", conditions={"设备": "外接加速卡"})
    row, = client.get("/api/industry/atlas").json()["devices"]
    assert not row["ai_compute"]
    data = client.get(f"/api/industry/topology/{row['id']}").json()
    assert data["inspector"]["kpi_cards"][0]["value"] == "待核对"
    assert any(external in r["facts"] for sec in data["inspector"]["specifications"] for r in sec["rows"])


@pytest.mark.parametrize("condition,has_compute", [
    ({"设备": "Expansion-X"}, False),
    ({"测试模型": "ChatModel"}, True),
])
def test_compute_conditions_use_connected_components_and_complete_terms(client, record, condition, has_compute):
    board = atlas.Node(kind="主板", name="Base")
    card = atlas.Node(kind="加速卡", name="Expansion-X")
    record(board, "兼容设备", card, level="厂商验证")
    record(card, "搭载芯片", atlas.Node(kind="芯片", name="Chip", category="独立 AI 加速器"))
    record(board, "规格", board, field="AI 算力", value="10 TOPS", conditions=condition)
    row, = client.get("/api/industry/atlas").json()["devices"]
    assert bool(row["ai_compute"]) == has_compute
    topology = client.get(f"/api/industry/topology/{row['id']}").json()
    assert ("10 TOPS" in topology["inspector"]["kpi_cards"][0]["value"]) == has_compute


@pytest.mark.parametrize("direct", [True, False])
def test_unknown_module_does_not_hide_a_proven_chip(client, record, direct):
    device = atlas.Node(kind="整机", name="Device")
    unknown = atlas.Node(kind="加速卡", name="A")
    known = atlas.Node(kind="加速卡", name="Z")
    chip = atlas.Node(kind="芯片", name="Processor", category="独立 AI 加速器")
    unknown_link = record(device, "包含组件", unknown)
    if not direct:
        record(device, "包含组件", known)
    installed = record(device if direct else known, "搭载芯片", chip)
    data = client.get(f"/api/industry/topology/{station.entity(device.kind, device.name)}").json()
    track = data["track_b"]
    assert track["chip"]["name"] == chip.name
    if direct:
        assert track["module"] is None
    else:
        assert track["module"]["name"] == known.name
    assert installed in track["facts"] and unknown_link not in track["facts"]


def test_carrier_compatibility_is_visible_in_reverse_without_becoming_an_installation(client, record):
    carrier = atlas.Node(kind="载板", name="Carrier")
    card = atlas.Node(kind="加速卡", name="Card")
    link = record(carrier, "兼容设备", card, level="厂商验证")
    record(card, "搭载芯片", atlas.Node(kind="芯片", name="NPU", category="独立 AI 加速器"))
    data = client.get(f"/api/industry/topology/{station.entity(card.kind, card.name)}").json()
    assert data["track_a"]["host"]["name"] == carrier.name
    assert data["track_a"]["host"]["compat"] and data["track_a"]["facts"] == [link]
    assert not data["downstream"]["devices"]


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


def test_version_providers_take_priority_over_inferred_hardware_ecosystems(client, record):
    software = atlas.Node(kind="软件", name="Runtime")
    for number, provider, grade in (("v1.2", "First", "人工核对"), ("v2.0", "Second", "厂商宣称")):
        record(software, "发布版本", atlas.Node(kind="软件版本", name=number))
        version = atlas.Node(kind="软件版本", name=f"Runtime {number}")
        record(atlas.Node(kind="厂商", name=provider), "提供软件", version, grade=grade)
        record(version, "支持设备", atlas.Node(kind="芯片", name="X100", brand="BoardCo", category="独立 AI 加速器"))
    url = "/api/industry/ecosystem"
    data = client.get(url).json()
    runtime, = data["software"]["items"]
    assert not runtime["vendor"] and runtime["vendor_id"] is None
    assert runtime["ecosystem"] == "通用与第三方"
    assert {v["name"]: [(s["name"], s["version_count"]) for s in v["software"]]
            for v in data["vendors"]["items"]} == {"First": [("Runtime", 1)], "Second": [("Runtime", 1)]}
    verified = client.get(url, params={"evidence": "verified"}).json()
    runtime, = verified["software"]["items"]
    vendor, = verified["vendors"]["items"]
    assert runtime["vendor"] == runtime["ecosystem"] == vendor["name"] == "First"
    assert runtime["vendor_id"] == vendor["id"]
    for query in ("v1.2", "Runtime v1.2"):
        software_row, = client.get(url, params={"q": query}).json()["software"]["items"]
        assert software_row["id"] == runtime["id"]


@pytest.mark.parametrize("with_brand", [False, True])
def test_version_provider_cannot_override_a_software_provider_or_brand(client, record, with_brand):
    developer = atlas.Node(kind="厂商", name="Developer")
    software = atlas.Node(kind="软件", name="Runtime", brand=developer.name if with_brand else "")
    if with_brand:
        record(developer, "承担角色", atlas.Node(kind="产业角色", name="ISV"))
    else:
        record(developer, "提供软件", software)
    record(software, "发布版本", atlas.Node(kind="软件版本", name="v1.0"))
    record(atlas.Node(kind="厂商", name="Distributor"), "提供软件", atlas.Node(kind="软件版本", name="Runtime v1.0"))
    data = client.get("/api/industry/ecosystem").json()
    runtime, = data["software"]["items"]
    assert runtime["vendor"] == runtime["ecosystem"] == developer.name
    assert runtime["vendor_id"] == station.entity(developer.kind, developer.name)
    assert {v["name"] for v in data["vendors"]["items"] if v["software"]} == {developer.name, "Distributor"}


def test_one_version_collects_each_usage_and_release_with_its_own_evidence(client, record):
    software = atlas.Node(kind="软件", name="Runtime")
    version = atlas.Node(kind="软件版本", name="v1.2")
    minimum = record(software, "关联版本", version, role="最低版本")
    release = record(software, "发布版本", version)
    tested = record(software, "关联版本", version, role="测试版本", grade="厂商宣称")
    for evidence in ("published", "verified"):
        data = client.get("/api/industry/ecosystem", params={"evidence": evidence}).json()
        runtime, = data["software"]["items"]
        entry, = runtime["versions"]
        assert data["kpis"]["version_count"] == runtime["version_count"] == 1
        expected = {(minimum, "关联版本", "最低版本"), (release, "发布版本", "")}
        if evidence == "published":
            expected.add((tested, "关联版本", "测试版本"))
        assert {(r["fact_id"], r["predicate"], r["role"]) for r in entry["relations"]} == expected
        assert not {"predicate", "role", "fact_id"}.intersection(entry)


def test_version_dependency_evidence_identifies_both_software_owners(client, record):
    runtime = atlas.Node(kind="软件", name="Runtime")
    compiler = atlas.Node(kind="软件", name="Compiler")
    version = atlas.Node(kind="软件版本", name="v6.4")
    release = record(runtime, "发布版本", version)
    tool_release = record(compiler, "发布版本", version)
    source = atlas.Node(kind="软件版本", name="Runtime v6.4")
    target = atlas.Node(kind="软件版本", name="Compiler v6.4")
    dependency = record(source, "依赖软件", target)
    extra = record(runtime, "关联版本", version, role="测试版本", grade="厂商宣称")
    record(runtime, "发布版本", atlas.Node(kind="软件版本", name="v7.0"))
    next_release = record(compiler, "发布版本", atlas.Node(kind="软件版本", name="v7.0"))
    upgrade = record(source, "依赖软件", atlas.Node(kind="软件版本", name="Compiler v7.0"), grade="厂商宣称")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    hardware = record(source, "支持设备", chip)
    model = record(source, "支持模型", atlas.Node(kind="模型", name="Reader"))
    for evidence in ("verified", "published"):
        data = client.get("/api/industry/ecosystem", params={"evidence": evidence}).json()
        software = {s["name"]: s for s in data["software"]["items"]}
        runtime_facts = {release, extra} if evidence == "published" else {release}
        dependencies = runtime_facts | {dependency, tool_release}
        if evidence == "published":
            dependencies.update((next_release, upgrade))
        assert software["Runtime"]["depends_on"][0]["facts"] == sorted(dependencies)
        assert software["Compiler"]["depended_by"][0]["facts"] == sorted(dependencies)
        assert set(software["Runtime"]["supported_hardware"][0]["facts"]) == runtime_facts | {hardware}
        assert set(software["Runtime"]["supported_models"][0]["facts"]) == runtime_facts | {model}
        cell = data["models"]["rows"][0]["support"]["x100"]
        assert cell["via"] == ["Runtime v6.4"]
        assert set(cell["facts"]) == runtime_facts | {hardware, model}

    dock = client.get(f"/api/industry/topology/{station.entity(chip.kind, chip.name)}").json()["dock"]
    assert {s["name"]: s["facts"] for s in dock["software"]} == {
        "Runtime": sorted([release, extra, hardware]),
        "Compiler": sorted([release, extra, dependency, tool_release, next_release, upgrade]),
    }
    assert set(dock["models"][0]["facts"]) == {release, extra, hardware, model}


def test_direct_software_evidence_does_not_include_unrelated_releases(client, record):
    runtime = atlas.Node(kind="软件", name="Runtime")
    compiler = atlas.Node(kind="软件", name="Compiler")
    for software in (runtime, compiler):
        record(software, "发布版本", atlas.Node(kind="软件版本", name="v6.4"))
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    hardware = record(runtime, "支持设备", chip)
    model = record(runtime, "支持模型", atlas.Node(kind="模型", name="Reader"))
    dependency = record(runtime, "依赖软件", compiler)
    data = client.get("/api/industry/ecosystem").json()
    software = {s["name"]: s for s in data["software"]["items"]}
    assert software["Runtime"]["depends_on"][0]["facts"] == [dependency]
    assert software["Compiler"]["depended_by"][0]["facts"] == [dependency]
    assert software["Runtime"]["supported_hardware"][0]["facts"] == [hardware]
    assert software["Runtime"]["supported_models"][0]["facts"] == [model]
    assert set(data["models"]["rows"][0]["support"]["x100"]["facts"]) == {hardware, model}
    dock = client.get(f"/api/industry/topology/{station.entity(chip.kind, chip.name)}").json()["dock"]
    assert {s["name"]: s["facts"] for s in dock["software"]} == {"Runtime": [hardware], "Compiler": [dependency]}
    assert set(dock["models"][0]["facts"]) == {hardware, model}


def test_verified_model_support_survives_an_unverified_version_owner(client, record):
    software = atlas.Node(kind="软件", name="Runtime")
    record(software, "发布版本", atlas.Node(kind="软件版本", name="v1.2"), grade="厂商宣称")
    record(software, "支持设备", atlas.Node(kind="芯片", name="Y200", category="独立 AI 加速器"))
    version = atlas.Node(kind="软件版本", name="Runtime v1.2")
    hw = record(version, "支持设备", atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器"))
    support = record(version, "支持模型", atlas.Node(kind="模型", name="Detector"))
    data = client.get("/api/industry/ecosystem", params={"evidence": "verified"}).json()
    runtime, = data["software"]["items"]
    assert not runtime["versions"] and not runtime["supported_models"]
    assert [item["name"] for item in runtime["supported_hardware"]] == ["Y200"]
    model, = data["models"]["rows"]
    assert set(model["support"]) == {"x100"}
    assert model["support"]["x100"]["via"] == ["v1.2"]
    assert set(model["support"]["x100"]["facts"]) == {hw, support}


def test_unowned_version_has_its_own_models_without_inventing_a_software_link(client, record):
    version = atlas.Node(kind="软件版本", name="Runtime v1.2")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    dependency = record(chip, "依赖软件", version)
    support = record(version, "支持模型", atlas.Node(kind="模型", name="Detector", category="目标检测"))
    record(atlas.Node(kind="软件", name="Runtime"), "支持设备", atlas.Node(kind="芯片", name="Y200"))
    data = client.get("/api/industry/ecosystem").json()
    runtime, = data["software"]["items"]
    assert not runtime["versions"] and not runtime["supported_models"]
    assert [item["name"] for item in runtime["supported_hardware"]] == ["Y200"]
    model, = data["models"]["rows"]
    assert set(model["support"]) == {"x100"}
    assert model["support"]["x100"]["via"] == [version.name]
    assert set(model["support"]["x100"]["facts"]) == {dependency, support}
    record(atlas.Node(kind="整机", name="Device"), "搭载芯片", chip)
    url = "/api/industry/atlas"
    params = {"task": "目标检测"}
    device, = client.get(url, params=params).json()["devices"]
    assert not client.get(url, params={**params, "software_id": runtime["id"]}).json()["devices"]
    dock = client.get(f"/api/industry/topology/{device['id']}").json()["dock"]
    assert not dock["software"] and [m["name"] for m in dock["models"]] == ["Detector"]
    assert set(dock["models"][0]["facts"]) == {dependency, support}


def test_software_ecosystem_uses_the_same_product_vendor_as_topology(client, record):
    maker = atlas.Node(kind="厂商", name="Maker")
    box = atlas.Node(kind="整机", name="Box")
    card = atlas.Node(kind="加速卡", name="Adapter")
    board = atlas.Node(kind="主板", name="Board", brand="Store")
    record(maker, "提供产品", box)
    record(card, "品牌归属", maker)
    record(board, "品牌归属", maker)
    record(atlas.Node(kind="厂商", name="Supplier"), "设计制造", card)
    for product in (box, card, board):
        record(atlas.Node(kind="软件", name=f"Driver {product.name}"), "支持设备", product)
        eid = station.entity(product.kind, product.name, brand=product.brand)
        assert client.get(f"/api/industry/topology/{eid}").json()["entity"]["vendor"] == maker.name
    software = client.get("/api/industry/ecosystem").json()["software"]["items"]
    assert len(software) == 3
    assert all(s["ecosystem"] == maker.name and not s["vendor"] for s in software)


def test_system_dependencies_do_not_assign_their_ecosystem_to_other_tools(client, record):
    system = atlas.Node(kind="软件", name="Operating System", brand="KernelCo", category="系统依赖")
    driver = atlas.Node(kind="软件", name="Driver")
    app = atlas.Node(kind="软件", name="Application")
    record(driver, "依赖软件", system)
    record(app, "依赖软件", driver)
    record(system, "依赖软件", atlas.Node(kind="软件", name="System Tool"))
    compiler = atlas.Node(kind="软件", name="Compiler", brand="ToolCo")
    record(compiler, "发布版本", atlas.Node(kind="软件版本", name="v1.0"))
    record(atlas.Node(kind="软件", name="Converter"), "依赖软件", atlas.Node(kind="软件版本", name="Compiler v1.0"))
    rows = client.get("/api/industry/ecosystem").json()["software"]["items"]
    assert {s["name"]: s["ecosystem"] for s in rows} == {
        "Operating System": "KernelCo", "Driver": "通用与第三方", "Application": "通用与第三方",
        "System Tool": "通用与第三方", "Converter": "ToolCo", "Compiler": "ToolCo",
    }


def test_ecosystem_search_keeps_every_model_path_and_counts_only_matching_rows(client, record):
    model = atlas.Node(kind="模型", name="Reader")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    drivers = [atlas.Node(kind="软件", name=f"Driver {number}") for number in range(4)]
    for driver in drivers:
        record(driver, "支持设备", chip)
        record(driver, "支持模型", model)
    detector = atlas.Node(kind="模型", name="Detector")
    record(chip, "支持模型", detector)
    record(atlas.Node(kind="芯片", name="Y200", category="独立 AI 加速器"), "支持模型", detector)
    url = "/api/industry/ecosystem"
    data = client.get(url, params={"q": drivers[-1].name}).json()
    row, = data["models"]["rows"]
    assert row["name"] == model.name
    assert row["support"]["x100"]["via"] == [s.name for s in drivers]
    assert [(c["name"], c["model_count"]) for c in data["models"]["chip_columns"]] == [(chip.name, 1)]
    empty = client.get(url, params={"q": "Unknown"}).json()
    assert not empty["models"]["chip_columns"] and not empty["models"]["rows"]


def test_vendor_search_preserves_the_complete_software_list(client, record):
    vendor = atlas.Node(kind="厂商", name="Vendor")
    record(vendor, "承担角色", atlas.Node(kind="产业角色", name="主板厂商"))
    record(vendor, "提供软件", atlas.Node(kind="软件", name="Composer"))
    data = client.get("/api/industry/ecosystem", params={"q": "模组与板卡厂商"}).json()
    assert not data["software"]["items"]
    card, = data["vendors"]["items"]
    assert [item["name"] for item in card["software"]] == ["Composer"]


def test_version_specific_capabilities_and_counts_keep_their_evidence(client, record):
    sw = atlas.Node(kind="软件", name="Runtime")
    for version, chip_name in (("v1.0", "X100"), ("v2.0", "Y200")):
        release = record(sw, "发布版本", atlas.Node(kind="软件版本", name=version))
        node = atlas.Node(kind="软件版本", name=f"Runtime {version}")
        chip = atlas.Node(kind="芯片", name=chip_name, category="独立 AI 加速器")
        hw = record(node, "支持设备", chip)
        if version == "v1.0":
            first_release, first_hw = release, hw
            support = record(node, "支持模型", atlas.Node(kind="模型", name="Detector"))
    data = client.get("/api/industry/ecosystem").json()
    row = data["models"]["rows"][0]
    assert [c["name"] for c in data["models"]["chip_columns"]] == ["X100"]
    cell, = row["support"].values()
    assert set(cell["facts"]) == {first_release, first_hw, support}
    assert cell["via"] == ["Runtime v1.0"]
    software, = data["software"]["items"]
    assert software["fact_count"] == software["source_count"] == 5
    assert software["version_count"] == 2
    empty = client.get("/api/industry/ecosystem", params={"q": "No matching product"}).json()
    assert empty["kpis"]["software_count"] == empty["kpis"]["version_count"] == 0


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
    for params in ({}, {"scope": "integrated", "software_id": _software_id("Driver")}):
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


def test_folded_devices_do_not_exchange_adoption_or_capabilities(client, record):
    first = atlas.Node(kind="整机", name="Box-A")
    second = atlas.Node(kind="整机", name="Box-B")
    record(first, "搭载芯片", atlas.Node(kind="芯片", name="NPU-A", category="独立 AI 加速器"))
    record(second, "搭载芯片", atlas.Node(kind="芯片", name="NPU-B", category="独立 AI 加速器"))
    record(first, "具有变体", second)
    project = atlas.Node(kind="采用案例", name="Project A", category="商业采用")
    record(project, "案例设备", first)
    record(project, "所属行业", atlas.Node(kind="行业领域", name="工业制造"))
    record(first, "规格", first, field="CPU", value="ARM")
    record(second, "规格", second, field="CPU", value="x86")
    record(atlas.Node(kind="软件", name="Runtime B"), "支持设备", second)
    record(first, "执行任务", atlas.Node(kind="AI任务", name="目标检测"))
    url = "/api/industry/atlas"
    data = client.get(url).json()
    device, = data["devices"]
    assert device["folded_count"] == 1
    assert {c["name"]: c["case_count"] for c in data["chips"]} == {"NPU-A": 1, "NPU-B": 0}
    assert data["cases"][0]["chip_keys"] == ["npu-a"]
    assert set(data["filter_options"]["hosts"]) == {"ARM", "x86"}
    industry = next(f for f in data["flows"]["device_to_industry"] if f["target"] == "industrial")
    assert industry["chips"] == ["npu-a"]
    for params in ({"scope": "commercial"}, {"stage": "商业采用"}, {"task": "目标检测"}, {"host": "ARM"}):
        selected = client.get(url, params=params).json()
        assert [c["name"] for c in selected["chips"]] == ["NPU-A"]
        assert [cs["name"] for cs in selected["cases"]] == [project.name]
    for params in ({"software_id": _software_id("Runtime B")}, {"host": "x86"}, {"q": "Box-B"}):
        selected = client.get(url, params=params).json()
        assert [c["name"] for c in selected["chips"]] == ["NPU-B"]
        assert not selected["cases"] and not selected["devices"][0]["stage"]
    assert not client.get(url, params={"software_id": _software_id("Runtime B"), "task": "目标检测"}).json()["devices"]


@pytest.mark.parametrize("board_kind,with_card", [("主板", False), ("单板计算机", True)])
def test_board_capabilities_apply_only_to_the_installed_path(client, record, board_kind, with_card):
    box = atlas.Node(kind="整机", name="Box")
    board = atlas.Node(kind=board_kind, name="Board")
    other = atlas.Node(kind="载板", name="Second board")
    card = atlas.Node(kind="加速卡", name="Card")
    record(box, "包含组件", board)
    record(box, "包含组件", other)
    if with_card:
        record(board, "包含组件", card)
    record(card if with_card else board, "搭载芯片", atlas.Node(kind="芯片", name="NPU-A", category="独立 AI 加速器"))
    record(other, "搭载芯片", atlas.Node(kind="芯片", name="NPU-B", category="独立 AI 加速器"))
    record(atlas.Node(kind="软件", name="Runtime"), "支持设备", board)
    record(board, "执行任务", atlas.Node(kind="AI任务", name="目标检测"))
    record(other, "执行任务", atlas.Node(kind="AI任务", name="语音处理"))
    record(atlas.Node(kind="采用案例", name="Project"), "案例设备", box)
    url = "/api/industry/atlas"
    for params in ({"software_id": _software_id("Runtime")}, {"task": "目标检测"}):
        data = client.get(url, params=params).json()
        assert {d["name"] for d in data["devices"]} == {"Box", "Board"}
        assert [c["name"] for c in data["chips"]] == ["NPU-A"]
        assert data["cases"][0]["chip_keys"] == ["npu-a"]
        option, = data["filter_options"]["software_groups"][0]["items"]
        assert option["direct_device_count"] == 2
    result = client.get(url, params={"software_id": _software_id("Runtime"), "task": "语音处理"}).json()
    assert not result["cases"] and not result["devices"]


@pytest.mark.parametrize("reverse", [False, True])
def test_each_board_keeps_its_own_host_and_installation_evidence(client, record, reverse):
    box = atlas.Node(kind="整机", name="System")
    chip = atlas.Node(kind="芯片", name="Common chip", category="独立 AI 加速器")
    card = atlas.Node(kind="加速卡", name="Card")
    record(atlas.Node(kind="采用案例", name="Project"), "案例设备", box)
    rows = [("Alpha", "ARM", True), ("Beta", "x86", False)]
    for label, arch, on_card in reversed(rows) if reverse else rows:
        board = atlas.Node(kind="主板", name=label)
        cpu = atlas.Node(kind="芯片", name=f"CPU {label}", category="主控处理器")
        record(box, "包含组件", board)
        record(board, "包含组件", cpu)
        record(cpu, "规格", cpu, field="CPU", value=arch)
        if on_card:
            record(board, "包含组件", card)
        record(card if on_card else board, "搭载芯片", chip)
        record(atlas.Node(kind="软件", name=f"Driver {label}"), "支持设备", board)
    url = "/api/industry/atlas"
    for label, arch, on_card in rows:
        params = {"software_id": _software_id(f"Driver {label}"), "host": arch}
        data = client.get(url, params=params).json()
        assert {d["name"] for d in data["devices"]} == {label, box.name}
        system = next(d for d in data["devices"] if d["name"] == box.name)
        assert system["host_chip"] == f"CPU {label}"
        assert system["case_ids"] == [data["cases"][0]["id"]]
        module, = data["modules"]
        assert module["is_virtual_direct"] is not on_card
        other = {**params, "host": "ARM" if arch == "x86" else "x86"}
        assert not client.get(url, params=other).json()["devices"]


def test_core_board_provides_the_host_for_an_attached_accelerator(client, record):
    box = atlas.Node(kind="整机", name="System")
    board = atlas.Node(kind="核心板", name="Board")
    card = atlas.Node(kind="扩展板", name="Expansion")
    cpu = atlas.Node(kind="芯片", name="Processor", category="主控处理器")
    chip = atlas.Node(kind="芯片", name="Accelerator", category="独立 AI 加速器")
    record(box, "包含组件", board)
    record(board, "搭载芯片", cpu)
    record(cpu, "规格", cpu, field="CPU", value="ARM")
    record(board, "包含组件", card)
    record(card, "搭载芯片", chip)
    record(atlas.Node(kind="采用案例", name="Deployment"), "案例设备", box)
    data = client.get("/api/industry/atlas", params={"host": "ARM"}).json()
    device, = data["devices"]
    assert device["host_chip"] == cpu.name and device["case_ids"] == [data["cases"][0]["id"]]
    assert [c["name"] for c in data["chips"]] == [chip.name]
    topology = client.get(f"/api/industry/topology/{device['id']}").json()
    assert topology["track_a"]["host"]["name"] == cpu.name
    assert topology["track_b"]["module"]["name"] == card.name


def test_board_architecture_precedes_a_different_cpu_in_the_parent(client, record):
    box = atlas.Node(kind="整机", name="Box")
    board = atlas.Node(kind="主板", name="Board")
    cpu = atlas.Node(kind="芯片", name="System processor", category="主控处理器")
    record(box, "包含组件", board)
    record(box, "搭载芯片", cpu)
    record(cpu, "规格", cpu, field="架构", value="x86")
    record(board, "规格", board, field="CPU", value="ARM")
    record(board, "搭载芯片", atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器"))
    url = "/api/industry/atlas"
    data = client.get(url, params={"host": "ARM"}).json()
    assert {d["name"] for d in data["devices"]} == {box.name, board.name}
    assert next(d for d in data["devices"] if d["name"] == box.name)["host_chip"] == board.name
    assert not client.get(url, params={"host": "x86"}).json()["devices"]


def test_topology_keeps_the_same_board_evidence_in_both_directions(client, record):
    box = atlas.Node(kind="整机", name="Box")
    board = atlas.Node(kind="主板", name="Board")
    card = atlas.Node(kind="加速卡", name="Card")
    inner = atlas.Node(kind="扩展板", name="Expansion")
    links = {record(box, predicate, board) for predicate in ("包含组件", "基于平台")}
    record(board, "兼容设备", card, level="厂商验证")
    installed = record(board, "包含组件", card)
    attached = record(card, "包含组件", inner)
    record(inner, "搭载芯片", atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器"))

    def topology(node):
        return client.get(f"/api/industry/topology/{station.entity(node.kind, node.name)}").json()

    system = topology(box)
    host = system["track_a"]["host"]
    assert set(host["facts"]) == set(system["track_a"]["facts"]) == links
    assert host["sources"] == 2
    assert set(system["inspector"]["kpi_cards"][1]["facts"]) == links
    outer = topology(card)
    assert not outer["track_a"]["host"]
    mounted, = outer["downstream"]["devices"]
    assert not mounted["compat"] and mounted["facts"] == [installed]
    parent, = topology(inner)["downstream"]["modules"]
    assert parent["name"] == card.name and parent["facts"] == [attached]


def test_model_derived_chip_links_are_reversible_only_with_unique_membership(client, record):
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    model = atlas.Node(kind="产品型号", name="Platform")
    membership = record(chip, "属于型号", model)
    device = atlas.Node(kind="整机", name="Box")
    base = record(device, "基于平台", model)
    url = f"/api/industry/topology/{station.entity(chip.kind, chip.name)}"
    result = client.get(url).json()
    box, = result["downstream"]["devices"]
    assert box["name"] == device.name and set(box["facts"]) == {base, membership}
    link, = result["inspector"]["relations"]["downstream"]
    assert link["peer_id"] == box["id"] and set(link["facts"]) == {base, membership}
    record(atlas.Node(kind="芯片", name="Unit 2", category="独立 AI 加速器"), "属于型号", model)
    result = client.get(url).json()
    assert not result["downstream"]["devices"] and not result["inspector"]["relations"]["downstream"]


def test_core_board_specs_cover_direct_and_attached_chips(client, record):
    box = atlas.Node(kind="整机", name="Box")
    core = atlas.Node(kind="核心板", name="Core")
    expansion = atlas.Node(kind="扩展板", name="Expansion")
    record(box, "包含组件", core)
    record(core, "规格", core, field="CPU", value="ARM")
    record(core, "包含组件", expansion)
    for source, name in ((core, "On board"), (expansion, "Separate")):
        record(source, "搭载芯片", atlas.Node(kind="芯片", name=name, category="独立 AI 加速器"))
    data = client.get("/api/industry/atlas", params={"host": "ARM"}).json()
    assert {c["name"] for c in data["chips"]} == {"On board", "Separate"}
    device, = data["devices"]
    assert {p["host_chip"] for p in device["paths"]} == {core.name}


@pytest.mark.parametrize("kind", ["核心板", "加速模组", "加速卡", "开发套件"])
def test_component_chains_support_cases_and_models_from_each_root(client, record, kind):
    core = atlas.Node(kind=kind, name="Core")
    card = atlas.Node(kind="扩展板", name="Expansion")
    chip = atlas.Node(kind="芯片", name="Processor", category="独立 AI 加速器")
    runtime = atlas.Node(kind="软件", name="Suite")
    record(atlas.Node(kind="整机", name="Box"), "包含组件", core)
    attach = record(core, "包含组件", card)
    mount = record(card, "搭载芯片", chip)
    adaptation = record(runtime, "支持设备", core)
    direct = record(core, "支持模型", atlas.Node(kind="模型", name="Direct"))
    via = record(runtime, "支持模型", atlas.Node(kind="模型", name="Reader", category="识别"))
    record(atlas.Node(kind="采用案例", name="Project"), "采用产品", core)
    for params in ({}, {"software_id": _software_id(runtime.name), "task": "识别"}):
        data = client.get("/api/industry/atlas", params=params).json()
        assert not data["gaps"]["unlinked_cases"]
        assert data["cases"][0]["chip_keys"] == [data["chips"][0]["key"]]
        assert [m["name"] for m in data["modules"]] == [card.name]
    models = client.get("/api/industry/ecosystem").json()["models"]["rows"]
    assert {m["name"]: set(m["support"]["processor"]["facts"]) for m in models} == {
        "Direct": {attach, mount, direct}, "Reader": {attach, mount, via, adaptation},
    }
    system = client.get(f"/api/industry/topology/{station.entity('整机', 'Box')}").json()
    assert system["track_b"]["module"]["name"] == card.name
    assert system["track_b"]["chip"]["name"] == chip.name
    box = next(d for d in data["devices"] if d["name"] == "Box")
    path, = box["paths"]
    assert path["component_ids"] == [station.entity(kind, core.name), station.entity(card.kind, card.name)]
    assert set(path["facts"]) == set(system["track_b"]["facts"])


def test_standalone_module_chain_keeps_its_filter_options(client, record):
    module = atlas.Node(kind="加速模组", name="Outer")
    child = atlas.Node(kind="扩展板", name="Inner")
    runtime = atlas.Node(kind="软件", name="Driver")
    record(module, "包含组件", child)
    record(child, "搭载芯片", atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器"))
    record(runtime, "支持设备", module)
    record(atlas.Node(kind="采用案例", name="Project"), "采用产品", module)
    url = "/api/industry/atlas"
    for params in ({}, {"software_id": _software_id(runtime.name)}):
        data = client.get(url, params=params).json()
        assert not data["devices"] and [c["name"] for c in data["cases"]] == ["Project"]
        driver, = data["filter_options"]["software_groups"][0]["items"]
        assert driver["name"] == runtime.name and driver["chip_count"] == 1
        assert driver["direct_device_count"] == 0


def test_core_module_compatibility_stays_on_its_own_topology(client, record):
    core = atlas.Node(kind="核心板", name="Core")
    card = atlas.Node(kind="加速卡", name="Optional")
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    record(atlas.Node(kind="整机", name="Box"), "包含组件", core)
    compatibility = record(core, "兼容设备", card, level="厂商验证")
    installed = record(card, "搭载芯片", chip)
    record(atlas.Node(kind="软件", name="Optional driver"), "支持设备", chip)
    topology = client.get(f"/api/industry/topology/{station.entity(core.kind, core.name)}").json()
    assert topology["track_b"]["module"]["compat"]
    assert topology["track_b"]["chip"]["name"] == chip.name
    assert set(topology["track_b"]["facts"]) == {compatibility, installed}
    assert not topology["dock"]["software"]
    assert not client.get("/api/industry/atlas").json()["devices"]


def test_host_uses_architecture_evidence_and_excludes_software_requirements(client, record):
    box = atlas.Node(kind="整机", name="System")
    cpu = atlas.Node(kind="芯片", name="Processor", category="主控处理器")
    record(box, "包含组件", cpu)
    record(cpu, "采用架构", atlas.Node(kind="计算架构", name="RISC-V"), grade="厂商宣称")
    record(box, "规格", box, field="支持软件", value="x86 build tools")
    record(box, "规格", box, field="GPU", value="ARM graphics processor")
    record(box, "规格", box, field="图形处理器", value="ARM")
    params = {"chip_role": "host"}
    url = "/api/industry/atlas"
    assert client.get(url, params=params).json()["filter_options"]["hosts"] == ["RISC-V"]
    verified = client.get(url, params={**params, "evidence": "verified"}).json()
    assert verified["devices"] and not verified["filter_options"]["hosts"]


@pytest.mark.parametrize("field,value,expected", [
    ("CPU架构", "采用ARM架构", "ARM"),
    ("处理器", "四核Cortex-A76", "ARM"),
    ("架构", "64位RISC-V处理器", "RISC-V"),
    ("CPU", "x86_64架构", "x86"),
])
def test_host_architecture_can_border_non_latin_text(client, record, field, value, expected):
    device = atlas.Node(kind="整机", name="System")
    record(device, "搭载芯片", atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器"))
    record(device, "规格", device, field=field, value=value)
    data = client.get("/api/industry/atlas").json()
    assert data["filter_options"]["hosts"] == [expected]


def test_each_host_path_uses_its_own_architecture(client, record):
    device = atlas.Node(kind="整机", name="System")
    record(device, "搭载芯片", atlas.Node(kind="芯片", name="Accelerator", category="独立 AI 加速器"))
    for arch in ("ARM", "x86"):
        cpu = atlas.Node(kind="芯片", name=f"CPU {arch}", category="主控处理器")
        record(device, "包含组件", cpu)
        record(cpu, "规格", cpu, field="CPU", value=arch)
    for arch in ("ARM", "x86"):
        data = client.get("/api/industry/atlas", params={"chip_role": "host", "host": arch}).json()
        assert set(data["filter_options"]["hosts"]) == {"ARM", "x86"}
        assert [c["name"] for c in data["chips"]] == [f"CPU {arch}"]
        assert data["devices"][0]["host_chip"] == f"CPU {arch}"
        selected = client.get("/api/industry/atlas", params={"host": arch}).json()
        assert [c["name"] for c in selected["chips"]] == ["Accelerator"]
        assert selected["devices"][0]["host_chip"] == f"CPU {arch}"


def test_related_modules_keep_distinct_physical_forms_in_flows(client, record):
    chip = atlas.Node(kind="芯片", name="Accelerator", category="独立 AI 加速器")
    cards = [atlas.Node(kind="加速模组", name=f"Module {key}") for key in ("M.2", "PCIe")]
    record(cards[0], "具有变体", cards[1])
    for i, card in enumerate(cards):
        record(card, "搭载芯片", chip)
        record(atlas.Node(kind="整机", name=f"System {i}"), "包含组件", card)
    data = client.get("/api/industry/atlas").json()
    assert {m["bucket_id"] for m in data["modules"]} == {"m2", "pcie"}
    assert {f["source"]: f["device_count"] for f in data["flows"]["module_to_device"]} == {"m2": 1, "pcie": 1}
    card_id = station.entity(cards[0].kind, cards[0].name)
    topology = client.get(f"/api/industry/topology/{card_id}").json()
    assert [v["name"] for v in topology["inspector"]["variants"]] == [cards[1].name]


def test_multi_card_topology_and_model_matrix_keep_all_installed_paths(client, record):
    box = atlas.Node(kind="整机", name="System")
    board = atlas.Node(kind="主板", name="Motherboard")
    base = record(box, "包含组件", board)
    software = atlas.Node(kind="软件", name="System runtime")
    supported = record(software, "支持设备", box)
    via = record(software, "支持模型", atlas.Node(kind="模型", name="Reader"))
    direct = record(box, "支持模型", atlas.Node(kind="模型", name="Detector"))
    expected = {}
    for tag in ("A", "B", "Optional"):
        card = atlas.Node(kind="加速卡", name=f"Card {tag}")
        chip = atlas.Node(kind="芯片", name=f"NPU-{tag}", category="独立 AI 加速器")
        driver = atlas.Node(kind="软件", name=f"Driver {tag}")
        chip_link = record(card, "搭载芯片", chip)
        record(driver, "支持设备", chip)
        record(driver, "支持模型", atlas.Node(kind="模型", name=f"Model {tag}"))
        if tag == "Optional":
            record(box, "兼容设备", card, level="厂商验证")
        else:
            board_link = record(board, "包含组件", card)
            expected[chip.name.lower()] = {base, board_link, chip_link}

    dock = client.get(f"/api/industry/topology/{station.entity(box.kind, box.name)}").json()["dock"]
    assert {s["name"] for s in dock["software"]} == {"Driver A", "Driver B", software.name}
    assert {m["name"] for m in dock["models"]} == {"Model A", "Model B", "Reader", "Detector"}
    matrix = client.get("/api/industry/ecosystem").json()["models"]
    for name, evidence in (("Detector", {direct}), ("Reader", {supported, via})):
        model = next(m for m in matrix["rows"] if m["name"] == name)
        assert {k: set(v["facts"]) for k, v in model["support"].items()} == {
            key: facts | evidence for key, facts in expected.items()
        }


def test_products_without_chip_evidence_keep_their_models_and_gaps(client, record):
    products = [atlas.Node(kind="整机", name=n) for n in ("A", "B", "C")]
    record(products[0], "具有变体", products[1])
    record(products[0], "搭载芯片", atlas.Node(kind="芯片", name="NPU", category="独立 AI 加速器"))
    for device in products[1:]:
        record(device, "支持模型", atlas.Node(kind="模型", name=f"Model {device.name}"))
        record(atlas.Node(kind="采用案例", name=f"Project {device.name}"), "案例设备", device)
    data = client.get("/api/industry/atlas").json()
    assert {d["name"] for d in data["gaps"]["unlinked_devices"]} == {"B", "C"}
    assert not data["cases"] and len(data["gaps"]["unlinked_cases"]) == 2
    assert data["devices"][0]["name"] == "A"
    rows = client.get("/api/industry/ecosystem").json()["models"]["rows"]
    assert {m["name"]: [d["name"] for d in m["devices"]] for m in rows} == {"Model B": ["B"], "Model C": ["C"]}
    assert all(not m["support"] for m in rows)


def test_category_evidence_takes_priority_over_software_names_and_guessed_tasks(client, record):
    device = atlas.Node(kind="整机", name="Box")
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    record(device, "搭载芯片", chip)
    tool = atlas.Node(kind="软件", name="Linux", category="SDK")
    dependency = atlas.Node(kind="软件", name="System layer", category="系统依赖")
    record(tool, "支持设备", chip)
    record(dependency, "支持设备", chip)
    model = atlas.Node(kind="模型", name="Detector")
    record(tool, "支持模型", model)
    url = "/api/industry/atlas"
    data = client.get(url).json()
    assert [i["name"] for g in data["filter_options"]["software_groups"] for i in g["items"]] == [tool.name]
    params = {"task": "目标检测", "software_id": _software_id(tool.name)}
    assert not client.get(url, params=params).json()["devices"]
    record(model, "执行任务", atlas.Node(kind="AI任务", name="目标检测"), grade="厂商宣称")
    assert client.get(url, params=params).json()["devices"]
    assert not client.get(url, params={**params, "evidence": "verified"}).json()["devices"]


@pytest.mark.parametrize("name", ["Liberty", "Open Tool"])
def test_guessing_a_category_does_not_hide_explicit_software_support(client, record, name):
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    device = atlas.Node(kind="整机", name="Box")
    tool = atlas.Node(kind="软件", name=name)
    record(device, "搭载芯片", chip)
    record(tool, "支持设备", chip)
    data = client.get("/api/industry/atlas").json()
    item, = [s for group in data["filter_options"]["software_groups"] for s in group["items"]]
    assert item["id"] == _software_id(name)
    selected = client.get("/api/industry/atlas", params={"software_id": item["id"]}).json()
    assert [d["name"] for d in selected["devices"]] == [device.name]


def test_task_from_another_runtime_cannot_satisfy_a_software_filter(client, record):
    box = atlas.Node(kind="整机", name="Device")
    chip = atlas.Node(kind="芯片", name="Chip", category="独立 AI 加速器")
    record(box, "搭载芯片", chip)
    record(atlas.Node(kind="采用案例", name="Project"), "案例设备", box)
    for name, task in (("Reader", "目标检测"), ("Listener", "语音处理")):
        runtime = atlas.Node(kind="软件", name=name)
        record(runtime, "支持设备", chip)
        record(runtime, "支持模型", atlas.Node(kind="模型", name=f"{name} model", category=task))
    url = "/api/industry/atlas"
    params = {"software_id": _software_id("Reader"), "task": "语音处理"}
    assert not client.get(url, params=params).json()["cases"]
    speech = client.get(url, params={"task": "语音处理"}).json()
    assert speech["cases"] and speech["chips"][0]["role_label"] == "独立 NPU"
    assert "生成式 AI / LLM / VLM" not in speech["filter_options"]["tasks"]
    assert client.get(url, params={**params, "software_id": _software_id("Listener")}).json()["cases"]
    record(box, "执行任务", atlas.Node(kind="AI任务", name="语音处理"))
    assert client.get(url, params=params).json()["cases"]


def test_bucket_representatives_belong_to_the_matching_device_variant(client, record):
    card = atlas.Node(kind="加速卡", name="Card")
    first = atlas.Node(kind="整机", name="First")
    second = atlas.Node(kind="整机", name="Second")
    record(first, "具有变体", second)
    record(card, "搭载芯片", atlas.Node(kind="芯片", name="Processor", category="独立 AI 加速器"))
    record(first, "包含组件", card)
    record(first, "规格", first, field="CPU", value="ARM")
    record(second, "兼容设备", card, level="厂商验证")
    record(second, "应用于", atlas.Node(kind="行业领域", name="智慧零售"))
    data = client.get("/api/industry/atlas").json()
    device, = data["devices"]
    module, = data["modules"]
    assert device["name"] == first.name
    assert module["device_count"] == 1
    path, = module["paths"]
    assert path["device_variant_count"] == 2 and "device_count" not in path
    for group, key in (("devices", "compat"), ("industries", "retail")):
        bucket = next(b for b in data["buckets"][group] if b["id"] == key)
        assert bucket["representatives"] == [second.name]


@pytest.mark.parametrize("kind,group", [("整机", "devices"), ("加速卡", "modules")])
def test_representative_does_not_borrow_a_variant_spec(client, record, kind, group):
    base = atlas.Node(kind=kind, name="Base")
    variant = atlas.Node(kind=kind, name="Config", variant="A")
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    record(base, "具有变体", variant)
    for product in (base, variant):
        record(product, "搭载芯片", chip)
    record(variant, "规格", variant, field="算力", value="7 TOPS")
    row, = client.get("/api/industry/atlas").json()[group]
    assert row["name"] == base.name and not row["badges"]
    assert [v["badges"] for v in row["variants"]] == [[], ["7 TOPS"]]


def test_shared_chip_does_not_collapse_individual_card_specs_and_cases(client, record):
    chip = atlas.Node(kind="芯片", name="Processor", category="独立 AI 加速器")
    cards = [atlas.Node(kind="加速卡", name=f"Card {i}") for i in range(2)]
    boxes = [atlas.Node(kind="整机", name=f"Box {i}") for i in range(2)]
    record(cards[0], "具有变体", cards[1])
    record(boxes[0], "具有变体", boxes[1])
    expected = {}
    for card, device, power in zip(cards, boxes, ("3 W", "9 W")):
        base = record(device, "包含组件", card)
        mount = record(card, "搭载芯片", chip)
        record(card, "规格", card, field="功耗", value=power)
        expected[station.entity(card.kind, card.name)] = (station.entity(device.kind, device.name), {base, mount}, power)
    record(atlas.Node(kind="采用案例", name="Direct"), "采用产品", chip)
    record(atlas.Node(kind="采用案例", name="Installed"), "案例设备", boxes[0])
    data = client.get("/api/industry/atlas").json()
    device, = data["devices"]
    module, = data["modules"]
    cases = {c["name"]: c["id"] for c in data["cases"]}
    assert data["chips"][0]["case_count"] == 2
    assert {v["id"]: v["badges"] for v in module["variants"]} == {i: [row[2]] for i, row in expected.items()}
    assert len(module["paths"]) == len(device["paths"]) == 2
    installed_device = station.entity(boxes[0].kind, boxes[0].name)
    for p in device["paths"]:
        device_id, evidence, _ = expected[p["module_id"]]
        assert p["device_id"] == device_id and set(p["facts"]) == evidence
        path, = [m for m in module["paths"] if m["module_id"] == p["module_id"]]
        assert path["device_variant_count"] == 1
        expected_cases = [cases["Installed"]] if device_id == installed_device else []
        assert p["case_ids"] == path["case_ids"] == expected_cases


@pytest.mark.parametrize("reverse", [False, True])
def test_filtered_cards_open_the_variant_that_supplied_the_path(client, record, reverse):
    boxes = [atlas.Node(kind="整机", name=f"System {i}") for i in range(2)]
    cards = [atlas.Node(kind="加速卡", name=f"Module {i}") for i in range(2)]
    record(boxes[0], "具有变体", boxes[1])
    record(cards[0], "具有变体", cards[1])
    chips = [atlas.Node(kind="芯片", name="AB-900" + grade, brand="Maker", category="独立 AI 加速器")
             for grade in ("H", "L")]
    for i in ((1, 0) if reverse else (0, 1)):
        record(boxes[i], "包含组件", cards[i])
        record(cards[i], "搭载芯片", chips[i])
        record(atlas.Node(kind="软件", name=f"Runtime {i}"), "支持设备", chips[i])
        for item in (chips[i], cards[i], boxes[i]):
            record(item, "规格", item, field="功耗", value=f"{i + 1} W")
    url = "/api/industry/atlas"
    groups = ("chips", "modules", "devices")
    all_data = client.get(url).json()
    assert all(len(all_data[key]) == 1 and all_data[key][0]["folded_count"] == 1 for key in groups)
    for i in range(2):
        runtime = f"Runtime {i}"
        data = client.get(url, params={"software_id": _software_id(runtime)}).json()
        for key, item in zip(groups, (chips[i], cards[i], boxes[i])):
            card, = data[key]
            assert card["name"] == item.name
            assert card["badges"] == [f"{i + 1} W"]
            topology = client.get(f"/api/industry/topology/{card['id']}").json()
            assert topology["entity"]["name"] == item.name
            assert [s["name"] for s in topology["dock"]["software"]] == [runtime]
        assert data["chips"][0]["software"] == [runtime]


def test_module_variants_and_device_variants_have_distinct_model_support(client, record):
    first = atlas.Node(kind="加速卡", name="Card-A")
    second = atlas.Node(kind="加速卡", name="Card-B")
    box = atlas.Node(kind="整机", name="Box-A")
    other = atlas.Node(kind="整机", name="Box-B")
    record(first, "搭载芯片", atlas.Node(kind="芯片", name="NPU-A", category="独立 AI 加速器"))
    record(second, "搭载芯片", atlas.Node(kind="芯片", name="NPU-B", category="独立 AI 加速器"))
    record(first, "具有变体", second)
    record(box, "包含组件", first)
    record(other, "包含组件", second)
    record(box, "具有变体", other)
    record(atlas.Node(kind="采用案例", name="Project A"), "采用产品", first)
    record(atlas.Node(kind="采用案例", name="Project B"), "案例设备", other)
    record(first, "支持模型", atlas.Node(kind="模型", name="Detector"))
    runtime = atlas.Node(kind="软件", name="Runtime")
    record(runtime, "支持设备", other)
    record(runtime, "支持模型", atlas.Node(kind="模型", name="Reader"))
    data = client.get("/api/industry/atlas").json()
    assert len(data["devices"]) == len(data["modules"]) == 1
    assert {c["name"]: c["chip_keys"] for c in data["cases"]} == {"Project A": ["npu-a"], "Project B": ["npu-b"]}
    models = client.get("/api/industry/ecosystem").json()["models"]
    assert {m["name"]: set(m["support"]) for m in models["rows"]} == {"Detector": {"npu-a"}, "Reader": {"npu-b"}}
    for variant in data["devices"][0]["variants"]:
        topology = client.get(f"/api/industry/topology/{variant['id']}").json()
        suffix = variant["name"][-1]
        assert topology["track_b"]["module"]["name"] == f"Card-{suffix}"
        assert topology["track_b"]["chip"]["name"] == f"NPU-{suffix}"


@pytest.mark.parametrize("key", ["software_id", "host", "task"])
def test_case_keeps_only_the_selected_devices_and_their_installed_components(client, record, key):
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
    values = {"software_id": _software_id(runtime.name), "host": "ARM", "task": "目标检测"}
    params = {key: values[key]}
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
    data = client.get("/api/industry/atlas", params={"software_id": _software_id("Driver")}).json()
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
    case, = client.get(url, params={"software_id": _software_id("Chip SDK")}).json()["cases"]
    assert case["chip_keys"] == ["x100"] and not case["module_keys"]
    data = client.get(url, params={"software_id": _software_id("Card SDK")}).json()
    case, = data["cases"]
    assert case["chip_keys"] == ["y200"]
    assert case["module_keys"] == [data["modules"][0]["key"]]
    assert not client.get(url, params={"host": "ARM"}).json()["cases"]
    groups = client.get(url).json()["filter_options"]["software_groups"]
    assert {item["name"] for group in groups for item in group["items"]} == {"Chip SDK", "Card SDK"}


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
    data = client.get(url, params={"software_id": _software_id("Chip SDK")}).json()
    assert data["modules"][0]["chip_keys"] == data["devices"][0]["chip_keys"] == ["x100"]
    assert [cs["chip_keys"] for cs in data["cases"]] == [["x100"], ["x100"]]
    data = client.get(url, params={"software_id": _software_id("Chip SDK"), "task": "目标检测"}).json()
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


def test_multi_industry_and_unlabelled_cases_are_counted_on_their_own_paths(client, record):
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器"))
    project = atlas.Node(kind="采用案例", name="Multiple sectors")
    record(project, "案例设备", box)
    record(project, "所属行业", atlas.Node(kind="行业领域", name="能源与基础设施"))
    record(project, "所属行业", atlas.Node(kind="行业领域", name="工业制造"))
    record(atlas.Node(kind="采用案例", name="Unknown sector"), "案例设备", box)
    data = client.get("/api/industry/atlas").json()
    assert data["kpis"]["cases"] == 2
    assert data["chips"][0]["industry_count"] == 2
    expected = {"energy": 1, "industrial": 1, "unclassified": 1}
    assert {f["target"]: f["case_count"] for f in data["flows"]["device_to_industry"]} == expected
    assert {b["id"]: b["case_count"] for b in data["buckets"]["industries"]} == expected
    assert {c["name"]: set(c["industry_ids"]) for c in data["cases"]} == {
        project.name: {"energy", "industrial"}, "Unknown sector": {"unclassified"},
    }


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


@pytest.mark.parametrize("kind,names,declare_model", [
    ("加速卡", ("Δ-300", "Θ-300"), False),
    ("加速模组", ("AB-1010", "AB-1010H"), True),
    ("整机", ("System-100", "System-100-INT"), True),
])
def test_display_grouping_preserves_distinct_names_and_models(client, record, kind, names, declare_model):
    chip = atlas.Node(kind="芯片", name="Chip", brand="ChipCo", category="独立 AI 加速器")
    for index, name in enumerate(names):
        item = atlas.Node(kind=kind, name=name, brand="DeviceCo")
        if declare_model:
            record(item, "属于型号", atlas.Node(kind="产品型号", name=f"Model {index}"))
        record(item, "搭载芯片", chip)
    data = client.get("/api/industry/atlas").json()
    items = data["devices" if kind == "整机" else "modules"]
    assert {item["name"] for item in items} == set(names)
    assert all(not item["folded_count"] for item in items)


@pytest.mark.parametrize("reverse", [False, True])
def test_unbranded_variant_cannot_bridge_suppliers(client, record, reverse):
    for kind in ("整机", "加速卡"):
        left = atlas.Node(kind=kind, name="Left", brand="First")
        right = atlas.Node(kind=kind, name="Right", brand="Second")
        middle = atlas.Node(kind=kind, name="Middle")
        relations = [(left, "具有变体", middle), (middle, "具有变体", right)]
        for relation in reversed(relations) if reverse else relations:
            record(*relation)
        for product in (left, right):
            record(product, "搭载芯片", atlas.Node(kind="芯片", name=product.name, category="独立 AI 加速器"))
    data = client.get("/api/industry/atlas").json()
    for items in (data["devices"], [m for m in data["modules"] if not m["is_virtual_direct"]]):
        assert {item["vendor"]: item["chip_keys"] for item in items} == {"First": ["left"], "Second": ["right"]}


def test_brand_assignments_override_earlier_variant_grouping(client, record):
    products = [atlas.Node(kind="整机", name=name) for name in ("Left", "Right")]
    record(products[0], "具有变体", products[1])
    for product in products:
        record(product, "品牌归属", atlas.Node(kind="厂商", name=f"Brand {product.name}"))
        record(product, "搭载芯片", atlas.Node(kind="芯片", name=product.name, category="独立 AI 加速器"))
    data = client.get("/api/industry/atlas").json()
    assert {d["vendor"] for d in data["devices"]} == {"Brand Left", "Brand Right"}


@pytest.mark.parametrize("kind,group", [("整机", "devices"), ("加速卡", "modules")])
def test_vendor_inventory_uses_a_member_with_its_own_brand_evidence(client, record, kind, group):
    vendor = atlas.Node(kind="厂商", name="Maker")
    known = atlas.Node(kind=kind, name="Registered")
    other = atlas.Node(kind=kind, name="Generic")
    record(known, "具有变体", other)
    record(vendor, "提供产品", known)
    record(other, "搭载芯片", atlas.Node(kind="芯片", name="Processor", category="独立 AI 加速器"))
    record(other, "规格", other, field="功耗", value="5 W")
    maker, = client.get("/api/industry/ecosystem").json()["vendors"]["items"]
    assert [item["name"] for item in maker[group]] == [known.name]
    product, = client.get("/api/industry/atlas").json()[group]
    assert product["name"] == other.name and not product["vendor"]


def test_vendor_inventory_keeps_products_without_a_chip_path(client, record):
    vendor = atlas.Node(kind="厂商", name="Maker")
    for kind in ("加速卡", "主板", "整机"):
        record(vendor, "提供产品", atlas.Node(kind=kind, name=kind))
    data = client.get("/api/industry/atlas").json()
    assert not data["modules"] and not data["devices"]
    maker, = client.get("/api/industry/ecosystem").json()["vendors"]["items"]
    assert [m["kind"] for m in maker["modules"]] == ["加速卡"]
    assert {d["kind"] for d in maker["devices"]} == {"主板", "整机"}
    assert all(d["unlinked"] for d in maker["devices"])
    assert maker["tier"] == "模组与板卡厂商"


def test_shared_series_is_not_a_chip_installation(client, record):
    chip = atlas.Node(kind="芯片", name="Processor", category="独立 AI 加速器")
    series = atlas.Node(kind="产品系列", name="Series 2027")
    module = atlas.Node(kind="加速模组", name="Module")
    box = atlas.Node(kind="整机", name="System")
    record(module, "属于系列", series)
    membership = record(chip, "属于系列", series)
    device_link = record(box, "包含组件", module)
    record(atlas.Node(kind="采用案例", name="Project"), "案例设备", box)
    url = "/api/industry/atlas"
    data = client.get(url).json()
    assert not data["cases"] and not data["devices"]
    topology = client.get(f"/api/industry/topology/{station.entity(box.kind, box.name)}").json()
    assert topology["track_b"]["chip"] is None

    platform = record(module, "基于平台", series)
    support = record(box, "支持模型", atlas.Node(kind="模型", name="Model"))
    data = client.get(url).json()
    assert [c["name"] for c in data["chips"]] == [chip.name]
    assert data["cases"][0]["chip_keys"] == [data["chips"][0]["key"]]
    row, = client.get("/api/industry/ecosystem").json()["models"]["rows"]
    cell, = row["support"].values()
    assert set(cell["facts"]) == {membership, device_link, platform, support}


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
    assert [item["name"] for group in groups for item in group["items"]] == ["Card Driver"]
    data = client.get("/api/industry/atlas", params={"software_id": _software_id("Card Driver")}).json()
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


@pytest.mark.parametrize("model_first", [True, False])
def test_version_support_does_not_inherit_software_models_by_record_order(client, record, model_first):
    software = atlas.Node(kind="软件", name="Runtime")
    record(software, "发布版本", atlas.Node(kind="软件版本", name="v1.0"))
    version = atlas.Node(kind="软件版本", name="Runtime v1.0")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", chip)
    relations = [
        (software, "支持模型", atlas.Node(kind="模型", name="Detector", category="目标检测")),
        (version, "支持设备", chip),
    ]
    for relation in relations if model_first else reversed(relations):
        record(*relation)
    record(version, "支持模型", atlas.Node(kind="模型", name="Speech", category="语音处理"))
    url = "/api/industry/atlas"
    assert not client.get(url, params={"software_id": _software_id(software.name), "task": "目标检测"}).json()["chips"]
    selected = client.get(url, params={"software_id": _software_id(software.name), "task": "语音处理"}).json()
    device, = selected["devices"]
    dock = client.get(f"/api/industry/topology/{device['id']}").json()["dock"]
    assert [m["name"] for m in dock["models"]] == ["Speech"]


def test_version_dependency_and_support_share_model_evidence(client, record):
    software = atlas.Node(kind="软件", name="Runtime")
    owner = record(software, "发布版本", atlas.Node(kind="软件版本", name="v1.0"))
    version = atlas.Node(kind="软件版本", name="Runtime v1.0")
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    record(atlas.Node(kind="整机", name="Box"), "搭载芯片", chip)
    dependency = record(chip, "依赖软件", version)
    support = record(version, "支持模型", atlas.Node(kind="模型", name="Detector", category="目标检测"))
    compiler = atlas.Node(kind="软件", name="Compiler")
    record(version, "依赖软件", compiler)
    record(compiler, "支持模型", atlas.Node(kind="模型", name="Speech", category="语音处理"))
    url = "/api/industry/atlas"
    data = client.get(url, params={"software_id": _software_id(software.name), "task": "目标检测"}).json()
    device, = data["devices"]
    assert not client.get(url, params={"software_id": _software_id(compiler.name)}).json()["devices"]
    assert not client.get(url, params={"task": "语音处理"}).json()["devices"]
    dock = client.get(f"/api/industry/topology/{device['id']}").json()["dock"]
    assert {s["name"]: s["link_type"] for s in dock["software"]} == {"Runtime": "direct", "Compiler": "dep"}
    model, = dock["models"]
    assert model["name"] == "Detector" and set(model["facts"]) == {owner, dependency, support}
    rows = client.get("/api/industry/ecosystem").json()["models"]["rows"]
    row = next(r for r in rows if r["name"] == "Detector")
    assert set(row["support"]["x100"]["facts"]) == set(model["facts"])


def test_topology_excludes_software_and_models_of_other_chip_grades(client, record):
    first = atlas.Node(kind="芯片", name="NS-900", brand="Maker", category="独立 AI 加速器")
    second = atlas.Node(kind="芯片", name="NS-900L", brand="Maker", category="独立 AI 加速器")
    box = atlas.Node(kind="整机", name="Box")
    record(box, "搭载芯片", first)
    record(atlas.Node(kind="软件", name="Driver L"), "支持设备", second)
    record(second, "支持模型", atlas.Node(kind="模型", name="Detector"))
    dock = client.get(f"/api/industry/topology/{station.entity(box.kind, box.name)}").json()["dock"]
    assert not dock["software"] and not dock["models"]


def test_all_explicit_model_tasks_reach_the_supported_hardware(client, record):
    chip = atlas.Node(kind="芯片", name="X100", category="独立 AI 加速器")
    software = atlas.Node(kind="软件", name="Runtime")
    model = atlas.Node(kind="模型", name="Multi-task")
    record(atlas.Node(kind="整机", name="Box"), "搭载芯片", chip)
    record(software, "支持设备", chip)
    record(software, "支持模型", model)
    tasks = {"图像分割", "目标检测"}
    for task in sorted(tasks):
        record(model, "执行任务", atlas.Node(kind="AI任务", name=task))
    for task in tasks:
        data = client.get("/api/industry/atlas", params={"task": task}).json()
        assert [d["name"] for d in data["devices"]] == ["Box"]
        assert set(data["chips"][0]["tasks"]) == tasks


def test_shared_product_model_cannot_merge_chips_from_different_vendors(client, record):
    model = atlas.Node(kind="产品型号", name="Common Model")
    for name, brand in (("X100", "First"), ("Z300", "Second")):
        chip = atlas.Node(kind="芯片", name=name, brand=brand, category="独立 AI 加速器")
        box = atlas.Node(kind="整机", name=f"Box {name}")
        record(chip, "属于型号", model)
        record(box, "搭载芯片", chip)
        record(atlas.Node(kind="采用案例", name=f"Project {name}"), "案例设备", box)
    record(atlas.Node(kind="整机", name="Generic Box"), "基于平台", model)
    data = client.get("/api/industry/atlas").json()
    assert {(c["name"], c["vendor"], c["case_count"]) for c in data["chips"]} == {
        ("X100", "First", 1), ("Z300", "Second", 1),
    }
    assert {d["name"] for d in data["devices"]} == {"Box X100", "Box Z300"}
    assert [d["name"] for d in data["gaps"]["unlinked_devices"]] == ["Generic Box"]


def test_chip_grade_folding_preserves_distinct_processor_roles(client, record):
    for name, role in (("AP-500", "主控处理器"), ("AP-500H", "独立 AI 加速器")):
        chip = atlas.Node(kind="芯片", name=name, brand="Maker", category=role)
        record(atlas.Node(kind="整机", name=f"Box {name}"), "搭载芯片", chip)
    for role, expected in (("host", "AP-500"), ("discrete", "AP-500H")):
        data = client.get("/api/industry/atlas", params={"chip_role": role}).json()
        assert [c["name"] for c in data["chips"]] == [expected]
        assert [d["name"] for d in data["devices"]] == [f"Box {expected}"]


def test_unbranded_variants_do_not_connect_distinct_chip_families(client, record):
    for variant, brand in (("A", "First"), ("B", "Second")):
        chip = atlas.Node(kind="芯片", name=f"Z{variant}", brand=brand, category="独立 AI 加速器")
        model = atlas.Node(kind="产品型号", name=f"Model {variant}")
        variant_chip = atlas.Node(kind="芯片", name="X100", variant=variant, category="独立 AI 加速器")
        record(chip, "属于型号", model)
        record(variant_chip, "属于型号", model)
        record(atlas.Node(kind="整机", name=f"Box {variant}"), "搭载芯片", chip)
    data = client.get("/api/industry/atlas").json()
    assert {(c["vendor"], c["device_count"]) for c in data["chips"]} == {("First", 1), ("Second", 1)}


def test_unambiguous_model_aliases_keep_their_hardware_links(client, record):
    chip = atlas.Node(kind="芯片", name="X100", brand="Maker", category="独立 AI 加速器")
    for suffix in ("A", "B"):
        model = atlas.Node(kind="产品型号", name=f"Alias {suffix}")
        record(chip, "属于型号", model)
        record(atlas.Node(kind="整机", name=f"Box {suffix}"), "基于平台", model)
        record(atlas.Node(kind="软件", name=f"Driver {suffix}"), "支持设备", model)
    for suffix in ("A", "B"):
        data = client.get("/api/industry/atlas", params={"software_id": _software_id(f"Driver {suffix}")}).json()
        assert [c["name"] for c in data["chips"]] == [chip.name]
        assert [d["name"] for d in data["devices"]] == [f"Box {suffix}"]


@pytest.mark.parametrize("model_on_device", [False, True])
def test_matching_chip_and_model_references_keep_one_physical_path(client, record, model_on_device):
    device = atlas.Node(kind="整机", name="System")
    card = atlas.Node(kind="加速卡", name="Card")
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    model = atlas.Node(kind="产品型号", name="Platform")
    runtime = atlas.Node(kind="软件", name="Suite")
    membership = record(chip, "属于型号", model)
    install = record(device, "包含组件", card)
    platform = record(device if model_on_device else card, "基于平台", model)
    mount = record(card if model_on_device else device, "搭载芯片", chip)
    record(runtime, "支持设备", model)
    for params in ({}, {"software_id": _software_id(runtime.name)}):
        data = client.get("/api/industry/atlas", params=params).json()
        box, = data["devices"]
        assert [m["name"] for m in data["modules"]] == [card.name]
        path, = box["paths"]
        assert path["module_id"] == station.entity(card.kind, card.name)
        assert path["chip_id"] == station.entity(chip.kind, chip.name)
        assert {membership, install, platform} <= set(path["facts"])
        if model_on_device:
            assert mount in path["facts"]
    topology = client.get(f"/api/industry/topology/{box['id']}").json()
    assert topology["track_b"]["chip"]["name"] == chip.name
    assert [s["name"] for s in topology["dock"]["software"]] == [runtime.name]


def test_one_model_resolves_its_chip_with_membership_evidence(client, record):
    chip = atlas.Node(kind="芯片", name="Unit", category="独立 AI 加速器")
    model = atlas.Node(kind="产品型号", name="Platform")
    device = atlas.Node(kind="整机", name="Box")
    runtime = atlas.Node(kind="软件", name="Suite")
    membership = record(chip, "属于型号", model, grade="厂商宣称")
    installed = record(device, "基于平台", model)
    record(runtime, "支持设备", chip)
    record(runtime, "支持模型", atlas.Node(kind="模型", name="Reader", category="识别"))
    params = {"software_id": _software_id(runtime.name), "task": "识别"}
    data = client.get("/api/industry/atlas", params=params).json()
    assert [c["name"] for c in data["chips"]] == [chip.name]
    path, = data["devices"][0]["paths"]
    assert set(path["facts"]) == {membership, installed}
    assert not client.get("/api/industry/atlas", params={**params, "evidence": "verified"}).json()["devices"]
    topology = client.get(f"/api/industry/topology/{station.entity(device.kind, device.name)}").json()
    assert [s["name"] for s in topology["dock"]["software"]] == [runtime.name]
    record(atlas.Node(kind="芯片", name="Other", category="独立 AI 加速器"), "属于型号", model)
    assert not client.get("/api/industry/atlas", params=params).json()["devices"]


def test_grade_names_do_not_override_explicit_product_models(client, record):
    for name, model_name in (("AP-500", "Alpha"), ("AP-500H", "Beta")):
        chip = atlas.Node(kind="芯片", name=name, brand="Maker", category="独立 AI 加速器")
        model = atlas.Node(kind="产品型号", name=model_name)
        record(chip, "属于型号", model)
        record(atlas.Node(kind="整机", name=f"Box {model_name}"), "基于平台", model)
    data = client.get("/api/industry/atlas").json()
    assert {(c["name"], c["device_count"]) for c in data["chips"]} == {("AP-500", 1), ("AP-500H", 1)}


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
