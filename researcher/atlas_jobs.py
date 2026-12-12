import asyncio
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

from . import atlas, continuity, db, knowledge, station
from .config import fingerprint, resolve_route, settings
from .industry import prompt
from .providers import Gateway, ResearchError, structured_json, yield_to_manual

EXTRACT = prompt("industry_extract")
VERIFY = prompt("industry_verify")
RULES = continuity.digest([EXTRACT, VERIFY, atlas.CATALOG])
CURRENT = """SELECT d.url,d.title,v.extent FROM documents d JOIN document_versions v ON v.document_id=d.id
    WHERE v.id=? AND d.content_hash=v.content_hash AND (v.extent LIKE '%原文%' OR v.extent LIKE '%网页内容%')
    AND NOT EXISTS (SELECT 1 FROM document_task_links l JOIN tasks t ON l.task_id=t.id
        WHERE l.recorded_version_id=v.id AND json_array_length(t.job_json,'$.selected_note_ids')>0)"""


def queue_version(c, version):
    if not c.execute(CURRENT, (version,)).fetchone():
        raise ValueError("需要当前版本的公开正文")
    c.execute("DELETE FROM industry_queue WHERE version_id=? AND rules!=?", (version, RULES))
    c.execute(
        "INSERT OR IGNORE INTO industry_queue(version_id,rules,status) VALUES(?,?,'ready')", (version, RULES)
    )


class Batch(BaseModel):
    facts: list[dict] = Field(max_length=32)
    gaps: list[str] = Field(default_factory=list, max_length=3)


class Check(BaseModel):
    index: int
    supported: bool = Field(strict=True)
    grade: Literal["厂商宣称", "客户确认", "合作方确认", "独立实测", "媒体转述", "待核实"]
    reason: str = Field(min_length=1)


class Checks(BaseModel):
    checks: list[Check]


def enqueue(*, version=None, source=None, question="", automatic=False):
    if sum(map(bool, (version, source, question.strip()))) != 1:
        raise ValueError("请指定一份资料或一个研究问题")
    route = resolve_route("deep_write")
    if not route.profile.chat_verified:
        raise ValueError("请先验证模型连接")
    job = station.encode({"version": version, "source": source, "question": question, "rules": RULES})
    with db.transaction() as c:
        existing = c.execute(
            "SELECT id FROM tasks WHERE kind='industry' AND job_json=? AND status IN ('queued','running')", (job,)
        ).fetchone()
        if existing:
            return existing[0]
        task = c.execute(
            """INSERT INTO tasks(kind,prompt,profile_id,profile_fingerprint,provider,model,created_at,job_json,automatic,priority,request_limit)
            VALUES('industry',?,?,?,?,?,?,?,?,?,?)""",
            (
                question or "产业资料归档与事实核验",
                route.profile.id,
                fingerprint(route.profile),
                route.profile.provider,
                route.profile.model,
                db.now(),
                job,
                int(automatic),
                -15 if automatic else 2,
                settings()["research"]["ingest_requests"],
            ),
        ).lastrowid
        if version:
            queue_version(c, version)
            c.execute(
                """UPDATE industry_queue SET task_id=?,status='ready' WHERE version_id=? AND rules=?
                AND status!='done'""",
                (task, version, RULES),
            )
        return task


async def request(gateway, key, instructions, payload, model):
    result = await gateway.complete(
        [{"role": "system", "content": instructions}, {"role": "user", "content": station.encode(payload)}],
        structured=True,
        request_key=key,
    )
    with gateway.validate_result(key):
        return model.model_validate(structured_json(result.text))


