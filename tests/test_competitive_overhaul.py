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


def test_adoption_case_identity_isolates_competing_vendors_and_products_and_merges_safely():
    deepx = station.entity("厂商", "DeepX")
    deepx_dup = station.entity("厂商", "DeepX Technologies")
    dx_m1m = station.entity("产品", "DX-M1M", parent_id=deepx)
    hailo = station.entity("厂商", "Hailo")
    hailo_10h = station.entity("产品", "Hailo-10H", parent_id=hailo)

    station.save_adoption_case(
        partner_name="某工业视觉客户", partner_role="终端客户", scenario="工业质检", stage="客户试点",
        evidence_grade="合作方确认", summary="采用 DeepX DX-M1M 进行 AOI 缺陷检测试点",
        vendor_entity_id=deepx, product_entity_id=dx_m1m,
    )
    station.save_adoption_case(
        partner_name="某工业视觉客户", partner_role="终端客户", scenario="工业质检", stage="客户试点",
        evidence_grade="独立实测", summary="同时测试 Hailo-10H 用于同产线对比试点",
        vendor_entity_id=hailo, product_entity_id=hailo_10h,
    )
    # Saving a case with omitted product for Hailo must not overwrite DeepX or inherit DX-M1M.
    station.save_adoption_case(
        partner_name="某工业视觉客户", partner_role="终端客户", scenario="工业质检", stage="客户试点",
        evidence_grade="媒体转述", summary="Hailo 厂商级合作意向（未指明具体芯片）",
        vendor_entity_id=hailo, product_entity_id=None,
    )
    # Updating the NULL-product case must upsert cleanly instead of inserting duplicates.
    station.save_adoption_case(
        partner_name="某工业视觉客户", partner_role="终端客户", scenario="工业质检", stage="客户试点",
        evidence_grade="合作方确认", summary="Hailo 厂商级合作意向已获确认",
        vendor_entity_id=hailo, product_entity_id=None,
    )

    rows = db.query("SELECT vendor_entity_id,product_entity_id,summary,evidence_grade FROM adoption_cases ORDER BY id")
    assert len(rows) == 3
    assert rows[0] == {
        "vendor_entity_id": deepx, "product_entity_id": dx_m1m,
        "summary": "采用 DeepX DX-M1M 进行 AOI 缺陷检测试点", "evidence_grade": "合作方确认",
    }
    assert rows[1] == {
        "vendor_entity_id": hailo, "product_entity_id": hailo_10h,
        "summary": "同时测试 Hailo-10H 用于同产线对比试点", "evidence_grade": "独立实测",
    }
    assert rows[2] == {
        "vendor_entity_id": hailo, "product_entity_id": None,
        "summary": "Hailo 厂商级合作意向已获确认", "evidence_grade": "合作方确认",
    }

    # Merging a duplicate vendor that has a colliding adoption case must not fail on UNIQUE constraint.
    station.save_adoption_case(
        partner_name="某工业视觉客户", partner_role="", scenario="工业质检", stage="客户试点",
        evaluation_criteria="延迟 < 20ms", evidence_grade="媒体转述", summary="重复厂商记录中的试点摘要",
        vendor_entity_id=deepx_dup, product_entity_id=dx_m1m,
    )
    with db.transaction() as con:
        station.merge_entity(con, deepx_dup, deepx)
    deepx_cases = db.query("SELECT vendor_entity_id,product_entity_id,evaluation_criteria FROM adoption_cases WHERE vendor_entity_id=?", (deepx,))
    assert deepx_cases == [{"vendor_entity_id": deepx, "product_entity_id": dx_m1m, "evaluation_criteria": "延迟 < 20ms"}]


