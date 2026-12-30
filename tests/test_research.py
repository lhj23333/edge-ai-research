import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit

import httpx
import pytest
from lxml import html

from researcher import continuity, db, knowledge, research, station
from researcher.config import COST_PROFILES, Profile, save_profile, settings, write_json
from researcher.ingest.collectors import FeedConfig, save_source
from researcher.providers import BudgetExceeded, Gateway, ResearchError, Source
from researcher.research_engine import ResearchRun, perform
from researcher.research_models import Draft, Finding, Gap, Point
from researcher.scheduler import release_expired, schedule_directed_research, tick
from researcher.worker import claim_task, loop, run_task


def test_research_entry_and_csrf(client, csrf):
    response = client.get("/research")
    assert response.status_code == 200
    assert "提出研究目标" in response.text
    assert client.post("/research", data={"message": "研究已有公开资料中的部署条件"}).status_code == 403
    response = client.post("/research", data={"csrf": csrf, "message": "研究已有公开资料中的部署条件"})
    assert "请在设置中添加并选择模型配置" in response.text
    assert not db.query("SELECT * FROM research_sessions")


def test_research_budget_and_settings_persist(client, csrf):
    response = client.post("/settings/research", data={"csrf": csrf, "question_requests": 18, "automatic_daily_requests": 20, "device": "cpu"})
    assert response.status_code == 200
    assert settings()["research"]["question_requests"] == 18
    assert settings()["research"]["device"] == "cpu"
    client.post("/settings", data={"section":"limits", "csrf": csrf, "daily_requests": 60, "task_requests": 8, "output_tokens": 4096})
    assert settings()["research"]["question_requests"] == 18
    client.post("/settings/research", data={"csrf": csrf, "question_requests": 0})
    assert settings()["research"]["question_requests"] == 18


def test_empty_research_session_and_evidence_are_not_created(client, csrf):
    assert client.get("/research/999999").status_code == 404
    assert client.post("/research/999999/messages", data={"csrf": csrf, "message": "继续检查原文"}).status_code == 404
    assert db.one("SELECT count(*) AS n FROM claim_evidence")["n"] == 0
    assert db.one("SELECT count(*) AS n FROM knowledge_items")["n"] == 0


def test_research_routes_accept_requests_with_a_tight_safety_limit(client, csrf):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      chat_verified=db.now(), input_price=8, output_price=28)
    save_profile(profile, secrets.token_urlsafe())
    payload = {"csrf": csrf, "message": "核对 Hailo-10H 的公开部署条件"}
    allowed = client.post("/research", data=payload, follow_redirects=False)
    session_path = allowed.headers["location"]
    task = db.one("SELECT id FROM tasks")["id"]
    client.post(f"/tasks/{task}/cancel", data={"csrf": csrf}, follow_redirects=False)
    source = Source("Hailo-10H", "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/",
                    "Hailo-10H supports edge generative AI applications.", "公开资料")
    document, version = station.save_document(source, None)
    claim = station.save_claim(document, version, source.content, source.content, "厂商宣称")
    event, _ = station.add_event({"identity_key": "hailo-10h-availability", "event_type": "产品发布", "title": source.title,
                                  "what_happened": source.content, "why_important": "支持边缘生成式推理。"}, [claim], [], [])
    config = settings()
    config["limits"]["daily_cost"] = 0.000001
    write_json("config.json", config)
    for path in ("/research", session_path + "/messages", f"/events/{event}/research"):
        result = client.post(path, data={**payload, "force_refresh": "yes"}, follow_redirects=False)
        assert result.status_code == 303 and not urlsplit(result.headers["location"]).query
        assert result.headers["location"].startswith("/research/")
    assert db.one("SELECT count(*) AS n FROM tasks WHERE status='queued'")["n"] == 3


def cost_profile_for_research(name="balanced", limit=None, *, search_verified=False):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      chat_verified=db.now(), search_verified=db.now() if search_verified else None, input_price=8, output_price=28)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config.update(cost_profile=name)
    config["research"]["device"] = "cpu"
    config["limits"]["daily_cost"] = limit
    write_json("config.json", config)
    return profile


def archived_hailo():
    source = Source("Hailo-10H", "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/",
                    "Hailo-10H supports edge generative AI applications in a standard M.2 form factor.", "公开资料")
    document, version = station.save_document(source, None)
    with db.transaction() as connection:
        station.save_document_chunk(connection, version, 0, 0, None, source.title, source.content)
    chunk = db.one("SELECT id FROM document_chunks WHERE version_id=?", (version,))["id"]
    return source, document, version, {**knowledge.ranked_chunks([chunk])[0], "chunk_id": chunk}


@pytest.fixture
def targeted_hailo(topic):
    source, document, version, chunk = archived_hailo()
    claim = station.save_claim(document, version, source.content, source.content, "厂商宣称")
    event, _ = station.add_event({"identity_key": "hailo-10h-availability", "event_type": "产品发布", "title": source.title,
                                  "what_happened": source.content, "why_important": "支持边缘生成式推理。"}, [claim], [], [topic["id"]])

    def enqueue(target_kind, *, automatic=False):
        if target_kind == "event":
            return research.enqueue_event(event, automatic=automatic)
        return research.enqueue("revise", research.topic_job(topic))

    return source, document, version, chunk, claim, enqueue


def hailo_review_state(chunk):
    statement = chunk["content"]
    reason = "产品资料直接说明了该形态。"
    draft = Draft(findings=[Finding(ref="hailo", statement=statement, label="厂商宣称", chunk_ids=[chunk["chunk_id"]])],
                  points=[Point(category="来源陈述", text=statement, finding_refs=["hailo"])], complete=True, completion_notes=reason)
    return {"draft": draft.model_dump(), "chunks": [chunk], "finish": {}, "errors": [], "round": 1}


def commit_partial_research(run, recalled, reason):
    draft = Draft(complete=False, completion_notes=reason)
    return asyncio.run(run.commit({**recalled, "draft": draft.model_dump()}))["outcome"]


def assert_research_restarts_at_planning(task, expected_reason="cost_safety_limit"):
    config = settings()
    config["research"]["device"] = "cpu"
    config["limits"]["daily_cost"] = 0.000001
    write_json("config.json", config)
    asyncio.run(perform(task))
    result = station.decode(db.one("SELECT result_json FROM tasks WHERE id=?", (task["id"],))["result_json"])
    assert result.get("skipped_reason") is None
    assert result["degraded_reason"] == expected_reason
    assert db.one("SELECT stage FROM task_steps WHERE task_id=? AND stage='研究目标与已有知识'", (task["id"],))
    assert db.one("SELECT status FROM research_operations WHERE task_id=? AND kind='plan'", (task["id"],)) == {"status": "blocked"}
    assert not db.one("SELECT id FROM usage WHERE task_id=?", (task["id"],))
    return result


def test_redline_keeps_latest_draft_without_model_calls():
    cost_profile_for_research(limit=0.000001)
    source, _, _, chunk = archived_hailo()
    task_id = research.enqueue("interactive", {"main_question": "核查 Hailo-10H 的部署形态"})
    task = claim_task(True)
    assert task["id"] == task_id
    run = ResearchRun(task)
    state = {"chunks": [chunk], "errors": [], "finish": {}, "round": 1}
    state.update(asyncio.run(run.synthesize(state)))
    result = asyncio.run(run.commit(state))["outcome"]
    assert result["degraded_reason"] == "cost_safety_limit"
    assert source.content in result["answer"]
    assert db.one("SELECT status FROM tasks WHERE id=?", (task_id,))["status"] == "partial"
    assert not db.query("SELECT id FROM model_call_ledger")


def test_research_keeps_evidence_labels_and_publishes_directly(client, topic, targeted_hailo):
    cost_profile_for_research()
    source, _, _, chunk, _, enqueue = targeted_hailo
    enqueue("event")
    run = ResearchRun(claim_task(True))
    chunk_id = chunk["chunk_id"]
    analysis = "标准 M.2 外形可能影响端侧设备的部署选型。"
    pending = "现有产品资料尚未明确持续运行的散热条件。"
    reason = "已对照产品资料整理原文、推断及未披露的条件。"
    draft = Draft.model_validate({
        "findings": [
            Finding(ref="fact", statement=source.content, label="公开披露", chunk_ids=[chunk_id]),
            Finding(ref="analysis", statement=analysis, label="分析判断", chunk_ids=[chunk_id]),
            Finding(ref="pending", statement=pending, label="待核实", chunk_ids=[chunk_id]),
        ],
        "points": [
            Point(category="来源陈述", text=source.content, finding_refs=["fact"]),
            Point(category="分析判断", text=analysis, finding_refs=["analysis"]),
            Point(category="适用边界", text=pending, finding_refs=["pending"]),
        ],
        "complete": True, "completion_notes": reason,
    })
    result = asyncio.run(run.commit({**hailo_review_state(chunk), "draft": draft.model_dump()}))["outcome"]

    claims = db.query("SELECT c.id,c.label,c.statement FROM claims c JOIN claim_evidence e ON e.claim_id=c.id WHERE e.task_id=? AND e.verdict='supported'", (run.task["id"],))
    assert {claim["label"]: claim["statement"] for claim in claims} == {"公开披露": source.content, "分析判断": analysis, "待核实": pending}
    assert result["complete"] is True
    assert db.query("SELECT body FROM knowledge_items") == [{"body": source.content}]


