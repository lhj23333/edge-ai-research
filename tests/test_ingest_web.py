import asyncio
import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from lxml import html

from researcher import continuity, db, knowledge, station
from researcher.config import ROOT, Profile, save_profile, settings, write_json
from researcher.industry import selection
from researcher.ingest import benchmark, jobs
from researcher.ingest.cluster import Decision, commit
from researcher.ingest.collectors import Entry, FeedConfig, save_source, stamp
from researcher.ingest.funnel import NamedEntity, Writeup, save_original
from researcher.ingest.gate import body_gate, observe, processing_source
from researcher.providers import ResearchError, Source
from researcher.research_engine import ResearchRun
from researcher.station_web import reading_snapshot
from researcher.worker import claim_task


@pytest.mark.parametrize("path", ["/admin/sources", "/admin/funnel", "/admin/eval", "/settings", "/updates?view=all", "/updates?view=heat"])
def test_pages_render(client, path):
    assert client.get(path).status_code == 200


def test_preview_and_collect_endpoint_use_the_same_publication_rules(client, csrf, raspberry_feed):
    source = FeedConfig(key="raspberry-pi", name="Raspberry Pi", kind="rss", tier="T1.5", url=raspberry_feed, publisher="raspberry-pi", enabled=True)
    data = {"csrf": csrf, "source": source.model_dump_json()}
    preview = client.post("/admin/sources/preview", data=data, headers={"Accept": "application/json"})
    assert preview.status_code == 200
    assert preview.json()["items"][0]["title"] == "Citizen science with Raspberry Pi"
    assert preview.json()["items"][0]["published_at"] == "2026-11-23T10:26:34+00:00"
    assert not db.query("SELECT id FROM feed_items") and not db.query("SELECT id FROM feed_runs")
    assert client.post("/admin/sources", data=data, follow_redirects=False).status_code == 303
    queued = client.post("/updates/collect", data={"csrf": csrf}, follow_redirects=False)
    assert queued.status_code == 303
    task = db.one("SELECT * FROM tasks")
    assert task["kind"] == "feed" and not task["session_id"] and task["priority"] < 0
    assert station.decode(task["job_json"])["source_ids"] == [db.one("SELECT id FROM feed_sources WHERE source_key='raspberry-pi'")["id"]]
    assert client.get(queued.headers["location"]).status_code == 200


def test_collect_blocks_unverified_configured_slots_and_uses_verified_fallback(client, csrf, raspberry_feed):
    save_source(FeedConfig(key="raspberry-pi", name="Raspberry Pi", kind="rss", tier="T1.5", url=raspberry_feed,
                           publisher="raspberry-pi", enabled=True))
    active = Profile(id="qwen", name="通义千问", provider="qwen", model="qwen-plus", base_url="https://dashscope.aliyuncs.com/api/v1")
    save_profile(active, secrets.token_urlsafe())
    rejected = client.post("/updates/collect", data={"csrf": csrf})
    assert "请先完成条目预筛所用模型的连接测试" in rejected.text
    assert jobs.enqueue(automatic=True) is None
    assert not db.query("SELECT id FROM tasks")
    verified = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url="https://api.deepseek.com/v1",
                       tier="reasoning", chat_verified=db.now())
    save_profile(verified, secrets.token_urlsafe())
    assert settings()["active_profile"] == active.id
    response = client.post("/updates/collect", data={"csrf": csrf}, follow_redirects=False)
    assert response.headers["location"].startswith("/tasks/")


def test_web_list_preview_reports_individual_detail_results_and_listing_failure(client, csrf, served_folder, tmp_path):
    dates = {
        "published-time": '<meta property="article:published_time" content="2026-07-09T16:22:00+09:00">',
        "pubdate": '<meta name="pubdate" content="2026/07/09">',
        "time-tag": '<time datetime="2026-07-09">July 9, 2026</time>',
        "json-ld": '<script type="application/ld+json">{"@graph":[{"@type":"NewsArticle","datePublished":"July 9, 2026"}]}</script>',
        "no-date": "<p>DX-M1 now runs SLMs fully on-device.</p>",
    }
    for name, markup in dates.items():
        prefix = "<!--" + " " * (160 * 1024) + "-->" if name == "published-time" else ""
        (tmp_path / f"{name}.html").write_text(f"<html>{prefix}{markup}</html>", encoding="utf-8")
    items = [*dates, "not-served"]
    (tmp_path / "news.html").write_text("<main>" + "".join(
        f'<article><h2><a href="/{name}.html">DX-M1 news — {name}</a></h2></article>' for name in items
    ) + "</main>", encoding="utf-8")
    data = {"csrf": csrf, "key": "deepx-news", "name": "DEEPX 官方新闻", "kind": "web_list", "tier": "T1",
            "publisher": "deepx", "url": served_folder + "/news.html",
            "options": json.dumps({"item": "article", "title": "h2", "url": "h2 a", "detail_date": 'meta[property="article:published_time"]'})}
    path = "/admin/sources/preview"
    headers = {"Accept": "application/json"}
    response = client.post(path, data=data, headers=headers)
    assert response.status_code == 200
    rows = response.json()["items"]
    assert [row["date_status"] for row in rows] == ["confirmed"] * 4 + ["date_not_found", "detail_request_failed"]
    assert rows[0]["published_at"] == "2026-07-09T07:22:00+00:00"
    assert all(row["published_at"] == "2026-07-09T00:00:00+00:00" for row in rows[1:4])
    assert "detail_date 或 date_format" in rows[4]["error"] and "HTTP 404" in rows[5]["error"]
    view = html.fromstring(client.post(path, data=data).content)
    assert "HTTP 404" in view.xpath("string(//article[@data-date-status='detail_request_failed'])")
    assert "DX-M1 news" in view.xpath("string(//article[@data-date-status='date_not_found'])")
    data["url"] = served_folder + "/absent-list.html"
    response = client.post(path, data=data, headers=headers)
    assert response.status_code == 422
    assert response.json() == {"code": "list_request_failed", "error": "列表页请求失败（HTTP 404）"}
    assert "列表页请求失败" in client.post(path, data=data).text


