import asyncio
import json
import secrets
from datetime import datetime, timedelta, timezone

from researcher import db, knowledge, research, station
from researcher.config import Profile, save_profile, settings, write_json
from researcher.industry import selection
from researcher.ingest.gate import gate_date
from researcher.providers import BudgetExceeded, Reply, Source, retry_delay, upstream_error_detail
from researcher.research_engine import validate_and_salvage_draft
from researcher.worker import claim_task, run_task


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


def test_p0_validate_and_salvage_keeps_valid_items_and_normalizes_minor_issues():
    raw = json.dumps({
        "draft": {
            "findings": [
                {"ref": "F1", "statement": "Radxa AICore DX-M1M 模块接口为 PCIe Gen3 x2。", "label": "公开披露", "chunk_ids": [101], "kind": "事实"},
                {"ref": "F2", "statement": "Hailo-10H 在 Raspberry Pi AI HAT+ 2 上标称 40 TOPS INT4。", "label": "厂商宣称", "chunk_ids": [102, 999], "kind": "事实"},
                {"ref": "F3", "statement": "未知标签自动归一为公开披露。", "label": "合作伙伴", "chunk_ids": [101], "kind": "商业进展"},
                {"ref": "F4", "statement": "空片段说法被安全跳过。", "label": "公开披露", "chunk_ids": [], "kind": "事实"},
            ],
            "points": [
                {"category": "来源陈述", "text": "已整理 DX-M1M 接口与 AI HAT+ 2 算力口径。", "finding_refs": ["F1", "F2"]},
                {"category": "分析判断", "text": "不带 finding_refs 的补充要点也允许保留。", "finding_refs": []},
            ],
            "completion_notes": "已完成资料收集与容错整理。",
            "complete": True,
        }
    }, ensure_ascii=False)
    draft, errors, repairs = validate_and_salvage_draft(raw, {101, 102}, {"topics": []})
    assert [f.ref for f in draft.findings] == ["F1", "F2", "F3"]
    assert draft.findings[1].chunk_ids == [102]
    assert draft.findings[2].label == "公开披露"
    assert len(draft.points) == 2
    assert any("999" in item for item in repairs)
    assert draft.complete is True


def test_p0_retry_switches_routes_to_current_settings_and_allows_partial():
    p1 = _verified_profile("old_model", "old-model")
    p2 = _verified_profile("new_model", "deepseek-v4-pro")
    cfg = settings()
    cfg["active_profile"] = p1.id
    cfg["model_routes"]["deep_write"] = {"enabled": True, "profile_id": p1.id}
    write_json("config.json", cfg)
    task_id = research.enqueue("question", {"main_question": "核实 DeepX DX-M1M 规格"})
    db.execute("UPDATE tasks SET status='partial', error='限流中断' WHERE id=?", (task_id,))
    cfg["active_profile"] = p2.id
    cfg["model_routes"]["deep_write"] = {"enabled": True, "profile_id": p2.id}
    write_json("config.json", cfg)
    research.retry(task_id)
    updated = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    assert updated["status"] == "queued"
    job = station.decode(updated["job_json"])
    write_route = next(item for item in job["routes"] if item["step"] == "deep_write")
    assert write_route["id"] == p2.id


def test_p0_upstream_error_and_retry_delay():
    assert "rate_limit" in upstream_error_detail({"error": {"code": "rate_limit", "message": "TPM exceeded"}})

    class FakeResp:
        headers = {"retry-after": "12"}

    assert retry_delay(FakeResp(), 0) == 12


def test_p1_collection_first_gate_and_entity_normalization():
    policy = selection()
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    five_days_ago = now - timedelta(days=5)
    thirty_days_ago = now - timedelta(days=30)
    two_years_ago = now - timedelta(days=730)
    # 14 天内的新资料直接进入 discovered（不再 48h 拦截）
    assert gate_date(five_days_ago, now, now, None, False, policy, tier="T1", category="开发者更新") == ("discovered", "")
    assert gate_date(five_days_ago, now, now, None, False, policy, tier="T2", category="垂直媒体") == ("discovered", "")
    # 超过 14 天但在 365 天历史窗内进入 history_track
    assert gate_date(thirty_days_ago, now, now, None, False, policy, tier="T1", category="开发者更新") == ("discovered", "history_track")
    # 缺少发布日期不再卡死在 pending_date，以发现时间兜底进入 discovered
    assert gate_date(None, now, now, None, False, policy, tier="T1", category="开发者更新") == ("discovered", "inferred_date")
    # 超过 365 天才归档过期
    assert gate_date(two_years_ago, now, now, None, False, policy, tier="T2", category="垂直媒体") == ("gated_archive", "expired")

    # CJK space normalization prevents software suite duplicates
    s1 = station.entity("软件", "Hailo AI 软件套件")
    s2 = station.entity("软件", "Hailo AI软件套件")
    assert s1 == s2


