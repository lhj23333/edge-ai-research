import asyncio
import re
from datetime import date

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from . import continuity, db, knowledge, research, station, task_state
from .config import settings
from .listing import listing
from .providers import ResearchError, Source
from .service import STATES, save_artifact
from .web_ids import RecordId, parse_record_id


def enqueue(kind, prompt, **options):
    payload = station.encode(options)
    with db.transaction() as connection:
        existing = connection.execute(
            "SELECT id FROM tasks WHERE kind=? AND prompt=? AND job_json=? AND status IN ('queued','running') "
            "AND cancel_requested=0",
            (kind, prompt, payload),
        ).fetchone()
        if existing:
            return existing["id"]
        return connection.execute(
            "INSERT INTO tasks(kind,prompt,job_json,profile_id,profile_fingerprint,provider,model,priority,created_at) "
            "VALUES(?,?,?,'','','','',5,?)",
            (kind, prompt, payload, db.now()),
        ).lastrowid


def document_list(q, history, number):
    source = "FROM document_versions v JOIN documents d ON d.id=v.document_id WHERE 1"
    if not history:
        source += " AND v.content_hash=d.content_hash"
    if q:
        source += """ AND (instr(lower(d.title),:q) OR instr(lower(d.url),:q)
                       OR instr(lower(d.publisher),:q) OR instr(lower(v.content),:q))"""
    fields = """
        d.id,d.title,d.url,d.publisher,d.published_at,v.id AS version_id,v.fetched_at,v.fetched_at AS last_fetched_at,v.extent,v.verification,
        v.content_hash=d.content_hash AS current,
        substr(v.content, CASE WHEN :q='' THEN 1 ELSE max(1,instr(lower(v.content),:q)-65) END,240) AS excerpt
    """
    return listing(
        "/evidence",
        number,
        {"view": "documents", "q": q, "history": "true" if history else ""},
        fields,
        source,
        {"q": q.lower()},
        "v.id DESC",
        size=15,
    )


async def perform(task):
    importing = task["kind"] == "archive"
    progress = "正在读取公开资料并保存快照" if importing else "正在建立本地索引、检索原文并重新排序"
    db.execute("UPDATE tasks SET progress=? WHERE id=?", (progress, task["id"]))
    if importing:
        try:
            result = await knowledge.archive_url(task["prompt"], task["id"])
        except (httpx.HTTPError, OSError) as error:
            raise ResearchError(f"读取来源失败（{type(error).__name__}），请检查网络或提供公开摘录") from error
        progress = {
            "existing": "原文没有变化，已关联已有版本",
            "new": "已归档原文",
            "updated": "已保存新的原文版本",
        }[result["change_type"]]
    else:
        options = station.decode(task["job_json"])
        hits = await asyncio.to_thread(knowledge.search, task["prompt"], options["limit"], options["history"])
        result = {"chunk_ids": [hit["chunk_id"] for hit in hits], "history": options["history"]}
        progress = f"找到 {len(hits)} 个相关片段" if hits else "没有匹配的原文片段"
    with db.transaction() as connection:
        task_state.complete(connection, task["id"], progress, result=result)


def can_export(task):
    if task["status"] not in {"success", "partial"}:
        return False
    if task["kind"] == "local_search":
        return bool(station.decode(task["result_json"]).get("chunk_ids"))
    return bool(task["session_id"] and task["result_text"])


def markdown_text(value):
    return re.sub(r"([\\`*_{}\[\]()<>#!|~])", r"\\\1", " ".join(value.split()))


def report_body(task, include_private=False):
    result = station.decode(task["result_json"])
    lines = [
        f"任务 #{task['id']} · {STATES[task['status']]} · {task['finished_at']}",
        "",
        markdown_text(task["prompt"]),
    ]
    notes = station.decode(task["job_json"]).get("selected_note_ids") or []
    if notes and not include_private:
        lines = [lines[0], "", "> 本轮使用私人批注，已排除研究问题、生成正文和批注，仅列出引用来源。"]
    else:
        if task["result_text"]:
            lines.extend(["", task["result_text"]])
        if notes:
            lines.extend(["", "> 隐私提示：此成果包含私人批注及使用批注生成的内容，请勿公开分享。"])
            for note in db.query(
                "SELECT id,body FROM annotations WHERE id IN (SELECT value FROM json_each(?))",
                (station.encode(notes),),
            ):
                lines.extend(["", f"### 私人批注 #{note['id']}", markdown_text(note["body"])])
    chunks = knowledge.ranked_chunks(result.get("chunk_ids") or [])
    if chunks:
        lines.extend(["", "## 来源与归档版本"])
    for item in chunks:
        anchor = f"/documents/{item['document_id']}?version={item['version_id']}#chunk-{item['id']}"
        lines.extend(
            [
                "",
                f"### {markdown_text(item['title'])}",
                "",
                f"[原始链接](<{httpx.URL(item['url'])}>) · [版本 #{item['version_id']} · 片段 #{item['id']}]({anchor})",
                "",
                f"{item['extent']} · 获取于 {item['fetched_at']}",
            ]
        )
        if task["kind"] == "local_search":
            lines.extend(["", "> " + markdown_text(item["content"])])
    return "\n".join(lines)


