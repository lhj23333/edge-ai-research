import asyncio
import fcntl
import logging
import os
import signal
from logging.handlers import RotatingFileHandler

from pydantic import ValidationError

from . import db, runtime, station, task_state
from .config import DATA, fingerprint, get_profile, mark_verified, prepare_data
from .providers import Cancelled, Gateway, ResearchError, YieldResearch
from .scheduler import tick

logger = logging.getLogger("researcher.worker")


async def perform(task):
    if task.get("session_id") and task["kind"] in {"interactive", "onboard", "question", "revise", "followup", "event_research"}:
        from .research_engine import perform as perform_research
        await perform_research(task)
        from .ingest import briefing
        briefing.compose()
    elif task["kind"] in {"archive", "local_search"}:
        from .archive import perform as perform_archive
        await perform_archive(task)
    elif task["kind"] == "industry":
        from .atlas_jobs import perform as collect_industry
        await collect_industry(task)
        from .ingest import briefing
        briefing.compose()
    elif task["kind"] == "source_discovery":
        from .ingest import discovery
        await discovery.perform(task)
    elif task["kind"] == "feed":
        from .ingest.jobs import perform as perform_feed
        await perform_feed(task)
    elif task["kind"] == "event_index":
        from .ingest.cluster import refresh_event_index
        count = await asyncio.to_thread(refresh_event_index)
        with db.transaction() as connection:
            task_state.complete(connection, task["id"], "向量索引更新完成", body=f"事件向量索引已更新，覆盖近期 {count} 件事件。")
    elif task["kind"] == "selectbench":
        from .ingest.benchmark import perform as perform_benchmark
        await perform_benchmark(task)
    elif task["kind"] == "briefing":
        from .ingest.briefing import perform as perform_briefing
        await perform_briefing(task)
    elif task["kind"] in {"test_chat", "test_search", "test_tools"}:
        await test_connection(task)
    else:
        raise ResearchError("该任务类型已停止执行")


async def test_connection(task):
    profile = get_profile(task["profile_id"])
    signature = task["profile_fingerprint"]
    if fingerprint(profile) != signature:
        raise ResearchError("排队期间模型配置发生变化，请重新创建任务")
    gateway = Gateway(profile, task["id"])
    gateway.checkpoint("正在调用本机 CLI 服务" if profile.transport == "cli" else "正在连接云端服务")
    mode = task["kind"]
    sources = []
    if mode == "test_chat":
        reply = await gateway.complete([{"role": "user", "content": "请用中文简短回复连接成功。"}], max_tokens=512)
        body = reply.text
    elif mode == "test_tools":
        from .research_models import Finish
        tool = {"type": "function", "function": {"name": "finish_research", "description": "提交工具调用测试结果", "parameters": Finish.model_json_schema()}}
        reply = await gateway.complete([{"role": "user", "content": "请调用 finish_research，reason 填写工具调用验证完成，complete 为 true，needs_input 留空。"}],
                                       tools=[tool], reasoning_effort="low", max_tokens=2048, operation="test_tools")
        calls = reply.message.get("tool_calls") or []
        if len(calls) != 1 or calls[0]["function"]["name"] != "finish_research":
            raise ResearchError("模型未返回有效的原生工具调用")
        Finish.model_validate_json(calls[0]["function"]["arguments"])
        body = "原生工具调用已通过实际请求验证。"
    else:
        query = "Python 官方文档 Python 3.10 更新"
        if profile.provider in {"qwen", "volcengine"}:
            reply = await gateway.complete([{"role": "user", "content": query + "，提供原始来源链接。"}], search=True, max_tokens=2048)
            sources = reply.sources
        else:
            sources = await gateway.search(query)
        if not sources:
            raise ResearchError("联网测试未取得来源")
        body = "已取得公开来源，验证了联网接口。"
    gateway.checkpoint()
    for source in sources:
        station.save_document(source, task["id"])
    mark_verified(profile, mode.removeprefix("test_"), db.now(), signature)
    with db.transaction() as connection:
        task_state.complete(connection, task["id"], "测试成功，已记录验证时间", body=body)