def test_redline_before_planning_finishes_the_graph_without_model_calls():
    cost_profile_for_research(limit=0.000001)
    task_id = research.enqueue("interactive", {"main_question": "核查 Hailo-10H 的部署形态"})
    asyncio.run(perform(claim_task(True)))
    task = db.one("SELECT status,result_json FROM tasks WHERE id=?", (task_id,))
    assert task["status"] == "partial"
    assert station.decode(task["result_json"])["degraded_reason"] == "cost_safety_limit"
    assert not db.query("SELECT id FROM model_call_ledger")


@pytest.mark.parametrize("target_kind", ["topic", "event"])
def test_unchanged_evidence_reuses_research_and_new_source_version_invalidates_it(targeted_hailo, target_kind):
    cost_profile_for_research()
    source, _, version, chunk, _, enqueue = targeted_hailo
    automatic = target_kind == "event"
    first = enqueue(target_kind, automatic=automatic)
    run = ResearchRun(claim_task(not automatic))
    assert run.unchanged_evidence() is None
    hash_before = run.evidence_hash
    draft = Draft(answer="已整理归档资料。", complete=True, completion_notes="当前只保存已归档的资料")
    state = {"draft": draft.model_dump(), "chunks": [chunk], "finish": {}, "errors": [], "round": 0}
    assert asyncio.run(run.commit(state))["outcome"]["evidence_hash"] == hash_before

    if automatic:
        second = research.enqueue_event(run.event_id, automatic=True, schedule_key=f"{run.task['schedule_key']}:repeat")
    else:
        second = enqueue(target_kind)
    asyncio.run(perform(claim_task(not automatic)))
    result = station.decode(db.one("SELECT result_json FROM tasks WHERE id=?", (second,))["result_json"])
    assert result["evidence_hash"] == hash_before
    assert result["reused_task_id"] == first and result["skipped_reason"] == "evidence_unchanged"
    assert not db.query("SELECT id FROM model_call_ledger")
    if automatic:
        assert enqueue(target_kind, automatic=True) == first

    updated = Source(source.title, source.url, source.content + "\nHailo-10H supports vision language models.", source.extent)
    assert station.save_document(updated, None)[1] != version
    third = enqueue(target_kind, automatic=automatic)
    current = ResearchRun(claim_task(not automatic))
    assert current.task["id"] == third and current.unchanged_evidence() is None
    assert current.evidence_hash != hash_before


def test_manual_event_research_does_not_reuse_automatic_offline_result(client, csrf, targeted_hailo):
    cost_profile_for_research(search_verified=True)
    _, _, _, _, _, enqueue = targeted_hailo
    automatic_id = enqueue("event", automatic=True)
    offline = ResearchRun(claim_task(False))
    assert offline.task["id"] == automatic_id and offline.unchanged_evidence() is None
    assert not offline.can_read and not offline.can_search
    recalled = asyncio.run(offline.recall({}))
    for tool in ("search_web", "read_source"):
        with pytest.raises(ResearchError, match="联网搜索|已归档资料"):
            asyncio.run(offline.execute_tool({"function": {"name": tool}}, recalled))
    result = commit_partial_research(offline, recalled, "已有归档只核实了产品形态。")
    assert not result["complete"]
    assert db.one("SELECT task_id FROM research_evidence_versions") == {"task_id": automatic_id}
    assert not db.query("SELECT id FROM usage WHERE task_id=?", (automatic_id,))

    response = client.post(f"/events/{offline.event_id}/research", data={"csrf": csrf}, follow_redirects=False)
    manual = ResearchRun(claim_task(True))
    assert response.status_code == 303 and response.headers["location"] == f"/research/{manual.task['session_id']}"
    assert manual.job == offline.job and manual.task["automatic"] == 0
    assert manual.can_read and manual.can_search
    assert manual.tool_allowed("read_source") and manual.tool_allowed("search_web")
    assert manual.unchanged_evidence() is None and manual.evidence_hash == offline.evidence_hash


def test_event_cache_tracks_unlinked_documents_archived_during_research(targeted_hailo):
    cost_profile_for_research()
    _, _, _, chunk, _, enqueue = targeted_hailo
    original_id = enqueue("event")
    original = ResearchRun(claim_task(True))
    assert original.unchanged_evidence() is None
    original_state = asyncio.run(original.recall({}))

    related, version = station.save_document(Source(
        "Hailo-10H 的 M.2 模块规格", "https://hailo.ai/products/ai-accelerators/hailo-10h-m-2-module/",
        "The Hailo-10H edge AI accelerator is available as an M.2 module for edge generative AI applications.", "文本原文",
    ), None)
    assert not db.one("SELECT id FROM claims WHERE document_id=?", (related,))
    assert version in {item["version_id"] for item in knowledge.search(original.goal)}
    assert version not in {item["version_id"] for item in asyncio.run(original.recall({}))["chunks"]}
    asyncio.run(original.commit({**original_state, **hailo_review_state(chunk)}))
    assert db.one("SELECT task_id,evidence_hash FROM research_evidence_versions") == {
        "task_id": original_id, "evidence_hash": original.evidence_hash,
    }

    assert enqueue("event") != original_id
    current = ResearchRun(claim_task(True))
    assert current.unchanged_evidence() is None and current.evidence_hash != original.evidence_hash
    recalled = asyncio.run(current.recall({}))
    assert recalled["archive_evidence_hash"] == current.evidence_hash
    assert recalled["chunks"][0]["chunk_id"] == chunk["chunk_id"]
    assert (related, version) in {(item["document_id"], item["version_id"]) for item in recalled["chunks"]}


def test_force_refresh_bypasses_event_evidence_cache(targeted_hailo):
    cost_profile_for_research()
    _, _, _, chunk, _, enqueue = targeted_hailo
    first = enqueue("event")
    original = ResearchRun(claim_task(True))
    assert original.unchanged_evidence() is None
    asyncio.run(original.commit(hailo_review_state(chunk)))

    enqueue("event")
    control = ResearchRun(claim_task(True))
    assert control.unchanged_evidence()["reused_task_id"] == first
    asyncio.run(perform(control.task))

    forced_id = research.enqueue("event_research", {**original.job, "force_refresh": True})
    forced = ResearchRun(claim_task(True))
    assert forced.task["id"] == forced_id
    assert forced.evidence_request() == original.evidence_request()
    assert forced.unchanged_evidence() is None


