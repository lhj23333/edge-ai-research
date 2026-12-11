import asyncio
import json
import secrets
from datetime import datetime, timedelta, timezone

from lxml import html

from researcher import db, knowledge, research, station
from researcher.config import Profile, save_profile, settings, write_json
from researcher.industry import selection
from researcher.ingest.gate import gate_date
from researcher.providers import Source, retry_delay, upstream_error_detail
from researcher.research_engine import ResearchRun, validate_and_salvage_draft
from researcher.research_models import Draft, Finding, FindingReview, Review
from researcher.research_review import accepted_findings


def _verified_profile(pid="deepseek", model="deepseek-v4-pro"):
    now = db.now()
    profile = Profile(
        id=pid, name=pid, provider="deepseek",
        base_url="https://api.deepseek.com/v1", model=model,
        chat_verified=now, search_verified=now, tools_verified=now,
        input_price=9.0, output_price=27.0, search_price=0.005,
    )
    save_profile(profile, secrets.token_urlsafe())
    return profile


def test_p0_validate_and_salvage_keeps_valid_items_and_strips_bad_chunk_ids():
    raw = json.dumps({
        "draft": {
            "findings": [
                {"ref": "F1", "statement": "Radxa AICore DX-M1M 模块接口为 PCIe Gen3 x2。", "label": "公开披露", "chunk_ids": [101], "kind": "事实"},
                {"ref": "F2", "statement": "Hailo-10H 在 Raspberry Pi AI HAT+ 2 上标称 40 TOPS INT4。", "label": "厂商宣称", "chunk_ids": [102, 999], "kind": "事实"},
                {"ref": "F3", "statement": "无效标签说法用于模拟 #83 literal_error。", "label": "合作伙伴", "chunk_ids": [101], "kind": "商业进展"},
                {"ref": "F4", "statement": "空片段说法用于模拟 #88 chunk_ids:too_short。", "label": "公开披露", "chunk_ids": [], "kind": "事实"},
            ],
            "points": [
                {"category": "来源陈述", "text": "已核验 DX-M1M 接口与 AI HAT+ 2 算力口径。", "finding_refs": ["F1", "F2"]},
                {"category": "分析判断", "text": "无效空引用要点用于模拟 #83 finding_refs:too_short。", "finding_refs": []},
            ],
            "fields": [
                {"entity": {"kind": "产品", "name": "Radxa AICore DX-M1M"}, "field_name": "主机与模组接口", "value": "PCIe Gen3 x2", "finding_ref": "F1"},
                {"entity": {"kind": "产品", "name": "Bad"}, "field_name": "主机与模组接口", "value": "无效引用", "finding_ref": "F3"},
            ],
            "completion_notes": "已完成核验与局部容错整理。",
            "complete": True,
        }
    }, ensure_ascii=False)
    draft, errors, repairs = validate_and_salvage_draft(raw, {101, 102}, {"topics": []})
    assert [f.ref for f in draft.findings] == ["F1", "F2"]
    assert draft.findings[1].chunk_ids == [102]
    assert len(draft.points) == 1 and draft.points[0].finding_refs == ["F1", "F2"]
    assert len(draft.fields) == 1 and draft.fields[0].field_name == "主机与模组接口"
    assert any("999" in item for item in repairs)
    assert len(errors) >= 3
    assert draft.complete is False