async def extract(task, version, gateway):
    with db.transaction() as c:
        queue_version(c, version)
        meta = dict(c.execute(CURRENT, (version,)).fetchone())
    catalog = atlas.catalog()
    state = db.one("SELECT * FROM industry_queue WHERE version_id=? AND rules=?", (version, RULES))
    if state["status"] == "done":
        return 0
    db.execute("UPDATE industry_queue SET task_id=? WHERE version_id=? AND rules=?", (task["id"], version, RULES))
    if not db.one("SELECT 1 FROM document_chunks WHERE version_id=?", (version,)):
        await asyncio.to_thread(knowledge.ensure_index, False, [version])
    count = 0
    start = state["next_position"]
    while True:
        rows = db.query(
            "SELECT id,position,content FROM document_chunks WHERE version_id=? AND position>=? ORDER BY position LIMIT 8",
            (version, start),
        )
        if not rows:
            if not start:
                raise ResearchError("原文没有有效片段")
            db.execute("UPDATE industry_queue SET status='done' WHERE version_id=? AND rules=?", (version, RULES))
            return count
        if task["automatic"]:
            yield_to_manual()
        gateway.checkpoint(f"提取行业事实 · {meta['title'][:70]} · 片段 {start + 1}")
        key = f"industry:{version}:{start}"
        payload = {**meta, "chunks": [{**row, "content": atlas.visible_text(row["content"])} for row in rows]}
        batch = await request(gateway, key, EXTRACT, {**payload, "taxonomy": catalog}, Batch)
        candidates, errors = [], []
        chunks = {row["id"]: row for row in rows}
        for raw in batch.facts:
            try:
                item = atlas.Assertion.model_validate(raw)
                atlas.validate(item, chunks.get(item.chunk_id), catalog["terms"])
            except ValueError as error:
                errors.append({"item": raw, "reason": str(error)[:400]})
            else:
                candidates.append(item)
        checks = {}
        if candidates:
            data = [
                {"index": i, **item.model_dump(mode="json", exclude_defaults=True)}
                for i, item in enumerate(candidates)
            ]
            checked = await request(gateway, key + ":check", VERIFY, {**payload, "facts": data}, Checks)
            checks = {row.index: row for row in checked.checks}
            if set(checks) != set(range(len(data))) or len(checked.checks) != len(data):
                raise ResearchError("逐项核验返回的序号不完整")
        gateway.checkpoint()
        start = rows[-1]["position"] + 1
        with db.transaction() as c:
            if not c.execute(CURRENT, (version,)).fetchone():
                raise ValueError("资料已更新或不再公开")
            for i, item in enumerate(candidates):
                check = checks[i]
                c.execute("SAVEPOINT assertion")
                try:
                    atlas.save(
                        c,
                        item,
                        task_id=task["id"],
                        grade=check.grade,
                        reason=check.reason,
                        supported=check.supported and check.grade != "待核实",
                    )
                except ValueError as error:
                    c.execute("ROLLBACK TO assertion")
                    errors.append({"item": item.model_dump(mode="json"), "reason": str(error)})
                else:
                    count += 1
                c.execute("RELEASE assertion")
            for err in errors:
                c.execute(
                    "INSERT INTO fact_revisions(action,snapshot,created_at) VALUES('提取异常',?,?)",
                    (station.encode({**err, "version": version}), db.now()),
                )
            for gap in batch.gaps:
                if gap.strip():
                    c.execute(
                        """INSERT OR IGNORE INTO research_gaps(identity_key,question,reason,completion,priority,
                        origin_task_id,next_check_at,created_at,updated_at) VALUES(?,?,?,?,3,?,?,?,?)""",
                        (
                            continuity.digest(gap),
                            gap,
                            meta["url"],
                            "取得可核对的一手原文",
                            task["id"],
                            db.now(),
                            db.now(),
                            db.now(),
                        ),
                    )
            c.execute(
                "UPDATE industry_queue SET next_position=?,reason=? WHERE version_id=? AND rules=?",
                (start, f"本批 {len(candidates)} 项，异常 {len(errors)} 项", version, RULES),
            )


async def perform(task):
    job = station.decode(task["job_json"])
    route = resolve_route("deep_write")
    if task["profile_fingerprint"] != fingerprint(route.profile) or job["rules"] != RULES:
        raise ValueError("模型配置或提取规则已变化，请重新提交任务")
    gateway = Gateway(route.profile, task["id"], route)
    versions = []
    if job["version"]:
        with db.transaction() as c:
            document = c.execute(
                "SELECT document_id FROM document_versions WHERE id=?", (job["version"],)
            ).fetchone()
            station.link_document(c, document[0], task["id"], job["version"])
        versions.append(job["version"])
    elif job["source"]:
        source = db.one("SELECT * FROM industry_sources WHERE id=?", (job["source"],))
        result = await knowledge.fetch(source["url"], task["id"], force=True)
        following = datetime.now(timezone.utc) + timedelta(days=source["interval_days"])
        db.execute(
            "UPDATE industry_sources SET last_check=?,version_id=?,next_check=?,message=? WHERE id=?",
            (db.now(), result["version_id"], following.isoformat(), result["change_type"], source["id"]),
        )
        versions.append(result["version_id"])
    else:
        sources = await gateway.search(
            job["question"] + " 官方产品手册 兼容清单 客户公告", request_key="industry:search", max_results=3
        )
        for source in sources:
            result = await knowledge.fetch(source.url, task["id"])
            with db.transaction() as c:
                queue_version(c, result["version_id"])
            versions.append(result["version_id"])
        if not versions:
            raise ResearchError("没有取得一手资料")
    total = 0
    for version in dict.fromkeys(versions):
        total += await extract(task, version, gateway)
    db.execute(
        """UPDATE tasks SET status='success',progress='核验完成',result_text=?,finished_at=?
                  WHERE id=? AND cancel_requested=0""",
        (f"检查 {len(versions)} 份资料，处理 {total} 条事实", db.now(), task["id"]),
    )