def register(app, submitted, redirect, required, text):
    router = APIRouter()

    @router.post("/evidence/source")
    def add_source(form=submitted):
        try:
            url = continuity.canonical_url(text(form, "url", 2500))
            if form.get("mode") == "excerpt":
                published = str(form.get("published_at", "")).strip()
                if published:
                    published = date.fromisoformat(published).isoformat()
                source = Source(
                    str(form.get("title", ""))[:300],
                    url,
                    text(form, "content", 30000),
                    "用户提供摘录",
                    published or None,
                )
                document_id, version_id = station.save_document(source, None)
                return redirect(f"/documents/{document_id}?version={version_id}", "已保存公开摘录，尚未独立核验")
            if form.get("mode") != "fetch":
                raise ValueError("请选择归档方式")
            return redirect(f"/tasks/{enqueue('archive', url)}")
        except (ValueError, ResearchError) as error:
            return redirect("/evidence", error=str(error))

    @router.post("/evidence/search")
    def search(form=submitted):
        try:
            question = text(form, "q", 500)
            limit = settings()["research"]["context_chunks"]
            task_id = enqueue("local_search", question, history=form.get("history") == "true", limit=limit)
            return redirect(f"/tasks/{task_id}")
        except ValueError as error:
            return redirect("/evidence", error=str(error))

    @router.post("/evidence/{task_id}/research")
    def investigate(task_id: RecordId, form=submitted):
        task = required(
            "SELECT result_json FROM tasks WHERE id=? AND kind='local_search' AND status='success'", (task_id,)
        )
        try:
            chunks = list(dict.fromkeys(parse_record_id(value) for value in form.getlist("chunk_id")))
            allowed = station.decode(task["result_json"])["chunk_ids"]
            if not chunks or not set(chunks) <= set(allowed):
                raise ValueError("请从本次检索结果中选择原文片段")
            if form.get("action") == "extract":
                from .atlas_jobs import queue_version

                versions = {r["version_id"] for r in knowledge.ranked_chunks(chunks)}
                with db.transaction() as c:
                    for version in versions:
                        queue_version(c, version)
                return redirect("/map?view=sources", f"已检查 {len(versions)} 份原文的抽取队列")
            identifier = research.enqueue(
                "interactive", {"main_question": text(form, "message", 5000), "chunk_ids": chunks}
            )
            return redirect(f"/tasks/{identifier}")
        except ValueError as error:
            return redirect(f"/tasks/{task_id}", error=str(error))

    def report_task(task_id):
        task = required("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not can_export(task):
            raise HTTPException(409, "该任务当前没有可导出的研究结果")
        return task

    @router.get("/tasks/{task_id}/export")
    def export(task_id: RecordId):
        return download(task_id, False)

    @router.post("/tasks/{task_id}/export")
    def private_export(task_id: RecordId, form=submitted):
        return download(task_id, form.get("include_private") == "yes")

    def download(task_id, include_private):
        task = report_task(task_id)
        heading = "本地检索结果" if task["kind"] == "local_search" else "研究报告"
        body = f"# {heading}\n\n{report_body(task, include_private)}\n"
        return PlainTextResponse(
            body,
            media_type="text/markdown",
            headers={
                "Content-Disposition": f'attachment; filename="research-task-{task_id}.md"',
            },
        )

    @router.post("/tasks/{task_id}/save")
    def save(task_id: RecordId, form=submitted):
        task = report_task(task_id)
        try:
            topic_id = parse_record_id(form["topic_id"]) if form.get("topic_id") else None
            if topic_id:
                required("SELECT id FROM topics WHERE id=?", (topic_id,))
            identifier = save_artifact(
                topic_id,
                text(form, "title", 180),
                report_body(task, form.get("include_private") == "yes"),
                task_id,
            )
            return redirect(f"/artifacts/{identifier}", "研究结果已保存到成果库")
        except ValueError as error:
            return redirect(f"/tasks/{task_id}", error=str(error))

    app.include_router(router)
