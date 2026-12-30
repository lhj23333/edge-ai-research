import re

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from . import continuity, db, research, station
from . import knowledge as evidence_store
from .config import ResearchSettings, config_lock, settings, write_json
from .listing import listing
from .web_ids import RecordId, parse_record_id


def register(app, page, submitted, redirect, required, text):
    router = APIRouter()

    @router.get("/research", response_class=HTMLResponse)
    def research_home(request: Request, q: str = "", p: RecordId = 1):
        q = q.strip()[:200]
        source = "FROM research_sessions s"
        if q:
            source += " WHERE instr(lower(s.title),:q) OR EXISTS (SELECT 1 FROM research_messages m WHERE m.session_id=s.id AND instr(lower(m.body),:q))"
        sessions, pager = listing("/research", p, {"q": q}, "s.id,s.title,s.status,s.updated_at", source,
                                  {"q": q.lower()}, "s.updated_at DESC,s.id DESC")
        gaps = db.query(f"SELECT g.*,{research.GAP_CONTINUATION_REQUIRED} AS continuation_required FROM research_gaps g "
                        "WHERE g.status!='resolved' ORDER BY g.priority DESC,g.updated_at DESC LIMIT 30")
        return page(request, "research.html", title="探索研究", sessions=sessions, pager=pager, q=q, notes=db.query("SELECT id,body FROM annotations WHERE archived=0 ORDER BY id DESC LIMIT 50"), gaps=gaps, knowledge_count=db.one("SELECT count(*) AS n FROM knowledge_items WHERE status='supported'")["n"])

    def job_from_form(form):
        purpose = str(form.get("purpose", "行业竞争"))
        if purpose not in station.PURPOSES:
            raise ValueError("请选择有效的研究用途")
        notes = [parse_record_id(value) for value in form.getlist("note_id")]
        for identifier in notes:
            if not db.one("SELECT id FROM annotations WHERE id=? AND archived=0", (identifier,)):
                raise ValueError("选中的批注不存在")
        pins = {key:[parse_record_id(x) for x in re.split(r"[，,\s]+",str(form.get(key,"")).strip()) if x]
                for key in research.PIN_KEYS}
        return {**pins,"main_question": text(form, "message", 5000), "purpose": purpose, "completion": str(form.get("completion", "形成有原文依据的结论、适用条件和仍待核实的问题"))[:1000], "conditions": {"scenario": str(form["scenario"])[:500]} if form.get("scenario") else {}, "selected_note_ids": notes, "force_refresh": form.get("force_refresh") == "yes"}

    @router.post("/research")
    def create_research(form=submitted):
        try:
            job = job_from_form(form)
            task_id = research.enqueue("interactive", job)
            task = db.one("SELECT session_id FROM tasks WHERE id=?", (task_id,))
            return redirect(f"/research/{task['session_id']}")
        except ValueError as error:
            return redirect("/research", error=str(error))

    @router.get("/research/{session_id}", response_class=HTMLResponse)
    def session_page(request: Request, session_id: RecordId):
        session = required("SELECT * FROM research_sessions WHERE id=?", (session_id,))
        task = db.one("SELECT * FROM tasks WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,))
        result = (station.decode(task["result_json"]) or {}) if task else {}
        identifiers = result.get("knowledge_ids") or []
        knowledge = list({item["id"]: item for item in (continuity.canonical_knowledge(identifier) for identifier in identifiers) if item}.values())
        feedback = db.query("SELECT * FROM research_feedback WHERE session_id=? ORDER BY id DESC", (session_id,))
        for entry in feedback:
            entry["item"] = continuity.canonical_knowledge(entry["item_id"]) if entry["item_id"] else None
        citations = evidence_store.document_access(db.query("""
            SELECT d.id AS document_id,d.title,d.url,v.id AS version_id,min(c.id) AS chunk_id
            FROM tasks t JOIN json_each(t.result_json,'$.chunk_ids') j
            JOIN document_chunks c ON c.id=j.value JOIN document_versions v ON v.id=c.version_id
            JOIN documents d ON d.id=v.document_id
            WHERE t.session_id=? GROUP BY d.id,v.id ORDER BY max(t.id) DESC,min(c.id)
        """, (session_id,)))
        scope = db.one("SELECT outputs_json FROM task_steps WHERE task_id=? AND stage='综合取材范围' ORDER BY id DESC LIMIT 1",(task["id"],)) if task else None
        coverage = station.decode(scope["outputs_json"]) if scope else {}
        pins = station.decode(task["job_json"]) if task else {}
        inspected = evidence_store.ranked_chunks(coverage.get("read",result.get("chunk_ids",[])))
        covered_entities = {r["entity"] for r in db.query("""
            SELECT DISTINCT j.value entity FROM json_each(?) j JOIN current_facts f ON j.value IN (f.subject,f.object)
            JOIN fact_evidence e ON e.fact_id=f.id WHERE e.verdict='支持'
            AND e.chunk_id IN (SELECT value FROM json_each(?))""",
            (station.encode(pins.get("pinned_entity_ids", [])),station.encode([i["id"] for i in inspected])))}
        return page(request, "research_session.html", covered_entities=covered_entities,
                    pins=pins, inspected=inspected, coverage=coverage,
                    topics=db.query("SELECT id,title FROM topics ORDER BY id DESC"), title=session["title"], session=session, task=task, result=result, knowledge=knowledge, messages=db.query("SELECT * FROM research_messages WHERE session_id=? ORDER BY id", (session_id,)), steps=db.query("SELECT * FROM task_steps WHERE task_id=? ORDER BY id", (task["id"],)) if task else [], calls=db.query("SELECT count(*) AS n,sum(input_tokens) AS inputs,sum(output_tokens) AS outputs FROM usage WHERE task_id=?", (task["id"],))[0] if task else {}, notes=db.query("SELECT id,body FROM annotations WHERE archived=0 ORDER BY id DESC LIMIT 50"), feedback=feedback, gaps=db.query("SELECT * FROM research_gaps WHERE origin_task_id IN (SELECT id FROM tasks WHERE session_id=?) ORDER BY priority DESC,id", (session_id,)),
                    citations=citations, includes_notes=bool(task and station.decode(task["job_json"]).get("selected_note_ids")))

    @router.post("/research/{session_id}/messages")
    def continue_research(session_id: RecordId, form=submitted):
        session = required("SELECT * FROM research_sessions WHERE id=?", (session_id,))
        try:
            job = job_from_form(form)
            job["scope"] = station.decode(session["scope_json"])
            previous = db.one("SELECT job_json,context_brief FROM tasks WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,))
            if previous:
                target = station.decode(previous["job_json"])
                if target.get("target_kind") in {"event", "topic", "entity"}:
                    job.update(target_kind=target["target_kind"], target_id=target["target_id"])
                if target.get("topic_id"):
                    job["topic_id"] = target["topic_id"]
            research.enqueue("interactive", job, session_id=session_id, brief_id=previous["context_brief"] if previous else None)
            return redirect(f"/research/{session_id}")
        except ValueError as error:
            return redirect(f"/research/{session_id}", error=str(error))

    @router.post("/research/{session_id}/feedback")
    def give_feedback(session_id: RecordId, form=submitted):
        required("SELECT id FROM research_sessions WHERE id=?", (session_id,))
        try:
            item_id = parse_record_id(form["item_id"]) if form.get("item_id") else None
            research.feedback(session_id, parse_record_id(form.get("task_id")), str(form.get("kind", "")), str(form.get("body", ""))[:2000], item_id)
            return redirect(f"/research/{session_id}", "反馈已保存")
        except (ValueError, TypeError) as error:
            return redirect(f"/research/{session_id}", error=str(error))

    @router.post("/research/gaps/{gap_id}/start")
    def start_gap(gap_id: RecordId, form=submitted):
        required("SELECT id FROM research_gaps WHERE id=?", (gap_id,))
        try:
            with db.transaction() as connection:
                gap = connection.execute(f"SELECT g.*,{research.GAP_CONTINUATION_REQUIRED} AS continuation_required "
                                         "FROM research_gaps g WHERE g.id=?", (gap_id,)).fetchone()
                if gap["continuation_required"]:
                    return redirect(f"/tasks/{gap['task_id']}")
                task_id = research.enqueue_gap(gap, connection)
            task = db.one("SELECT session_id FROM tasks WHERE id=?", (task_id,))
            return redirect(f"/research/{task['session_id']}")
        except ValueError as error:
            return redirect("/research", error=str(error))

    def set_gap_automation(gap_id, action):
        required("SELECT id FROM research_gaps WHERE id=?", (gap_id,))
        if action not in ("enable", "pause"):
            return redirect("/research", error="请选择允许或暂停自动跟进")
        with db.transaction() as connection:
            gap = connection.execute("SELECT id,task_id,status FROM research_gaps WHERE id=?", (gap_id,)).fetchone()
            if gap["status"] == "resolved":
                return redirect("/research", error="该后续问题已解决")
            timestamp = db.now()
            if action == "pause":
                research.pause_gap(gap, connection)
                return redirect("/research", "已暂停自动跟进")
            if gap["status"] in {"paused", "deferred"}:
                connection.execute("UPDATE research_gaps AS g SET automatic_allowed=1,status='open',next_check_at=?,updated_at=?,"
                                   f"task_id=CASE WHEN status='paused' AND NOT {research.GAP_CONTINUATION_REQUIRED} THEN NULL ELSE task_id END WHERE id=?",
                                   (timestamp, db.now(timespec="microseconds"), gap_id))
            else:
                connection.execute("UPDATE research_gaps SET automatic_allowed=1 WHERE id=?", (gap_id,))
        return redirect("/research", "已授权自动跟进")

    @router.post("/research/gaps/{gap_id}/automation")
    def gap_automation(gap_id: RecordId, form=submitted):
        return set_gap_automation(gap_id, form.get("action"))

    @router.post("/research/gaps/{gap_id}/pause")
    def pause_gap(gap_id: RecordId, form=submitted):
        return set_gap_automation(gap_id, "pause")

    @router.post("/settings/research")
    def save_research_settings(form=submitted):
        try:
            with config_lock():
                saved = settings()
                values = {key: form.get(key, value) for key, value in saved["research"].items()}
                if "event_research_setting" in form:
                    values["automatic_event_research"] = form.get("automatic_event_research") == "yes"
                saved["research"] = ResearchSettings(**values).model_dump()
                write_json("config.json", saved)
            return redirect("/settings#research", "研究额度与本地检索设置已保存")
        except ValidationError:
            return redirect("/settings#research", error="研究设置格式无效，请检查允许范围")

    app.include_router(router)
