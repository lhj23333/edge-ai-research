import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field
from pypdf.errors import PdfReadError

from . import atlas, continuity, db, knowledge, station, task_state
from .config import resolve_route, routes_fingerprint, settings
from .industry import prompt
from .providers import (
    BudgetExceeded,
    Cancelled,
    Gateway,
    ResearchError,
    UnknownOutcome,
    structured_json,
    yield_to_manual,
)

EXTRACT = prompt("industry_extract")
VERIFY = prompt("industry_verify")
RULES = continuity.digest([EXTRACT, VERIFY, atlas.CATALOG])
SPECS = prompt("industry_specs")
VERIFY_SPECS = VERIFY + """
逐项按 lines 和 context 中的标题、型号、表头和列顺序核查引文归属与参数值。
必须有明确的原文支持，不依据目录推断。区分不同品牌、形态、版本、整机和组件，空列不能沿用邻列。
核对接口选择、容量、典型值和适用范围。引文所在行可结合前文明确的型号或表头核验。
"""
SPEC_RULES = "spec:" + continuity.digest([SPECS, VERIFY_SPECS, atlas.CATALOG])
CURRENT = """SELECT d.url,d.title,v.extent FROM documents d JOIN document_versions v ON v.document_id=d.id
    WHERE v.id=? AND d.content_hash=v.content_hash AND (v.extent LIKE '%原文%' OR v.extent LIKE '%网页内容%')
    AND NOT EXISTS (SELECT 1 FROM document_task_links l JOIN tasks t ON l.task_id=t.id
        WHERE l.recorded_version_id=v.id AND json_array_length(t.job_json,'$.selected_note_ids')>0)"""


def queue_version(c, version, rules=RULES):
    if not c.execute(CURRENT, (version,)).fetchone():
        raise ValueError("需要当前版本的公开正文")
    c.execute("""UPDATE industry_queue SET status='history' WHERE version_id=? AND rules!=?
                 AND (rules LIKE 'spec:%')=? AND status!='history'""",
              (version, rules, rules.startswith("spec:")))
    c.execute(
        "INSERT OR IGNORE INTO industry_queue(version_id,rules,status) VALUES(?,?,'ready')", (version, rules)
    )


class Batch(BaseModel):
    facts: list[Any] = Field(max_length=32)
    gaps: list[str] = Field(default_factory=list, max_length=3)


class Check(BaseModel):
    index: int
    supported: bool = Field(strict=True)
    grade: Literal["厂商宣称", "客户确认", "合作方确认", "独立实测", "媒体转述", "待核实"]
    reason: str = Field(min_length=1)


class Checks(BaseModel):
    checks: list[Any]


class Specification(atlas.Strict):
    product: int
    line: int = Field(ge=1)
    end_line: int | None = Field(default=None, ge=1)
    field: str
    value: str
    conditions: dict[str, str] = Field(default_factory=dict)


class Specifications(BaseModel):
    facts: list[Any]