def test_p0_revision_round_pins_previous_draft_chunks():
    _verified_profile()
    task_id = research.enqueue("interactive", {"main_question": "复核 DeepX DX-M1M 接口与 DX-COM 更新"})
    task = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    run = ResearchRun(task)
    # Seed 8 chunks so context_chunks=6 would have evicted older ones in previous implementation
    cfg = settings()
    cfg["research"]["context_chunks"] = 4
    write_json("config.json", cfg)
    run = ResearchRun(task)
    doc_id, ver_id = station.save_document(Source("Radxa DX-M1M", "https://docs.radxa.com/aicore/dx-m1", "Radxa AICore DX-M1M PCIe Gen3 x2"), task_id)
    chunk_ids = []
    with db.transaction() as con:
        for pos in range(8):
            station.save_document_chunk(con, ver_id, pos, pos * 20, None, f"Sec {pos}", f"Chunk content {pos} for DX-M1M PCIe")
        chunk_ids = [row["id"] for row in con.execute("SELECT id FROM document_chunks WHERE version_id=? ORDER BY position", (ver_id,))]
    chunks = [{**knowledge.chunk_row(cid), "chunk_id": cid} for cid in chunk_ids]
    pinned = chunk_ids[-2:]
    prev_draft = Draft(
        findings=[Finding(ref="F1", statement="Radxa DX-M1M 模块接口为 PCIe Gen3 x2。", label="公开披露", chunk_ids=pinned)],
        points=[], completion_notes="待补充更多测试条件。", complete=False,
    )
    prev_review = Review(
        findings=[FindingReview(ref="F1", verdict="supported", reason="原文明确支持该说法")],
        points=[], completion_satisfied=False, uncertainties=["需要补充功耗测试条件"],
    )
    state = {"chunks": chunks, "draft": prev_draft.model_dump(), "review": prev_review.model_dump(), "review_round": 1, "finish": {}, "errors": []}
    prepared = asyncio.run(run.synthesis_inputs(state))
    selected_ids = {item["chunk_id"] for item in prepared["chunks"]}
    assert set(pinned) <= selected_ids
    user_payload = json.loads(prepared["messages"][1]["content"])
    assert "experiences" not in user_payload["memory"]


def test_p0_retry_switches_routes_to_current_settings_and_allows_partial():
    p1 = _verified_profile("old_model", "old-model")
    p2 = _verified_profile("new_model", "deepseek-v4-pro")
    cfg = settings()
    cfg["active_profile"] = p1.id
    cfg["model_routes"]["deep_review"] = {"enabled": True, "profile_id": p1.id}
    write_json("config.json", cfg)
    task_id = research.enqueue("question", {"main_question": "核实 DeepX DX-M1M 规格"})
    db.execute("UPDATE tasks SET status='partial', error='限流中断' WHERE id=?", (task_id,))
    # Switch deep_review to p2 and retry
    cfg["active_profile"] = p2.id
    cfg["model_routes"]["deep_review"] = {"enabled": True, "profile_id": p2.id}
    write_json("config.json", cfg)
    research.retry(task_id)
    updated = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    assert updated["status"] == "queued"
    job = station.decode(updated["job_json"])
    review_route = next(item for item in job["routes"] if item["step"] == "deep_review")
    assert review_route["id"] == p2.id


def test_p0_scope_guard_blocks_out_of_scope_findings():
    draft = Draft(
        findings=[
            Finding(ref="F1", statement="Raspberry Pi 官方公告标注 AI HAT+ 2 为 40 TOPS (INT4)。", label="公开披露", chunk_ids=[1]),
            Finding(ref="F2", statement="第三方论文转述 Hailo-10H INT8 为 20 TOPS。", label="公开披露", chunk_ids=[2]),
        ],
        points=[], completion_notes="完成单字段核验。", complete=True,
    )
    reviews = {
        "F1": FindingReview(ref="F1", verdict="supported", reason="符合官方来源范围", in_scope=True),
        "F2": FindingReview(ref="F2", verdict="supported", reason="超出单字段官方发布范围", in_scope=False),
    }
    accepted = accepted_findings(draft, reviews)
    assert list(accepted.keys()) == ["F1"]


def test_p0_upstream_error_and_retry_delay():
    assert "rate_limit" in upstream_error_detail({"error": {"code": "rate_limit", "message": "TPM exceeded"}})

    class FakeResp:
        headers = {"retry-after": "12"}

    assert retry_delay(FakeResp(), 0) == 12