def test_topic_cache_tracks_recalled_unlinked_archive_versions(topic, targeted_hailo):
    cost_profile_for_research()
    config = settings()
    config["research"]["context_chunks"] = 4
    write_json("config.json", config)
    _, linked_document, _, chunk, _, _ = targeted_hailo
    goal = "Hailo-10H edge AI accelerator M.2 module deployment and hardware specifications"
    job = {**research.topic_job(topic), "main_question": goal}
    materials = (
        ("software", "The Hailo-10H edge AI accelerator runs generative AI models with the Hailo software suite."),
        ("form-factor", "Hailo-10H M.2 modules are designed for edge AI accelerator deployments."),
        ("hardware", "Hailo-10H offloads neural network inference from the host processor in edge AI systems."),
    )
    for name, text in materials:
        station.save_document(Source("Hailo-10H " + name, f"https://hailo.ai/{name}", text, "文本原文"), None)

    original_id = research.enqueue("revise", job)
    original = ResearchRun(claim_task(True))
    assert original.unchanged_evidence() is None
    assert linked_document in {item["document_id"] for item in original.topic_archive}
    asyncio.run(original.commit(hailo_review_state(chunk)))
    original_hash = original.evidence_hash

    unrelated, _ = station.save_document(Source("Bananas", "https://www.rhs.org.uk/plants/banana",
                                               "Bananas ripen as the fruit releases ethylene gas. A paper bag keeps the gas around the fruit.", "文本原文"), None)
    assert unrelated not in {item["document_id"] for item in knowledge.search(goal)}
    reuse_id = research.enqueue("revise", job)
    asyncio.run(perform(claim_task(True)))
    reused = station.decode(db.one("SELECT result_json FROM tasks WHERE id=?", (reuse_id,))["result_json"])
    assert reused["skipped_reason"] == "evidence_unchanged" and reused["reused_task_id"] == original_id
    assert reused["evidence_hash"] == original_hash

    related, version = station.save_document(Source("Hailo-10H edge AI accelerator M.2 module specifications",
                                                    "https://hailo.ai/products/ai-accelerators/hailo-10h-m-2-module/",
                                                    "The Hailo-10H edge AI accelerator is available as an M.2 module. Its deployment uses a host with a compatible M.2 slot.",
                                                    "文本原文"), None)
    assert not db.one("SELECT id FROM claims WHERE document_id=?", (related,))
    assert (related, version) in {(item["document_id"], item["version_id"]) for item in knowledge.search(goal)}
    rerun_id = research.enqueue("revise", job)
    task = claim_task(True)
    assert task["id"] == rerun_id
    rerun = ResearchRun(task)
    assert rerun.unchanged_evidence() is None
    state = asyncio.run(rerun.recall({}))
    assert state["archive_evidence_hash"] == rerun.evidence_hash
    synthesized = asyncio.run(rerun.synthesis_inputs(state))
    assert (related, version) in {(item["document_id"], item["version_id"]) for item in synthesized["chunks"]}
    result = assert_research_restarts_at_planning(task)
    assert result["evidence_hash"] != original_hash
    assert related in result["inspected_document_ids"] and unrelated not in result["inspected_document_ids"]
    recalled = db.one("SELECT outputs_json FROM task_steps WHERE task_id=? AND stage='研究目标与已有知识'", (rerun_id,))
    assert version in {item["version_id"] for item in knowledge.ranked_chunks(station.decode(recalled["outputs_json"])["chunk_ids"])}


@pytest.mark.parametrize(("target_kind", "feedback_kind"), [("topic", "incorrect"), ("event", "outdated")])
def test_feedback_invalidates_evidence_cache_without_document_changes(targeted_hailo, target_kind, feedback_kind):
    cost_profile_for_research()
    _, _, _, chunk, _, enqueue = targeted_hailo
    original_id = enqueue(target_kind)
    original = ResearchRun(claim_task(True))
    assert original.unchanged_evidence() is None
    result = asyncio.run(original.commit(hailo_review_state(chunk)))["outcome"]
    assert result["complete"]
    item_id, = result["knowledge_ids"]

    other_kind = "event" if target_kind == "topic" else "topic"
    other_id = enqueue(other_kind)
    other = ResearchRun(claim_task(True))
    assert other.unchanged_evidence() is None
    assert asyncio.run(other.commit(hailo_review_state(chunk)))["outcome"]["knowledge_ids"] == [item_id]
    assert {row["task_id"] for row in db.query("SELECT task_id FROM research_evidence_versions")} == {original_id, other_id}

    reused_id = enqueue(target_kind)
    reused_task = claim_task(True)
    assert reused_task["id"] == reused_id
    asyncio.run(perform(reused_task))
    reused = station.decode(db.one("SELECT result_json FROM tasks WHERE id=?", (reused_id,))["result_json"])
    assert reused["skipped_reason"] == "evidence_unchanged" and reused["reused_task_id"] == original_id

    research.feedback(reused_task["session_id"], reused_id, feedback_kind, "请核对模块适用的版本", item_id)
    assert continuity.canonical_knowledge(item_id)["status"] == "needs_review"
    assert not db.query("SELECT task_id FROM research_evidence_versions")
    with db.open_database() as connection:
        assert original.current_evidence_hash(connection) == original.evidence_hash

    rerun_id = enqueue(target_kind)
    rerun_task = claim_task(True)
    assert rerun_task["id"] == rerun_id
    assert_research_restarts_at_planning(rerun_task)


def test_existing_evidence_cache_rechecks_invalidated_knowledge_on_read_and_write(targeted_hailo):
    cost_profile_for_research()
    _, _, _, chunk, claim, enqueue = targeted_hailo
    original_id = enqueue("topic")
    original = ResearchRun(claim_task(True))
    assert original.unchanged_evidence() is None
    state = hailo_review_state(chunk)
    prior = asyncio.run(original.commit(state))["outcome"]
    item_id, = prior["knowledge_ids"]

    rerun_id = enqueue("topic")
    rerun = ResearchRun(claim_task(True))
    cached = rerun.unchanged_evidence()
    assert cached["reused_task_id"] == original_id
    knowledge.put_knowledge("Hailo-10H 的 M.2 模块适用条件应以产品说明为准。", "事实", [claim], None,
                            existing_id=item_id, change_type="updated")
    assert continuity.canonical_knowledge(item_id)["status"] == "needs_review"
    assert db.one("SELECT task_id FROM research_evidence_versions") == {"task_id": original_id}
    assert rerun.unchanged_evidence() is None
    assert not rerun.finish_result(cached, cached["answer"], verify_cached_evidence=True)
    assert db.one("SELECT status FROM tasks WHERE id=?", (rerun_id,)) == {"status": "running"}

    rerun_result = asyncio.run(rerun.commit(state))["outcome"]
    assert rerun_result["knowledge_ids"] == [item_id]
    assert db.one("SELECT task_id FROM research_evidence_versions") == {"task_id": original_id}


@pytest.mark.parametrize("change", ["preset", "model_slot"])
def test_evidence_cache_uses_effective_policy_and_model_routes(targeted_hailo, change):
    _, _, _, chunk, _, enqueue = targeted_hailo
    cost_profile_for_research("eco")
    config = settings()
    for step in ("deep_plan", "deep_write"):
        _, effort, tokens = COST_PROFILES["eco"].slots[step]
        config["model_routes"][step] = {"profile_id": "glm", "reasoning_effort": effort, "output_tokens": tokens}
    write_json("config.json", config)
    original_id = enqueue("topic")
    original = ResearchRun(claim_task(True))
    assert original.unchanged_evidence() is None
    state = hailo_review_state(chunk)
    result = asyncio.run(original.commit(state))["outcome"]
    assert result["complete"] is True
    assert db.one("SELECT task_id FROM research_evidence_versions") == {"task_id": original_id}

    same = enqueue("topic")
    asyncio.run(perform(claim_task(True)))
    reused = station.decode(db.one("SELECT result_json FROM tasks WHERE id=?", (same,))["result_json"])
    assert reused["skipped_reason"] == "evidence_unchanged" and reused["reused_task_id"] == original_id

    if change == "preset":
        config["cost_profile"] = "deep"
    else:
        profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat",
                          chat_verified=db.now(), base_url="https://api.deepseek.com/v1")
        save_profile(profile, secrets.token_urlsafe())
        config = settings()
        config["model_routes"]["deep_plan"]["profile_id"] = profile.id
    write_json("config.json", config)
    next_id = enqueue("topic")
    next_task = claim_task(True)
    assert next_task["id"] == next_id
    rerun = ResearchRun(next_task)
    assert rerun.evidence_request() != original.evidence_request()
    assert rerun.unchanged_evidence() is None and rerun.evidence_hash == original.evidence_hash
    if change == "preset":
        assert rerun.routes_fingerprint == original.routes_fingerprint
        assert rerun.remaining_pages() == COST_PROFILES["deep"].web_pages
        assert_research_restarts_at_planning(next_task)
    else:
        assert rerun.cost_profile == "eco" and rerun.routes_fingerprint != original.routes_fingerprint
        assert rerun.gateway.route.profile.id == profile.id
        rerun_result = assert_research_restarts_at_planning(next_task, "pricing_unavailable")
        assert f"{profile.model}（deep_plan）" in rerun_result["degraded_detail"]


