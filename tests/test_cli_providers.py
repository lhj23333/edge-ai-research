import asyncio
import json
import os
import secrets
import stat
import sys
from pathlib import Path

import pytest
from lxml import html

from researcher import db
from researcher.cli_providers import (
    AGY_ARG_LIMIT_BYTES,
    CliTransientError,
    CliUnavailableError,
    _build_command,
    _parse_codebuddy_output,
    detect_cli,
    extract_json_text,
    resolve_cli_binary,
    run_cli_prompt,
)
from researcher.config import (
    MODEL_STEPS,
    ROOT,
    Profile,
    active_cli_profile,
    fingerprint,
    resolve_route,
    save_profile,
    settings,
    write_json,
)
from researcher.providers import Gateway, ResearchError
from researcher.service import enqueue_test
from researcher.worker import perform


def _make_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _write_codex_fixture(tmp_path: Path, *, sleep_seconds: float = 0.0, auth_error: bool = False) -> Path:
    body = f"""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if "--version" in args:
    print("codex-cli 0.177.1-test")
    sys.exit(0)
if {auth_error!r}:
    print("Error: not logged in", file=sys.stderr)
    sys.exit(1)
if {sleep_seconds!r} > 0:
    time.sleep({sleep_seconds!r})

out_file = None
if "-o" in args:
    out_file = Path(args[args.index("-o") + 1])
schema_file = None
if "--output-schema" in args:
    schema_file = Path(args[args.index("--output-schema") + 1])
prompt = sys.stdin.read()
is_search = "--search" in args
cwd = os.getcwd()

if is_search:
    payload = {{
        "results": [
            {{
                "title": "Hailo-10H Official Product Page",
                "url": "https://hailo.ai/products/ai-accelerators/hailo-10h/",
                "content": "Hailo-10H 边缘推理加速器支持 40 TOPS INT4 算力，面向端侧生成式 AI。",
                "published_at": "2026-01-15",
            }},
            {{
                "title": "Invalid URL Should Be Skipped",
                "url": "ftp://invalid.example.com/file",
                "content": "bad scheme",
                "published_at": None,
            }},
        ]
    }}
    text = json.dumps(payload, ensure_ascii=False)
elif "finish_research" in prompt and "提交工具调用测试结果" in prompt:
    text = json.dumps({{"reason": "工具调用验证完成", "complete": True, "needs_input": ""}}, ensure_ascii=False)
elif "<available_tools>" in prompt:
    text = json.dumps({{
        "thought": "先检索本地知识库并准备结束",
        "final_message": "",
        "tool_calls": [
            {{"name": "search_knowledge", "arguments_json": json.dumps({{"query": "Hailo-10H 算力", "include_history": False}}, ensure_ascii=False)}}
        ],
    }}, ensure_ascii=False)
elif "<output_protocol>" in prompt and schema_file is not None:
    text = json.dumps({{"keep": True, "reason": "与端侧 AI 加速器相关"}}, ensure_ascii=False)
else:
    text = f"连接成功|cwd={{cwd}}|len={{len(prompt)}}"

if out_file is not None:
    out_file.write_text(text, encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": "t-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"id": "i-1", "type": "agent_message", "text": text, "phase": "final_answer"}}}}, ensure_ascii=False))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 320, "output_tokens": 64}}}}))
"""
    return _make_executable(tmp_path / "codex", body)


def _write_agy_fixture(tmp_path: Path) -> Path:
    body = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if "--version" in args:
    print("1.5.29-test")
    sys.exit(0)
prompt = args[args.index("-p") + 1] if "-p" in args else ""
if "prompt.txt" in prompt and Path("prompt.txt").exists():
    prompt = Path("prompt.txt").read_text(encoding="utf-8")
if "<search_query>" in prompt:
    resp = json.dumps({
        "results": [
            {
                "title": "Python 3.12 Documentation",
                "url": "https://docs.python.org/3.12/",
                "content": "Official Python 3.12 documentation.",
                "published_at": "2025-04-01",
            }
        ]
    }, ensure_ascii=False)
elif "finish_research" in prompt and "提交工具调用测试结果" in prompt:
    resp = json.dumps({"reason": "工具调用验证完成", "complete": True, "needs_input": ""}, ensure_ascii=False)
else:
    resp = f"agy连接成功|len={len(prompt)}"
print(json.dumps({
    "conversation_id": "c-1",
    "status": "SUCCESS",
    "response": resp,
    "usage": {"input_tokens": 210, "output_tokens": 42},
}, ensure_ascii=False))
"""
    return _make_executable(tmp_path / "agy", body)


def _write_codebuddy_fixture(tmp_path: Path) -> Path:
    body = """
