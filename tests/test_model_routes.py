import asyncio
import hashlib
import json
import secrets
import socket
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from lxml import html
from pydantic import HttpUrl

from researcher import db
from researcher.config import COST_PROFILES, MODEL_STEPS, Limits, Profile, resolve_route, save_profile, settings, write_json
from researcher.providers import BudgetExceeded, Gateway, ResearchError, UnknownOutcome, cost_windows
from researcher.service import enqueue_test, usage_summary


@pytest.mark.parametrize(("name", "rounds", "pages", "tiers", "polish", "plan"), [
    ("eco", 1, 4, ("economy",) * 6, False, "qwen"),
    ("balanced", 2, 10, ("economy", "economy", "economy", "primary", "primary", "primary"), False, "glm"),
    ("deep", 3, 20, ("economy", "primary", "primary", "reasoning", "primary", "reasoning"), True, "deepseek"),
])
def test_presets_select_verified_models(client, csrf, name, rounds, pages, tiers, polish, plan):
    assert settings()["cost_profile"] == "balanced"
    profiles = (
        Profile(id="glm", name="智谱", provider="zhipu", base_url="https://open.bigmodel.cn/api/paas/v4",
                model="GLM-5.2", tier="primary", chat_verified=db.now()),
        Profile(id="qwen", name="通义千问", provider="qwen", base_url="https://dashscope.aliyuncs.com/api/v1",
                model="qwen-turbo", tier="economy", chat_verified=db.now()),
        Profile(id="deepseek", name="DeepSeek", provider="deepseek", base_url="https://api.deepseek.com/v1",
                model="deepseek-reasoner", tier="reasoning", chat_verified=db.now()),
    )
    for profile in profiles:
        save_profile(profile, secrets.token_urlsafe())
    response = client.post("/settings/cost", data={"csrf": csrf, "cost_profile": name}, follow_redirects=False)
    assert response.status_code == 303 and settings()["cost_profile"] == name
    policy = COST_PROFILES[name]
    assert (policy.review_rounds, policy.web_pages, policy.polish_briefing) == (rounds, pages, polish)
    assert tuple(policy.slots[step][0] for step in MODEL_STEPS) == tiers
    assert tuple(resolve_route(step).profile.id for step in MODEL_STEPS) == (
        "qwen", "glm" if name == "deep" else "qwen", "glm" if name == "deep" else "qwen",
        plan, "qwen" if name == "eco" else "glm", plan,
    )