def test_archived_items_support_release_score_and_audited_event_selection(client, csrf, served_folder, tmp_path):
    now = datetime.now(timezone.utc)
    published = now - timedelta(days=35)
    title = "Hailo-10H Edge AI Accelerator"
    summary = "Hailo-10H supports edge generative AI applications in a standard M.2 form factor."
    for filename in ("products", "deployment"):
        (tmp_path / f"{filename}.html").write_text(
            f'<html><head><title>{title}</title><meta name="pubdate" content="{stamp(published)}"></head>'
            f"<body><article><h1>{title}</h1><p>{summary}</p></article></body></html>", encoding="utf-8",
        )
    feed = FeedConfig(key="hailo-releases", name="Hailo 官方资料", kind="rss", tier="T1", publisher="hailo",
                      url=served_folder + "/feed.xml", enabled=True, published_after=stamp(now - timedelta(days=14)))
    source_id = save_source(feed)
    with db.transaction() as connection:
        source = connection.execute("SELECT * FROM feed_sources WHERE id=?", (source_id,)).fetchone()
        observe(connection, source, [Entry(served_folder + f"/{name}.html", title, summary, published) for name in ("products", "deployment")],
                now, selection())
    release_item, manual_item = db.query("SELECT * FROM feed_items ORDER BY id")
    assert {item["state"] for item in (release_item, manual_item)} == {"gated_archive"}
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      input_price=8, output_price=28)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["daily_cost"] = 0.000001
    write_json("config.json", config)

    release = f"/admin/funnel/{release_item['id']}"
    assert "送回评估" in client.get(f"/admin/funnel?item_id={release_item['id']}").text
    client.post(release + "/retry", data={"csrf": csrf})
    assert db.one("SELECT state FROM feed_items WHERE id=?", (release_item["id"],))["state"] == "gated_archive"
    response = client.post(release + "/retry", data={"csrf": csrf, "reason": "补评官方产品公告"}, follow_redirects=False)
    assert response.headers["location"].startswith("/tasks/")
    assert db.one("SELECT state,gate_reason,manual_release FROM feed_items WHERE id=?", (release_item["id"],)) == {
        "state": "discovered", "gate_reason": "", "manual_release": 1,
    }
    task = claim_task(foreground=False)
    asyncio.run(jobs.perform(task))
    # T1 一手信源跳过预筛与重复评分，直接进入摘要写作（write）阶段
    assert db.one("SELECT stage FROM item_evaluations WHERE item_id=?", (release_item["id"],))["stage"] == "write"
    release_view = client.get(f"/admin/funnel?item_id={release_item['id']}")
    assert "人工操作记录" in release_view.text and "补评官方产品公告" in release_view.text

    source = Source(title, "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/", summary, "公开资料", stamp(published))
    document, version = station.save_document(source, None)
    claim = station.save_claim(document, version, summary, summary, "厂商宣称")
    event, _ = station.add_event({"identity_key": "hailo|10h|announcement", "event_type": "产品发布",
                                  "title": title, "what_happened": summary, "why_important": "公布模块形态。"}, [claim], [], [])
    path = f"/admin/funnel/{manual_item['id']}"
    score = client.post(path + "/score", data={"csrf": csrf, "score": 90, "reason": "有厂商原文和发布日期"})
    assert "评分已达门槛，待继续处理" in score.text
    assert client.post(path + "/assign", data={"csrf": csrf, "event_id": event, "reason": "同一型号发布"}).status_code == 200
    response = client.post(path + "/retry", data={"csrf": csrf}, follow_redirects=False)
    assert response.headers["location"].startswith("/tasks/")
    task = claim_task(foreground=False)
    asyncio.run(jobs.perform(task))
    item = db.one("SELECT * FROM feed_items WHERE id=?", (manual_item["id"],))
    assert (item["state"], item["manual_target_event_id"], item["score"], item["manual_score"]) == ("selected", event, None, 90)
    assert item["version_id"] and db.query("SELECT stage FROM item_evaluations WHERE item_id=?", (item["id"],)) == [{"stage": "write"}]
    assert db.query("SELECT action FROM feed_manual_reviews WHERE item_id=? ORDER BY id", (item["id"],)) == [
        {"action": "score"}, {"action": "assignment"}, {"action": "release"},
    ]
    writeup = Writeup(title=title, summary=summary, importance_reason="公布模块形态", event_type="产品发布")
    decision = Decision(relation="new_event", confidence="high", event_id=None, reason="独立候选")
    assert commit(item, writeup, decision, [], False, now, selection()) == event
    assert db.one("SELECT manual,final_event_id FROM event_cluster_decisions WHERE item_id=?", (item["id"],)) == {"manual": 1, "final_event_id": event}
    assert not db.query("SELECT id FROM usage")