def test_retry_completed_partial_task_restarts_graph_and_finishes(monkeypatch):
    from researcher import research_engine, research_review
    from researcher.providers import Reply
    from researcher.research_models import CompletionReview, EvidenceReview, Point, PointReview
    from researcher.worker import claim_task, run_task

    _verified_profile()
    cfg = settings()
    cfg["cost_profile"] = "eco"  # review_rounds == 1
    write_json("config.json", cfg)

    doc_id, ver_id = station.save_document(
        Source("Radxa AICore DX-M1M Docs", "https://docs.radxa.com/aicore/dx-m1",
               "Radxa AICore DX-M1M uses a PCIe Gen3 x2 host interface and supports 25 TOPS INT8."),
        None,
    )
    with db.transaction() as con:
        station.save_document_chunk(
            con, ver_id, 0, 0, None, "Specs",
            "Radxa AICore DX-M1M uses a PCIe Gen3 x2 host interface and supports 25 TOPS INT8.",
        )
        chunk_id = con.execute("SELECT id FROM document_chunks WHERE version_id=? LIMIT 1", (ver_id,)).fetchone()["id"]
    chunk = {**knowledge.chunk_row(chunk_id), "chunk_id": chunk_id}

    monkeypatch.setattr(knowledge, "search", lambda query, limit=None, include_history=False: [chunk])
    monkeypatch.setattr(knowledge, "context", lambda query: {"knowledge": [], "judgments": [], "gaps": []})
    monkeypatch.setattr(knowledge, "related_knowledge", lambda query, limit=8: [])
    monkeypatch.setattr(knowledge, "event_candidates", lambda *args, **kwargs: [])

    synth_calls = []
    review_calls = []

    async def fake_complete(self, messages, tools=None, structured=False, request_key=None, operation="chat", **kwargs):
        if operation == "plan":
            payload = {"role": "assistant", "content": "已有本地归档原文，结束检索进入整理。"}
            if request_key:
                db.execute(
                    "INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,outputs_json,created_at,updated_at) "
                    "VALUES(?,?,?,'success','{}','{}',?,?) ON CONFLICT(task_id,operation_key) DO UPDATE SET status='success'",
                    (self.task_id, request_key, operation, db.now(), db.now()),
                )
            return Reply(payload["content"], [], payload)
        if operation == "synthesis":
            synth_calls.append(request_key)
            draft_obj = {
                "draft": {
                    "findings": [{
                        "ref": "F1",
                        "statement": "Radxa AICore DX-M1M 采用 PCIe Gen3 x2 主机接口并标称 25 TOPS INT8。",
                        "label": "公开披露",
                        "chunk_ids": [chunk_id],
                        "kind": "事实",
                    }],
                    "points": [{
                        "category": "来源陈述",
                        "text": "Radxa AICore DX-M1M 主机接口为 PCIe Gen3 x2。",
                        "finding_refs": ["F1"],
                    }],
                    "completion_notes": "已完成规格核验整理。",
                    "complete": True,
                }
            }
            if request_key:
                db.execute(
                    "INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,outputs_json,created_at,updated_at) "
                    "VALUES(?,?,?,'success','{}','{}',?,?) ON CONFLICT(task_id,operation_key) DO UPDATE SET status='success'",
                    (self.task_id, request_key, operation, db.now(), db.now()),
                )
            text = json.dumps(draft_obj, ensure_ascii=False)
            return Reply(text, [], {"role": "assistant", "content": text})
        raise AssertionError(f"Unexpected operation: {operation}")

    async def fake_submit(run, payload, model, name, operation):
        review_calls.append((operation, len(synth_calls)))
        if model is EvidenceReview:
            return EvidenceReview(
                findings=[FindingReview(
                    ref=item["ref"], verdict="supported", reason="原文直接支持该说法内容",
                    existing_knowledge_id=None, change_type="new", dedup_reason="新发现的事实记录",
                    revalidated=False, supported_statement="", in_scope=True,
                ) for item in payload["draft"]["findings"]],
                points=[PointReview(index=index, verdict="supported", reason="要点与原文内容完全一致")
                        for index in payload["allowed_point_indices"]],
                updates=[],
            )
        if model is CompletionReview:
            # First run ends as partial (review_round_limit); retry run completes cleanly.
            complete = len(synth_calls) >= 2
            return CompletionReview(
                complete=complete,
                notes="首轮尚需复核修订以补充条件。" if not complete else "修订后已完全满足本次核验标准。",
                uncertainties=[] if complete else ["需补充接口核验"],
            )
        raise AssertionError(f"Unexpected review model: {model}")

    monkeypatch.setattr(research_engine.Gateway, "complete", fake_complete)
    monkeypatch.setattr(research_review, "submit", fake_submit)

    task_id = research.enqueue("question", {"main_question": "核实 Radxa AICore DX-M1M 主机接口规格"})
    first = claim_task(True)
    assert first["id"] == task_id
    asyncio.run(run_task(first))

    after_first = db.one("SELECT status,session_id,result_json FROM tasks WHERE id=?", (task_id,))
    assert after_first["status"] == "partial"
    assert station.decode(after_first["result_json"])["degraded_reason"] == "review_round_limit"
    assert len(synth_calls) == 1

    # User retries the completed partial task; it must restart the graph instead of hanging in running.
    research.retry(task_id)
    retried = claim_task(True)
    assert retried["id"] == task_id
    asyncio.run(run_task(retried))

    after_retry = db.one("SELECT status,session_id,result_json FROM tasks WHERE id=?", (task_id,))
    assert after_retry["status"] == "success"
    assert len(synth_calls) == 2
    assert synth_calls[1].endswith(":1")
    assert db.one("SELECT status FROM research_sessions WHERE id=?", (after_retry["session_id"],))["status"] == "complete"
    # Session is not blocked and accepts follow-up tasks.
    followup_id = research.enqueue("interactive", {"main_question": "继续核实功耗条件"}, session_id=after_retry["session_id"])
    assert followup_id != task_id


