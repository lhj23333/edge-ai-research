import asyncio
import json
import secrets

import httpx

from researcher import db, research, station
from researcher.config import Profile, save_profile, settings, write_json
from researcher.providers import Source, retry_delay, upstream_error_detail
from researcher.research_engine import (
    ResearchRun,
    unverified_draft,
    validate_and_salvage_draft,
)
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
                {"ref": "F3", "statement": "双方可能正在讨论合作。", "label": "合作伙伴", "chunk_ids": [101], "kind": "商业进展"},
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
    draft, _, repairs = validate_and_salvage_draft(raw, {101, 102}, {"topics": []})
    assert [f.ref for f in draft.findings] == ["F1", "F2", "F3"]
    assert draft.findings[1].chunk_ids == [102]
    assert [f.label for f in draft.findings] == ["公开披露", "厂商宣称", "待核实"]
    assert draft.findings[2].chunk_ids == [101]
    assert any("F3" in item for item in repairs)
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

    assert retry_delay(httpx.Response(429, headers={"Retry-After": "12"}), 0) == 12


def test_software_entity_normalization():
    s1 = station.entity("软件", "Hailo AI 软件套件")
    s2 = station.entity("软件", "Hailo AI软件套件")
    assert s1 == s2


def test_research_budget_and_retry_with_local_evidence():
    _verified_profile()
    cfg = settings()
    cfg["limits"]["daily_cost"] = 0.000001
    write_json("config.json", cfg)
    source = Source("DEEPX 产品目录", "https://deepx.ai/products/",
                    "DX-M1M\nType: AI Accelerator\nAI Perf: 25 TOPS / 3W (Typical)", "公开摘录")
    doc, version = station.save_document(source, None)
    task_id = research.enqueue("interactive", {"main_question": "核实 DX-M1M 的算力", "pinned_document_ids":[doc]})
    asyncio.run(run_task(claim_task(True)))
    task = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    assert task["status"] == "partial" and "25 TOPS" in task["result_text"]
    assert station.decode(task["result_json"])["degraded_reason"] == "cost_safety_limit"
    research.retry(task_id)
    resumed = claim_task(True)
    assert resumed["id"] == task_id
    assert ResearchRun(resumed).load_archive()[0]["version_id"] == version
    asyncio.run(run_task(resumed))
    assert db.one("SELECT status FROM tasks WHERE id=?", (task_id,))["status"] == "partial"
    assert not db.query("SELECT id FROM usage")
    assert research.enqueue("interactive", {"main_question":"继续核实功耗条件"}, session_id=task["session_id"]) != task_id


def test_unstructured_prose_cannot_publish_uncited_facts():
    _verified_profile()
    task = research.enqueue("interactive", {"main_question": "核实 DX-M1M 的部署条件"})
    run = ResearchRun(claim_task(True))
    draft = unverified_draft("DX-M1M 采用 M.2 形态。")
    assert not draft.complete and not draft.findings
    asyncio.run(run.commit({"draft": draft.model_dump(), "finish": {}, "errors": [],
                            "chunks": [], "round": 1, "degraded_reason": "invalid_output", "degraded_detail": draft.completion_notes}))
    stored = db.one("SELECT status,result_text FROM tasks WHERE id=?", (task,))
    assert stored["status"] == "partial" and draft.answer in stored["result_text"]
    assert not db.query("SELECT id FROM claims")
    assert not db.query("SELECT id FROM knowledge_items")