def test_routes_and_event_research_bind_local_evidence(client, csrf):
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url="https://api.deepseek.com/v1", chat_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    source = Source("Hailo-10H AI Accelerator", "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/", "Hailo-10H supports edge generative AI applications.", "公开资料", "2025-07-23T00:00:00+00:00")
    document, version = station.save_document(source, None)
    claim = station.save_claim(document, version, source.content, source.content, "厂商宣称")
    event, _ = station.add_event({"identity_key": "hailo|hailo-10h|edge-generative-ai", "event_type": "产品发布", "title": source.title, "what_happened": source.content, "why_important": "边缘生成式推理能力。"}, [claim], [], [])
    assert knowledge.event_documents(event)[0]["version_id"] == version
    assert "多源时间线" in client.get(f"/events/{event}?timeline=desc").text
    response = client.post("/settings/routes", data={"csrf": csrf, "prefilter_profile_id": profile.id, "prefilter_output_tokens": 384})
    assert response.status_code == 200
    assert settings()["model_routes"]["prefilter"]["output_tokens"] == 384
    for _ in range(2):
        queued = client.post(f"/events/{event}/research", data={"csrf": csrf}, follow_redirects=False)
        assert queued.status_code == 303
    task, = db.query("SELECT * FROM tasks")
    assert json.loads(task["job_json"])["target_id"] == event
    assert queued.headers["location"] == f"/research/{task['session_id']}"
    assert not db.query("SELECT id FROM usage")


def commit_feed_report(source_id, source, writeup, now, score, category="", *, decision=None, visible_at=None):
    document, version = station.save_document(Source(writeup.title, source["url"], writeup.summary, "公开资料", stamp(now)), None)
    item_id = db.execute("INSERT INTO feed_items(source_id,canonical_url,original_url,title,category,published_at,discovered_at,tier,publisher_key,document_id,version_id,score,state,updated_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'selected',?)",
                         (source_id, source["url"], source["url"], writeup.title, category, stamp(now), stamp(now), source["tier"], source["publisher"], document, version, score, stamp(now)))
    item = db.one("SELECT * FROM feed_items WHERE id=?", (item_id,))
    event = commit(item, writeup, decision or Decision(reason="首次归档发布资料"), [], False, visible_at or now, selection())
    return item, event


def test_event_page_queues_topic_revision_using_local_evidence(client, csrf):
    topic = {"kind": "专题", "name": "Hailo 边缘推理", "question": "Hailo 的板卡和 SDK 有哪些部署条件？"}
    assert client.post("/watchlist/add", data={"csrf": csrf, **topic}, follow_redirects=False).status_code == 303
    topic_id = db.one("SELECT id FROM topics WHERE title=?", (topic["name"],))["id"]
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url="https://api.deepseek.com/v1",
                      chat_verified=db.now(), search_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    source = {"url": "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/", "tier": "T1", "publisher": "hailo"}
    publisher = save_source(FeedConfig(key="hailo", name="Hailo", kind="external", tier=source["tier"], publisher=source["publisher"], enabled=True))
    writeup = Writeup(title="Hailo-10H AI Accelerator", summary="Hailo-10H supports edge generative AI applications.",
                      importance_reason="边缘生成式推理设备", event_type="产品发布", topic_ids=[topic_id])
    item, event = commit_feed_report(publisher, source, writeup, datetime.now(timezone.utc), 96)
    with db.transaction() as connection:
        station.save_document_chunk(connection, item["version_id"], 0, 0, None, writeup.title, writeup.summary)
    response = client.get(f"/events/{event}")
    assert response.status_code == 200 and "刷新相关专题判断" in response.text and "无需联网搜索" in response.text
    action = f"/knowledge/{topic_id}/revise"
    form, = html.fromstring(response.content).xpath(f"//form[@method='post' and @action='{action}']")
    form_data = dict(form.form_values())
    assert form_data == {"csrf": csrf, "event_id": str(event)}
    assert client.post(action, data={"event_id": event}).status_code == 403
    assert "error=" in client.post(action, data={"csrf": csrf, "event_id": event + 1}, follow_redirects=False).headers["location"]
    queued = client.post(action, data=form_data, follow_redirects=False)
    assert queued.status_code == 303
    task, = db.query("SELECT * FROM tasks")
    assert (task["kind"], task["status"], task["topic_id"], task["automatic"]) == ("revise", "queued", topic_id, 0)
    assert queued.headers["location"] == f"/tasks/{task['id']}"
    run = ResearchRun(claim_task(foreground=True))
    context = run.base_context()
    assert context["target"]["id"] == topic_id and context["trigger_event"]["id"] == event
    assert context["revision_purposes"] == ["行业竞争", "部署决策"]
    assert {entry["id"] for entry in context["scope"]["topics"]} == {topic_id}
    assert not run.can_search and not run.can_read and not context["refresh_required"]
    for name, arguments, error in (("search_web", {"query": writeup.title}, "未启用联网搜索"), ("read_source", {"url": source["url"]}, "限定为已归档资料")):
        tool_call = {"id": name, "function": {"name": name, "arguments": json.dumps(arguments)}}
        with pytest.raises(ResearchError, match=error):
            asyncio.run(run.execute_tool(tool_call, {"visited": []}))
    chunk, = knowledge.event_chunks(event, 4)
    tool_call = {"id": "read_evidence", "function": {"name": "read_evidence", "arguments": json.dumps({"chunk_ids": [chunk["chunk_id"]]})}}
    result = asyncio.run(run.execute_tool(tool_call, {"visited": []}))
    assert result["chunks"][0]["content"] == writeup.summary and not db.query("SELECT id FROM usage")


