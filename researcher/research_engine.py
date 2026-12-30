import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from typing import TypedDict
from urllib.parse import urlsplit

import httpx
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from . import continuity, db, knowledge, research, station, task_state
from .config import COST_PROFILES, DATA, ResearchSettings, settings
from .industry import selection
from .providers import (
    BudgetExceeded,
    Cancelled,
    Gateway,
    ResearchError,
    UnknownOutcome,
    structured_json,
    yield_to_manual,
)
from .research_models import (
    FACT_LABELS,
    PLANNING,
    PROMPT_VERSION,
    SYNTHESIS,
    TOOLS,
    Draft,
    DraftSubmission,
    ExtractEvent,
    Finding,
    Gap,
    JudgmentProposal,
    Point,
    WatchProposal,
    tool_definitions,
)

REQUEST_SNAPSHOT_VERSION = 4
MAX_SYNTHESIS_CHUNKS = 32
CORE_JOB_KEYS = (
    "main_question", "subquestions", "conditions", "target_kind", "target_id", "topic_id",
    "purpose", "completion", "selected_note_ids", "scope", "chunk_ids", "pinned_document_ids", "pinned_version_ids", "pinned_entity_ids", "trigger_event_id",
)

LABEL_ALIASES = {
    "公开披露": "公开披露", "官方披露": "公开披露", "官方数据": "公开披露", "事实": "公开披露", "公开信息": "公开披露",
    "厂商宣称": "厂商宣称", "官方宣称": "厂商宣称", "厂商表述": "厂商宣称",
    "分析判断": "分析判断", "分析": "分析判断", "推断": "分析判断", "结论": "分析判断",
    "待核实": "待核实", "未核实": "待核实",
}
KIND_ALIASES = {"事实", "术语", "部署条件", "软件条件", "商业进展"}
POINT_CATEGORY_ALIASES = {
    "来源陈述": "来源陈述", "事实陈述": "来源陈述", "信息汇总": "来源陈述",
    "分析判断": "分析判断", "分析": "分析判断", "结论": "分析判断",
    "适用边界": "适用边界", "限制条件": "适用边界", "边界": "适用边界",
}


def format_validation_error(prefix, error):
    details = []
    for item in error.errors()[:4]:
        loc = ".".join(str(part) for part in item.get("loc", ()))
        msg = item.get("type", "invalid")
        bad_input = item.get("input")
        snippet = f"={bad_input!r}" if isinstance(bad_input, (str, int, float, bool)) and len(repr(bad_input)) <= 40 else ""
        details.append(f"{loc}{snippet}:{msg}" if loc else f"{msg}")
    return f"{prefix}: " + ", ".join(details)


def _normalize_conditions(raw):
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip() and v is not None and str(v).strip()}


def validate_and_salvage_draft(raw_text, allowed_chunk_ids, scope):
    try:
        parsed = structured_json(raw_text)
    except ValueError as error:
        raise ResearchError(f"模型返回的不是合法 JSON：{error}") from None
    if not isinstance(parsed, dict):
        raise ResearchError("模型返回的 JSON 顶层必须是对象")
    payload = parsed.get("draft") if isinstance(parsed.get("draft"), dict) else parsed
    if not isinstance(payload, dict):
        raise ResearchError("模型返回的 JSON 缺少 draft 对象")

    errors = []
    repairs = []
    valid_findings = []
    seen_refs = set()
    allowed = set(allowed_chunk_ids)
    allowed_ordered = list(allowed_chunk_ids)

    raw_findings = payload.get("findings") or []
    if not isinstance(raw_findings, list):
        errors.append("draft.findings 必须是数组")
        raw_findings = []
    for idx, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            continue
        candidate = dict(item)
        ref = str(candidate.get("ref") or f"f{idx + 1}").strip()
        if ref in seen_refs:
            ref = f"{ref}_{idx + 1}"
            repairs.append(f"重复的说法编号已重命名为 {ref}")
        candidate["ref"] = ref
        label = str(candidate.get("label") or "").strip()
        if label not in LABEL_ALIASES:
            repairs.append(f"发现 {ref} 缺少有效证据类别，已标为待核实")
        candidate["label"] = LABEL_ALIASES.get(label, "待核实")
        raw_kind = str(candidate.get("kind") or "事实").strip()
        candidate["kind"] = raw_kind if raw_kind in KIND_ALIASES else "事实"
        candidate["conditions"] = _normalize_conditions(candidate.get("conditions"))
        raw_cids = candidate.get("chunk_ids")
        if isinstance(raw_cids, (int, str)) and not isinstance(raw_cids, bool):
            raw_cids = [raw_cids]
        if isinstance(raw_cids, list):
            kept = []
            dropped = []
            for cid in raw_cids:
                try:
                    cid_int = int(cid) if not isinstance(cid, bool) else None
                except (TypeError, ValueError):
                    cid_int = None
                if cid_int is not None and cid_int in allowed:
                    if cid_int not in kept:
                        kept.append(cid_int)
                else:
                    dropped.append(cid)
            if dropped and kept:
                repairs.append(f"发现 {ref} 移除了无效片段 {dropped}")
            candidate["chunk_ids"] = kept
        else:
            candidate["chunk_ids"] = []
        if not candidate["chunk_ids"]:
            if allowed_ordered:
                errors.append(f"draft.findings.{idx} ({ref}): chunk_ids 均不在给定原文片段内")
            continue
        try:
            finding = Finding.model_validate(candidate)
        except ValidationError as error:
            errors.append(format_validation_error(f"draft.findings.{idx} ({ref})", error))
            continue
        valid_findings.append(finding)
        seen_refs.add(finding.ref)

    valid_points = []
    raw_points = payload.get("points") or []
    if isinstance(raw_points, list):
        for idx, item in enumerate(raw_points):
            if isinstance(item, str) and item.strip():
                candidate = {"category": "来源陈述", "text": item.strip(), "finding_refs": []}
            elif isinstance(item, dict):
                candidate = dict(item)
                candidate["category"] = POINT_CATEGORY_ALIASES.get(str(candidate.get("category") or "").strip(), "来源陈述")
                refs = candidate.get("finding_refs")
                if isinstance(refs, list):
                    candidate["finding_refs"] = [str(r) for r in dict.fromkeys(str(r) for r in refs) if str(r) in seen_refs]
                else:
                    candidate["finding_refs"] = []
            else:
                continue
            try:
                valid_points.append(Point.model_validate(candidate))
            except ValidationError as error:
                errors.append(format_validation_error(f"draft.points.{idx}", error))

    def salvage_list(key, model_cls, ref_check=None):
        items = payload.get(key) or []
        if not isinstance(items, list):
            return []
        accepted = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            try:
                validated = model_cls.model_validate(item)
            except ValidationError as error:
                errors.append(format_validation_error(f"draft.{key}.{idx}", error))
                continue
            if ref_check:
                reason = ref_check(validated)
                if reason:
                    errors.append(f"draft.{key}.{idx}: {reason}")
                    continue
            accepted.append(validated)
        return accepted

    valid_events = salvage_list(
        "events", ExtractEvent,
        lambda ev: None if (not ev.claim_refs or set(ev.claim_refs) <= seen_refs) else "claim_refs 包含不存在的发现",
    )
    scope_topic_ids = {item["id"] for item in (scope or {}).get("topics", [])}

    def check_judgment(item):
        refs = set(item.supporting_refs + item.opposing_refs)
        if refs and not refs <= seen_refs:
            return f"引用了不存在的发现 {sorted(refs - seen_refs)}"
        if item.topic_id not in scope_topic_ids:
            return f"topic_id={item.topic_id} 不在当前研究范围内"
        return None

    valid_judgments = salvage_list("judgments", JudgmentProposal, check_judgment)
    valid_proposals = salvage_list(
        "proposals", WatchProposal,
        lambda item: None if (not item.finding_ref or item.finding_ref in seen_refs) else f"finding_ref={item.finding_ref!r} 不存在",
    )
    valid_gaps = salvage_list(
        "gaps", Gap,
        lambda item: None if set(item.finding_refs) <= seen_refs else "finding_refs 引用了不存在的发现",
    )

    raw_uncertainties = payload.get("uncertainties") or []
    uncertainties = [str(item).strip() for item in raw_uncertainties if isinstance(item, str) and item.strip()][:20] if isinstance(raw_uncertainties, list) else []
    answer = str(payload.get("answer") or payload.get("summary") or "").strip()[:16000]
    complete = payload.get("complete", True)
    if isinstance(complete, str) and complete.strip().lower() in {"true", "false"}:
        complete = complete.strip().lower() == "true"
    if not isinstance(complete, bool):
        errors.append("draft.complete 必须是布尔值，已按未完成处理")
        complete = False
    notes = str(payload.get("completion_notes") or "").strip()
    if not notes:
        notes = "已基于收集到的资料完成整理。" if complete else "研究尚未完成。"

    draft = Draft(
        answer=answer,
        findings=valid_findings[:40],
        points=valid_points[:12],
        events=valid_events[:12],
        judgments=valid_judgments[:12],
        proposals=valid_proposals[:9],
        gaps=valid_gaps[:8],
        uncertainties=uncertainties,
        completion_notes=notes[:1000],
        complete=complete,
    )
    return draft, errors, repairs