async def run_task(task):
    operation = asyncio.create_task(perform(task))
    try:
        while not operation.done():
            await asyncio.wait((operation,), timeout=0.5)
            if operation.done():
                break
            row = db.one("SELECT cancel_requested FROM tasks WHERE id=?", (task["id"],))
            if row["cancel_requested"]:
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
                raise Cancelled("任务已取消，已发出的服务商请求仍可能产生费用")
            db.execute("UPDATE tasks SET heartbeat=? WHERE id=?", (db.now(), task["id"]))
        await operation
        row = db.one("SELECT status,cancel_requested FROM tasks WHERE id=?", (task["id"],))
        if row["status"] == "running" and row["cancel_requested"]:
            raise Cancelled("任务已取消")
        if row["status"] == "running":
            raise ResearchError("任务执行结束但没有保存完成状态，请检查运行日志")
    except (YieldResearch, Cancelled) as error:
        with db.transaction() as connection:
            if isinstance(error, YieldResearch) and connection.execute(
                "UPDATE tasks SET status='queued',progress='已保存进度，等待手动研究完成后继续' WHERE id=? AND cancel_requested=0",
                (task["id"],),
            ).rowcount:
                return
            task_state.stop_task(connection, task["id"], "cancelled", str(error) or "任务已取消")
    except asyncio.CancelledError:
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        with db.transaction() as connection:
            task_state.interrupt(connection, task["id"])
        raise
    except Exception as error:
        message = str(error) if isinstance(error, (ResearchError, ValueError)) and not isinstance(error, ValidationError) else f"研究处理失败（{type(error).__name__}），结果未保存，请检查配置或运行日志"
        if isinstance(error, ValidationError):
            fields = ", ".join(".".join(str(part) for part in item["loc"]) + ":" + item["type"] for item in error.errors()[:5])
            message = "结构化研究结果未通过校验：" + fields + "；原文和实际返回内容已保留"
        if task["kind"] == "event_index":
            message = f"事件向量索引更新失败（{type(error).__name__}），人工审核记录已保存。"
        logger.error("任务 %s 执行失败，错误类型 %s", task["id"], type(error).__name__, exc_info=not isinstance(error, (ResearchError, ValueError)))
        with db.transaction() as connection:
            task_state.stop_task(connection, task["id"], "failed", message)


async def heartbeat():
    while True:
        runtime.pulse()
        await asyncio.sleep(3)


def claim_task(foreground):
    with db.transaction() as connection:
        task = connection.execute("SELECT * FROM tasks WHERE status='queued' AND cancel_requested=0 AND (priority>0)=? ORDER BY priority DESC,id LIMIT 1", (foreground,)).fetchone()
        if task:
            started = task["started_at"] or db.now()
            connection.execute("UPDATE tasks SET status='running',started_at=?,heartbeat=? WHERE id=?", (started, db.now(), task["id"]))
            return {**dict(task), "status": "running", "started_at": started}
    return None


async def loop():
    from .ingest.collectors import ensure_catalog
    ensure_catalog()
    task_state.recover()
    pulse = asyncio.create_task(heartbeat())
    stop = asyncio.Event()
    running = {True: None, False: None}
    event_loop = asyncio.get_running_loop()
    for event in (signal.SIGTERM, signal.SIGINT):
        event_loop.add_signal_handler(event, stop.set)
    try:
        while not stop.is_set():
            if pulse.done():
                await pulse
            tick()
            for lane, operation in running.items():
                if operation and operation.done():
                    await operation
                    running[lane] = None
            for lane, operation in running.items():
                if operation is None and (lane or running[True] is None):
                    task = claim_task(lane)
                    if task:
                        running[lane] = asyncio.create_task(run_task(task))
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
    except asyncio.CancelledError:
        pass
    finally:
        active = [operation for operation in running.values() if operation is not None]
        for operation in active:
            operation.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        pulse.cancel()
        await asyncio.gather(pulse, return_exceptions=True)
        db.execute("DELETE FROM runtime WHERE name IN ('worker_heartbeat','worker_build')")


def main():
    os.umask(0o077)
    prepare_data()
    handler = RotatingFileHandler(DATA / "worker.log", maxBytes=1_000_000, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    with (DATA / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("当前数据目录已有 worker 正在运行") from None
        db.initialize()
        logger.info("后台研究服务启动")
        asyncio.run(loop())
        logger.info("后台研究服务停止")


if __name__ == "__main__":
    main()