def test_event_page_requires_multiple_distinct_high_score_events_since_topic_revision(client, csrf):
    assert client.post("/watchlist/add", data={"csrf": csrf, "kind": "专题", "name": "Hailo 边缘推理", "question": "软件发布影响哪些应用？"}, follow_redirects=False).status_code == 303
    topic_id = db.one("SELECT id FROM topics WHERE title='Hailo 边缘推理'")["id"]
    now = datetime.now(timezone.utc)
    source = {"url": "https://ai.zhiding.cn/2025/0723/3169328.shtml", "tier": "T2", "publisher": "zhiding"}
    publisher = save_source(FeedConfig(key="zhiding", name="至顶网", kind="external", tier="T2", publisher="zhiding", enabled=True))
    report = Writeup(title="Hailo-10H 边缘生成式 AI 加速器", summary="Hailo-10H 支持边缘生成式 AI 推理。", importance_reason="边缘生成式推理设备",
                     event_type="产品发布", entities=[NamedEntity(kind="厂商", name="Hailo")], topic_ids=[topic_id])
    item, event = commit_feed_report(publisher, source, report, now, 94)
    page = f"/events/{event}"
    assert "刷新相关专题判断" not in client.get(page).text
    next_report = report.model_copy(update={"topic_ids": [], "title": "Hailo-10H 进入商业部署", "event_type": "商业进展"})
    other = {**source, "url": "https://www.geekpark.net/news/351800"}
    _, other_event = commit_feed_report(publisher, other, next_report, now, 93)
    assert event != other_event and "刷新相关专题判断" in client.get(page).text
    claim = station.save_claim(item["document_id"], item["version_id"], report.summary, report.summary, "公开披露")
    station.revise(topic_id, "行业竞争", "已有边缘推理产品发布。", "初步判断", "公开资料", "待查商用规模", "整理已有资料", event, [claim], [])
    assert "刷新相关专题判断" not in client.get(page).text


@pytest.mark.parametrize(("locked", "has_claim"), [(False, False), (True, False), (True, True)])
def test_manual_score_over_threshold_requires_retry_to_restore_public_event(client, csrf, locked, has_claim):
    source = {"url": "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/", "tier": "T1", "publisher": "hailo"}
    publisher = save_source(FeedConfig(key="hailo", name="Hailo", kind="external", tier="T1", publisher="hailo", enabled=True))
    report = Writeup(title="Hailo-10H AI Accelerator", summary="Hailo-10H supports edge generative AI applications.", importance_reason="公开边缘推理规格", event_type="产品发布")
    item, event = commit_feed_report(publisher, source, report, datetime.now(timezone.utc), 88)
    action = f"/admin/funnel/{item['id']}"
    public_path = f"/events/{event}"
    candidate_path = f"/documents/{item['document_id']}?version={item['version_id']}"
    if locked:
        response = client.post(f"{action}/assign", data={"csrf": csrf, "event_id": event, "reason": "确认原始发布资料归属"})
        assert response.context["notice"] and not response.context["error"]
    if has_claim:
        claim_id = station.save_claim(item["document_id"], item["version_id"], report.summary, report.summary, "公开披露")
        db.execute("INSERT INTO event_claims(event_id,claim_id) VALUES(?,?)", (event, claim_id))
        client.post(f"/claims/{claim_id}/verify", data={"csrf": csrf, "verification": "人工核对原网页摘录"})
        db.execute("UPDATE events SET title=?,product_version=? WHERE id=?", ("Hailo-10H 边缘生成式 AI 加速器", "Hailo-10H", event))
    event_fields = db.one("SELECT title,product_version FROM events WHERE id=?", (event,))
    assert public_path in html.fromstring(client.get("/updates").content).xpath("//a/@href")
    assert selection().threshold(item["tier"], item["category"]) == 35
    assert client.get("/").context["metrics"]["events"] == 1
    for score in (10, 32, 85):
        response = client.post(f"{action}/score", data={"csrf": csrf, "score": score, "reason": "重新核对归档资料"}, follow_redirects=False)
        assert response.status_code == 303
        assert db.one("SELECT state,manual_score,event_id FROM feed_items WHERE id=?", (item["id"],)) == {"state": "scored_out", "manual_score": score, "event_id": event}
        assert db.one("SELECT state,representative_document_id,cluster_locked FROM events WHERE id=?", (event,)) == {
            "state": "active" if has_claim else "archived", "representative_document_id": None, "cluster_locked": int(locked),
        }
        assert client.get("/").context["metrics"]["events"] == int(has_claim)
        assert public_path not in html.fromstring(client.get("/updates").content).xpath("//a/@href")
        all_updates = html.fromstring(client.get("/updates?view=all").content)
        candidates = all_updates.xpath("//section[.//h2[normalize-space()='达到浏览门槛的其他资料']]//a/@href")
        assert not candidates and candidate_path not in all_updates.xpath("//a/@href")
        detail = client.get(response.headers["location"])
        forms = html.fromstring(detail.content).xpath(f"//form[@action='{action}/retry']")
        assert bool(forms) == (score == 85)
    assert "人工评分已保存，当前仍未公开展示为入选事件，请点击下方「继续处理」" in detail.text
    direct = client.get(f"/admin/funnel?item_id={item['id']}")
    assert "评分已达门槛，待继续处理" in direct.text
    assert "当前仍未公开展示为入选事件" in direct.text
    assert forms[0].xpath("./button[@class='button primary']/text()") == ["继续处理"]
    retry = client.post(forms[0].action, data=dict(forms[0].form_values()), follow_redirects=False)
    assert retry.status_code == 303 and retry.headers["location"].startswith("/tasks/")
    task = claim_task(foreground=False)
    assert retry.headers["location"] == f"/tasks/{task['id']}"
    asyncio.run(jobs.perform(task))
    assert db.one("SELECT status FROM tasks WHERE id=?", (task["id"],))["status"] == "success"
    assert db.one("SELECT state,event_id FROM feed_items WHERE id=?", (item["id"],)) == {"state": "clustered", "event_id": event}
    assert db.one("SELECT state,representative_document_id FROM events WHERE id=?", (event,)) == {
        "state": "active", "representative_document_id": item["document_id"],
    }
    assert db.one("SELECT title,product_version FROM events WHERE id=?", (event,)) == event_fields
    assert client.get("/").context["metrics"]["events"] == 1
    assert station.decode(db.one("SELECT event_ids_json FROM daily_briefings")["event_ids_json"]) == [event]
    assert public_path in html.fromstring(client.get("/updates").content).xpath("//a/@href")
    assert candidate_path not in html.fromstring(client.get("/updates?view=all").content).xpath("//a/@href")