def test_p1_dual_track_gate_and_entity_normalization_and_reclassify():
    policy = selection()
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    five_days_ago = now - timedelta(days=5)
    # T1 developer update > 48h old enters history_track instead of expired
    assert gate_date(five_days_ago, now, now, None, False, policy, tier="T1", category="开发者更新") == ("discovered", "history_track")
    # T2 general media > 48h old is still expired
    assert gate_date(five_days_ago, now, now, None, False, policy, tier="T2", category="垂直媒体") == ("gated_archive", "expired")

    # CJK space normalization prevents software suite duplicates
    s1 = station.entity("软件生态", "Hailo AI 软件套件")
    s2 = station.entity("软件生态", "Hailo AI软件套件")
    assert s1 == s2

    # Reclassify + generalized merge works for software entities
    axcl = station.entity("产品", "AXCL")
    axcl_rt = station.entity("软件生态", "AXCL运行时")
    with db.transaction() as con:
        station.reclassify_entity(con, axcl, "软件生态")
        target = station.merge_entity(con, axcl_rt, axcl)
    assert target == axcl
    assert db.one("SELECT kind FROM entities WHERE id=?", (axcl,))["kind"] == "软件生态"


def test_p2_compare_missing_cell_and_tasks_and_sdk_release_ui(client, csrf):
    deepx = station.entity("厂商", "DeepX")
    dx_m1m = station.entity("产品", "Radxa AICore DX-M1M", parent_id=deepx)
    dx_suite = station.entity("软件生态", "DX-AllSuite")
    doc_id, ver_id = station.save_document(Source("Radxa DX-M1M", "https://docs.radxa.com/aicore/dx-m1", "PCIe Gen3 x2"), None)
    claim_id = station.save_claim(doc_id, ver_id, "模块接口 PCIe Gen3 x2", "PCIe Gen3 x2", "公开披露")
    db.execute("INSERT INTO entity_fields(entity_id,field_name,value,claim_id,updated_at) VALUES(?,?,?,?,?)",
               (dx_m1m, "主机与模组接口", "PCIe Gen3 x2", claim_id, db.now()))
    station.save_sdk_release(dx_suite, "v2.5.1", target_chips="DX-M1M", operator_changes="修复 CLIP 精度回退", claim_id=claim_id)
    station.save_adoption_case(
        partner_name="Radxa", partner_role="板卡厂", scenario="边缘视觉", stage="模组板卡集成",
        evidence_grade="合作方确认", summary="推出 AICore DX-M1M 模组", vendor_entity_id=deepx,
        product_entity_id=dx_m1m, claim_id=claim_id,
    )

    compare = client.get("/compare", params=[("id", dx_m1m)])
    assert compare.status_code == 200
    assert "主机与模组接口" in compare.text
    assert "定向补研" in compare.text

    q_resp = client.get("/questions", params={"target_kind": "entity", "target_id": dx_m1m, "field": "内存与带宽"})
    assert q_resp.status_code == 200
    assert "核实 Radxa AICore DX-M1M 的「内存与带宽」规格与官方依据" in q_resp.text

    sw_resp = client.get(f"/entities/{dx_suite}")
    assert sw_resp.status_code == 200
    assert "v2.5.1" in sw_resp.text and "修复 CLIP 精度回退" in sw_resp.text

    vendor_resp = client.get(f"/entities/{deepx}")
    assert vendor_resp.status_code == 200
    assert "Radxa" in vendor_resp.text and "模组板卡集成" in vendor_resp.text

    _verified_profile()
    tid = research.enqueue("question", {"main_question": "核实 DeepX DX-M1M 功耗与接口"})
    tasks_resp = client.get("/tasks")
    assert "核实 DeepX DX-M1M 功耗与接口" in tasks_resp.text
    assert "模型配置测试" not in tasks_resp.text
    task_resp = client.get(f"/tasks/{tid}")
    assert "实际模型" in task_resp.text