def enqueue(*, version=None, source=None, question="", automatic=False, specs_only=False):
    if sum(map(bool, (version, source, question.strip()))) != 1:
        raise ValueError("请指定一份资料或一个研究问题")
    if specs_only and not version:
        raise ValueError("补提规格需要指定公开原文版本")
    rules = SPEC_RULES if specs_only else RULES
    job = station.encode({"version": version, "source": source, "question": question, "rules": rules})
    label = question
    with db.transaction() as c:
        existing = c.execute(
            "SELECT id FROM tasks WHERE kind='industry' AND job_json=? AND status IN ('queued','running')", (job,)
        ).fetchone()
        if existing:
            return existing[0]
        if specs_only:
            if not c.execute(CURRENT, (version,)).fetchone():
                raise ValueError("需要当前版本的公开正文")
            previous = c.execute("""SELECT q.task_id FROM industry_queue q JOIN tasks t ON q.task_id=t.id
                WHERE q.version_id=? AND q.rules=? AND (q.status='done' OR t.status IN ('queued','running'))""",
                (version, rules)).fetchone()
            if previous:
                return previous[0]
        if version:
            doc = c.execute(CURRENT,(version,)).fetchone()
            if not doc:
                raise ValueError("需要当前版本的公开正文")
            label = f"{'规格' if specs_only else '事实与规格'} · V{version} · {urlsplit(doc['url']).hostname} · {doc['title']}"
        elif source:
            doc = c.execute("SELECT name,url FROM industry_sources WHERE id=?",(source,)).fetchone()
            if not doc:
                raise ValueError("资料入口不存在")
            label = f"{urlsplit(doc['url']).hostname} · {doc['name']}"
        route = resolve_route("deep_write")
        if not route.profile.chat_verified:
            raise ValueError("请先验证模型连接")
        task = c.execute(
            """INSERT INTO tasks(kind,prompt,profile_id,profile_fingerprint,provider,model,created_at,job_json,automatic,priority,request_limit)
            VALUES('industry',?,?,?,?,?,?,?,?,?,?)""",
            (
                label,
                route.profile.id,
                routes_fingerprint([route]),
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
            queue_version(c, version, rules)
            c.execute(
                """UPDATE industry_queue SET task_id=?,status='ready' WHERE version_id=? AND rules=?
                AND status!='done'""",
                (task, version, rules),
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


def products_for_version(version):
    rows = db.query("""
        SELECT DISTINCT e.id,e.kind,e.name,e.brand,e.variant FROM current_facts f
        JOIN fact_evidence ev ON ev.fact_id=f.id JOIN claims c ON c.id=ev.claim_id
        JOIN entities e ON e.id IN (f.subject,f.object)
        WHERE c.document_version_id=? AND ev.verdict='支持' AND c.verification!='人工核对发现不符'
        ORDER BY e.id
    """, (version,))
    return {r["id"]: atlas.Node(kind=r["kind"], name=r["name"], brand=r["brand"], variant=r["variant"]) for r in rows
            if atlas.allowed(atlas.CATALOG["relations"]["规格"][0], r["kind"])}


def specification_context(version, meta, rows, products, staged=None):
    # 保留序号和整行原文。表头与相邻片段仅作为上下文，不能占用当前批次的引文编号。
    start, end = rows[0]["position"], rows[-1]["position"]
    context = [r for r in staged if r["position"] == 0 and start or
               start-6 <= r["position"] < start or r["position"] == end+1] if staged is not None else db.query("""SELECT position,heading,content FROM document_chunks WHERE version_id=:version
        AND (position=0 OR position BETWEEN :start-6 AND :end+1 OR position IN (
            SELECT position FROM document_chunks c WHERE c.version_id=:version AND c.position<:start-6
            AND EXISTS(SELECT 1 FROM json_each(:models) WHERE instr(lower(c.content),lower(value))>0)
            ORDER BY position DESC LIMIT 2))
        AND position NOT BETWEEN :start AND :end ORDER BY position""",
        {"version": version, "start": start, "end": end, "models": station.encode([n.name for n in products.values()])})
    lines, locations = [], []
    for row in rows:
        locations.append({"chunk_id": row["id"], "position": row["position"], "first_line": len(lines) + 1})
        for line in atlas.visible_text(row["content"]).splitlines():
            if line.strip():
                lines.append((row["id"], line.strip()))
    known = {i: dict(id=i, **p.model_dump(), specs=[]) for i, p in products.items()}
    for fact in [] if staged is not None else db.query("""SELECT subject,details FROM current_facts WHERE predicate='规格'
            AND subject IN (SELECT value FROM json_each(?)) ORDER BY id""", (station.encode(list(products)),)):
        known[fact["subject"]]["specs"].append(station.decode(fact["details"]))
    payload = {**meta, "context": context, "locations": locations,
               "lines": [[i, text] for i, (_, text) in enumerate(lines, 1)]}
    return payload, lines, list(known.values())


async def extract_specs(gateway, key, version, meta, rows, products, staged=None):
    payload, lines, known = specification_context(version, meta, rows, products, staged)
    result = await request(gateway, key, SPECS, {**payload, "products": known}, Specifications)
    return payload, *specification_rows(result.facts, lines, products)


def specification_rows(rows, lines, products):
    facts, errors = [], []
    for raw in rows:
        try:
            spec = Specification.model_validate(raw)
            last = spec.end_line or spec.line
            if (spec.product not in products or not spec.line <= last <= len(lines)
                    or lines[spec.line-1][0] != lines[last-1][0]):
                raise ValueError("规格的产品或原文行号无效")
        except ValueError as error:
            candidate = raw if isinstance(raw, dict) else {}
            start = candidate.get("line")
            end = candidate.get("end_line") or start
            original = [[i, c, t] for i, (c, t) in enumerate(lines, 1)
                        if isinstance(start, int) and isinstance(end, int) and start <= i <= end]
            errors.append({"item": raw, "reason": str(error)[:400],
                           "products": {i:p.model_dump() for i,p in products.items()},
                           "range": [start, end], "original": original, "line_count": len(lines)})
            continue
        product = products[spec.product].model_dump()
        facts.append({
            "source": product, "target": product, "predicate": "规格",
            "chunk_id": lines[spec.line - 1][0],
            "quote": "\n".join(t for _, t in lines[spec.line - 1:last]),
            "details": spec.model_dump(exclude={"product", "line", "end_line"}),
        })
    return facts, errors


async def checked_batch(gateway, key, version, meta, rows, products, specs, catalog, staged=None):
    errors = []
    if specs:
        payload, facts, errors = await extract_specs(gateway, key, version, meta, rows, products, staged)
        gaps = []
    else:
        payload = {**meta, "chunks": [{**row, "content": atlas.visible_text(row["content"])} for row in rows]}
        batch = await request(gateway, key, EXTRACT, {**payload, "taxonomy": catalog}, Batch)
        facts, gaps = batch.facts, batch.gaps
    candidates = []
    chunks = {row["id"]: row for row in rows}
    for raw in facts:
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
        checked = await request(gateway, key + ":check", VERIFY_SPECS if specs else VERIFY,
                                {**payload, "facts": data}, Checks)
        duplicates = set()
        for raw in checked.checks:
            try:
                check = Check.model_validate(raw)
                if not 0 <= check.index < len(data):
                    raise ValueError("核验序号超出候选范围")
            except ValueError as error:
                errors.append({"item": raw, "reason": str(error)[:400]})
                continue
            if check.index in checks:
                duplicates.add(check.index)
            checks[check.index] = check
        for index in duplicates:
            del checks[index]
    return candidates, checks, errors, gaps


async def extract(task, version, gateway, rules=RULES, products=None):
    specs = rules == SPEC_RULES
    with db.transaction() as c:
        queue_version(c, version, rules)
        meta = dict(c.execute(CURRENT, (version,)).fetchone())
        meta["cover"] = c.execute("SELECT substr(content,1,1600) FROM document_versions WHERE id=?",(version,)).fetchone()[0]
        c.execute("""UPDATE industry_queue SET task_id=?,status='ready'
            WHERE version_id=? AND rules=? AND status!='done'""", (task["id"], version, rules))
    catalog = atlas.catalog()
    state = db.one("SELECT * FROM industry_queue WHERE version_id=? AND rules=?", (version, rules))
    if state["status"] == "done":
        return 0
    if specs and not products:
        raise ResearchError("该版本尚无已确认的产品，请先提取行业事实")
    if not db.one("SELECT 1 FROM document_chunks WHERE version_id=?", (version,)):
        await asyncio.to_thread(knowledge.ensure_index, False, [version])
    count = 0
    start = state["next_position"]
    while True:
        rows = db.query(
            "SELECT id,position,content FROM document_chunks WHERE version_id=? AND position>=? ORDER BY position LIMIT ?",
            (version, start, 2 if specs else 8),
        )
        if not rows:
            if not start:
                raise ResearchError("原文没有有效片段")
            db.execute("UPDATE industry_queue SET status='done',reason='' WHERE version_id=? AND rules=?", (version, rules))
            return count
        if task["automatic"]:
            yield_to_manual()
        gateway.checkpoint(f"{'补提产品规格' if specs else '提取行业事实'} · {meta['title'][:70]} · 片段 {start + 1}")
        key = f"{'spec' if specs else 'industry'}:{version}:{start}"
        candidates, checks, errors, gaps = await checked_batch(gateway,key,version,meta,rows,products,specs,catalog)
        gateway.checkpoint()
        start = rows[-1]["position"] + 1
        with db.transaction() as c:
            if not c.execute(CURRENT, (version,)).fetchone():
                raise ValueError("资料已更新或不再公开")
            # 先建立经核验的版本归属，再处理同批依赖和支持关系。核验编号沿用原顺序。
            for i, item in sorted(enumerate(candidates), key=lambda pair: pair[1].predicate not in station.VERSION_RELATIONS):
                if i not in checks:
                    errors.append({"item": item.model_dump(mode="json"), "reason": "缺少唯一有效的逐项核验记录"})
                    continue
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
                    "INSERT INTO fact_revisions(action,snapshot,created_at,state) VALUES('提取异常',?,?,'open')",
                    (station.encode({**err, "version": version, "task":task["id"], "stage":key}), db.now()),
                )
            for gap in gaps:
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
                (start, f"本批 {len(candidates)} 项，异常 {len(errors)} 项", version, rules),
            )


async def perform(task):
    from .ingest import pipeline
    job = station.decode(task["job_json"])
    route = resolve_route("deep_write")
    if task["profile_fingerprint"] != routes_fingerprint([route]) or job["rules"] not in {RULES, SPEC_RULES}:
        raise ValueError("模型配置或提取规则已变化，请重新提交任务")
    gateway = Gateway(route.profile, task["id"], route)
    gateway.preflight()
    versions, failures = [], []
    if job["version"]:
        if task["automatic"] and job["rules"]==RULES and not db.one(
                "SELECT 1 FROM industry_queue WHERE version_id=? AND status='done' AND rules NOT LIKE 'spec:%'",
                (job["version"],)):
            current = db.one(CURRENT,(job["version"],))
            if not current:
                raise ResearchError("当前版本不再可用")
            try:
                result = await pipeline.fetch(current["url"],task["id"],force=True)
            except pipeline.Rejected as error:
                with db.transaction() as c:
                    c.execute("UPDATE industry_queue SET status='history',reason=? WHERE version_id=? AND rules=?",
                              (str(error),job["version"],RULES))
                    task_state.complete(c,task["id"],"本次未入选",body=str(error))
                return
            job["version"] = result["version_id"]
        with db.transaction() as c:
            document = c.execute(
                "SELECT document_id FROM document_versions WHERE id=?", (job["version"],)
            ).fetchone()
            station.link_document(c, document[0], task["id"], job["version"])
        versions.append(job["version"])
    elif job["source"]:
        source = db.one("SELECT * FROM industry_sources WHERE id=?", (job["source"],))
        try:
            result = await pipeline.fetch(source["alternative"] or source["url"], task["id"], force=True)
        except pipeline.Rejected as error:
            following = datetime.now(timezone.utc) + timedelta(days=source["interval_days"])
            with db.transaction() as c:
                c.execute("UPDATE industry_sources SET last_check=?,next_check=?,message=? WHERE id=?",
                          (db.now(),following.isoformat(),str(error),source["id"]))
                task_state.complete(c,task["id"],"本次未入选",body=str(error))
            return
        except (httpx.HTTPError,OSError) as error:
            raise ResearchError(knowledge.fetch_error(error)) from error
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
            try:
                result = await pipeline.fetch(source.url, task["id"])
                with db.transaction() as c:
                    queue_version(c, result["version_id"])
                versions.append(result["version_id"])
            except (Cancelled,BudgetExceeded,UnknownOutcome):
                raise
            except (ResearchError,httpx.HTTPError,OSError,ValueError,PdfReadError) as error:
                failures.append(f"{source.url} · {knowledge.fetch_error(error)}")
        if not versions:
            raise ResearchError("没有取得一手资料 " + "，".join(failures))
    total = db.one("SELECT count(DISTINCT fact_id) AS n FROM fact_evidence WHERE task_id=?",(task["id"],))["n"]
    finished = []
    for version in dict.fromkeys(versions):
        try:
            if job["rules"] == RULES:
                total += await extract(task, version, gateway)
            products = products_for_version(version)
            if products or job["rules"] == SPEC_RULES:
                total += await extract(task, version, gateway, SPEC_RULES, products)
        except (Cancelled,BudgetExceeded,UnknownOutcome):
            raise
        except (ValueError,ResearchError,httpx.HTTPError,PdfReadError,OSError) as error:
            detail = f"V{version} · {knowledge.fetch_error(error) if isinstance(error,httpx.HTTPError) else error}"
            failures.append(detail)
            db.execute("UPDATE industry_queue SET status='failed',reason=? WHERE version_id=? AND task_id=? AND status='ready'",
                       (detail,version,task["id"]))
            db.execute("UPDATE industry_sources SET message=? WHERE version_id=?", (detail,version))
        else:
            finished.append(version)
            db.execute("""UPDATE industry_sources SET message=?,last_check=?,version_id=?
                WHERE version_id=? OR coalesce(nullif(alternative,''),url) IN (
                    SELECT a.url FROM source_aliases a JOIN document_versions v ON a.document_id=v.document_id
                    WHERE v.id=?)""", (f"V{version} 核验完成", db.now(), version, version, version))
    if not finished and not total:
        raise ResearchError("，".join(failures))
    with db.transaction() as c:
        issues = c.execute("SELECT count(*) FROM fact_revisions WHERE state='open' AND json_extract(snapshot,'$.task')=?",
                           (task["id"],)).fetchone()[0]
        progress = f"完成 {len(finished)} 份，处理 {total} 条事实，{issues} 条异常，{len(failures)} 份失败"
        task_state.complete(c,task["id"],progress,body="\n\n".join([progress,*failures]),
                            result={"versions":finished,"errors":failures,"issues":issues},
                            status="partial" if failures or issues else "success")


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
                     AND rules NOT LIKE 'spec:%'
                     AND status IN ('done','ready')""",
            (RULES,),
        )
    row = db.one(
        """SELECT q.version_id FROM industry_queue q JOIN document_versions v ON q.version_id=v.id
        JOIN documents d ON v.document_id=d.id WHERE d.content_hash=v.content_hash
        AND q.status='ready' AND q.task_id IS NULL AND q.rules=?
        AND NOT EXISTS(SELECT 1 FROM feed_items i WHERE i.version_id=v.id AND i.state!='clustered')
        ORDER BY q.version_id DESC LIMIT 1""",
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
        """SELECT q.version_id FROM industry_queue q JOIN document_versions v ON v.id=q.version_id
           JOIN documents d ON v.document_id=d.id AND v.content_hash=d.content_hash
           WHERE q.status='history' AND q.rules NOT LIKE 'spec:%'
           AND NOT EXISTS(SELECT 1 FROM feed_items i WHERE i.version_id=v.id AND i.state!='clustered')
           AND NOT EXISTS (SELECT 1 FROM industry_queue n WHERE n.version_id=q.version_id AND n.rules=?)
           ORDER BY q.version_id DESC LIMIT 1""", (RULES,)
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