def test_home_excludes_unverified_or_previously_published_material(client):
    samples = [row for row in benchmark.samples() if row["group"] == "hailo-rpi5-examples"]
    source = {"url": samples[0]["url"], "tier": "T1", "publisher": "hailo"}
    publisher = save_source(FeedConfig(key="hailo", name="Hailo", kind="external", tier="T1", publisher="hailo", enabled=True))
    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=selection().freshness_hours + 1)
    report = Writeup(title=samples[0]["title"], summary=samples[0]["summary"], importance_reason=samples[0]["note"], event_type="软件更新")
    _, event = commit_feed_report(publisher, source, report, old, 88)
    saved = samples[1]
    document, version = station.save_document(Source(saved["title"], saved["url"], saved["summary"], "用户提供摘录"), None)
    external = next(row for row in benchmark.samples() if row["group"] == "sima-palette-3" and row["tier"] == "T1")
    sima = save_source(FeedConfig(key="sima", name="SiMa.ai", kind="external", tier="T1", publisher="sima", enabled=True))
    for sample, source_id, publisher_key, document_id, version_id in ((saved, publisher, "hailo", document, version), (external, sima, "sima", None, None)):
        db.execute("INSERT INTO feed_items(source_id,canonical_url,original_url,title,published_at,discovered_at,tier,publisher_key,document_id,version_id,state,gate_reason,updated_at) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,'gated_archive','expired',?)",
                   (source_id, sample["url"], sample["url"], sample["title"], stamp(old), stamp(now), sample["tier"], publisher_key, document_id, version_id, stamp(now)))

    rendered = html.fromstring(client.get("/").content)
    links = rendered.xpath("//section[.//h2[normalize-space()='归档背景资料']]//a")
    assert not links and external["url"] not in rendered.xpath("//a/@href")
    assert not client.get("/").context["events"]


def test_legacy_event_context_renders_without_collection_metrics(client):
    source = Source("Hailo-10H AI Accelerator", "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/", "Hailo-10H supports edge generative AI applications.")
    document, version = station.save_document(source, None)
    claim = station.save_claim(document, version, source.content, source.content, "厂商宣称")
    event, _ = station.add_event({"identity_key": "hailo|10h|announce", "event_type": "产品发布", "title": source.title,
                                 "what_happened": source.content, "why_important": "边缘推理设备"}, [claim], [], [])
    legacy = db.one("SELECT id,title,event_type,what_happened,why_important,occurred_at,published_at,created_at,background,1 AS evidence_count FROM events WHERE id=?", (event,))
    for path in ("/", "/updates?view=all", f"/events/{event}"):
        response = client.get(path)
        assert response.status_code == 200
        assert source.title in response.template.render({**response.context, "events": [legacy], "event": legacy})
    updates = client.get("/updates?view=all")
    assert "0 分" in updates.template.render({**updates.context, "events": [dict(legacy, feed_score=0)]})


def test_redirect_duplicate_links_to_current_original_version(client, tmp_path, served_folder):
    published = db.now()
    original_url = served_folder + "/original.html"
    (tmp_path / "original.html").write_text(
        f'<html><head><meta property="article:published_time" content="{published}"></head><body>第二版原文</body></html>'
    )

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", original_url)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler) as server:
        redirect_url = f"http://127.0.0.1:{server.server_port}/redirect"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            source_id = save_source(FeedConfig(key="redirect-feed", name="重定向信源", kind="rss", tier="T2",
                                               url=served_folder + "/feed.xml", publisher="redirect-feed", enabled=True))
            document_id, prior_version = station.save_document(Source("同一资料", original_url, "第一版原文", "原文", published), None)
            _, current_version = station.save_document(Source("同一资料", original_url, "第二版原文", "原文", published), None)
            assert current_version > prior_version
            item_sql = ("INSERT INTO feed_items(source_id,canonical_url,original_url,title,published_at,discovered_at,tier,publisher_key,document_id,version_id,updated_at) "
                        "VALUES(?,?,?,'同一资料',?,?,'T2','redirect-feed',?,?,?)")
            db.execute(item_sql, (source_id, original_url, original_url, published, published, document_id, prior_version, published))
            duplicate_id = db.execute(item_sql, (source_id, redirect_url, redirect_url, published, published, None, None, published))
            item = db.one("SELECT * FROM feed_items WHERE id=?", (duplicate_id,))
            source = db.one("SELECT * FROM feed_sources WHERE id=?", (source_id,))
            task_id = jobs.enqueue()

            async def fetch_duplicate():
                async with httpx.AsyncClient(trust_env=False) as http:
                    return await save_original(item, source, task_id, http, None, selection())

            assert asyncio.run(fetch_duplicate()) is None
        finally:
            server.shutdown()
            thread.join()

    assert db.one("SELECT state,document_id,version_id FROM feed_items WHERE id=?", (duplicate_id,)) == {
        "state": "duplicate", "document_id": document_id, "version_id": current_version,
    }
    for version_id in (current_version, None):
        db.execute("UPDATE feed_items SET version_id=? WHERE id=?", (version_id, duplicate_id))
        response = client.get("/admin/funnel", params={"item_id": duplicate_id})
        assert response.status_code == 200
        href, = html.fromstring(response.content).xpath("//a[normalize-space(.)='保存的原文']/@href")
        expected = f"/documents/{document_id}"
        if version_id is not None:
            expected += f"?version={version_id}"
        assert href == expected
        original = client.get(href)
        assert original.status_code == 200
        assert original.context["selected_version"] == current_version