def test_route_fallback_and_step_override():
    deep = Profile(id="deepseek", name="DeepSeek", provider="deepseek", base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    fast = Profile(id="qwen", name="通义千问", provider="qwen", base_url="https://dashscope.aliyuncs.com/api/v1", model="qwen-plus")
    config = settings()
    config.update(active_profile=deep.id, profiles=[profile.model_dump(mode="json") for profile in (deep, fast)])
    config["model_routes"]["score"] = {"profile_id": fast.id, "output_tokens": 768}
    config["model_routes"]["deep_plan"] = {"reasoning_effort": "max"}
    config["model_routes"]["deep_write"] = {"profile_id": fast.id}
    config["model_routes"]["deep_review"] = {"enabled": False, "profile_id": fast.id}
    write_json("config.json", config)
    assert set(settings()["model_routes"]) == set(MODEL_STEPS)
    assert resolve_route("score").profile.id == fast.id
    assert resolve_route("score").output_tokens == 768
    assert resolve_route("score").reasoning_effort == "disabled"
    assert resolve_route("deep_plan").profile.id == deep.id
    assert resolve_route("deep_plan").reasoning_effort == "max"
    assert resolve_route("deep_write").profile.id == fast.id
    assert resolve_route("deep_review").profile.id == deep.id
    assert resolve_route("deep_review").output_tokens == 16384


def test_default_routes_use_verified_models_across_tiers():
    active = Profile(id="unverified", name="待验证配置", provider="deepseek", base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    ark = Profile(id="ark", name="火山方舟", provider="volcengine", base_url="https://ark.cn-beijing.volces.com/api/v3",
                  model="doubao-seed-2-0-pro", tier="primary", chat_verified=db.now())
    qwen = Profile(id="qwen", name="通义千问", provider="qwen", base_url="https://dashscope.aliyuncs.com/api/v1",
                   model="qwen-plus", tier="reasoning", chat_verified=db.now())
    config = settings()
    config.update(active_profile=active.id, profiles=[profile.model_dump(mode="json") for profile in (active, ark, qwen)])
    assert [resolve_route(step, config=config).profile.id for step in MODEL_STEPS] == ["ark", "ark", "ark", "qwen", "ark", "qwen"]
    config["profiles"].pop()
    for step in ("deep_plan", "deep_review"):
        with pytest.raises(ValueError, match="支持原生工具调用"):
            resolve_route(step, config=config)


def test_volcengine_tool_test_is_disabled_and_rejected(client, csrf):
    profile = Profile(id="ark", name="火山方舟", provider="volcengine", base_url="https://ark.cn-beijing.volces.com/api/v3", model="doubao-seed-2-0-pro")
    save_profile(profile, secrets.token_urlsafe())
    response = client.get("/settings")
    assert "仅支持对话与上游采集，暂不支持深研工具调用" in response.text
    tools_button, = html.fromstring(response.content).xpath("//form[input[@name='mode' and @value='test_tools']]/button")
    assert "disabled" in tools_button.attrib
    with pytest.raises(ValueError, match="火山方舟暂不支持深研工具调用"):
        enqueue_test("test_tools", profile.id)
    response = client.post("/settings/test", data={"csrf": csrf, "mode": "test_tools", "profile_id": profile.id})
    assert "火山方舟暂不支持深研工具调用" in response.text
    assert not db.query("SELECT id FROM tasks")


@pytest.mark.parametrize(("field", "label"), [("daily_cost", "每日"), ("monthly_cost", "每月")])
def test_budget_reservations_are_shared_across_routes(field, label):
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"][field] = 0.01
    write_json("config.json", config)
    task = db.execute("INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('feed','running',?,?,?,?,?)", (profile.id, "", profile.provider, profile.model, db.now()))
    Gateway(profile, task, resolve_route("prefilter")).reserve("prefilter", 0.007)
    with pytest.raises(BudgetExceeded, match=label) as error:
        Gateway(profile, task, resolve_route("score")).reserve("score", 0.007)
    assert all(value in str(error.value) for value in ("单次预计费用 ¥0.007", "窗口内已用 ¥0.007", "配置上限 ¥0.01"))
    assert db.query("SELECT route,reserved_estimate FROM usage") == [{"route": "prefilter", "reserved_estimate": 0.007}]


def test_deep_reservation_estimates_multilingual_tokens_and_reports_missing_prices():
    profile = Profile(id="glm", name="智谱", provider="zhipu", model="GLM-5.2", base_url="https://open.bigmodel.cn/api/paas/v4",
                      input_price=8, output_price=28)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["daily_cost"] = 0.10
    write_json("config.json", config)
    task = db.execute("INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('interactive','running',?,?,?,?,?)",
                      (profile.id, "", profile.provider, profile.model, db.now()))
    review = Gateway(profile, task, resolve_route("deep_review"))
    payload = {"messages": [{"role": "user", "content": "核对爱芯元智与瑞芯微的量化和吞吐测试条件。" * 50}], "max_tokens": 32768}
    assert review.request_cost(payload, "structured") > 0.90
    payload["max_tokens"] = 2048
    estimate = review.request_cost(payload, "structured")
    assert 0 < estimate < 0.10
    with pytest.raises(BudgetExceeded, match="GLM-5.2.*deep_review.*搜索单价"):
        review.reserve("search", review.request_cost({}, "search"))
    with pytest.raises(BudgetExceeded, match="GLM-5.2.*deep_review.*输出单价"):
        Gateway(profile.model_copy(update={"output_price": None}), task, review.route).reserve("structured")
    with pytest.raises(BudgetExceeded, match=r"每日总费用安全红线.*单次预计费用 ¥0.2.*配置上限 ¥0.1"):
        review.reserve("structured", 0.2)
    assert not db.query("SELECT id FROM usage")
    review.reserve("structured", estimate)
    assert db.one("SELECT reserved_estimate FROM usage")["reserved_estimate"] == estimate


@pytest.mark.parametrize(("provider", "model", "url", "searches"), [
    ("qwen", "qwen-plus", "https://dashscope.aliyuncs.com/api/v1", 1),
    ("volcengine", "doubao-seed-2-0-pro", "https://ark.cn-beijing.volces.com/api/v3", 3),
])
def test_search_generation_reserves_both_charges(provider, model, url, searches):
    profile = Profile(id=provider, name=provider, provider=provider, base_url=url, model=model,
                      input_price=2, output_price=10, search_price=0.01)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["daily_cost"] = 0.01 * searches + 0.001
    write_json("config.json", config)
    task = db.execute("INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('test_search','running',?,?,?,?,?)",
                      (profile.id, "", provider, model, db.now()))
    gateway = Gateway(profile, task)
    messages = [{"role": "user", "content": "查找 Hailo-10H 的官方产品说明"}]
    with pytest.raises(BudgetExceeded, match="每日"):
        asyncio.run(gateway.complete(messages, search=True, max_tokens=512, request_key="search-test"))
    assert db.one("SELECT kind,status FROM research_operations") == {"kind": "search_generate", "status": "blocked"}
    assert not db.query("SELECT id FROM usage")
    assert gateway.cost("search", None, None) == 0.01
    assert gateway.cost("search_generate", 400, 300, searches) == pytest.approx(0.0038 + 0.01 * searches)


@pytest.mark.parametrize(("effort", "thinking"), [("default", {}), ("disabled", {"enable_thinking": False}), ("low", {"enable_thinking": True})])
def test_qwen_route_uses_the_explicit_thinking_setting_when_present(effort, thinking):
    profile = Profile(id="qwen", name="通义千问", provider="qwen", base_url="https://dashscope.aliyuncs.com/api/v1",
                      model="qwen-plus", input_price=2, output_price=10)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["daily_cost"] = 0.001
    config["model_routes"]["prefilter"] = {"reasoning_effort": effort}
    write_json("config.json", config)
    task = db.execute("INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('feed','running',?,?,?,?,?)",
                      (profile.id, "", profile.provider, profile.model, db.now()))
    gateway = Gateway(profile, task, resolve_route("prefilter"))
    messages = [{"role": "user", "content": "概括 Hailo-10H 的产品用途"}]
    with pytest.raises(BudgetExceeded, match="每日"):
        asyncio.run(gateway.complete(messages, request_key="thinking-test"))
    parameters = {"result_format": "message", "max_tokens": 512, **thinking}
    expected = {"model": profile.model, "input": {"messages": messages}, "parameters": parameters}
    request = json.loads(db.one("SELECT inputs_json FROM research_operations")["inputs_json"])
    assert request["request_hash"] == hashlib.sha256(json.dumps(expected, ensure_ascii=False).encode()).hexdigest()


@pytest.mark.parametrize(("status", "reported_usage", "expected_cost"), [
    (401, {}, 0), (403, {}, 0), (400, {"prompt_tokens": 12, "completion_tokens": 8}, 0.000104),
    (400, {"total_tokens": 0}, 0), (503, {"total_tokens": 0}, 0),
])
def test_http_failure_reconciles_the_reservation(local_gateway, status, reported_usage, expected_cost):
    base_url, endpoints, received = local_gateway
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url=base_url,
                      input_price=2, output_price=10)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["monthly_cost"] = 0.015
    write_json("config.json", config)
    task = db.execute("INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('test_chat','running',?,?,?,?,?)",
                      (profile.id, "", profile.provider, profile.model, db.now()))
    gateway = Gateway(profile, task)
    endpoints["/reject"] = lambda request: (status, {"error": {"type": "invalid_request_error"}, "usage": reported_usage})
    endpoints["/accept"] = lambda request: (200, {"usage": {"total_tokens": 0}})
    payload = {"model": profile.model, "max_tokens": 1000}
    with pytest.raises(ResearchError, match=f"HTTP {status}"):
        asyncio.run(gateway.post("/reject", payload, "chat", "failure"))
    failed = db.one("SELECT status,input_tokens,output_tokens,estimate,reserved_estimate FROM usage WHERE status='failed'")
    assert failed == {"status": "failed", "input_tokens": reported_usage.get("prompt_tokens"),
                      "output_tokens": reported_usage.get("completion_tokens"), "estimate": pytest.approx(expected_cost),
                      "reserved_estimate": gateway.request_cost(payload, "chat")}
    assert failed["reserved_estimate"] * 2 > config["limits"]["monthly_cost"]
    ledger = db.query("SELECT status,estimated_cost FROM model_call_ledger ORDER BY id")
    retries = 2 if status == 503 else 0
    assert ledger == [{"status": "retry", "estimated_cost": 0}] * retries + [{"status": "failed", "estimated_cost": pytest.approx(expected_cost)}]
    asyncio.run(gateway.post("/accept", payload, "chat", "success"))
    assert received == ["/reject"] * (retries + 1) + ["/accept"]
    assert db.one("SELECT estimate FROM usage WHERE status='success'")["estimate"] is None
    assert db.one("SELECT estimated_cost FROM model_call_ledger WHERE status='success'")["estimated_cost"] == failed["reserved_estimate"]


@pytest.mark.parametrize(("status", "body"), [(503, {}), (200, b'{"usage":')])
def test_unknown_http_cost_keeps_reservation(local_gateway, status, body):
    base_url, endpoints, received = local_gateway
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url=base_url,
                      input_price=2, output_price=10)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"]["monthly_cost"] = 0.015
    write_json("config.json", config)
    task_id = enqueue_test("test_chat", profile.id)
    db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
    gateway = Gateway(profile, task_id)
    payload = {"model": profile.model, "max_tokens": 1000}
    endpoints["/request"] = lambda request: (status, body)
    expected_error = BudgetExceeded if status == 503 else UnknownOutcome
    with pytest.raises(expected_error):
        asyncio.run(gateway.post("/request", payload, "chat"))
    reserved = gateway.request_cost(payload, "chat")
    assert db.query("SELECT estimated_cost FROM model_call_ledger") == [{"estimated_cost": reserved}]
    assert received == ["/request"]
    with pytest.raises(BudgetExceeded, match="每月总费用"):
        gateway.reserve("chat", reserved)