def test_topic_schedule_quota_keeps_attempts_after_timeout(topic):
    cost_profile_for_research("eco")
    now = datetime.now(timezone.utc)
    checked = now.isoformat(timespec="seconds")
    due = (now - timedelta(minutes=1)).isoformat(timespec="seconds")
    db.execute("UPDATE station_settings SET auto_enabled=1,watchlist_confirmed=1,sources_confirmed=1 WHERE id=1")
    db.execute("INSERT INTO topic_research_schedules(topic_id,frequency,schedule_time,weekday,next_run) VALUES(?,'daily','09:00',0,?)",
               (topic["id"], due))
    schedule_directed_research()
    task = claim_task(False)
    gateway = ResearchRun(task).gateway
    payload = {"messages": [{"role": "user", "content": topic["question"]}], "max_tokens": 128}
    for _ in range(COST_PROFILES["eco"].daily_topic_calls):
        gateway.reserve("plan", gateway.request_cost(payload, "plan"), tokens=gateway.request_tokens(payload, "plan"))
    with pytest.raises(BudgetExceeded, match="定时专题研究"):
        gateway.reserve("plan", gateway.request_cost(payload, "plan"))
    db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task["id"],))
    db.execute("UPDATE topic_retry_quotas SET auto_released_at=? WHERE task_id=?", (due, task["id"]))
    release_expired(checked)
    quota = db.one("SELECT attempt_count,status FROM topic_retry_quotas WHERE task_id=?", (task["id"],))
    assert quota == {"attempt_count": 8, "status": "expired"}
    assert db.one("SELECT status FROM tasks WHERE id=?", (task["id"],))["status"] == "interrupted"
    assert db.one("SELECT max(attempt_count) AS attempts FROM model_call_ledger WHERE task_id=?", (task["id"],))["attempts"] == 8


def test_session_feedback_remains_visible_with_archived_citations(client, csrf, served_folder):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      chat_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    task_id = research.enqueue("interactive", {"main_question": "核验 Hailo-10H 的部署形态"})
    task = db.one("SELECT session_id FROM tasks WHERE id=?", (task_id,))
    path = f"/research/{task['session_id']}"
    statement = "Hailo-10H is available in a standard M.2 form factor."
    url = served_folder + "/hailo-10h.txt"
    source = Source("Hailo-10H", url, statement, "用户提供摘录")
    document, version = station.save_document(source, task_id)
    claim = station.save_claim(document, version, statement, statement, "厂商宣称", manual_excerpt=True)
    chunk = db.one("SELECT id FROM document_chunks WHERE version_id=?", (version,))["id"]
    item = knowledge.put_knowledge(statement, "事实", [claim], task_id)
    db.execute("UPDATE tasks SET status='success',result_json=? WHERE id=?",
               (station.encode({"knowledge_ids": [item], "document_ids": [document], "chunk_ids": [chunk]}), task_id))
    db.execute("INSERT INTO research_messages(session_id,task_id,role,body,created_at) VALUES(?,?,'assistant',?,?)",
               (task["session_id"], task_id, statement, db.now()))
    with httpx.Client(trust_env=False) as requester:
        response = requester.get(url)
        with pytest.raises(httpx.HTTPStatusError) as failure:
            response.raise_for_status()
    knowledge.record_fetch_failure(document, failure.value)
    feedback = client.post(path + "/feedback", data={"csrf": csrf, "task_id": task_id, "item_id": item,
                                                     "kind": "outdated", "body": "请复核模块形态的适用版本"}, follow_redirects=False)
    assert feedback.status_code == 303 and "反馈已保存" in unquote(feedback.headers["location"])
    page = client.get(path)
    tree = html.fromstring(page.content)
    assert all(part in page.text for part in ("历史反馈记录", "已经过时", "请复核模块形态的适用版本", "当前核验状态：需要重新核验", statement, "HTTP 404"))
    assert tree.xpath("//a[normalize-space(.)='本地归档原文']/@href") == [f"/documents/{document}?version={version}#chunk-{chunk}"]
    assert tree.xpath("//a[contains(.,'外部原文链接')]/@href") == [url]
    assert client.get(f"/documents/{document}?version={version}").status_code == 200
    assert "请优先查看本地归档" in client.get("/evidence").text


@pytest.mark.parametrize(("kind", "expected"), [("research", "interactive"), ("chat", "interactive"), ("summary", "revise")])
def test_historical_topic_tasks_keep_directed_scope(client, csrf, topic, kind, expected):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      chat_verified=db.now(), search_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    path = f"/topics/{topic['id']}/tasks"
    assert client.post(path, data={"kind": kind}).status_code == 403
    fields = {"csrf": csrf, "kind": kind}
    if kind == "chat":
        fields["prompt"] = "核查 Hailo-10H 的测试条件"
    response = client.post(path, data=fields, follow_redirects=False)
    task = db.one("SELECT * FROM tasks")
    assert response.status_code == 303 and response.headers["location"] == f"/tasks/{task['id']}"
    assert task["kind"] == expected and task["topic_id"] == topic["id"] and task["session_id"]
    assert task["priority"] > 0 and not task["automatic"]
    run = ResearchRun(task)
    assert run.base_context()["target"]["title"] == topic["title"]
    assert [scope["id"] for scope in run.scope["topics"]] == [topic["id"]]
    assert bool(run.can_search) == (kind != "summary")
    if kind == "chat":
        assert run.goal == fields["prompt"]
    assert not db.query("SELECT id FROM feed_runs")


def test_historical_topic_chat_can_continue_with_its_original_brief(client, csrf, topic):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      chat_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    original = db.execute("INSERT INTO tasks(topic_id,kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES(?,'research','success','','','','',?)",
                          (topic["id"], db.now()))
    brief = db.execute("INSERT INTO briefs(topic_id,task_id,title,body,created_at) VALUES(?,?,?,?,?)",
                       (topic["id"], original, "Hailo-10H 上市历史简报", "Hailo 公告称已开始接受订单。", db.now()))
    fields = {"csrf": csrf, "kind": "chat", "prompt": "核对旧简报中的公开发售日期", "brief_id": brief}
    path = f"/topics/{topic['id']}/tasks"
    rejected = client.post(path, data={**fields, "brief_id": 9223372036854775808})
    assert "记录编号必须是" in rejected.text
    assert not db.one("SELECT id FROM research_sessions")
    assert client.post(path, data=fields, follow_redirects=False).status_code == 303
    task = db.one("SELECT * FROM tasks WHERE session_id IS NOT NULL")
    assert ResearchRun(task).base_context()["historical_brief"]["title"] == "Hailo-10H 上市历史简报"
    client.post(f"/tasks/{task['id']}/cancel", data={"csrf": csrf}, follow_redirects=False)
    continued = client.post(f"/research/{task['session_id']}/messages", data={"csrf": csrf, "message": "继续核对官方发售公告"},
                            follow_redirects=False)
    assert continued.headers["location"] == f"/research/{task['session_id']}"
    latest = db.one("SELECT * FROM tasks WHERE session_id=? ORDER BY id DESC LIMIT 1", (task["session_id"],))
    run = ResearchRun(latest)
    assert run.base_context()["target"]["id"] == topic["id"]
    assert latest["context_brief"] == brief