def test_selectbench_keeps_labeled_groups_separate():
    entries = benchmark.samples()
    development = [row for row in entries if row["split"] == "development"]
    holdout = [row for row in entries if row["split"] == "holdout"]
    assert len(development) == len(holdout) == 10
    assert {row["group"] for row in development}.isdisjoint(row["group"] for row in holdout)
    for split in (development, holdout):
        assert {row["tier"] for row in split} == {"T1", "T1.5", "T2"}
        assert sum(row["expected"] for row in split) == 5
        assert any(row["published_at"] is None and not row["expected"] for row in split)
        assert any(len({row["tier"] for row in split if row["group"] == item["group"]}) > 1 for item in split)
        report = benchmark.summarize(split, [], [])
        assert report["metrics"]["coverage"] == 0
        assert sum(metrics["total"] for metrics in report["by_tier"].values()) == len(split)


def test_selectbench_aggregates_tier_metrics_for_publication_date_baseline():
    entries = [row for row in benchmark.samples() if row["split"] == "development"]
    outcomes = [dict(row, selected=row["published_at"] is not None) for row in entries]
    report = benchmark.summarize(entries, outcomes, [])
    assert report["metrics"]["coverage"] == 1
    assert report["metrics"]["precision"] == pytest.approx(5 / 8)
    assert report["metrics"]["recall"] == 1
    assert report["metrics"]["f1"] == pytest.approx(10 / 13)
    assert report["by_tier"]["T1"]["f1"] == 1
    assert report["by_tier"]["T1.5"]["precision"] == pytest.approx(1 / 2)
    assert report["by_tier"]["T2"]["f1"] == pytest.approx(1 / 2)


def test_selectbench_custom_model_fields_only_cover_evaluated_steps(client):
    rendered = html.fromstring(client.get("/admin/eval").content)
    forms = rendered.xpath("//form[@action='/admin/eval']")
    assert len(forms) == len(benchmark.SPLITS)
    for form in forms:
        assert form.xpath(".//details[summary='自定义模型槽位']//select/@name") == ["prefilter", "score"]


def test_selectbench_reuses_cached_body_and_prefers_archived_original(served_folder, tmp_path, capsys):
    readme = tmp_path / "README.md"
    readme.write_bytes((ROOT / "README.md").read_bytes())
    url = f"{served_folder}/{readme.name}"
    key = continuity.text_hash(url)

    async def exercise():
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(url)
            response.raise_for_status()
            content, title, _, extent = knowledge.extract_resource(response.content, response.headers["content-type"], url)
            cached = content.strip()
            assert cached != content
            readme.unlink()

            station.save_document(Source(title, url, content.splitlines()[0], "用户提供摘录"), None)
            continuity.cache_put("selectbench_text", key, cached)
            assert await benchmark.sample_text(client, url) == cached

            station.save_document(Source(title, url, content, extent), None)
            assert await benchmark.sample_text(client, url) == content
            db.execute("DELETE FROM content_cache WHERE namespace='selectbench_text' AND content_hash=?", (key,))
            assert await benchmark.sample_text(client, url) == content
            assert continuity.cache_get("selectbench_text", key) is None

    asyncio.run(exercise())
    assert capsys.readouterr().err.count('"GET /README.md HTTP/1.1"') == 1


def test_selectbench_refetches_rejected_body(served_folder, tmp_path):
    page = tmp_path / "README.md"
    url = f"http://1.1.1.1/{page.name}"
    key = continuity.text_hash(url)
    readme = (ROOT / "README.md").read_text()
    heading = readme.splitlines()[0]
    page.write_text(heading)

    async def exercise():
        async with httpx.AsyncClient(proxy=served_folder, trust_env=False) as client:
            rejected = await benchmark.sample_text(client, url)
            assert body_gate(rejected) == "short_body"
            assert continuity.cache_get(benchmark.TEXT_CACHE, key) is None
            continuity.cache_put(benchmark.TEXT_CACHE, key, rejected)
            page.write_text(readme)
            accepted = await benchmark.sample_text(client, url)
            assert not body_gate(accepted)
            assert continuity.cache_get(benchmark.TEXT_CACHE, key) == accepted

    asyncio.run(exercise())


def test_eval_enqueue_requires_verified_routes_before_resolving_credentials(client, csrf):
    def enqueue():
        return client.post("/admin/eval", data={"csrf": csrf, "split": "development"})

    assert "请先添加评测模型并完成连接测试" in enqueue().text
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="glm-5.2", base_url="https://open.bigmodel.cn/api/paas/v4")
    save_profile(profile, secrets.token_urlsafe())
    assert "自定义档位条目预筛所用模型的连接测试" in enqueue().text
    assert not db.query("SELECT id FROM tasks")


def test_eval_compares_profiles_and_keeps_partial_results_at_the_safety_limit(client, csrf):
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="glm-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      input_price=10, output_price=10, chat_verified=db.now())
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["daily_cost"] = 0.001
    write_json("config.json", config)

    def enqueue(split):
        response = client.post("/admin/eval", data={"csrf": csrf, "split": split, "compare": "yes",
                                                   "variant": ["eco", "balanced", "deep", "custom"],
                                                   "score": profile.id}, follow_redirects=False)
        assert response.status_code == 303
        return response.headers["location"]

    development = enqueue("development")
    running = claim_task(False)
    assert development == f"/tasks/{running['id']}"
    holdout = enqueue("holdout")
    assert development != holdout
    assert enqueue("development") == development
    assert enqueue("holdout") == holdout
    for task in db.query("SELECT job_json FROM tasks ORDER BY id"):
        job = station.decode(task["job_json"])
        assert job["samples"] and all(row["split"] == job["split"] for row in job["samples"])
    asyncio.run(benchmark.perform(running))
    outcome = db.one("SELECT status,progress,error,result_json FROM tasks WHERE id=?", (running["id"],))
    assert outcome["status"] == "failed" and outcome["progress"] == "评测部分完成"
    assert "每日" in outcome["error"] and "费用" in outcome["error"]
    report = station.decode(outcome["result_json"])
    assert set(report["comparison"]) == {"eco", "balanced", "deep", "custom"}
    for run in report["comparison"].values():
        assert 0 < run["metrics"]["coverage"] < 1
        assert run["metrics"]["accuracy"] == 1
        assert run["usage"]["calls"] == 0
        assert sum(tier["total"] for tier in run["by_tier"].values()) == 10
    assert "查看评测任务与用量" in client.get("/admin/eval").text
    assert not db.query("SELECT id FROM usage")