def test_retry_partial_task_degraded_in_review_restarts_from_review(monkeypatch):
    from researcher import research_engine, research_review
    from researcher.providers import BudgetExceeded, Reply
    from researcher.research_models import CompletionReview, EvidenceReview, PointReview
    from researcher.worker import claim_task, run_task

    _verified_profile()
    doc_id, ver_id = station.save_document(
        Source("Hailo-10H Specs", "https://hailo.ai/products/hailo-10h",
               "Hailo-10H delivers up to 40 TOPS INT4 for edge generative AI."),
        None,
    )
    with db.transaction() as con:
        station.save_document_chunk(
            con, ver_id, 0, 0, None, "Specs",
            "Hailo-10H delivers up to 40 TOPS INT4 for edge generative AI.",
        )
        chunk_id = con.execute("SELECT id FROM document_chunks WHERE version_id=? LIMIT 1", (ver_id,)).fetchone()["id"]
    chunk = {**knowledge.chunk_row(chunk_id), "chunk_id": chunk_id}

    monkeypatch.setattr(knowledge, "search", lambda query, limit=None, include_history=False: [chunk])
    monkeypatch.setattr(knowledge, "context", lambda query: {"knowledge": [], "judgments": [], "gaps": []})
    monkeypatch.setattr(knowledge, "related_knowledge", lambda query, limit=8: [])
    monkeypatch.setattr(knowledge, "event_candidates", lambda *args, **kwargs: [])

    synth_calls = []
    review_attempts = 0

    async def fake_complete(self, messages, tools=None, structured=False, request_key=None, operation="chat", **kwargs):
        if operation == "plan":
            return Reply("结束检索", [], {"role": "assistant", "content": "结束检索"})
        if operation == "synthesis":
            synth_calls.append(request_key)
            draft_obj = {
                "draft": {
                    "findings": [{
                        "ref": "F1",
                        "statement": "Hailo-10H 标称最高 40 TOPS INT4 算力。",
                        "label": "厂商宣称",
                        "chunk_ids": [chunk_id],
                        "kind": "事实",
                    }],
                    "points": [{
                        "category": "来源陈述",
                        "text": "Hailo-10H 官方标称算力为 40 TOPS INT4。",
                        "finding_refs": ["F1"],
                    }],
                    "completion_notes": "已提取官方算力宣称。",
                    "complete": True,
                }
            }
            if request_key:
                db.execute(
                    "INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,outputs_json,created_at,updated_at) "
                    "VALUES(?,?,?,'success','{}','{}',?,?) ON CONFLICT(task_id,operation_key) DO UPDATE SET status='success'",
                    (self.task_id, request_key, operation, db.now(), db.now()),
                )
            text = json.dumps(draft_obj, ensure_ascii=False)
            return Reply(text, [], {"role": "assistant", "content": text})
        raise AssertionError(f"Unexpected operation: {operation}")

    async def fake_submit(run, payload, model, name, operation):
        nonlocal review_attempts
        if model is EvidenceReview:
            review_attempts += 1
            if review_attempts == 1:
                raise BudgetExceeded("已达到单次任务费用红线", "cost_safety_limit")
            return EvidenceReview(
                findings=[FindingReview(
                    ref=item["ref"], verdict="supported", reason="原文明确支持该说法内容",
                    existing_knowledge_id=None, change_type="new", dedup_reason="新发现的事实记录",
                    revalidated=False, supported_statement="", in_scope=True,
                ) for item in payload["draft"]["findings"]],
                points=[PointReview(index=index, verdict="supported", reason="要点与原文内容完全一致")
                        for index in payload["allowed_point_indices"]],
                updates=[],
            )
        return CompletionReview(complete=True, notes="本次核验已全部完成并满足要求。", uncertainties=[])

    monkeypatch.setattr(research_engine.Gateway, "complete", fake_complete)
    monkeypatch.setattr(research_review, "submit", fake_submit)

    task_id = research.enqueue("interactive", {"main_question": "核实 Hailo-10H INT4 标称算力"})
    first = claim_task(True)
    asyncio.run(run_task(first))
    assert db.one("SELECT status FROM tasks WHERE id=?", (task_id,))["status"] == "partial"
    assert len(synth_calls) == 1

    research.retry(task_id)
    retried = claim_task(True)
    asyncio.run(run_task(retried))
    assert db.one("SELECT status FROM tasks WHERE id=?", (task_id,))["status"] == "success"
    # Restarted directly at review without re-running synthesis!
    assert len(synth_calls) == 1
    assert review_attempts == 3  # 1 failed finding batch + 1 finding batch + 1 point batch