def schedule(enabled):
    if not enabled or db.one("SELECT id FROM tasks WHERE status IN ('running','queued') LIMIT 1"):
        return
    config = settings()
    if not config["profiles"] or not config["research"]["automatic_daily_requests"]:
        return
    from zoneinfo import ZoneInfo

    from .config import Limits
    from .providers import cost_windows, usage_counts, usage_day_bounds

    limits = Limits(**config["limits"])
    zone = ZoneInfo(limits.timezone)
    today = datetime.now(zone).date()
    with db.open_database() as c:
        used, automatic = usage_counts(c, usage_day_bounds(today, zone))
        if min(limits.daily_requests - used, config["research"]["automatic_daily_requests"] - automatic) < 2:
            return
        if any(spent >= limit for _, limit, spent in cost_windows(c, limits, today.isoformat())):
            return
    with db.transaction() as c:
        c.execute("""DELETE FROM industry_queue WHERE version_id IN (SELECT v.id FROM document_versions v
            JOIN documents d ON d.id=v.document_id WHERE v.content_hash!=d.content_hash)
            OR EXISTS(SELECT 1 FROM document_task_links l JOIN tasks t ON l.task_id=t.id
            WHERE l.recorded_version_id=industry_queue.version_id AND json_array_length(t.job_json,'$.selected_note_ids')>0)""")
        c.execute(
            """UPDATE industry_queue SET status='history',task_id=NULL WHERE rules!=? AND rules!='initial'
                     AND status!='history'""",
            (RULES,),
        )
    row = db.one(
        """SELECT q.version_id FROM industry_queue q JOIN document_versions v ON q.version_id=v.id
        JOIN documents d ON v.document_id=d.id WHERE d.content_hash=v.content_hash
        AND q.status='ready' AND q.task_id IS NULL AND q.rules=? ORDER BY q.version_id DESC LIMIT 1""",
        (RULES,),
    )
    if row:
        return enqueue(version=row["version_id"], automatic=True)
    source = db.one(
        "SELECT id FROM industry_sources WHERE enabled AND coalesce(next_check,'')<=? ORDER BY next_check,id LIMIT 1",
        (db.now(),),
    )
    if source:
        return enqueue(source=source["id"], automatic=True)
    gap = db.one("""SELECT g.id,g.question FROM research_gaps g WHERE status='open' AND automatic_allowed=0
        AND EXISTS (SELECT 1 FROM tasks WHERE id=g.origin_task_id AND kind='industry')
        AND reason LIKE 'http%' AND attempts=0 AND (EXISTS (
        SELECT 1 FROM entities e WHERE e.followed AND e.state='active' AND instr(lower(g.question),lower(e.name))) OR EXISTS (
        SELECT 1 FROM topics t WHERE research_state='active' AND instr(g.question,t.title)))
        ORDER BY priority DESC,id LIMIT 1""")
    if gap:
        task = enqueue(question=gap["question"], automatic=True)
        db.execute("UPDATE research_gaps SET attempts=attempts+1,task_id=? WHERE id=?", (task, gap["id"]))
        return task
    history = db.one(
        """SELECT version_id FROM industry_queue WHERE status='history' ORDER BY version_id DESC LIMIT 1"""
    )
    if history:
        return enqueue(version=history["version_id"], automatic=True)


def finish_job(task):
    job = station.decode(task["job_json"])
    row = db.one("SELECT status,error FROM tasks WHERE id=?", (task["id"],))
    if row["status"] not in {"interrupted", "cancelled", "failed"}:
        return
    with db.transaction() as c:
        c.execute(
            "UPDATE industry_queue SET status='failed',reason=? WHERE task_id=? AND status!='done'",
            (row["error"] or row["status"], task["id"]),
        )
        if job["source"]:
            retry = datetime.now(timezone.utc) + timedelta(hours=6)
            c.execute(
                "UPDATE industry_sources SET next_check=?,message=? WHERE id=?",
                (retry.isoformat(), row["error"] or row["status"], job["source"]),
            )