def test_tick_enqueues_only_authorized_open_due_gaps_and_respects_daily_quota(client, csrf):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      chat_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["research"]["followups_per_day"] = 1
    write_json("config.json", config)

    def store_gap(question, priority, allowed=True):
        gap = Gap(question=question, priority=priority, reason="公开资料尚无完整实测条件。",
                  completion="找到标明型号和功耗测量方式的一手资料。")
        identifier = research.save_gap(gap, {"id": None}, [])
        db.execute("UPDATE research_gaps SET automatic_allowed=? WHERE id=?", (int(allowed), identifier))
        return identifier

    authorized = store_gap("核验 Hailo-10H 的功耗测量条件", 3)
    excess = store_gap("核验 Hailo-8 的单批量延迟数据", 1)
    unauthorized = store_gap("核验 Edge TPU 支持的量化精度", 5, allowed=False)
    paused = store_gap("核验 Palette SDK 的部署前置条件", 5)
    future = store_gap("核验 HailoRT 新版本对主机的要求", 5)
    db.execute("UPDATE research_gaps SET next_check_at='2999-01-01T00:00:00+00:00' WHERE id=?", (future,))
    assert client.post(f"/research/gaps/{paused}/pause", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    for gates in ("watchlist_confirmed=1,sources_confirmed=1", "auto_enabled=1,watchlist_confirmed=0", "watchlist_confirmed=1,sources_confirmed=0"):
        db.execute(f"UPDATE station_settings SET {gates} WHERE id=1")
        tick()
        assert not db.query("SELECT id FROM tasks")
    db.execute("UPDATE station_settings SET sources_confirmed=1 WHERE id=1")
    tick()
    tick()
    task = db.one("SELECT * FROM tasks")
    assert task["kind"] == "followup" and task["automatic"] == 1 and task["priority"] == 0
    assert station.decode(task["job_json"])["gap_id"] == authorized
    assert db.one("SELECT task_id,status,attempts FROM research_gaps WHERE id=?", (authorized,)) == {"task_id": task["id"], "status": "running", "attempts": 1}
    assert claim_task(True) is None
    assert client.post(f"/research/gaps/{authorized}/pause", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    research.finish_gap(task, False)
    tick()
    assert db.query("SELECT status FROM tasks") == [{"status": "cancelled"}]
    gaps = {row["id"]: row for row in db.query("SELECT id,status,task_id FROM research_gaps")}
    assert gaps[paused]["status"] == gaps[authorized]["status"] == "paused"
    assert all(gaps[identifier]["task_id"] is None for identifier in (paused, excess, unauthorized, future))


def save_followup_gap(*, target_kind="domain", target_id=None):
    return research.save_gap(Gap(question="核验 Hailo-10H 的功耗测量条件", priority=3,
                                 reason="产品页未说明测量条件。", completion="找到公开资料说明工作负载和测量条件。",
                                 target_kind=target_kind, target_id=target_id), {"id": None}, [])


def archive_clustered_hailo_item(event_id, document_id, version_id):
    source_id = save_source(FeedConfig(key="hailo-release", name="Hailo 产品发布", kind="external", tier="T1", publisher="hailo"))
    document = db.one("SELECT url,title FROM documents WHERE id=?", (document_id,))
    timestamp = db.now()
    return db.execute("INSERT INTO feed_items(source_id,canonical_url,original_url,title,published_at,discovered_at,tier,publisher_key,"
                      "document_id,version_id,event_id,score,state,updated_at,event_visible_at) "
                      "VALUES(?,?,?,?,?,?,'T1','hailo',?,?,?,95,'clustered',?,?)",
                      (source_id, document["url"], document["url"], document["title"], timestamp, timestamp,
                       document_id, version_id, event_id, timestamp, timestamp))


def test_gap_automation_form_authorizes_pauses_and_resumes(client, csrf):
    cost_profile_for_research(search_verified=True)
    gap_id = save_followup_gap()
    path = f"/research/gaps/{gap_id}/automation"
    db.execute("UPDATE station_settings SET auto_enabled=1,watchlist_confirmed=1,sources_confirmed=1 WHERE id=1")
    tick()
    assert not db.query("SELECT id FROM tasks WHERE kind='followup'")
    assert db.one("SELECT automatic_allowed FROM research_gaps WHERE id=?", (gap_id,)) == {"automatic_allowed": 0}
    assert client.post(path, data={"action": "enable"}).status_code == 403
    assert client.post(path, data={"csrf": csrf, "action": "enable"}, headers={"Origin": "https://hailo.ai"}).status_code == 403

    def submit(label, status, action):
        page = client.get("/research")
        form, = html.fromstring(page.content).xpath("//form[@action=$path]", path=path)
        assert status in form.getparent().getparent().text_content()
        button, = form.xpath("./button[@name='action']")
        assert button.text_content() == label and button.get("value") == action
        token, = form.xpath("./input[@name='csrf']/@value")
        response = client.post(form.get("action"), data={"csrf": token, "action": button.get("value")}, follow_redirects=False)
        assert response.status_code == 303 and "error=" not in response.headers["location"]

    submit("允许自动跟进", "未开启自动跟进", "enable")
    tick()
    queued = db.one("SELECT id,session_id,automatic FROM tasks WHERE status='queued' AND kind='followup'")
    assert queued["automatic"] == 1
    submit("暂停自动跟进", "已授权自动跟进", "pause")
    assert db.one("SELECT status FROM tasks WHERE id=?", (queued["id"],)) == {"status": "cancelled"}
    assert db.one("SELECT status FROM research_sessions WHERE id=?", (queued["session_id"],)) == {"status": "cancelled"}
    db.execute("UPDATE research_gaps SET next_check_at='2999-01-01T00:00:00+00:00' WHERE id=?", (gap_id,))
    submit("恢复自动跟进", "未开启自动跟进", "enable")
    gap = db.one("SELECT status,automatic_allowed,next_check_at,updated_at FROM research_gaps WHERE id=?", (gap_id,))
    assert gap["status"] == "open" and gap["automatic_allowed"] == 1
    now = db.now(timespec="microseconds")
    assert gap["next_check_at"] <= now and gap["updated_at"] <= now
    assert gap["next_check_at"] <= db.now()

    tick()
    running = claim_task(False)
    assert running["id"] != queued["id"] and running["automatic"] == 1
    submit("暂停自动跟进", "已授权自动跟进", "pause")
    assert db.one("SELECT status,cancel_requested FROM tasks WHERE id=?", (running["id"],)) == {"status": "running", "cancel_requested": 1}
    submit("恢复自动跟进", "未开启自动跟进", "enable")
    asyncio.run(run_task(running))
    assert db.one("SELECT status FROM tasks WHERE id=?", (running["id"],)) == {"status": "cancelled"}
    assert db.one("SELECT status,automatic_allowed FROM research_gaps WHERE id=?", (gap_id,)) == {"status": "open", "automatic_allowed": 1}


@pytest.mark.parametrize(("target_kind", "trigger"), [
    ("domain", "due"), ("topic", "event"), ("entity", "event"), ("topic", "visible"), ("entity", "visible"), ("topic", "version"),
])
def test_tick_rechecks_authorized_deferred_gaps(client, csrf, topic, target_kind, trigger):
    cost_profile_for_research(search_verified=True)
    target_id = None
    if target_kind == "topic":
        target_id = topic["id"]
        assert client.post("/watchlist/add", data={"csrf": csrf, "kind": "专题", "name": topic["title"],
                                                 "question": topic["question"]}, follow_redirects=False).status_code == 303
    elif target_kind == "entity":
        client.post("/watchlist/add", data={"csrf": csrf, "kind": "厂商", "name": "Hailo"})
        target_id = db.one("SELECT id FROM entities WHERE name='Hailo'")["id"]
    gap_id = save_followup_gap(target_kind=target_kind, target_id=target_id)
    assert client.post(f"/research/gaps/{gap_id}/automation", data={"csrf": csrf, "action": "enable"}, follow_redirects=False).status_code == 303
    assert client.post(f"/research/gaps/{gap_id}/start", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    previous = claim_task(True)
    older = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    last_check = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    if trigger == "version":
        source, _, _, _ = archived_hailo()
        _, old_version = station.save_document(source, previous["id"])
        db.execute("UPDATE document_versions SET fetched_at=? WHERE id=?", (older, old_version))
    first_run = ResearchRun(previous)
    commit_partial_research(first_run, asyncio.run(first_run.recall({})), "已有归档未说明功耗测量条件。")
    gap = db.one("SELECT status,next_check_at,updated_at FROM research_gaps WHERE id=?", (gap_id,))
    assert gap["status"] == "deferred"
    updated_at = datetime.fromisoformat(gap["updated_at"])
    assert gap["updated_at"] == updated_at.isoformat(timespec="microseconds")
    assert abs((datetime.fromisoformat(gap["next_check_at"]) - updated_at) - timedelta(days=7)) <= timedelta(seconds=1)
    db.execute("UPDATE research_gaps SET updated_at=? WHERE id=?", (last_check, gap_id))
    db.execute("UPDATE station_settings SET auto_enabled=1,watchlist_confirmed=1,sources_confirmed=1 WHERE id=1")
    tick()
    assert not db.query("SELECT id FROM tasks WHERE automatic=1")

    if trigger == "due":
        db.execute("UPDATE research_gaps SET next_check_at=? WHERE id=?", (db.now(), gap_id))
    elif trigger == "version":
        archived = Source(source.title, source.url, source.content + " Hailo-10H supports generative AI at the edge.", source.extent)
        assert station.save_document(archived, previous["id"])[1] != old_version
    else:
        source, document, version, _ = archived_hailo()
        claim = station.save_claim(document, version, source.content, source.content, "厂商宣称")
        event_id, _ = station.add_event({"identity_key": "hailo-10h-availability", "event_type": "产品发布", "title": source.title,
                                         "what_happened": source.content, "why_important": "支持边缘生成式推理。"}, [claim],
                                        [target_id] if target_kind == "entity" else [], [target_id] if target_kind == "topic" else [])
        if trigger == "visible":
            db.execute("UPDATE events SET updated_at=? WHERE id=?", (older, event_id))
            db.execute("UPDATE document_versions SET fetched_at=? WHERE id=?", (older, version))
            item_id = archive_clustered_hailo_item(event_id, document, version)
            same_second = datetime.fromisoformat(last_check)
            deferred_at = same_second.replace(microsecond=600_000).isoformat(timespec="microseconds")
            for visible_at, gap_updated_at in ((same_second, last_check), (same_second.replace(microsecond=100_000), deferred_at)):
                db.execute("UPDATE feed_items SET event_visible_at=? WHERE id=?",
                           (visible_at.isoformat(timespec="microseconds"), item_id))
                db.execute("UPDATE research_gaps SET updated_at=? WHERE id=?", (gap_updated_at, gap_id))
                tick()
                assert db.one("SELECT status FROM research_gaps WHERE id=?", (gap_id,)) == {"status": "deferred"}
            db.execute("UPDATE feed_items SET event_visible_at=? WHERE id=?",
                       (same_second.replace(microsecond=900_000).isoformat(timespec="microseconds"), item_id))

    tick()
    scheduled = claim_task(False)
    assert scheduled is not None
    run = ResearchRun(scheduled)
    assert run.task["kind"] == "followup" and run.task["automatic"] == 1
    assert run.job["gap_id"] == gap_id and not run.can_read and not run.can_search
    assert db.one("SELECT status,task_id FROM research_gaps WHERE id=?", (gap_id,)) == {"status": "running", "task_id": run.task["id"]}


@pytest.mark.parametrize(("paused", "submitted"), [(False, False), (True, False), (False, True), (True, True)])
def test_worker_restart_preserves_followup_deadline_and_request_history(client, csrf, paused, submitted):
    profile = cost_profile_for_research(search_verified=True)
    gap_id = save_followup_gap()
    deadline = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    db.execute("UPDATE research_gaps SET next_check_at=? WHERE id=?", (deadline, gap_id))
    db.execute("UPDATE station_settings SET auto_enabled=1,watchlist_confirmed=1,sources_confirmed=1 WHERE id=1")
    authorization = f"/research/gaps/{gap_id}/automation"
    client.post(authorization, data={"csrf": csrf, "action": "enable"}, follow_redirects=False)
    schedule_directed_research()
    running = claim_task(False)
    if submitted:
        key = "plan:1"
        db.execute("INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,created_at,updated_at) VALUES(?,?,'plan','retry_pending','{}',?,?)",
                   (running["id"], key, db.now(), db.now()))
        Gateway(profile, running["id"]).reserve("plan", 0.01, key)
    if paused:
        client.post(authorization, data={"csrf": csrf, "action": "pause"}, follow_redirects=False)
    db.execute("UPDATE station_settings SET auto_enabled=0 WHERE id=1")

    async def restart_worker():
        worker = asyncio.create_task(loop())
        await asyncio.sleep(0)
        worker.cancel()
        await worker

    asyncio.run(restart_worker())
    assert db.one("SELECT status FROM tasks WHERE id=?", (running["id"],)) == {"status": "interrupted"}
    assert db.one("SELECT status FROM research_sessions WHERE id=?", (running["session_id"],)) == {"status": "interrupted"}
    assert db.one("SELECT status,next_check_at,task_id FROM research_gaps WHERE id=?", (gap_id,)) == {
        "status": "paused" if paused else "open", "next_check_at": deadline, "task_id": running["id"],
    }
    if paused:
        client.post(authorization, data={"csrf": csrf, "action": "enable"}, follow_redirects=False)
    db.execute("UPDATE station_settings SET auto_enabled=1 WHERE id=1")
    schedule_directed_research()
    if submitted:
        assert db.query("SELECT id FROM tasks WHERE kind='followup'") == [{"id": running["id"]}]
        assert db.one("SELECT status FROM research_operations WHERE task_id=?", (running["id"],)) == {"status": "unknown"}
        assert db.query("SELECT status,estimated_cost FROM model_call_ledger WHERE task_id=?", (running["id"],)) == [
            {"status": "interrupted", "estimated_cost": 0.01},
        ]
        response = client.post(f"/research/gaps/{gap_id}/start", data={"csrf": csrf}, follow_redirects=False)
        assert response.headers["location"] == f"/tasks/{running['id']}"
        client.post(f"/tasks/{running['id']}/retry", data={"csrf": csrf}, follow_redirects=False)
        resumed = claim_task(False)
        assert resumed["id"] == running["id"] and resumed["request_limit"] == running["request_limit"]
        assert Gateway(profile, resumed["id"]).remaining() == resumed["request_limit"] - 1
        assert db.one("SELECT status FROM research_operations WHERE task_id=?", (running["id"],)) == {"status": "retry_authorized"}
    else:
        assert claim_task(False)["id"] != running["id"]


@pytest.mark.parametrize("limit", ["daily_cost", "monthly_cost"])
def test_tick_preserves_topic_due_time_and_event_key_at_cost_redline(client, csrf, topic, targeted_hailo, limit):
    profile = cost_profile_for_research(search_verified=True)
    _, document, version, _, _, _ = targeted_hailo
    event = db.one("SELECT id FROM events")["id"]
    archive_clustered_hailo_item(event, document, version)
    with db.open_database() as connection:
        event_key = research.event_schedule_key(connection, event)
    due = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")
    topic_key = f"topic-revision:{topic['id']}:{due}"
    db.execute("INSERT INTO topic_research_schedules(topic_id,frequency,schedule_time,weekday,next_run) VALUES(?,'daily','09:00',0,?)",
               (topic["id"], due))
    db.execute("UPDATE station_settings SET auto_enabled=1,watchlist_confirmed=1,sources_confirmed=1 WHERE id=1")
    config = settings()
    config["research"]["automatic_event_research"] = True
    config["limits"][limit] = 0.01
    write_json("config.json", config)
    task_id = research.enqueue("interactive", {"main_question": "检查 Hailo-10H 的公开资料"})
    usage_task = claim_task(True)
    assert usage_task["id"] == task_id
    Gateway(profile, task_id).reserve("generation", estimate=0.01)
    assert client.post(f"/tasks/{task_id}/cancel", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    asyncio.run(run_task(usage_task))

    tick()
    assert not db.query("SELECT id FROM tasks WHERE automatic=1 OR schedule_key IN (?,?)", (topic_key, event_key))
    assert not db.query("SELECT task_id FROM topic_retry_quotas")
    assert db.one("SELECT next_run FROM topic_research_schedules WHERE topic_id=?", (topic["id"],)) == {"next_run": due}

    config["limits"][limit] = 1.0
    write_json("config.json", config)
    for gate in ("watchlist_confirmed", "sources_confirmed"):
        db.execute(f"UPDATE station_settings SET {gate}=0 WHERE id=1")
        tick()
        assert not db.query("SELECT id FROM tasks WHERE automatic=1")
        db.execute(f"UPDATE station_settings SET {gate}=1 WHERE id=1")
    tick()
    revision = db.one("SELECT id,automatic FROM tasks WHERE kind='revise' AND schedule_key=?", (topic_key,))
    assert revision["automatic"] == 1
    assert db.one("SELECT next_run FROM topic_research_schedules WHERE topic_id=?", (topic["id"],))["next_run"] > db.now()
    assert client.post(f"/tasks/{revision['id']}/cancel", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    tick()
    assert db.one("SELECT automatic,status FROM tasks WHERE kind='event_research' AND schedule_key=?", (event_key,)) == {
        "automatic": 1, "status": "queued",
    }


@pytest.mark.parametrize("url", ["http://127.0.0.1", "http://169.254.169.254", "http://[::1]", "http://localhost"])
def test_source_reader_rejects_private_network(url):
    with pytest.raises(ResearchError):
        asyncio.run(knowledge.public_target(url))


def test_pinned_reading_and_document_search(client, csrf):
    cost_profile_for_research(limit=0.000001)
    source, doc, version, chunk = archived_hailo()
    message = "Hailo-10H 的部署形态"
    response = client.post("/research", data={"csrf":csrf, "message":message, "chunk_ids":chunk["id"],
                           "pinned_document_ids":doc, "pinned_version_ids":version})
    assert response.template.name == "research_session.html"
    task = claim_task(True)
    run = ResearchRun(task)
    chunks = run.load_archive()
    assert [r["chunk_id"] for r in chunks] == [chunk["id"]]
    assert chunks[0]["pinned"] and source.content in chunks[0]["content"]
    state = {"chunks":chunks, "finish":{}, "errors":[]}
    result = asyncio.run(run.synthesis_inputs(state))
    assert result["chunks"] == chunks
    assert knowledge.search_in_document(doc, message)[0]["chunk_id"] == chunk["id"]
    assert client.get(response.url).context["coverage"]["selected"] == [chunk["id"]]
    identity = run.request_identity()
    run.job["chunk_ids"] = []
    assert run.request_identity() != identity


def test_perform_resumes_pre_upgrade_checkpoint_at_removed_review_node():
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.graph import END, START, StateGraph
    from researcher.research_engine import DATA, State

    cost_profile_for_research()
    source, _, _, chunk = archived_hailo()
    task_id = research.enqueue("interactive", {"main_question": "核查 Hailo-10H 规格"})
    task = claim_task(True)
    assert task["id"] == task_id

    draft = Draft(
        answer="Hailo-10H 官方规格整理完成。",
        findings=[Finding(ref="f1", statement=source.content[:200], label="公开披露", chunk_ids=[chunk["chunk_id"]])],
        complete=True,
    )

    async def seed_legacy_checkpoint():
        legacy = StateGraph(State)
        legacy.add_node("synthesize", lambda s: s)
        legacy.add_node("review", lambda s: s)
        legacy.add_node("commit", lambda s: s)
        legacy.add_edge(START, "synthesize")
        legacy.add_edge("synthesize", "review")
        legacy.add_edge("review", "commit")
        legacy.add_edge("commit", END)
        async with AsyncSqliteSaver.from_conn_string(str(DATA / "researcher.sqlite3")) as saver:
            graph = legacy.compile(checkpointer=saver)
            cfg = {"configurable": {"thread_id": f"research:{task['id']}:{task['created_at']}"}}
            await graph.aupdate_state(
                cfg,
                {"draft": draft.model_dump(), "chunks": [chunk], "memory": {}, "finish": {"reason": "done", "complete": True}, "round": 1, "errors": []},
                as_node="synthesize",
            )
            snap = await graph.aget_state(cfg)
            assert snap.next == ("review",)

    asyncio.run(seed_legacy_checkpoint())
    asyncio.run(perform(task))
    finished = db.one("SELECT status,result_text FROM tasks WHERE id=?", (task_id,))
    assert finished["status"] == "success"
    assert "Hailo-10H 官方规格整理完成。" in finished["result_text"]


@pytest.mark.parametrize("complete", [False, "false", "unknown"])
def test_commit_honors_draft_complete_false_and_keeps_gap_unresolved(complete):
    from researcher.research_engine import validate_and_salvage_draft

    cost_profile_for_research()
    source, _, _, chunk = archived_hailo()
    gap_id = research.save_gap(
        Gap(question="核查 Hailo-10H 量产交期与功耗口径", priority=3, reason="仍缺实测口径", completion="找到官方完整测试条件"),
        {"id": None},
        [],
    )
    with db.transaction() as connection:
        gap = connection.execute("SELECT * FROM research_gaps WHERE id=?", (gap_id,)).fetchone()
        task_id = research.enqueue_gap(gap, connection)
    task = claim_task(True)
    assert task["id"] == task_id
    run = ResearchRun(task)
    raw = station.encode({"draft": {
        "answer": "已收集初步规格，但量产交期尚待进一步核实。",
        "findings": [{"ref": "f1", "statement": source.content[:200], "label": "公开披露", "chunk_ids": [chunk["chunk_id"]]}],
        "complete": complete,
        "completion_notes": "仍缺官方量产时间表。",
    }})
    draft, _, _ = validate_and_salvage_draft(raw, [chunk["chunk_id"]], run.scope)
    outcome = asyncio.run(run.commit({"draft": draft.model_dump(), "chunks": [chunk], "memory": {}, "finish": {}, "round": 1, "errors": []}))["outcome"]
    assert outcome["complete"] is False
    assert outcome["outcome"] == "partial"
    assert db.one("SELECT status FROM tasks WHERE id=?", (task_id,))["status"] == "partial"
    assert db.one("SELECT status FROM research_gaps WHERE id=?", (gap_id,))["status"] != "resolved"


def test_empty_topic_scope_rejects_judgments_in_salvage_and_publish(topic):
    from researcher.research_engine import validate_and_salvage_draft
    from researcher.research_models import JudgmentProposal

    cost_profile_for_research()
    source, _, _, chunk = archived_hailo()
    raw = station.encode({
        "draft": {
            "findings": [{"ref": "f1", "statement": source.content[:200], "label": "公开披露", "chunk_ids": [chunk["chunk_id"]]}],
            "judgments": [{
                "topic_id": topic["id"],
                "purpose": "行业竞争",
                "conclusion": "不应写入越权专题的判断",
                "status": "初步判断",
                "supporting_refs": ["f1"],
            }],
            "complete": True,
        }
    })
    salvaged, errors, _ = validate_and_salvage_draft(raw, {chunk["chunk_id"]}, {"topics": [], "entities": []})
    assert salvaged.judgments == []
    assert any("不在当前研究范围内" in err for err in errors)

    entity_id = station.entity("厂商", "Hailo")
    task_id = research.enqueue("interactive", {
        "main_question": "仅研究 Hailo 厂商资料",
        "target_kind": "entity",
        "target_id": entity_id,
        "scope": {"topics": [], "entities": [{"id": entity_id, "kind": "厂商", "name": "Hailo"}]},
    })
    run = ResearchRun(claim_task(True))
    assert run.task["id"] == task_id
    draft = Draft(
        answer="Hailo 厂商梳理完成。",
        findings=[Finding(ref="f1", statement=source.content[:200], label="公开披露", chunk_ids=[chunk["chunk_id"]])],
        judgments=[JudgmentProposal(topic_id=topic["id"], purpose="行业竞争", conclusion="越权专题判断", supporting_refs=["f1"])],
        complete=True,
    )
    outcome = asyncio.run(run.commit({"draft": draft.model_dump(), "chunks": [chunk], "memory": {}, "finish": {}, "round": 1, "errors": []}))["outcome"]
    assert outcome["complete"] is True
    assert outcome["revision_ids"] == []
    assert not db.query("SELECT id FROM judgments WHERE topic_id=?", (topic["id"],))


def test_unclassified_findings_cannot_support_a_judgment(topic):
    from researcher.research_engine import validate_and_salvage_draft

    cost_profile_for_research()
    _, _, _, chunk = archived_hailo()
    research.enqueue("revise", research.topic_job(topic))
    run = ResearchRun(claim_task(True))
    raw = station.encode({"draft": {
        "findings": [
            {"ref": "a", "statement": "预计下月量产", "label": "个人推测", "chunk_ids": [chunk["chunk_id"]]},
            {"ref": "b", "statement": "尚未公布交期", "chunk_ids": [chunk["chunk_id"]]},
        ],
        "judgments": [{"topic_id": topic["id"], "conclusion": "即将量产", "supporting_refs": ["a", "b"]}],
    }})
    draft, _, _ = validate_and_salvage_draft(raw, [chunk["chunk_id"]], run.scope)
    assert len(draft.judgments) == 1
    outcome = asyncio.run(run.commit({"draft": draft.model_dump(), "chunks": [chunk], "finish": {}, "round": 1, "errors": []}))["outcome"]
    assert outcome["revision_ids"] == []
    assert [f.label for f in draft.findings] == ["待核实", "待核实"]


def test_non_factual_judgment_evidence_is_filtered_without_failing_commit(topic):
    from researcher.research_models import JudgmentProposal

    cost_profile_for_research()
    source, _, _, chunk = archived_hailo()
    task_id = research.enqueue("interactive", {
        "main_question": "核查专题判断依据过滤",
        "topic_id": topic["id"],
        "target_kind": "topic",
        "target_id": topic["id"],
        "scope": {"topics": [{"id": topic["id"], "title": topic["title"], "question": topic["question"]}], "entities": []},
    })
    run = ResearchRun(claim_task(True))
    assert run.task["id"] == task_id
    # 1. 仅有非事实说法（分析判断 / 待核实）时，跳过该判断且不导致整次任务失败。
    draft_non_fact = Draft(
        answer="整理完成。",
        findings=[
            Finding(ref="f_ana", statement="推测该方案在边缘端具备一定竞争力。", label="分析判断", chunk_ids=[chunk["chunk_id"]]),
            Finding(ref="f_tbd", statement="具体供货节奏尚待官方确认。", label="待核实", chunk_ids=[chunk["chunk_id"]]),
        ],
        judgments=[
            JudgmentProposal(topic_id=topic["id"], purpose="行业竞争", conclusion="仅基于推测的竞争判断", supporting_refs=["f_ana", "f_tbd"]),
            JudgmentProposal(topic_id=topic["id"], purpose="部署决策", conclusion="空引用但无任何事实说法的部署判断", supporting_refs=[]),
        ],
        complete=True,
    )
    outcome = asyncio.run(run.commit({"draft": draft_non_fact.model_dump(), "chunks": [chunk], "memory": {}, "finish": {}, "round": 1, "errors": []}))["outcome"]
    assert outcome["complete"] is True
    assert outcome["revision_ids"] == []
    assert "未采纳的条目" in outcome["answer"]
    assert not db.query("SELECT id FROM judgments WHERE topic_id=?", (topic["id"],))

    # 2. 混合事实与非事实时，仅保留事实依据写入 station.revise()。
    task_id2 = research.enqueue("interactive", {
        "main_question": "混合证据专题判断测试",
        "topic_id": topic["id"],
        "target_kind": "topic",
        "target_id": topic["id"],
        "scope": {"topics": [{"id": topic["id"], "title": topic["title"], "question": topic["question"]}], "entities": []},
    })
    run2 = ResearchRun(claim_task(True))
    assert run2.task["id"] == task_id2
    draft_mixed = Draft(
        answer="混合依据整理完成。",
        findings=[
            Finding(ref="f_fact", statement=source.content[:200], label="公开披露", chunk_ids=[chunk["chunk_id"]]),
            Finding(ref="f_ana", statement="补充分析观点。", label="分析判断", chunk_ids=[chunk["chunk_id"]]),
        ],
        judgments=[
            JudgmentProposal(topic_id=topic["id"], purpose="行业竞争", conclusion="结合公开披露更新竞争判断", supporting_refs=["f_fact", "f_ana"]),
            JudgmentProposal(topic_id=topic["id"], purpose="部署决策", conclusion="未引用证据的判断不能借用其他事实"),
        ],
        complete=True,
    )
    outcome2 = asyncio.run(run2.commit({"draft": draft_mixed.model_dump(), "chunks": [chunk], "memory": {}, "finish": {}, "round": 1, "errors": []}))["outcome"]
    assert outcome2["complete"] is True
    assert len(outcome2["revision_ids"]) == 1
    assert "未引用证据的判断不能借用其他事实" in outcome2["answer"]
    labels = [
        row["label"]
        for row in db.query("SELECT c.label FROM judgment_evidence je JOIN claims c ON c.id=je.claim_id WHERE je.version_id=?", (outcome2["revision_ids"][0],))
    ]
    assert labels == ["公开披露"]


def test_continuing_partial_research_uses_fresh_synthesis_key_and_completes(local_gateway):
    base_url, endpoints, received = local_gateway
    profile = Profile(
        id="ds", name="DeepSeek", provider="deepseek", base_url=base_url, model="deepseek-chat",
        chat_verified=db.now(), search_verified=db.now(), input_price=1, output_price=2,
    )
    save_profile(profile, secrets.token_urlsafe())
    cfg = settings()
    cfg["cost_profile"] = "eco"
    cfg["research"]["device"] = "cpu"
    write_json("config.json", cfg)
    source, _, _, chunk = archived_hailo()

    synthesis_calls = []

    def sse_reply(content, usage):
        frame = {"choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": "stop"}], "usage": usage}
        return (f"data: {station.encode(frame)}\n\ndata: [DONE]\n\n").encode()

    def chat_handler(request):
        if request.get("tools"):
            usage = {"prompt_tokens": 50, "completion_tokens": 20}
            text = "资料已足够进入整理"
            if request.get("stream"):
                return 200, sse_reply(text, usage)
            return 200, {"choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}], "usage": usage}
        synthesis_calls.append(request)
        if len(synthesis_calls) == 1:
            draft_payload = {
                "draft": {
                    "answer": "首轮仅完成初步整理，仍有关键参数待核实。",
                    "findings": [{"ref": "f1", "statement": source.content[:200], "label": "公开披露", "chunk_ids": [chunk["chunk_id"]]}],
                    "complete": False,
                    "completion_notes": "首轮未完成。",
                }
            }
        else:
            draft_payload = {
                "draft": {
                    "answer": "续跑后已完成完整核实与整理。",
                    "findings": [{"ref": "f1", "statement": source.content[:200], "label": "公开披露", "chunk_ids": [chunk["chunk_id"]]}],
                    "complete": True,
                    "completion_notes": "续跑完成。",
                }
            }
        usage = {"prompt_tokens": 80, "completion_tokens": 40}
        encoded = station.encode(draft_payload)
        if request.get("stream"):
            return 200, sse_reply(encoded, usage)
        return 200, {"choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": encoded}}], "usage": usage}

    endpoints["/chat/completions"] = chat_handler
    task_id = research.enqueue("interactive", {"main_question": "核查 Hailo-10H 公开资料", "chunk_ids": [chunk["chunk_id"]]})
    asyncio.run(perform(claim_task(True)))
    first_task = db.one("SELECT status,result_text FROM tasks WHERE id=?", (task_id,))
    assert first_task["status"] == "partial"
    assert "首轮仅完成初步整理" in first_task["result_text"]
    assert len(synthesis_calls) == 1

    # 不修改模型设置直接继续执行，必须使用新的 synthesis operation_key 发起新一轮整理并完成。
    research.retry(task_id)
    asyncio.run(perform(claim_task(True)))
    second_task = db.one("SELECT status,result_text FROM tasks WHERE id=?", (task_id,))
    assert second_task["status"] == "success"
    assert "续跑后已完成完整核实与整理" in second_task["result_text"]
    assert len(synthesis_calls) == 2
    synth_keys = [
        row["operation_key"]
        for row in db.query("SELECT operation_key FROM research_operations WHERE task_id=? AND kind='synthesis' ORDER BY id", (task_id,))
    ]
    assert len(synth_keys) == 2 and synth_keys[0] != synth_keys[1]


def test_save_research_event_validates_identity_type_and_version_before_reusing_existing_id(topic):
    from researcher.research_engine import save_research_event
    from researcher.research_models import ExtractEvent

    source, document_id, version_id, chunk = archived_hailo()
    claim_id = station.save_claim(document_id, version_id, source.content[:200], source.content, "公开披露")
    scope = {"topics": [topic], "entities": []}

    v4 = ExtractEvent(
        identity_key="hailo|hailort|v4.18",
        event_type="软件更新",
        version="4.18",
        title="HailoRT 4.18 发布",
        what_happened="Hailo 发布 HailoRT 4.18 软件套件。",
        topic_ids=[topic["id"]],
    )
    v4_id, created = save_research_event(v4, [chunk], [claim_id], scope)
    assert created is True

    # 1. 兼容的 identity_key + event_type + version 可正常复用原事件。
    v4_same = v4.model_copy(update={"existing_event_id": v4_id})
    reused_id, created_same = save_research_event(v4_same, [chunk], [claim_id], scope)
    assert reused_id == v4_id and created_same is False

    # 2. 不同身份与版本误指 existing_event_id 时，必须另建事件且不得污染原事件别名。
    v5_distinct = ExtractEvent(
        identity_key="hailo|hailort|v5.0",
        existing_event_id=v4_id,
        event_type="软件更新",
        version="5.0",
        title="HailoRT 5.0 发布",
        what_happened="Hailo 发布 HailoRT 5.0 新大版本。",
        topic_ids=[topic["id"]],
    )
    v5_id, created_v5 = save_research_event(v5_distinct, [chunk], [claim_id], scope)
    assert v5_id != v4_id and created_v5 is True
    v4_aliases = {row["identity_key"] for row in db.query("SELECT identity_key FROM event_aliases WHERE event_id=?", (v4_id,))}
    assert station.normalized("hailo|hailort|v5.0") not in v4_aliases

    # 3. 即使 identity_key 相同但版本号冲突，也必须拆分为独立事件而非并入旧版本。
    v5_same_key = v4.model_copy(update={"existing_event_id": v4_id, "version": "5.1", "title": "HailoRT 5.1 发布"})
    v51_id, created_v51 = save_research_event(v5_same_key, [chunk], [claim_id], scope)
    assert v51_id not in {v4_id, v5_id} and created_v51 is True
    assert db.one("SELECT product_version FROM events WHERE id=?", (v4_id,))["product_version"] == "4.18"
    assert db.one("SELECT product_version FROM events WHERE id=?", (v51_id,))["product_version"] == "5.1"

    # 未指定事件编号时，按同一别名查找也必须校验版本和类型。
    automatic = v5_same_key.model_copy(update={"existing_event_id": None})
    assert save_research_event(automatic, [chunk], [claim_id], scope) == (v51_id, False)
    other_type = v4.model_copy(update={"event_type": "产品发布"})
    product_id, created = save_research_event(other_type, [chunk], [claim_id], scope)
    assert created and product_id != v4_id
    assert save_research_event(other_type, [chunk], [claim_id], scope) == (product_id, False)

    db.execute("UPDATE events SET state='archived' WHERE id=?", (v51_id,))
    with pytest.raises(ResearchError, match="已停用"):
        save_research_event(automatic, [chunk], [claim_id], scope)