def test_timezone_change_counts_existing_requests(client, csrf):
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url="https://api.deepseek.com")
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"].update(timezone="Etc/GMT+12", daily_requests=1, daily_cost=0.02)
    write_json("config.json", config)
    task_id = enqueue_test("test_chat", profile.id)
    db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
    Gateway(profile, task_id).reserve("chat", 0.01)

    response = client.post("/settings/limits", data={"csrf": csrf, "timezone": "Pacific/Kiritimati"})
    assert response.context["usage"]["requests"] == 1
    assert response.context["usage"]["ledger_cost"] == pytest.approx(0.01)
    assert client.get("/").context["usage_days"][-1]["n"] == 1
    gateway = Gateway(profile, task_id)
    assert gateway.remaining() == 0
    with pytest.raises(BudgetExceeded, match="每日请求次数上限"):
        gateway.reserve("chat", 0.001)


def test_cost_windows_use_local_day_and_month_boundaries():
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url="https://api.deepseek.com")
    save_profile(profile, secrets.token_urlsafe())
    task_id = enqueue_test("test_chat", profile.id)
    db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
    gateway = Gateway(profile, task_id)
    for hour, cost in [(15, 0.02), (16, 0.03)]:
        usage_id = gateway.reserve("chat", cost)
        created = datetime(2026, 2, 28, hour, tzinfo=timezone.utc)
        db.execute("UPDATE usage SET created_at=?,day=? WHERE id=?", (created.isoformat(), created.date().isoformat(), usage_id))
    limits = Limits(timezone="Asia/Shanghai", daily_cost=1, monthly_cost=2)
    with db.open_database() as connection:
        assert [cost for _, _, cost in cost_windows(connection, limits, "2026-03-01")] == [0.03, 0.03]
        assert [cost for _, _, cost in cost_windows(connection, limits, "2026-03-02")] == [0, 0.03]