import json, sys

args = sys.argv[1:]
if "--version" in args:
    print("2.191.0-test")
    sys.exit(0)
prompt = sys.stdin.read()
if "<search_query>" in prompt:
    resp = json.dumps({
        "results": [
            {
                "title": "CodeBuddy Web Result",
                "url": "https://example.org/edge-npu",
                "content": "Edge NPU benchmark report.",
                "published_at": "2026-02-01",
            }
        ]
    }, ensure_ascii=False)
elif "finish_research" in prompt and "提交工具调用测试结果" in prompt:
    resp = json.dumps({"reason": "工具调用验证完成", "complete": True, "needs_input": ""}, ensure_ascii=False)
else:
    resp = "codebuddy连接成功"
envelope = [
    {"type": "message", "role": "assistant", "content": resp},
    {"type": "result", "subtype": "success", "is_error": False, "result": resp, "usage": {"input_tokens": 180, "output_tokens": 35}},
]
print(json.dumps(envelope, ensure_ascii=False))
"""
    return _make_executable(tmp_path / "codebuddy", body)


def test_single_cli_profile_unifies_all_routes_and_restores_api_on_switch(tmp_path):
    codex_bin = _write_codex_fixture(tmp_path)
    api_eco = Profile(id="api_eco", name="千问廉价", provider="qwen", base_url="https://dashscope.aliyuncs.com/api/v1", model="qwen-turbo", tier="economy", chat_verified=db.now())
    api_pri = Profile(id="api_pri", name="智谱主力", provider="zhipu", base_url="https://open.bigmodel.cn/api/paas/v4", model="glm-5", tier="primary", chat_verified=db.now())
    cli_codex = Profile(id="codex_cli", name="Codex 本地", provider="cli_codex", cli_path=str(codex_bin), chat_verified=db.now())
    save_profile(api_eco, secrets.token_urlsafe())
    save_profile(api_pri, secrets.token_urlsafe())
    save_profile(cli_codex)

    # 先处于 API 模式，验证正常分层路由且不混入 CLI。
    config = settings()
    config["active_profile"] = api_pri.id
    config["model_routes"]["score"] = {"enabled": True, "profile_id": api_eco.id, "reasoning_effort": "high", "output_tokens": 1024}
    write_json("config.json", config)
    assert active_cli_profile() is None
    assert resolve_route("score").profile.id == api_eco.id
    assert resolve_route("deep_plan").profile.id == api_pri.id

    # 激活单 CLI 后，全部槽位统一走该 CLI 入口，同时保留槽位思考强度和输出上限。
    config["active_profile"] = cli_codex.id
    write_json("config.json", config)
    assert active_cli_profile().id == cli_codex.id
    assert [resolve_route(step).profile.id for step in MODEL_STEPS] == [cli_codex.id] * len(MODEL_STEPS)
    assert resolve_route("score").reasoning_effort == "high"
    assert resolve_route("score").output_tokens == 1024

    # 切回 API 后恢复原有 API 槽位路由。
    config["active_profile"] = api_pri.id
    write_json("config.json", config)
    assert resolve_route("score").profile.id == api_eco.id
    assert resolve_route("deep_plan").profile.id == api_pri.id


@pytest.mark.parametrize(("provider", "factory"), [
    ("cli_codex", _write_codex_fixture),
    ("cli_antigravity", _write_agy_fixture),
    ("cli_codebuddy", _write_codebuddy_fixture),
])
def test_all_three_cli_adapters_pass_chat_search_and_tools_verification(tmp_path, provider, factory):
    binary = factory(tmp_path)
    info = detect_cli(provider, str(binary), use_cache=False)
    assert info["available"] is True and info["path"] == str(binary)

    profile = Profile(id=provider, name=f"测试-{provider}", provider=provider, cli_path=str(binary))
    save_profile(profile)
    for mode in ("test_chat", "test_search", "test_tools"):
        task_id = enqueue_test(mode, profile.id)
        task = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
        asyncio.run(perform({**task, "status": "running"}))
        finished = db.one("SELECT status,result_text,error FROM tasks WHERE id=?", (task_id,))
        assert finished["status"] == "success", finished

    reloaded = Profile(**next(p for p in settings()["profiles"] if p["id"] == profile.id))
    assert reloaded.chat_verified and reloaded.search_verified and reloaded.tools_verified
    # 确认 CLI 真实 token 用量已记录到 usage 表。
    usage_rows = db.query("SELECT input_tokens,output_tokens,status FROM usage WHERE profile_id=?", (profile.id,))
    assert len(usage_rows) == 3
    assert all(row["status"] == "success" and row["input_tokens"] > 0 and row["output_tokens"] > 0 for row in usage_rows)


def test_cli_multi_tool_bridging_large_prompt_sandbox_and_cost_redline(tmp_path):
    codex_bin = _write_codex_fixture(tmp_path)
    agy_bin = _write_agy_fixture(tmp_path)
    codex_profile = Profile(id="codex_plan", name="Codex", provider="cli_codex", cli_path=str(codex_bin))
    agy_profile = Profile(id="agy_big", name="Agy", provider="cli_antigravity", cli_path=str(agy_bin))
    save_profile(codex_profile)
    save_profile(agy_profile)

    # 开启全局费用红线，确认订阅制 CLI 不因缺少单价而被 pricing_unavailable 阻断。
    config = settings()
    config["limits"]["daily_cost"] = 0.01
    write_json("config.json", config)

    task_id = db.execute(
        "INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('interactive','running',?,?,?,?,?)",
        (codex_profile.id, fingerprint(codex_profile), codex_profile.provider, codex_profile.model, db.now()),
    )
    gw = Gateway(codex_profile, task_id, resolve_route("deep_plan"))

    # 1. 多工具桥接（deep_plan）还原标准 tool_calls。
    tools = [
        {"type": "function", "function": {"name": "search_knowledge", "description": "本地检索", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}},
        {"type": "function", "function": {"name": "finish_research", "description": "结束", "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}}}},
    ]
    reply = asyncio.run(gw.complete([{"role": "user", "content": "研究 Hailo-10H"}], tools=tools, request_key="plan:0", operation="plan"))
    calls = reply.message.get("tool_calls") or []
    assert len(calls) == 1 and calls[0]["function"]["name"] == "search_knowledge"
    assert json.loads(calls[0]["function"]["arguments"])["query"] == "Hailo-10H 算力"

    # 2. 超大 Prompt（> 180KB）经 stdin 传递与空沙箱目录隔离（cwd 使用独立的系统临时目录）。
    huge = "端侧推理测试数据 " * 15000
    huge_reply = asyncio.run(gw.complete([{"role": "user", "content": huge}], request_key="huge:0"))
    assert "连接成功" in huge_reply.text
    sandbox_cwd = Path(huge_reply.text.split("|cwd=")[1].split("|")[0])
    assert not sandbox_cwd.resolve().is_relative_to(ROOT.resolve())
    assert sandbox_cwd.parent.stat().st_mode & 0o077 == 0
    assert not sandbox_cwd.is_relative_to(db.DATA)
    assert not sandbox_cwd.exists()

    # 3. Antigravity 超大 Prompt 自动走临时目录 prompt.txt，避免 ARG_MAX 限制。
    agy_gw = Gateway(agy_profile, task_id)
    agy_reply = asyncio.run(agy_gw.complete([{"role": "user", "content": huge}], request_key="agy:huge"))
    assert "agy连接成功" in agy_reply.text

    # 4. 联网搜索自动过滤非法协议 URL 并返回有效来源。
    sources = asyncio.run(gw.search_uncached("Hailo-10H", request_key="search:1", max_results=6))
    assert len(sources) == 1
    assert sources[0].url == "https://hailo.ai/products/ai-accelerators/hailo-10h/"


def test_cli_auth_error_cancellation_and_path_security(tmp_path):
    # 白名单之外的可执行文件名必须被拒绝。
    bad_bin = _make_executable(tmp_path / "sh", "exit 0\n")
    with pytest.raises(CliUnavailableError, match="可执行文件名"):
        resolve_cli_binary("cli_codex", str(bad_bin))

    # 未登录错误被明确分类为 ResearchError 且不无限重试。
    auth_bin = _write_codex_fixture(tmp_path, auth_error=True)
    auth_profile = Profile(id="codex_auth", name="Codex", provider="cli_codex", cli_path=str(auth_bin))
    save_profile(auth_profile)
    task_id = db.execute(
        "INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('test_chat','running',?,?,?,?,?)",
        (auth_profile.id, fingerprint(auth_profile), auth_profile.provider, auth_profile.model, db.now()),
    )
    gw = Gateway(auth_profile, task_id)
    with pytest.raises(ResearchError, match="尚未登录"):
        asyncio.run(gw.complete([{"role": "user", "content": "hi"}], request_key="auth:0"))

    # 取消任务时进程组被即时终止回收，不遗留后台进程。
    pid_file = tmp_path / "child.pid"
    slow_bin = _make_executable(
        tmp_path / "agy",
        f"import os, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        f"time.sleep(60)\n",
    )
    slow_profile = Profile(id="agy_slow", name="AgySlow", provider="cli_antigravity", cli_path=str(slow_bin))
    save_profile(slow_profile)
    slow_gw = Gateway(slow_profile, task_id)

    async def cancel_midflight():
        task = asyncio.create_task(slow_gw.complete([{"role": "user", "content": "hi"}], request_key="cancel:0"))
        for _ in range(40):
            if pid_file.exists():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_midflight())
    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild_pid, 0)


def test_settings_web_form_saves_and_activates_cli_profile(client, csrf, tmp_path):
    codex_bin = _write_codex_fixture(tmp_path)
    catalog_resp = client.get("/api/cli/catalog")
    assert catalog_resp.status_code == 200
    payload = catalog_resp.json()
    assert set(payload["catalogs"]) == {"cli_codex", "cli_antigravity", "cli_codebuddy"}
    assert "xhigh" in payload["effort_labels"]

    response = client.post(
        "/settings/cli",
        data={
            "csrf": csrf,
            "provider": "cli_codex",
            "cli_path": str(codex_bin),
            "model": "gpt-6.2-sol",
            "reasoning_effort": "xhigh",
            "activate": "yes",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    saved = settings()["profiles"][0]
    assert saved["transport"] == "cli"
    assert saved["base_url"] is None
    assert saved["model"] == "gpt-6.2-sol"
    assert saved["reasoning_effort"] == "xhigh"
    assert saved["cli_path"] == str(codex_bin)
    assert settings()["active_profile"] == saved["id"]
    assert all(resolve_route(step).reasoning_effort == "xhigh" for step in MODEL_STEPS)

    page = client.get("/settings")
    document = html.fromstring(page.content)
    workbench = json.loads(document.get_element_by_id("cli-workbench-data").text)
    assert workbench["active_profile_id"] == saved["id"]
    assert document.xpath("//*[@data-cli-refresh]")
    providers = document.xpath("//form[@action='/settings/profiles']//select[@name='provider']/option/@value")
    assert providers and not set(providers).intersection(payload["catalogs"])


def test_cli_extracts_structured_responses():
    assert json.loads(extract_json_text('前置说明\n```json\n{"a": 1}\n```\n后记')) == {"a": 1}
    dsml_raw = '<｜DSML｜ calls>\n<｜DSML｜ invoke name="StructuredOutput">\n<｜DSML｜ parameter name="keep" string="false">false</｜DSML｜ parameter>\n<｜DSML｜ parameter name="reason" string="true">无有效摘要</｜DSML｜ parameter>\n</｜DSML｜ invoke>\n</｜DSML｜ calls>'
    assert json.loads(extract_json_text(dsml_raw)) == {"keep": False, "reason": "无有效摘要"}
    assert json.loads(extract_json_text('{"a": 1, "b": [2, 3,],}')) == {"a": 1, "b": [2, 3]}


def test_antigravity_command_never_uses_auto_or_skip_permissions(tmp_path):
    agy_bin = _write_agy_fixture(tmp_path)
    profile = Profile(id="agy_safe", name="Agy", provider="cli_antigravity", cli_path=str(agy_bin))
    for search, prompt in [(True, "Hailo-10H"), (False, "x" * (AGY_ARG_LIMIT_BYTES + 1024))]:
        cmd, _, _ = _build_command(profile, str(agy_bin), prompt, tmp_path, search=search)
        assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "plan"
        assert "auto" not in cmd
        assert "--dangerously-skip-permissions" not in cmd


def test_codebuddy_is_error_raises_or_avoids_returning_error_as_text():
    # 即使前置存在 assistant 消息，is_error=true 的限流/普通错误也必须抛出异常而非当作模型正文返回。
    rate_limit_envelope = json.dumps([
        {"type": "message", "role": "assistant", "content": "准备检索..."},
        {"type": "result", "is_error": True, "result": "Error: 429 rate limit exceeded"},
    ])
    with pytest.raises(CliTransientError):
        _parse_codebuddy_output(rate_limit_envelope)

    generic_err_envelope = json.dumps([
        {"type": "message", "role": "assistant", "content": "正在分析..."},
        {"type": "result", "is_error": True, "result": "Internal execution failure"},
    ])
    with pytest.raises(CliUnavailableError):
        _parse_codebuddy_output(generic_err_envelope)

    # 联网检索已采集 raw_sources 后若触达 max_turns，保留 sources 且不把错误字符串当作正文。
    partial_search_envelope = json.dumps([
        {"type": "tool_result", "content": {"url": "https://hailo.ai/products/", "title": "Hailo"}},
        {"type": "result", "is_error": True, "result": "Reached max turns", "structured_output": {"error": "incomplete"}},
    ])
    with pytest.raises(CliUnavailableError):
        _parse_codebuddy_output(partial_search_envelope)
    parsed = _parse_codebuddy_output(partial_search_envelope, search=True)
    assert parsed.raw_sources and parsed.text == ""


def test_settings_custom_cli_path_discovery_and_script_escape(client, csrf, tmp_path, monkeypatch):
    custom_dir = tmp_path / "isolated_bin"
    custom_dir.mkdir()
    codex_bin = _write_codex_fixture(custom_dir)
    monkeypatch.setenv("PATH", str(tmp_path / "empty_path"))

    xss_model = "gpt-5</script><img src=x onerror=alert(1)>"
    resp = client.post(
        "/settings/cli",
        data={
            "csrf": csrf,
            "provider": "cli_codex",
            "cli_path": str(codex_bin),
            "model": xss_model,
            "reasoning_effort": "high",
            "activate": "yes",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    # 末尾的旧配置不能覆盖当前激活的自定义路径。
    save_profile(Profile(id="inactive", name="历史配置", provider="cli_codex", cli_path=str(tmp_path / "missing" / "codex")))
    initial = html.fromstring(client.get("/settings").content)
    data = json.loads(initial.get_element_by_id("cli-workbench-data").text)
    assert data["catalogs"]["cli_codex"]["pending"] is True
    assert data["profiles"]["cli_codex"]["cli_path"] == str(codex_bin)

    catalog_resp = client.get("/api/cli/catalog?refresh=1")
    assert catalog_resp.status_code == 200
    codex_cat = catalog_resp.json()["catalogs"]["cli_codex"]
    assert codex_cat["available"] is True
    assert codex_cat["path"] == str(codex_bin)

    page = client.get("/settings")
    assert page.status_code == 200
    assert "</script><img" not in page.text
    embedded = json.loads(html.fromstring(page.content).get_element_by_id("cli-workbench-data").text)
    assert embedded["profiles"]["cli_codex"]["model"] == xss_model
    assert embedded["catalogs"]["cli_codex"]["available"] is True


def test_execute_cli_oserror_marks_usage_and_operation_failed(tmp_path):
    codex_bin = _write_codex_fixture(tmp_path)
    profile = Profile(id="codex_oserr", name="Codex", provider="cli_codex", cli_path=str(codex_bin))
    save_profile(profile)
    task_id = db.execute(
        "INSERT INTO tasks(kind,status,profile_id,profile_fingerprint,provider,model,created_at) VALUES('interactive','running',?,?,?,?,?)",
        (profile.id, fingerprint(profile), profile.provider, profile.model, db.now()),
    )
    gw = Gateway(profile, task_id)

    async def failing_invoker(_timeout):
        raise OSError("Argument list too long")

    with pytest.raises(ResearchError, match="进程启动失败"):
        asyncio.run(gw.execute_cli("cli://cli_codex/complete", {"messages": []}, "chat", "oserr:0", failing_invoker))

    assert db.one("SELECT status FROM usage WHERE task_id=?", (task_id,))["status"] == "failed"
    assert db.one("SELECT status FROM research_operations WHERE task_id=? AND operation_key=?", (task_id, "oserr:0"))["status"] == "failed"


def test_run_cli_prompt_offloads_build_command_off_event_loop(tmp_path, monkeypatch):
    import threading
    from researcher import cli_providers

    codex_bin = _write_codex_fixture(tmp_path)
    profile = Profile(id="codex_async", name="Codex", provider="cli_codex", cli_path=str(codex_bin))
    orig_build = cli_providers._build_command

    event_loop_thread = threading.get_ident()
    build_threads = []

    def record_build_thread(*args, **kwargs):
        build_threads.append(threading.get_ident())
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(cli_providers, "_build_command", record_build_thread)
    result = asyncio.run(run_cli_prompt(profile, "hello", timeout=15.0))
    assert "连接成功" in result.text
    assert build_threads and event_loop_thread not in build_threads
