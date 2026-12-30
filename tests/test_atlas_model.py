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