def test_network_errors_do_not_consume_quota_and_usage_matches_cost_windows(local_gateway, client):
    base_url, endpoints, _ = local_gateway
    profile = Profile(id="deepseek", name="DeepSeek", provider="deepseek", model="deepseek-chat", base_url=base_url,
                      input_price=2, output_price=10)
    save_profile(profile, secrets.token_urlsafe())
    config = settings()
    config["limits"].update(daily_requests=2, task_requests=2, daily_cost=0.015, monthly_cost=0.02)
    write_json("config.json", config)
    task = db.execute("INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('test_chat','running',?,?,?,?,?)",
                      (profile.id, "", profile.provider, profile.model, db.now()))
    route = resolve_route("prefilter")
    payload = {"model": profile.model, "max_tokens": 1000}
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        unreachable = profile.model_copy(update={"base_url": HttpUrl(f"https://127.0.0.1:{unavailable.getsockname()[1]}")})
        disconnected = Gateway(unreachable, task, route)
        with pytest.raises(ResearchError, match="无法连接服务商"):
            asyncio.run(disconnected.post("/retry", payload, "chat", "offline"))
    assert db.query("SELECT status,attempt_count FROM model_call_ledger ORDER BY id") == [
        {"status": "network_error", "attempt_count": attempt} for attempt in range(1, 4)
    ]
    gateway = Gateway(profile, task, route)
    assert gateway.remaining() == 2
    endpoints["/accept"] = lambda request: (200, {"usage": {"prompt_tokens": 400, "completion_tokens": 20}})
    asyncio.run(gateway.post("/accept", payload, "chat", "connected"))
    assert gateway.remaining() == 1
    gateway.reserve("chat", estimate=0.01)
    assert gateway.remaining() == 0
    with pytest.raises(BudgetExceeded, match="每日请求次数上限"):
        gateway.reserve("chat", estimate=0.001)
    day = datetime.now(ZoneInfo(config["limits"]["timezone"])).date().isoformat()
    with db.open_database() as connection:
        windows = list(cost_windows(connection, Limits(**config["limits"]), day))
    summary = usage_summary()
    assert summary == {"requests": 2, "input_tokens": 400, "output_tokens": 20, "unknown": 1,
                       "estimate": pytest.approx(0.001), "ledger_cost": pytest.approx(0.011)}
    assert [spent for _, _, spent in windows] == [summary["ledger_cost"]] * 2
    assert usage_summary(by_route=True) == [{"route": "prefilter", **summary}]
    assert "含预留占用（红线口径）" in client.get("/settings").text