@pytest.mark.parametrize("relation", ["same_event", "follow_up"])
def test_home_keeps_valid_coverage_after_a_score_change(client, csrf, relation):
    now = datetime.now(timezone.utc)
    feed = save_source(FeedConfig(key="sample", name="样本", kind="external", tier="T2", publisher="sample", enabled=True))
    source = dict(url="https://example.org/first", tier="T2", publisher="sample")
    report = Writeup(title="设备首发", summary="新型设备公布了产品规格。", importance_reason="设备发布", event_type="产品发布")
    first, event = commit_feed_report(feed, source, report, now, 90)
    original = db.one("SELECT available_at FROM discoveries")
    other = report.model_copy(update={"title": "厂商发布说明", "summary": "厂商提供了新的发行说明。"})
    second, _ = commit_feed_report(feed, dict(source, url="https://example.org/second"), other, now, 85,
                                   decision=Decision(relation=relation, event_id=event))
    if relation == "same_event":
        response = client.post(f"/admin/funnel/{first['id']}/assign", data=dict(csrf=csrf, event_id=event, reason="确认归属"))
        assert not response.context["error"]
    assert len(client.get("/").context["events"]) == (1 if relation == "same_event" else 2)
    for item in (first, second):
        response = client.post(f"/admin/funnel/{item['id']}/score", data=dict(csrf=csrf, score=5, reason="重新核对"))
        assert not response.context["error"]
        rows = client.get("/").context["events"]
        if item is first:
            remaining, = rows
            assert remaining["title"] == other.title and remaining["what_happened"] == other.summary
            assert remaining["representative_document_id"] == second["document_id"]
            if relation == "same_event":
                assert remaining["available_at"] == original["available_at"]
        else:
            assert not rows


def test_home_marks_a_report_read_only_after_it_is_visible(client):
    published = datetime.fromisoformat("2025-07-23T04:00:00+00:00")
    summary = Writeup(title="Hailo-10H AI Accelerator", summary="Hailo-10H 支持边缘生成式 AI 推理。", importance_reason="公布边缘推理能力", event_type="产品发布")

    def publish(key, decision=None):
        source = save_source(FeedConfig(key=key, name=key, kind="external", tier="T2", publisher=key, enabled=True))
        return commit_feed_report(source, dict(url=f"https://example.org/{key}", publisher=key, tier="T2"),
                                  summary, published, 88, decision=decision, visible_at=datetime.now(timezone.utc))

    def current_form():
        return {element.name: element.value for element in html.fromstring(client.get("/").text).xpath("//form[@id='reading-visit']//input")}

    _, event = publish("first")
    assert client.get("/").context["events"][0]["id"] == event
    old_form = current_form()
    second, _ = publish("second", Decision(relation="same_event", event_id=event))
    assert len(db.query("SELECT id FROM discoveries")) == 1
    newer_form = current_form()
    assert second["discovered_at"] < old_form["reading_at"] < newer_form["reading_feed_at"]
    assert client.post("/reading/visit", data=old_form).status_code == 200
    state, latest, events = reading_snapshot(published + timedelta(hours=1))
    assert state["last_feed_visible_at"] == old_form["reading_feed_at"]
    assert events == [{"id": event, "title": summary.title, "visible_at": latest}]
    assert client.post("/reading/visit", data=newer_form).status_code == 200
    assert client.post("/reading/visit", data=old_form).status_code == 200
    assert reading_snapshot(published + timedelta(hours=1))[2] == []


def test_external_push_validates_session_and_deduplicates(client, csrf):
    source = FeedConfig(key="external-local", name="本机推送", kind="external", tier="T2", publisher="external-local", enabled=True)
    client.post("/admin/sources", data={"csrf": csrf, "source": source.model_dump_json()}, follow_redirects=False)
    identifier = db.one("SELECT id FROM feed_sources WHERE source_key='external-local'")["id"]
    path = f"/admin/sources/{identifier}/push"
    url = "https://www.raspberrypi.com/news/citizen-science-with-raspberry-pi/"
    entry = {"url": url, "title": "Citizen science with Raspberry Pi"}
    assert client.post(path, json=[entry]).status_code == 403
    headers = {"X-Researcher-CSRF": csrf}
    assert client.post(path, headers=headers, json=[entry]).json()["new"] == 1
    assert client.post(path, headers=headers, json=[{**entry, "url": url + "?utm_source=newsletter"}]).json()["new"] == 0
    assert db.one("SELECT state FROM feed_items")["state"] == "discovered"
    assert not db.query("SELECT id FROM usage")