def unverified_draft(text):
    prose = text.strip()
    if not prose:
        raise ResearchError("模型未返回有效研究内容")
    return Draft(answer=prose[:16000], complete=False,
                 completion_notes="未取得可核验的结构化引文，以下正文仅供复核。")


class State(TypedDict, total=False):
    messages: list[dict]
    chunks: list[dict]
    memory: dict
    round: int
    calls: list[dict]
    visited: list[str]
    no_progress: int
    errors: list[str]
    finish: dict
    draft: dict
    outcome: dict
    degraded_reason: str
    degraded_detail: str
    archive_evidence_hash: str | None
    synthesis_attempt: int


def supported_knowledge(connection, result):
    for identifier in result.get("knowledge_ids") or []:
        item = continuity.canonical_knowledge(identifier, connection=connection)
        if not item or item["status"] != "supported":
            return False
    return True


class ResearchRun:
    def __init__(self, task):
        self.task = task
        self.job = station.decode(task["job_json"])
        config = settings()
        self.config = ResearchSettings(**config["research"])
        self.cost_profile = self.job.get("cost_profile", config["cost_profile"])
        self.cost = COST_PROFILES[self.cost_profile]
        plan, write = research.check_routes(task, config)
        self.routes_fingerprint = self.job["routes_fingerprint"]
        self.gateway = Gateway(plan.profile, task["id"], plan)
        self.writer = Gateway(write.profile, task["id"], write)
        self.prompt_version = self.job.get("prompt_version", PROMPT_VERSION)
        self.event_id = self.job.get("target_id") if self.job.get("target_kind") == "event" else self.job.get("conditions", {}).get("research_context", {}).get("event_id")
        if task["kind"] == "revise":
            self.event_id = self.job.get("trigger_event_id", self.event_id)
        self.private = bool(self.job.get("selected_note_ids"))
        self.can_read = not task.get("automatic") and not self.private and task["kind"] != "revise"
        self.can_search = (
            self.can_read
            and task["kind"] in {"interactive", "question", "event_research", "followup", "onboard"}
            and plan.profile.provider in research.SEARCH_PROVIDERS
            and bool(plan.profile.search_verified or plan.profile.transport == "cli")
        )
        self.goal = self.job["main_question"]
        self.scope = self.job.get("scope", station.station_scope())
        self.started = datetime.fromisoformat(task["started_at"] or db.now())
        # 为最终整理保留请求额度。
        self.final_reserve = min(3, max(2, self.gateway.limits.task_requests - 2))
        self.web_lock = asyncio.Lock()
        self.target_kind = self.job.get("target_kind", "topic" if self.job.get("topic_id") else None)
        self.target_id = self.job.get("target_id") or self.job.get("topic_id")
        self.evidence_hash = None
        self.topic_archive = None

    def checkpoint(self, progress):
        if self.task.get("automatic"):
            yield_to_manual()
        self.gateway.checkpoint(progress)

    def record(self, stage, status="success", inputs=None, outputs=None):
        station.record_step(self.task["id"], stage, status, inputs, outputs)

    def request_identity(self):
        core_job = {key: self.job.get(key) for key in CORE_JOB_KEYS}
        return {"version": REQUEST_SNAPSHOT_VERSION, "job_hash": continuity.digest(core_job),
                "prompt_version": self.prompt_version}

    def unchanged_evidence(self):
        if (self.job.get("force_refresh") or self.private or self.task["kind"] not in {"revise", "event_research"}
                or self.target_kind not in {"topic", "event"} or not self.target_id):
            return None
        self.topic_archive = self.load_archive()
        with db.open_database() as connection:
            connection.execute("BEGIN")
            return self.cached_evidence(connection)

    def cached_evidence(self, connection):
        self.evidence_hash = self.current_evidence_hash(connection)
        prior = connection.execute(
            "SELECT t.id,t.result_json FROM research_evidence_versions v JOIN tasks t ON t.id=v.task_id "
            "WHERE v.target_kind=? AND v.target_id=? AND v.request_hash=? AND v.evidence_hash=? AND t.status IN ('success','partial')",
            (self.target_kind, self.target_id, self.evidence_request(), self.evidence_hash),
        ).fetchone()
        if not prior:
            return None
        result = station.decode(prior["result_json"])
        if result and supported_knowledge(connection, result):
            return {**result, "evidence_hash": self.evidence_hash, "skipped_reason": "evidence_unchanged",
                    "reused_task_id": prior["id"], "changes": []}
        return None

    def current_evidence_hash(self, connection):
        versions = None
        if self.topic_archive is not None:
            versions = sorted({(item["document_id"], item["version_id"]) for chunk in self.topic_archive
                               for item in (chunk, *chunk.get("same_content_sources", []))})
        return continuity.evidence_hash(connection, self.target_kind, self.target_id, archive_versions=versions)

    def evidence_request(self):
        policy = {"cost_profile": self.cost_profile, "web_pages": self.cost.web_pages,
                  "max_rounds": self.config.max_rounds, "context_chunks": self.config.context_chunks,
                  "routes_fingerprint": self.routes_fingerprint, "automatic": bool(self.task.get("automatic")),
                  "can_read": self.can_read, "can_search": self.can_search}
        return continuity.digest([continuity.processing_context(self.job), self.task.get("context_brief"),
                                  self.job.get("trigger_event_id"), self.pins(), self.scope, policy])

    def saved_request(self, key):
        previous = db.one("SELECT * FROM research_operations WHERE task_id=? AND operation_key=?", (self.task["id"], "request_inputs:" + key))
        if not previous:
            return None
        saved = station.decode(previous["inputs_json"])
        expected = self.request_identity()
        if saved.get("version") == REQUEST_SNAPSHOT_VERSION and saved != expected:
            return None
        return station.decode(previous["outputs_json"])

    async def prepare_request(self, key, build):
        prepared = self.saved_request(key)
        if prepared is not None:
            return prepared
        prepared = await build()
        identity = self.request_identity()
        db.execute(
            "INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,outputs_json,created_at,updated_at) "
            "VALUES(?,?,'request_inputs','success',?,?,?,?) "
            "ON CONFLICT(task_id,operation_key) DO UPDATE SET inputs_json=excluded.inputs_json,outputs_json=excluded.outputs_json,updated_at=excluded.updated_at",
            (self.task["id"], "request_inputs:" + key, station.encode(identity), station.encode(prepared), db.now(), db.now()),
        )
        return prepared

    def exhausted(self):
        return self.gateway.remaining() <= self.final_reserve or (datetime.now(timezone.utc) - self.started).total_seconds() >= self.config.timeout_minutes * 60

    def notes(self):
        notes = []
        for identifier in self.job.get("selected_note_ids", []):
            note = db.one("SELECT id,body,target_kind,target_id FROM annotations WHERE id=? AND archived=0", (identifier,))
            if not note:
                raise ResearchError("本次选择的个人批注已经不存在或归档")
            notes.append(note)
        return notes

    def refresh_required(self):
        if not self.can_read:
            return False
        if self.event_id:
            return bool(self.job.get("force_refresh"))
        return bool(self.job.get("force_refresh") or any(word in self.goal for word in ("最新", "今日", "近期", "最近")))

    def base_context(self):
        target = None
        if self.task["kind"] == "revise":
            target = db.one("SELECT id,title,question FROM topics WHERE id=?", (self.job.get("target_id") or self.job.get("topic_id"),))
        elif self.event_id:
            target = db.one("SELECT id,title,event_type,what_happened,published_at,product_version,first_party_confirmed FROM events WHERE id=?", (self.event_id,))
        elif self.job.get("target_kind") == "topic":
            target = db.one("SELECT id,title,question FROM topics WHERE id=?", (self.job.get("target_id"),))
        elif self.job.get("target_kind") == "entity":
            target = db.one("SELECT id,name,kind,summary FROM entities WHERE id=?", (self.job.get("target_id"),))
        history = db.query("SELECT m.role,m.body FROM research_messages m JOIN tasks t ON t.id=m.task_id "
                           "WHERE m.session_id=? AND t.id<? AND coalesce(json_array_length(t.job_json,'$.selected_note_ids'),0)=0 "
                           "ORDER BY m.id DESC LIMIT 10", (self.task["session_id"], self.task["id"]))
        context = {
            "prompt_version": self.prompt_version, "utc_time": self.started.isoformat(), "task_kind": self.task["kind"],
            "goal": self.goal, "force_refresh": self.job.get("force_refresh", False), "refresh_required": self.refresh_required(),
            "completion": self.job.get("completion", "形成有原文依据的结论、适用条件与仍待核实的问题"),
            "conditions": self.job.get("conditions", {}), "subquestions": self.job.get("subquestions", []),
            "scope": self.scope, "target": target, "selected_personal_notes": self.notes(), "conversation": list(reversed(history)),
        }
        if self.task.get("context_brief"):
            brief = db.one("SELECT title,body FROM briefs WHERE id=? AND topic_id=?", (self.task["context_brief"], self.task["topic_id"]))
            if brief:
                context["historical_brief"] = {"title": brief["title"], "body": brief["body"][:12000], "usage": "仅供理解历史讨论，关键结论须结合原文。"}
        if self.task["kind"] == "revise":
            context["revision_purposes"] = sorted(station.PURPOSES)
            if self.event_id:
                context["trigger_event"] = db.one("SELECT id,title,event_type,what_happened,published_at,product_version,first_party_confirmed FROM events WHERE id=?", (self.event_id,))
        return context

    def pins(self):
        return {k: self.job.get(k,[]) for k in research.PIN_KEYS}

    def load_archive(self):
        pins = self.pins()
        if not any(pins.values()):
            return knowledge.search(self.goal, self.config.context_chunks)
        chunks = {item["id"]: {**item,"chunk_id":item["id"]} for item in knowledge.ranked_chunks(pins["chunk_ids"])}
        versions = dict.fromkeys(pins["pinned_version_ids"])
        for doc in pins["pinned_document_ids"]:
            versions[knowledge.current_version(doc)] = None
        groups = []
        for version in versions:
            row = db.one("SELECT document_id FROM document_versions WHERE id=?", (version,))
            groups.append(knowledge.search_in_document(row["document_id"],self.goal, version_id=version))
        for entity in pins["pinned_entity_ids"]:
            rows = db.query("""SELECT DISTINCT e.chunk_id FROM current_facts f JOIN fact_evidence e ON f.id=e.fact_id
                JOIN claims cl ON cl.id=e.claim_id JOIN document_versions v ON v.id=cl.document_version_id
                JOIN documents d ON d.id=v.document_id WHERE ? IN (f.subject,f.object)
                AND e.verdict='支持' AND v.content_hash=d.content_hash AND cl.verification!='人工核对发现不符'
                ORDER BY e.chunk_id DESC LIMIT 6""",(entity,))
            groups.append([{**item,"chunk_id":item["id"]} for item in knowledge.ranked_chunks([r["chunk_id"] for r in rows])])
        for i in range(max(map(len,groups),default=0)):
            for group in groups:
                if i<len(group):
                    chunks.setdefault(group[i]["chunk_id"],group[i])
        return [{**item,"pinned":True} for item in chunks.values()]

    async def ranked_archive(self):
        if self.topic_archive is not None:
            return self.topic_archive
        return await asyncio.to_thread(self.load_archive)

    async def recall(self, state):
        self.checkpoint("检索已有领域知识与完整原文")
        chunks = await self.ranked_archive()
        if self.event_id and not any(self.pins().values()):
            seed = knowledge.event_chunks(self.event_id, max(4, self.config.context_chunks // 2))
            present = {item["chunk_id"] for item in seed}
            chunks = (seed + [item for item in chunks if item["chunk_id"] not in present])[:self.config.context_chunks]
        memory = await asyncio.to_thread(knowledge.context, self.goal)
        self.record("研究目标与已有知识", inputs={"goal": self.goal, "scope": self.scope}, outputs={"chunk_ids": [item["chunk_id"] for item in chunks], "knowledge_ids": [item["id"] for item in memory["knowledge"]], "prompt_version": self.prompt_version})
        self.record("原文索引", outputs={"chunks": db.one("SELECT count(*) AS n FROM document_chunks")["n"]})
        context = self.base_context()
        context["existing_knowledge"] = memory
        context["initial_evidence"] = chunks
        if not self.can_read:
            context["mode"] = "仅整理本机已有证据，不使用联网工具。"
        context["recent_searches"] = continuity.cache_candidates(self.task) if self.can_search else []
        return {"messages": [{"role": "system", "content": PLANNING}, {"role": "user", "content": station.encode(context)}], "chunks": chunks, "memory": memory, "round": 0, "calls": [], "visited": [], "no_progress": 0, "errors": [], "finish": {}, "archive_evidence_hash": self.evidence_hash}

    def tool_allowed(self, name):
        if name == "search_web":
            return self.can_search and self.remaining_pages() > 0
        if name == "read_source":
            return self.can_read and (self.remaining_pages() > 0 or db.one(
                "SELECT 1 FROM research_operations WHERE task_id=? AND kind='web_page' LIMIT 1", (self.task["id"],),
            ) is not None)
        return True

    def remaining_pages(self):
        used = db.one("SELECT count(*) AS n FROM research_operations WHERE task_id=? AND kind='web_page'", (self.task["id"],))["n"]
        return max(0, self.cost.web_pages - used)

    def reserve_page(self, url):
        url = continuity.canonical_url(url)
        key = "page:" + continuity.digest(url)
        with db.transaction() as connection:
            if connection.execute("SELECT id FROM research_operations WHERE task_id=? AND operation_key=?", (self.task["id"], key)).fetchone():
                return True
            used = connection.execute("SELECT count(*) FROM research_operations WHERE task_id=? AND kind='web_page'", (self.task["id"],)).fetchone()[0]
            if used >= self.cost.web_pages:
                return False
            connection.execute("INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,created_at,updated_at) "
                               "VALUES(?,?,'web_page','success',?,?,?)", (self.task["id"], key, station.encode({"url": url}), db.now(), db.now()))
            return True

    def planner_tools(self, definitions):
        return [item for item in definitions if self.tool_allowed(item["function"]["name"])]

    async def plan(self, state):
        request_key = f"planner:{self.prompt_version}:{state['round']}"
        if self.saved_request(request_key) is None and (self.exhausted() or state["round"] >= self.config.max_rounds or state["no_progress"] >= 2):
            reason = "达到调查时间或请求额度限制" if self.exhausted() else "已达到轮次上限" if state["round"] >= self.config.max_rounds else "连续两轮未取得新的可用资料"
            self.record("调查停止", outputs={"reason": reason, "rounds": state["round"]})
            return {"finish": {"reason": reason, "complete": True}, "calls": []}
        self.checkpoint(f"收集资料：第 {state['round'] + 1} 轮")

        async def build():
            messages = list(state["messages"])
            progress = {"remaining_requests": self.gateway.remaining(), "reserved_final_requests": self.final_reserve,
                        "round": state["round"] + 1, "unresolved_errors": state["errors"][-4:],
                        "recent_searches": continuity.cache_candidates(self.task) if self.tool_allowed("search_web") else []}
            if self.can_read:
                reservations = db.query("SELECT json_extract(inputs_json,'$.url') AS url FROM research_operations "
                                        "WHERE task_id=? AND kind='web_page' ORDER BY id", (self.task["id"],))
                progress["remaining_web_pages"] = max(0, self.cost.web_pages - len(reservations))
                progress["reserved_web_urls"] = [row["url"] for row in reservations if row["url"]]
            messages.append({"role": "user", "content": station.encode(progress)})
            return {"messages": messages, "tools": self.planner_tools(tool_definitions())}

        prepared = await self.prepare_request(request_key, build)
        messages = prepared["messages"]
        try:
            self.gateway.preflight()
            reply = await self.gateway.complete(messages, tools=prepared["tools"], request_key=request_key, operation="plan")
        except BudgetExceeded as error:
            return {"finish": {"reason": str(error), "complete": False}, "calls": [],
                    "degraded_reason": error.reason, "degraded_detail": str(error)}
        message = reply.message
        calls = (message.get("tool_calls") or [])[:2]
        if not calls:
            return {"messages": messages + [message], "calls": [], "finish": {"reason": reply.text or "资料收集完成", "complete": True}}
        if len(calls) != len(message.get("tool_calls") or []):
            message = {**message, "tool_calls": calls}
        self.record(f"调查计划 {state['round'] + 1}", outputs={"actions": [{"tool": call["function"]["name"], "arguments": call["function"]["arguments"]} for call in calls]})
        return {"messages": messages + [message], "calls": calls}

    async def execute_tool(self, call, state):
        name = call["function"]["name"]
        if name not in TOOLS:
            raise ResearchError("模型请求了未提供的研究工具")
        if (name == "search_web" and not self.can_search) or (name == "read_source" and not self.can_read):
            raise ResearchError("本次研究未启用联网搜索" if name == "search_web" else "本次研究限定为已归档资料")
        model = TOOLS[name][0]
        arguments = model.model_validate_json(call["function"]["arguments"])
        if name == "finish_research":
            return {"finish": arguments.model_dump()}
        identity_arguments = arguments.model_dump()
        if name == "search_web":
            identity_arguments = {"query": continuity.normalized(arguments.query)}
            if continuity.measurement_units(arguments.query):
                identity_arguments["units"] = continuity.measurement_units(arguments.query)
        elif name == "read_source":
            identity_arguments = {"url": continuity.canonical_url(arguments.url)}
        signature = continuity.digest([name, identity_arguments])
        if signature in state["visited"]:
            return {"error": "该操作已经执行，请选择其他资料或结束调查", "signature": signature}
        key = "tool:" + call["id"]
        previous = db.one("SELECT * FROM research_operations WHERE task_id=? AND operation_key=?", (self.task["id"], key))
        if previous and previous["status"] == "success":
            return station.decode(previous["outputs_json"])
        self.checkpoint("读取研究资料：" + name)
        if name == "search_knowledge":
            chunks = await asyncio.to_thread(knowledge.search, arguments.query, None, arguments.include_history)
            result = {"chunks": chunks, "memory": await asyncio.to_thread(knowledge.context, arguments.query)}
        elif name == "search_web":
            available = self.remaining_pages()
            if not available:
                return {"error": "已达到本档位的网页检索上限", "signature": signature}
            sources = await self.gateway.search(arguments.query, request_key="search:" + signature, reuse_query_key=arguments.reuse_query_key,
                                                reserve_requests=self.final_reserve, max_results=min(6, available))
            documents = [dict(url=s.url,title=s.title,published_at=s.published_at) for s in sources if self.reserve_page(s.url)]
            new_ids = {doc["id"] for item in documents if (doc := continuity.document_for_url(item["url"]))}
            result = {"documents":documents,"chunks":[],"status":"checked" if sources else "no_results",
                      **self.gateway.search_checks.get("search:"+signature,{})}
            query_key = hashlib.sha256(station.encode([arguments.query, self.scope]).encode()).hexdigest()
            db.execute("INSERT INTO research_experiences(query_key,query,scope_json,document_ids_json,last_result,last_used_at) VALUES(?,?,?,?,?,?) ON CONFLICT(query_key) DO UPDATE SET document_ids_json=excluded.document_ids_json,last_result=excluded.last_result,last_used_at=excluded.last_used_at", (query_key, arguments.query, station.encode(self.scope), station.encode(list(new_ids)), "检索取得资料" if sources else "本次查询未取得结果", db.now()))
        elif name == "read_source":
            if not self.reserve_page(arguments.url):
                return {"error": "已达到本档位的网页检索上限，只能读取本次已计数的 URL", "signature": signature}
            from .ingest import pipeline
            result = await pipeline.fetch(arguments.url, self.task["id"], force=self.job.get("force_refresh", False))
            result["chunks"] = await asyncio.to_thread(knowledge.search_in_document,result["document_id"],self.goal,
                                                        version_id=result["version_id"])
        elif name == "search_in_document":
            result = {"chunks":await asyncio.to_thread(knowledge.search_in_document,arguments.document_id,
                                                      arguments.query,version_id=arguments.version_id)}
        elif name == "read_evidence":
            chunks = knowledge.ranked_chunks(arguments.chunk_ids)
            if not chunks:
                raise ResearchError("原文片段编号不存在")
            result = {"chunks": [{**item, "chunk_id": item["id"]} for item in chunks]}
        elif name == "inspect_topic":
            topic = db.one("SELECT id,title,question,research_state FROM topics WHERE id=?", (arguments.topic_id,))
            if not topic:
                raise ResearchError("专题不存在")
            result = {"topic": topic, "judgments": db.query("SELECT j.*,v.conclusion,v.boundaries,v.unresolved FROM judgments j JOIN judgment_versions v ON v.id=j.current_version_id WHERE j.topic_id=?", (arguments.topic_id,)), "events": await self.recall_events(topic["question"], topic_id=arguments.topic_id), "chunks": db.query("SELECT DISTINCT c.id AS chunk_id,c.content,c.version_id,d.id AS document_id,d.title,d.url,v.fetched_at,v.extent,v.verification FROM judgments j JOIN judgment_evidence je ON je.version_id=j.current_version_id JOIN claim_evidence ce ON ce.claim_id=je.claim_id JOIN document_chunks c ON c.id=ce.chunk_id JOIN document_versions v ON v.id=c.version_id JOIN documents d ON d.id=v.document_id WHERE j.topic_id=? LIMIT 30", (arguments.topic_id,))}
        else:
            raise ResearchError("未知研究工具")
        result["signature"] = signature
        db.execute("INSERT INTO research_operations(task_id,operation_key,kind,status,inputs_json,outputs_json,created_at,updated_at) VALUES(?,?,?,'success',?,?,?,?) ON CONFLICT(task_id,operation_key) DO UPDATE SET status='success',outputs_json=excluded.outputs_json,updated_at=excluded.updated_at", (self.task["id"], key, name, station.encode(arguments.model_dump()), station.encode(result), db.now(), db.now()))
        return result

    async def act(self, state):
        budget_blocked = None

        async def execute(call):
            nonlocal budget_blocked
            if call["function"]["name"] in {"search_web", "read_source"}:
                async with self.web_lock:
                    if budget_blocked:
                        return budget_blocked
                    try:
                        return await self.execute_tool(call, state)
                    except BudgetExceeded as error:
                        budget_blocked = error
                        return error
            return await self.execute_tool(call, state)

        results = await asyncio.gather(*(execute(call) for call in state["calls"]), return_exceptions=True)
        chunks = {item["chunk_id"]: item for item in state["chunks"]}
        before_ids = set(chunks)
        before = {continuity.content_identity(item["content"]) for item in chunks.values()}
        messages, errors, visited = list(state["messages"]), list(state["errors"]), list(state["visited"])
        finish, degradation = {}, {}
        for call, result in zip(state["calls"], results):
            if isinstance(result, (Cancelled, UnknownOutcome)):
                raise result
            if isinstance(result, BudgetExceeded):
                degradation = {"degraded_reason": result.reason, "degraded_detail": str(result)}
            if isinstance(result, BaseException):
                if not isinstance(result, (ResearchError, httpx.HTTPError, OSError, ValueError)):
                    raise result
                message = knowledge.fetch_error(result)
                result = {"error": message}
                errors.append(message)
                self.record(f"工具失败 {state['round'] + 1} {call['function']['name']}", "failed", outputs=result)
            for chunk in result.get("chunks", []):
                chunks[chunk["chunk_id"]] = {**chunks.get(chunk["chunk_id"],{}),**chunk,"tool":call["function"]["name"]}
            if result.get("signature"):
                visited.append(result["signature"])
            if result.get("finish"):
                finish = result["finish"]
            compact = dict(result)
            if "chunks" in compact:
                compact["chunks"] = compact["chunks"][:8]
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": station.encode(compact)})
        round_number = state["round"] + 1
        self.record(f"调查执行 {round_number}", inputs={"tools": [item["function"]["name"] for item in state["calls"]]}, outputs={"new_chunk_ids": list(set(chunks) - before_ids), "errors": errors[-2:]})
        gained = {continuity.content_identity(item["content"]) for item in chunks.values()} - before
        return {"messages": messages, "chunks": list(chunks.values()), "round": round_number, "visited": visited, "no_progress": 0 if gained else state["no_progress"] + 1,
                "errors": errors, "finish": finish or ({"reason": degradation["degraded_detail"]} if degradation else {}), **degradation}

    async def synthesis_inputs(self, state):
        pinned = set(self.job.get("chunk_ids",[]))
        def priority(item):
            if item["chunk_id"] in pinned:
                return 0
            if item.get("pinned"):
                return 1
            if item.get("tool") in {"read_source","read_evidence","search_in_document"}:
                return 2
            return 3 if item.get("tool") else 4
        ordered = sorted(state["chunks"],key=priority)
        selected = ordered[:max(MAX_SYNTHESIS_CHUNKS, sum(priority(i)<3 for i in ordered))]
        self.record("综合取材范围",outputs={"read":[i["chunk_id"] for i in ordered],
                    "selected":[i["chunk_id"] for i in selected], "uncovered":[i["chunk_id"] for i in ordered[len(selected):]]})
        context = self.base_context()
        full_memory = await asyncio.to_thread(knowledge.context, self.goal)
        memory = {key: full_memory[key] for key in ("knowledge", "judgments", "gaps", "industry") if key in full_memory}
        policy = selection()
        topic_id = self.target_id if self.target_kind == "topic" else None
        event_list = await self.recall_events(self.goal, target_id=self.event_id, topic_id=topic_id)
        context.update(documents=selected, memory=memory, stop=state["finish"], errors=state["errors"],
                       event_types=policy.event_types, known_events=event_list)
        allowance = self.gateway.limits.task_requests
        context["output_limits"] = {"findings": 16 if allowance >= 18 else 10 if allowance >= 12 else 6,
                                    "points": 6 if allowance >= 18 else 4 if allowance >= 12 else 3,
                                    "optional_updates_total": 14 if allowance >= 18 else 8 if allowance >= 12 else 4}
        schema = DraftSubmission.model_json_schema()
        for field in ("findings", "points"):
            schema["$defs"]["Draft"]["properties"][field]["maxItems"] = context["output_limits"][field]
        context["schema"] = schema
        return {"messages": [{"role": "system", "content": SYNTHESIS}, {"role": "user", "content": station.encode(context)}], "chunks": selected, "memory": memory}

    async def recall_events(self, query, *, target_id=None, topic_id=None):
        window = self.started - timedelta(days=max(90, selection().cluster_days))
        return await asyncio.to_thread(knowledge.event_candidates, query, window, self.cost.event_candidates,
                                       target_id=target_id, topic_id=topic_id)

    async def synthesize(self, state):
        if state.get("degraded_reason"):
            return self.fallback_draft(state, state["degraded_reason"], state["degraded_detail"])
        if state["finish"].get("needs_input"):
            draft = Draft(complete=False, completion_notes=state["finish"]["needs_input"])
            return {"draft": draft.model_dump()}
        attempt = int(state.get("synthesis_attempt") or 0)
        request_key = self._synthesis_key(attempt)
        if self.saved_request(request_key) is None:
            error = self.gateway.reached_cost_redline()
            if not error and not self.gateway.remaining():
                error = self.gateway.exhausted_budget()
            if error:
                return self.fallback_draft(state, error.reason, str(error))
        self.checkpoint("整理收集到的资料并生成研究结论")
        prepared = await self.prepare_request(request_key, lambda: self.synthesis_inputs(state))
        try:
            self.writer.preflight()
            reply = await self.writer.complete(prepared["messages"], structured=True, request_key=request_key, operation="synthesis")
        except BudgetExceeded as error:
            return self.fallback_draft(state, error.reason, str(error))
        allowed = [item["chunk_id"] for item in prepared["chunks"]]
        errors = []
        repairs = []
        try:
            draft, errors, repairs = validate_and_salvage_draft(reply.text, allowed, self.scope)
        except ResearchError as first_error:
            draft = None
            errors = [str(first_error)]

        # 仅在缺少可用内容时请求一次格式修正。
        needs_repair = draft is None or (not draft.findings and not draft.points and not draft.answer)
        if needs_repair and self.gateway.remaining() > 1 and self.gateway.reached_cost_redline() is None:
            repair_key = request_key + ":repair"
            repair_payload = {
                "goal": self.goal,
                "allowed_chunk_ids": allowed,
                "validation_errors": errors[:8],
                "previous_draft": reply.text[:8000],
                "schema": DraftSubmission.model_json_schema(),
                "instruction": "请输出合法 JSON（包含 draft 对象，至少填写 answer 或 points 与 findings），不要附加解释文字。",
            }
            try:
                repaired_reply = await self.writer.complete(
                    [{"role": "system", "content": SYNTHESIS}, {"role": "user", "content": station.encode(repair_payload)}],
                    structured=True, request_key=repair_key, operation="synthesis_repair",
                )
                draft, repaired_errors, repaired_notes = validate_and_salvage_draft(repaired_reply.text, allowed, self.scope)
                errors, repairs = repaired_errors, repairs + repaired_notes
            except (Cancelled, UnknownOutcome):
                raise
            except (ResearchError, ValueError) as error:
                errors.append(str(error))

        incomplete = {}
        if draft is None or not (draft.findings or draft.points or draft.answer):
            draft = unverified_draft(reply.text)
            incomplete = {"degraded_reason": "invalid_output", "degraded_detail": draft.completion_notes}
            repairs.append(draft.completion_notes)

        if errors or repairs:
            self.record("结果整理与容错修复", "success", outputs={"errors": errors[:10], "repairs": repairs[:10]})
        self.record("研究结果整理", "success", {"chunk_ids": allowed, "prompt_version": self.prompt_version}, {"draft": draft.model_dump()})
        return {"draft": draft.model_dump(), "chunks": prepared["chunks"], "memory": prepared["memory"], **incomplete}

    def fallback_draft(self, state, reason, detail):
        if state.get("draft"):
            return {"degraded_reason": reason, "degraded_detail": detail}
        findings, points = [], []
        material = sorted(state["chunks"], key=lambda c: not (c.get("pinned") or c.get("tool")))
        for chunk in material[:12]:
            statement = chunk["content"].strip()[:500]
            if len(statement) < 2:
                continue
            ref = str(len(findings) + 1)
            findings.append(Finding(ref=ref, statement=statement, label="待核实", chunk_ids=[chunk["chunk_id"]]))
            points.append(Point(category="来源陈述", text=statement, finding_refs=[ref]))
        draft = Draft(findings=findings, points=points, complete=False, completion_notes=detail)
        return {"draft": draft.model_dump(), "degraded_reason": reason, "degraded_detail": detail}

    def _find_existing_knowledge(self, statement, conditions, memory_items):
        identity = continuity.content_identity(statement)
        for item in memory_items:
            if item.get("status") != "supported":
                continue
            if continuity.content_identity(item["body"]) == identity and continuity.compatible_conditions(
                station.decode(item.get("conditions_json")), conditions,
            ):
                return item["id"]
        return None

    def publish(self, draft, chunks, accepted, memory, update_errors):
        references, fact_references, knowledge_ids = {}, {}, []
        memory_items = memory.get("knowledge", []) if isinstance(memory, dict) else []
        for ref, finding in accepted.items():
            claim_ids = []
            for chunk_id in finding.chunk_ids:
                chunk = chunks[chunk_id]
                claim_id = station.save_claim(chunk["document_id"], chunk["version_id"], finding.statement, chunk["content"], finding.label)
                claim_ids.append(claim_id)
                db.execute(
                    "INSERT INTO claim_evidence(claim_id,chunk_id,task_id,verdict,reason,created_at) VALUES(?,?,?,'supported','依据已归档原文片段整理',?) "
                    "ON CONFLICT(claim_id,chunk_id) DO UPDATE SET verdict=excluded.verdict,reason=excluded.reason,task_id=excluded.task_id",
                    (claim_id, chunk_id, self.task["id"], db.now()),
                )
                db.execute("INSERT OR IGNORE INTO document_task_links(document_id,task_id) VALUES(?,?)", (chunk["document_id"], self.task["id"]))
            references[ref] = list(dict.fromkeys(claim_ids))
            if finding.label not in FACT_LABELS:
                continue
            fact_references[ref] = references[ref]
            existing_id = self._find_existing_knowledge(finding.statement, finding.conditions, memory_items)
            identifier = knowledge.put_knowledge(
                finding.statement,
                finding.kind,
                fact_references[ref],
                self.task["id"],
                finding.conditions,
                self.job.get("target_id") if self.job.get("target_kind") == "topic" else self.job.get("topic_id"),
                self.job.get("target_id") if self.job.get("target_kind") == "entity" else None,
                "依据收集到的公开资料自动整理",
                existing_id=existing_id,
                change_type="existing" if existing_id else "new",
            )
            knowledge_ids.append(identifier)

        def resolve_fact_claims(refs):
            ids = [cid for r in refs for cid in fact_references.get(r, [])]
            return list(dict.fromkeys(ids))

        event_ids, revision_ids = [], []
        if self.event_id:
            versions = {item["version_id"] for item in knowledge.event_documents(self.event_id)}
            with db.transaction() as connection:
                for identifiers in fact_references.values():
                    for identifier in identifiers:
                        if connection.execute("SELECT document_version_id FROM claims WHERE id=?", (identifier,)).fetchone()[0] in versions:
                            connection.execute("INSERT OR IGNORE INTO event_claims(event_id,claim_id) VALUES(?,?)", (self.event_id, identifier))
            event_ids.append(self.event_id)

        for event in draft.events:
            claim_ids = resolve_fact_claims(event.claim_refs)
            if not claim_ids:
                continue
            try:
                cited = [chunks[cid] for ref in event.claim_refs if ref in accepted for cid in accepted[ref].chunk_ids]
                event_id, _ = save_research_event(event, cited, claim_ids, self.scope)
                if event_id not in event_ids:
                    event_ids.append(event_id)
            except (ResearchError, ValueError) as error:
                update_errors.append("行业事件未保存：" + str(error))

        scope_topic_ids = {item["id"] for item in self.scope.get("topics", [])}
        for proposal in draft.judgments:
            if proposal.topic_id not in scope_topic_ids:
                continue
            supports = resolve_fact_claims(proposal.supporting_refs)
            opposes = resolve_fact_claims(proposal.opposing_refs)
            if not supports and not opposes:
                update_errors.append("专题判断缺少公开披露或厂商宣称依据，未保存：" + proposal.conclusion[:80])
                continue
            revision_event_id = self.job.get("trigger_event_id") or (event_ids[0] if event_ids else None)
            try:
                identifier, created = station.revise(
                    proposal.topic_id, proposal.purpose, proposal.conclusion, proposal.status,
                    proposal.boundaries, proposal.unresolved,
                    ("整理已有证据：" if self.task["kind"] == "revise" else "研究证据更新：") + proposal.reason,
                    revision_event_id, supports, opposes,
                )
            except (ResearchError, ValueError) as error:
                update_errors.append("专题判断未保存：" + str(error))
                continue
            if created:
                revision_ids.append(identifier)
            knowledge_ids.append(knowledge.put_knowledge(
                proposal.conclusion, "专题判断", supports + opposes, self.task["id"],
                {"purpose": proposal.purpose, "boundaries": proposal.boundaries},
                topic_id=proposal.topic_id, reason=proposal.reason,
            ))

        for proposal in draft.proposals:
            if proposal.finding_ref not in fact_references:
                continue
            ref_finding = accepted[proposal.finding_ref]
            document_id = chunks[ref_finding.chunk_ids[0]]["document_id"] if ref_finding and ref_finding.chunk_ids else None
            db.execute(
                "INSERT INTO watchlist_proposals(kind,name,reason,document_id,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(kind,name) DO UPDATE SET reason=excluded.reason,document_id=coalesce(excluded.document_id,watchlist_proposals.document_id)",
                (proposal.kind, proposal.name, (proposal.question + "\n" if proposal.question else "") + proposal.reason, document_id, db.now()),
            )

        gaps = []
        for gap in draft.gaps:
            claim_ids = resolve_fact_claims(gap.finding_refs)
            try:
                gaps.append(research.save_gap(gap, self.task, claim_ids))
            except ResearchError:
                pass

        with db.transaction() as connection:
            reviewed_chunks = {cid for finding in accepted.values() for cid in finding.chunk_ids}
            for chunk_id in reviewed_chunks:
                if self.job.get("chunk_ids"):
                    connection.execute("UPDATE document_chunks SET processing_state='reviewed' WHERE id=?", (chunk_id,))
                connection.execute(
                    "INSERT INTO evidence_processing(chunk_id,context_key,task_id,status) VALUES(?,?,?,'reviewed') "
                    "ON CONFLICT(chunk_id,context_key) DO UPDATE SET task_id=excluded.task_id,status=excluded.status",
                    (chunk_id, continuity.processing_context(self.job), self.task["id"]),
                )
            connection.execute("UPDATE ingestion_queue SET extraction_state='reviewed' WHERE version_id IN (SELECT version_id FROM document_chunks GROUP BY version_id HAVING sum(processing_state='pending')=0)")
        return references, fact_references, knowledge_ids, event_ids, revision_ids, gaps

    async def commit(self, state):
        self.checkpoint("保存私有研究结果" if self.private else "保存研究结论与收集到的资料")
        draft = Draft.model_validate(state["draft"])
        chunks = {item["chunk_id"]: item for item in state["chunks"]}
        accepted = {}
        update_errors = []
        for finding in draft.findings:
            valid_cids = [cid for cid in finding.chunk_ids if cid in chunks]
            if not valid_cids:
                continue
            if db.one("SELECT id FROM claims WHERE statement=? AND verification='人工核对发现不符'", (finding.statement,)):
                update_errors.append("人工核验已指出该说法与原文不符，未再次采纳：" + finding.statement)
                continue
            accepted[finding.ref] = finding.model_copy(update={"chunk_ids": valid_cids})

        if self.private:
            references = {ref: [] for ref in accepted}
            fact_references = {}
            knowledge_ids, event_ids, revision_ids, gaps = [], [], [], []
        else:
            references, fact_references, knowledge_ids, event_ids, revision_ids, gaps = self.publish(
                draft, chunks, accepted, state.get("memory") or {}, update_errors,
            )

        points = []
        for index, point in enumerate(draft.points):
            refs = [ref for ref in point.finding_refs if ref in accepted]
            cited = list(dict.fromkeys(cid for ref in refs for cid in references.get(ref, [])))
            points.append({**point.model_dump(), "finding_refs": refs, "index": index, "claim_ids": cited})
            if not self.private and point.category == "分析判断" and refs and set(refs) <= fact_references.keys():
                fact_claim_ids = list(dict.fromkeys(cid for ref in refs for cid in fact_references[ref]))
                knowledge_ids.append(knowledge.put_knowledge(
                    point.text, "研究分析", fact_claim_ids, self.task["id"],
                    topic_id=self.job.get("topic_id"), reason="基于收集到的公开资料生成分析结论",
                ))

        # 若未生成 points 但有 findings，自动把 findings 组织为结论要点，确保页面有完整可读正文。
        if not points and accepted and not draft.answer:
            for index, (ref, finding) in enumerate(accepted.items()):
                points.append({
                    "category": "来源陈述",
                    "text": finding.statement,
                    "finding_refs": [ref],
                    "index": index,
                    "claim_ids": references.get(ref, []),
                })

        uncertainties = list(dict.fromkeys(draft.uncertainties))
        degraded_reason = state.get("degraded_reason")
        has_content = bool(points or draft.answer or accepted)
        complete = bool(draft.complete) and has_content and not state["finish"].get("needs_input") and not degraded_reason

        output = ["## 研究结论"]
        if draft.answer:
            output.append(draft.answer)
        for point in points:
            citations = {}
            for ref in point["finding_refs"]:
                finding = accepted[ref]
                label = f"（{finding.label}）" if finding.label not in FACT_LABELS else ""
                for chunk_id in finding.chunk_ids:
                    chunk = chunks[chunk_id]
                    document_id, version_id, url = chunk["document_id"], chunk["version_id"], chunk["url"]
                    saved_url = f"/documents/{document_id}?version={version_id}#chunk-{chunk_id}"
                    citations.setdefault((chunk_id, label), f"[外部原文链接 · {urlsplit(url).hostname}](<{url}>)（[本地归档原文]({saved_url})）{label}")
            suffix = ("\n\n" + " ".join(citations.values())) if citations else ""
            output.append(f"### {point['category']}\n\n{point['text']}{suffix}")
        if not has_content:
            output.append("现有资料不足以形成有效回答，已保留本次收集的资料记录。")

        if draft.completion_notes:
            output.extend(["## 整理说明", draft.completion_notes])
        if degraded_reason and state.get("degraded_detail"):
            output.extend(["## 额度或中断提示", state["degraded_detail"]])
        if state["finish"].get("needs_input"):
            output.extend(["## 需要补充", state["finish"]["needs_input"]])
        if uncertainties:
            output.extend(["## 待进一步了解", "\n".join("- " + value for value in uncertainties)])
        if draft.gaps:
            output.extend(["## 后续可关注问题", "\n".join("- " + item.question for item in draft.gaps)])
        if update_errors:
            output.extend(["## 未采纳的条目", "\n".join("- " + value for value in update_errors)])
        body = "\n\n".join(output)

        used_chunk_ids = {cid for finding in accepted.values() for cid in finding.chunk_ids}
        summary_text = draft.answer[:600] if draft.answer else "\n".join(item["text"] for item in points[:3])
        result = {
            "answer": body,
            "summary": summary_text,
            "points": points,
            "complete": complete,
            "outcome": "needs_input" if state["finish"].get("needs_input") else "complete" if complete else "partial",
            "needs_input": state["finish"].get("needs_input", ""),
            "uncertainties": uncertainties,
            "completion_notes": draft.completion_notes,
            "stop_reason": state["finish"].get("reason"),
            "document_ids": list(dict.fromkeys(chunks[cid]["document_id"] for cid in used_chunk_ids)),
            "inspected_document_ids": list(dict.fromkeys(chunk["document_id"] for chunk in state["chunks"])),
            "chunk_ids": list(used_chunk_ids),
            "knowledge_ids": list(dict.fromkeys(knowledge_ids)),
            "gap_ids": gaps,
            "event_ids": event_ids,
            "revision_ids": revision_ids,
            "rounds": state["round"],
            "prompt_version": self.prompt_version,
        }
        if self.evidence_hash is not None:
            result["evidence_hash"] = self.evidence_hash
        if degraded_reason:
            result.update(degraded_reason=degraded_reason, degraded_detail=state["degraded_detail"], draft=draft.model_dump())
        result["changes"] = [] if self.private else db.query("SELECT item_id,change_type,related_id,reason FROM knowledge_changes WHERE task_id=?", (self.task["id"],))
        checks = [station.decode(item["outputs_json"]).get("checked_at") for item in db.query("SELECT outputs_json FROM research_operations WHERE task_id=? AND kind IN ('search_web','read_source') AND status='success'", (self.task["id"],))]
        checked_times = [value for value in checks if value]
        if checked_times:
            result["checked_at"] = min(checked_times)
        if not self.private:
            self.record("知识保存", outputs={"knowledge_ids": result["knowledge_ids"], "gap_ids": gaps, "events": event_ids, "revisions": revision_ids})
        self.finish_result(result, body)
        return {"outcome": result}

    def finish_result(self, result, body, *, verify_cached_evidence=False):
        with db.transaction() as connection:
            if verify_cached_evidence:
                current = self.cached_evidence(connection)
                if current != result:
                    return False
            if self.task["kind"] == "onboard" and not self.private:
                result["companies"] = connection.execute("SELECT count(*) FROM watchlist_proposals WHERE kind='company'").fetchone()[0]
                result["topics"] = connection.execute("SELECT count(*) FROM watchlist_proposals WHERE kind='topic'").fetchone()[0]
            progress = (
                "证据版本未变化，已复用研究结果" if result.get("skipped_reason")
                else "研究完成" if result["complete"]
                else "部分完成（已保存收集到的资料与草稿）"
            )
            task_status = "success" if result["complete"] else "partial"
            task_state.complete(connection,self.task["id"],progress,status=task_status,result=result,body=body)
            if not connection.execute("SELECT id FROM research_messages WHERE task_id=? AND role='assistant'", (self.task["id"],)).fetchone():
                connection.execute("INSERT INTO research_messages(session_id,task_id,role,body,created_at) VALUES(?,?,'assistant',?,?)", (self.task["session_id"], self.task["id"], body, db.now()))
            else:
                connection.execute("UPDATE research_messages SET body=? WHERE task_id=? AND role='assistant'", (body, self.task["id"]))
            connection.execute("UPDATE research_sessions SET status=?,updated_at=? WHERE id=?", (result["outcome"], db.now(), self.task["session_id"]))
            connection.execute("UPDATE research_questions SET status=?,updated_at=? WHERE task_id=?", ("answered" if result["complete"] else "partial", db.now(), self.task["id"]))
            if (self.evidence_hash is not None and not result.get("skipped_reason")
                    and not result.get("degraded_reason")
                    and not result.get("needs_input")
                    and supported_knowledge(connection, result)
                    and self.evidence_hash == self.current_evidence_hash(connection)):
                connection.execute(
                    "INSERT INTO research_evidence_versions VALUES(?,?,?,?,?) "
                    "ON CONFLICT(target_kind,target_id,request_hash) DO UPDATE SET evidence_hash=excluded.evidence_hash,task_id=excluded.task_id",
                    (self.target_kind, self.target_id, self.evidence_request(), self.evidence_hash, self.task["id"]),
                )
            if not self.private:
                from .ingest import discoveries
                discoveries.research(connection,self.task["id"],result.get("knowledge_ids",[]),result.get("event_ids",[]))
                research.finish_gap(self.task, result["complete"], connection=connection)
        if self.private or result.get("skipped_reason"):
            return True
        used_documents = set(result["document_ids"])
        for experience in db.query("SELECT id,document_ids_json FROM research_experiences"):
            if set(station.decode(experience["document_ids_json"])) & used_documents:
                db.execute("UPDATE research_experiences SET useful_count=useful_count+?,failure_count=failure_count+? WHERE id=?", (int(bool(result["knowledge_ids"])), int(not result["complete"]), experience["id"]))
        return True

    def _synthesis_key(self, attempt=0):
        return f"synthesis:json:{self.prompt_version}" if attempt <= 0 else f"synthesis:json:{self.prompt_version}:{attempt}"

    def _next_synthesis_attempt(self, state):
        attempt = int(state.get("synthesis_attempt") or 0)
        while db.one(
            "SELECT id FROM research_operations WHERE task_id=? AND operation_key=? AND status='success'",
            (self.task["id"], self._synthesis_key(attempt)),
        ):
            attempt += 1
        return attempt

    def restart_completed_state(self, state):
        next_attempt = self._next_synthesis_attempt(state)
        if not state.get("chunks") or bool(state.get("finish", {}).get("needs_input")):
            next_round = state.get("round", 0)
            while db.one(
                "SELECT id FROM research_operations WHERE task_id=? AND operation_key=? AND status='success'",
                (self.task["id"], f"planner:{self.prompt_version}:{next_round}"),
            ) and next_round < self.config.max_rounds:
                next_round += 1
            return "recall", {
                "round": next_round, "calls": [], "no_progress": 0, "errors": [],
                "finish": {}, "draft": {}, "outcome": {}, "degraded_reason": "", "degraded_detail": "",
                "synthesis_attempt": next_attempt,
            }
        # 兼容升级前停在已移除 review 节点的旧断点：已有草稿且尚未 commit 时，直接进入 commit。
        if state.get("draft") and not state.get("outcome") and not state.get("degraded_reason"):
            return "synthesize", {
                "draft": state["draft"],
                "errors": [], "degraded_reason": "", "degraded_detail": "",
            }
        return "plan", {
            "calls": [], "errors": [],
            "finish": state.get("finish") or {"reason": "继续整理已保存资料", "complete": True},
            "draft": {}, "outcome": {}, "degraded_reason": "", "degraded_detail": "",
            "synthesis_attempt": next_attempt,
        }

    def reusable_result(self):
        if self.task["kind"] not in {"interactive", "question"} or self.private or self.job.get("force_refresh") or any(word in self.goal for word in ("最新", "今日", "近期", "最近")):
            return None
        candidates = db.query("SELECT id,result_json,job_json,finished_at FROM tasks WHERE prompt=? AND context_brief IS ? AND status='success' AND id!=? ORDER BY id DESC LIMIT 10",
                              (self.goal, self.task.get("context_brief"), self.task["id"]))
        for candidate in candidates:
            job = station.decode(candidate["job_json"])
            result = station.decode(candidate["result_json"])
            checked_at = result.get("checked_at") or candidate["finished_at"]
            if not checked_at or datetime.fromisoformat(checked_at) < datetime.now(timezone.utc) - timedelta(hours=self.config.query_cache_hours):
                continue
            if any(job.get(k,[]) != self.job.get(k,[]) for k in research.PIN_KEYS):
                continue
            if not result.get("complete") or result.get("prompt_version") != PROMPT_VERSION or not result.get("knowledge_ids") or job.get("conditions", {}) != self.job.get("conditions", {}) or job.get("target_kind") != self.job.get("target_kind") or job.get("target_id") != self.job.get("target_id"):
                continue
            if job.get("selected_note_ids") or job.get("scope") != self.scope or any(job.get(key) != self.job.get(key) for key in ("purpose", "completion", "subquestions")):
                continue
            items = [continuity.canonical_knowledge(identifier) for identifier in result["knowledge_ids"]]
            chunks = knowledge.ranked_chunks(result.get("chunk_ids", []))
            if not chunks or any(item is None or item["status"] != "supported" for item in items) or any(item is None or not knowledge.fresh(item) for item in chunks):
                continue
            if any(knowledge.current_version(item["document_id"]) != item["version_id"] for item in chunks):
                continue
            result["knowledge_ids"] = list(dict.fromkeys(item["id"] for item in items))
            result["checked_at"] = checked_at
            result["changes"] = []
            result["answer"] = f"已有答案及证据仍在查询复用期限内，本次没有新增内容。\n\n[查看已有研究答案](/tasks/{candidate['id']})\n\n上次完成时间：{checked_at}。需要立即检查变化时请选择“检查最新资料”。"
            return {**result, "reused_task_id": candidate["id"]}
        return None


def _research_event_target(event, event_type):
    # 模型提供的编号可能缺失或指向其他事件。按实际写入时使用的别名核对目标。
    def lookup(key):
        row = db.one("""
            SELECT id, state, canonical_event_id, event_type, product_version FROM events
            WHERE id=coalesce((SELECT event_id FROM event_aliases WHERE identity_key=?),
                              (SELECT id FROM events WHERE identity_key=?))
        """, (key, key))
        if not row:
            return None, ""
        if row["state"] != "active" or row["canonical_event_id"] is not None:
            raise ResearchError("事件已停用或尚未确认，未关联新证据")
        suffix = []
        if row["event_type"] != event_type:
            suffix.append(event_type)
        if version and row["product_version"] and version != station.normalized(row["product_version"]):
            suffix.append(version)
        return row["id"], "|".join(suffix)

    version = station.normalized(event.version)
    key = station.normalized(event.identity_key)
    identifier, suffix = lookup(key)
    if suffix:
        key = f"{key}|{suffix}"
        identifier, conflict = lookup(key)
        if conflict:
            raise ResearchError("事件别名对应的类型或版本不一致，未关联新证据")
    return key, identifier


def save_research_event(event, chunks, claim_ids, scope):
    event_type = event.event_type if event.event_type in selection().event_types else "其他"
    valid_topics = sorted(set(event.topic_ids) & {item["id"] for item in scope.get("topics", [])})
    identity_key, existing_event_id = _research_event_target(event, event_type)
    occurred = supported_event_date(event.occurred_at, chunks)
    entities = [station.entity(item.kind, item.name, brand=item.brand, variant=item.variant) for item in event.entities]
    return station.add_event(
        {**event.model_dump(), "identity_key": identity_key, "event_type": event_type, "topic_ids": valid_topics, "occurred_at": occurred, "background": True},
        claim_ids, entities, valid_topics, existing_event_id,
    )


def supported_event_date(value, chunks=None):
    if not value:
        return None
    try:
        day = datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
        return day.isoformat()
    except ValueError:
        return None


def route_plan(state):
    return "synthesize" if state.get("finish") or not state.get("calls") else "act"


def route_act(state):
    return "synthesize" if state.get("finish") else "plan"


async def perform(task):
    run = ResearchRun(task)
    reused = await asyncio.to_thread(run.unchanged_evidence)
    if reused:
        run.checkpoint("底层证据未变化，复用已有研究")
        if run.finish_result(reused, reused["answer"], verify_cached_evidence=True):
            run.record("复用证据版本", outputs={"task_id": reused["reused_task_id"], "evidence_hash": run.evidence_hash})
            return
    reused = run.reusable_result()
    if reused:
        run.record("复用有效研究", outputs={"task_id": reused["reused_task_id"], "knowledge_ids": reused["knowledge_ids"]})
        run.finish_result(reused, reused["answer"])
        return
    builder = StateGraph(State)
    for name in ("recall", "plan", "act", "synthesize", "commit"):
        builder.add_node(name, getattr(run, name))
    builder.add_edge(START, "recall")
    builder.add_edge("recall", "plan")
    builder.add_conditional_edges("plan", route_plan)
    builder.add_conditional_edges("act", route_act)
    builder.add_edge("synthesize", "commit")
    builder.add_edge("commit", END)
    async with AsyncSqliteSaver.from_conn_string(str(DATA / "researcher.sqlite3")) as saver:
        graph = builder.compile(checkpointer=saver)
        config = {"configurable": {"thread_id": f"research:{task['id']}:{task['created_at']}"}, "recursion_limit": 80}
        snapshot = await graph.aget_state(config)
        if snapshot.values and run.job.get("context_policy_version") != research.CONTEXT_POLICY_VERSION:
            previous_private = db.one("SELECT id FROM tasks WHERE session_id=? AND id<? AND json_array_length(job_json,'$.selected_note_ids')>0 LIMIT 1", (task["session_id"], task["id"]))
            if run.private or previous_private:
                raise ResearchError("已有研究进度可能包含个人批注，请在会话中发起新一轮研究")
        if snapshot.values and run.topic_archive is not None and snapshot.values.get("archive_evidence_hash") != run.evidence_hash:
            run.evidence_hash = None
        if snapshot.values and (not snapshot.next or any(node not in graph.nodes for node in snapshot.next)):
            as_node, patch = run.restart_completed_state(snapshot.values)
            await graph.aupdate_state(config, patch, as_node=as_node)
        await graph.ainvoke(None if snapshot.values else {}, config, durability="sync")