def test_streamlined_research_completes_end_to_end_in_two_calls_and_recovers_on_retry(monkeypatch):
    from researcher import research_engine

    _verified_profile()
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
    monkeypatch.setattr(knowledge, "event_candidates", lambda *args, **kwargs: [])

    calls = []
    fail_once = {"flag": True}

    async def fake_complete(self, messages, tools=None, structured=False, request_key=None, operation="chat", **kwargs):
        calls.append(operation)
        if operation == "plan":
            return Reply("已有本地归档原文，结束检索进入整理。", [], {"role": "assistant", "content": "已有本地归档原文，结束检索进入整理。"})
        if operation == "synthesis":
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise BudgetExceeded("模拟额度暂停", "cost_safety_limit")
            draft_obj = {
                "draft": {
                    "answer": "Radxa AICore DX-M1M 采用 PCIe Gen3 x2 接口，标称 25 TOPS INT8。",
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
                    "completion_notes": "已完成规格收集与整理。",
                    "complete": True,
                }
            }
            text = json.dumps(draft_obj, ensure_ascii=False)
            return Reply(text, [], {"role": "assistant", "content": text})
        raise AssertionError(f"Unexpected operation: {operation}")

    monkeypatch.setattr(research_engine.Gateway, "complete", fake_complete)

    # First run degrades cleanly on budget exceeded
    task_id = research.enqueue("question", {"main_question": "核实 Radxa AICore DX-M1M 主机接口规格"})
    first = claim_task(True)
    asyncio.run(run_task(first))
    assert db.one("SELECT status FROM tasks WHERE id=?", (task_id,))["status"] == "partial"

    # Retry completes directly without any review loop (only 1 synthesis call!)
    research.retry(task_id)
    retried = claim_task(True)
    asyncio.run(run_task(retried))
    after_retry = db.one("SELECT status,session_id,result_text FROM tasks WHERE id=?", (task_id,))
    assert after_retry["status"] == "success"
    assert "PCIe Gen3 x2" in after_retry["result_text"]
    assert db.one("SELECT status FROM research_sessions WHERE id=?", (after_retry["session_id"],))["status"] == "complete"
    # Session is not blocked and accepts follow-up tasks.
    followup_id = research.enqueue("interactive", {"main_question": "继续核实功耗条件"}, session_id=after_retry["session_id"])
    assert followup_id != task_id


def test_prose_fallback_never_crashes_research_when_model_skips_json(monkeypatch):
    from researcher import research_engine

    _verified_profile()
    doc_id, ver_id = station.save_document(
        Source("Hailo-10H Specs", "https://hailo.ai/products/hailo-10h", "Hailo-10H delivers 40 TOPS INT4."),
        None,
    )
    with db.transaction() as con:
        station.save_document_chunk(con, ver_id, 0, 0, None, "Specs", "Hailo-10H delivers 40 TOPS INT4.")
        chunk_id = con.execute("SELECT id FROM document_chunks WHERE version_id=? LIMIT 1", (ver_id,)).fetchone()["id"]
    chunk = {**knowledge.chunk_row(chunk_id), "chunk_id": chunk_id}

    monkeypatch.setattr(knowledge, "search", lambda query, limit=None, include_history=False: [chunk])
    monkeypatch.setattr(knowledge, "context", lambda query: {"knowledge": [], "judgments": [], "gaps": []})
    monkeypatch.setattr(knowledge, "event_candidates", lambda *args, **kwargs: [])

    async def fake_complete(self, messages, tools=None, structured=False, request_key=None, operation="chat", **kwargs):
        if operation == "plan":
            return Reply("结束探索", [], {"role": "assistant", "content": "结束探索"})
        return Reply("Hailo-10H 官方标称算力为 40 TOPS（INT4），适合边缘生成式 AI 场景。", [], {"role": "assistant", "content": "Hailo-10H 官方标称算力为 40 TOPS（INT4），适合边缘生成式 AI 场景。"})

    monkeypatch.setattr(research_engine.Gateway, "complete", fake_complete)

    task_id = research.enqueue("interactive", {"main_question": "调研 Hailo-10H 算力"})
    first = claim_task(True)
    asyncio.run(run_task(first))
    finished = db.one("SELECT status,result_text FROM tasks WHERE id=?", (task_id,))
    assert finished["status"] == "success"
    assert "40 TOPS" in finished["result_text"]