def test_source_without_history_can_be_deleted_and_catalog_does_not_restore_it(client, csrf):
    client.get("/admin/sources").raise_for_status()
    deleted = db.one("SELECT * FROM feed_sources ORDER BY id DESC LIMIT 1")
    path = f"/admin/sources/{deleted['id']}/delete"
    assert path in html.fromstring(client.get("/admin/sources").content).xpath("//form/@action")
    assert client.post(path).status_code == 403
    response = client.post(path, data={"csrf": csrf})
    assert response.status_code == 200 and "信源已删除" in response.text
    assert not db.one("SELECT id FROM feed_sources WHERE source_key=?", (deleted["source_key"],))
    assert db.one("SELECT action FROM feed_source_lifecycle WHERE source_id=?", (deleted["id"],)) == {"action": "delete"}
    replacement = save_source(FeedConfig(key="replacement", name="新信源", kind="external", tier="T2", publisher="replacement"))
    assert replacement > deleted["id"]
    assert not db.query("PRAGMA foreign_key_check")


@pytest.mark.parametrize("history", ["run", "item", "both"])
def test_source_with_history_can_be_archived_and_restored(client, csrf, history):
    source = FeedConfig(key="hailo-archive", name="Hailo 采集验证", kind="external", tier="T1", publisher="hailo", enabled=True)
    identifier = save_source(source)
    path = f"/admin/sources/{identifier}"
    now = db.now()
    if history in {"run", "both"}:
        db.execute("INSERT INTO feed_runs(source_id,started_at) VALUES(?,?)", (identifier, now))
    if history in {"item", "both"}:
        url = "https://hailo.ai/products/ai-accelerators/hailo-10h-ai-accelerator/"
        db.execute("INSERT INTO feed_items(source_id,canonical_url,original_url,title,discovered_at,tier,publisher_key,updated_at) "
                   "VALUES(?,?,?,'Hailo-10H AI Accelerator',?,'T1','hailo',?)", (identifier, url, url, now, now))
    runs = db.query("SELECT * FROM feed_runs WHERE source_id=?", (identifier,))
    items = db.query("SELECT * FROM feed_items WHERE source_id=?", (identifier,))
    forms = html.fromstring(client.get("/admin/sources").content).xpath("//form/@action")
    assert path + "/delete" not in forms and path + "/archive" in forms
    assert client.post(path + "/delete").status_code == 403
    rejected = client.post(path + "/delete", data={"csrf": csrf})
    assert rejected.status_code == 200 and "无法删除。请改用归档" in rejected.text
    assert client.post(path + "/archive").status_code == 403
    assert client.post(path + "/archive", data={"csrf": csrf}).status_code == 200
    assert source.name not in client.get("/admin/sources").text
    archive = client.get("/admin/sources?archived=true")
    assert source.name in archive.text and "归档时间" in archive.text
    assert path + "/restore" in html.fromstring(archive.content).xpath("//form/@action")
    assert client.post(path + "/push", json=[], headers={"X-Researcher-CSRF": csrf}).status_code == 404
    forbidden_edit = client.post("/admin/sources", data={"csrf": csrf, "source_id": identifier, "source": source.model_dump_json()})
    assert "请先恢复已归档信源" in forbidden_edit.text
    if items:
        with db.open_database() as connection:
            assert processing_source(connection, items[0]["id"]) is None
    assert client.post(path + "/restore").status_code == 403
    restored = client.post(path + "/restore", data={"csrf": csrf})
    assert restored.status_code == 200 and "信源已恢复为停用状态" in restored.text
    assert source.name in restored.text and source.name not in client.get("/admin/sources?archived=true").text
    assert db.one("SELECT enabled,archived_at FROM feed_sources WHERE id=?", (identifier,)) == {"enabled": 0, "archived_at": None}
    assert db.query("SELECT action FROM feed_source_lifecycle WHERE source_id=? ORDER BY id", (identifier,)) == [
        {"action": "archive"}, {"action": "restore"},
    ]
    assert db.query("SELECT * FROM feed_runs WHERE source_id=?", (identifier,)) == runs
    assert db.query("SELECT * FROM feed_items WHERE source_id=?", (identifier,)) == items
    assert not db.query("PRAGMA foreign_key_check")


def test_only_enabled_official_sources_supply_publisher_prefixes(client, csrf):
    official = FeedConfig(key="official-hailo", name="Hailo 官方", kind="external", tier="T1", publisher="hailo-official",
                          owner="Hailo", publisherUrlPrefixes=["https://hailo.ai/products/"], enabled=True)
    observer = FeedConfig(key="observed-products", name="观察外部报道", kind="external", tier="T2", publisher="observer", enabled=True)
    official_id, observer_id = save_source(official), save_source(observer)
    headers = {"X-Researcher-CSRF": csrf}
    assert client.post(f"/admin/sources/{official_id}/push", json=[], headers=headers).status_code == 200
    push_path = f"/admin/sources/{observer_id}/push"
    assert client.post(push_path, json=[], headers=headers).status_code == 200

    def push_and_check(product, expected):
        url = f"https://hailo.ai/products/{product}/"
        response = client.post(push_path, headers=headers, json=[{"title": product, "url": url, "published_at": db.now()}])
        assert response.status_code == 200 and response.json()["new"] == 1
        item = db.one("SELECT tier,publisher_key,owner_entity_id FROM feed_items WHERE canonical_url=?", (url,))
        assert (item["tier"], item["publisher_key"]) == expected
        assert bool(item["owner_entity_id"]) == (expected[0] == "T1")

    push_and_check("hailo-10h", ("T1", "hailo-official"))
    assert client.post("/admin/sources", data={"csrf": csrf, "source_id": official_id,
                       "source": official.model_copy(update={"enabled": False}).model_dump_json()}).status_code == 200
    push_and_check("hailo-8", ("T2", "observer"))
    assert client.post(f"/admin/sources/{official_id}/archive", data={"csrf": csrf}).status_code == 200
    push_and_check("hailo-15", ("T2", "observer"))
