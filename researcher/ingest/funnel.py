import asyncio
from typing import Literal
from datetime import datetime, timedelta, timezone

import httpx
from lxml import etree
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator
from pypdf.errors import PdfReadError

from .. import continuity, db, knowledge, station
from ..atlas import Kind, visible_text
from ..config import resolve_route
from ..industry import prompt
from ..providers import (
    BudgetExceeded,
    Gateway,
    ResearchError,
    UnknownOutcome,
    completion_choice,
    completion_text,
    structured_json,
    yield_to_manual,
)
from .collectors import (
    article,
    detail_date,
    matches_prefix,
    parse_date,
    source_config,
    stamp,
)
from .gate import (
    BODY_GATE_LABELS,
    body_gate,
    existing_item,
    known_document,
    processing_source,
    publication_state,
    publisher_for,
    publishers,
)


def contains_quote(content,quote):
    value = station.normalized(quote)
    return len(value)>=4 and (value in station.normalized(content) or value in station.normalized(visible_text(content)))


class Assessment(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reason: str = Field(default="已完成评估", max_length=500)


class Prefilter(Assessment):
    keep: bool


class Score(Assessment):
    relevance: int = Field(ge=0, le=20)
    novelty: int = Field(ge=0, le=30)
    impact: int = Field(ge=0, le=20)
    evidence: int = Field(ge=0, le=20)
    timeliness: int = Field(ge=0, le=10)
    kind: Literal["news", "reference", "case"]
    current: bool = Field(strict=True)
    applicability: str = Field(max_length=600)
    addition: str = Field(max_length=600)
    overlap: str = Field(max_length=500)
    quote: str = Field(max_length=1200)

    @property
    def score(self):
        return self.relevance + self.novelty + self.impact + self.evidence + self.timeliness

    def rejection(self, content, published, discovered, policy, manual=None):
        if (self.score if manual is None else manual) < policy.threshold("T1", ""):
            return "信息价值不足"
        if not self.relevance or not self.novelty or not self.addition.strip():
            return "没有可确认的相关新增信息"
        if not self.evidence or not contains_quote(content,self.quote):
            return "核心引文缺失或与原文不符"
        if self.kind == "news":
            if not published or not timedelta(0) <= discovered - published <= timedelta(hours=policy.freshness_hours):
                return "动态缺少可信日期或超过时效"
        elif not self.current or not contains_quote(content,self.applicability):
            return "缺少当前适用依据"
        return ""


class NamedEntity(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: Kind = "产品型号"
    brand: str = Field(default="", max_length=120)
    variant: str = Field(default="", max_length=100)
    name: str = Field(min_length=1, max_length=120)


class Writeup(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=1, max_length=180)
    summary: str = Field(min_length=1, max_length=700)
    importance_reason: str = Field(default="", max_length=700)
    event_type: str = Field(default="其他", max_length=80)
    tags: list[str] = Field(default_factory=list, max_length=3)
    version: str = Field(default="", max_length=80)
    entities: list[NamedEntity] = Field(default_factory=list, max_length=8)
    topic_ids: list[int] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def validate_category(self, info: ValidationInfo):
        if info.context:
            allowed = set(info.context["event_types"])
            if self.event_type not in allowed:
                self.event_type = "其他" if "其他" in allowed else next(iter(allowed))
            self.tags = [tag for tag in dict.fromkeys(self.tags) if tag in allowed and tag != self.event_type]
        return self


def model_request(stage, payload, result_model):
    prompt_name = "score" if stage in ("score", "score_1", "score_2") else stage
    route = "cluster" if stage == "write" else prompt_name
    instruction = prompt(prompt_name)
    schema = result_model.model_json_schema()
    version = continuity.digest([instruction, schema, "正文摘要"] if stage == "write" else [instruction, schema])[:20]
    messages = [{"role": "system", "content": instruction},
                {"role": "user", "content": station.encode({"data": payload, "output_schema": schema})}]
    return route, version, messages


def assessment_row(item_id, stage, version, route, task_id, messages):
    data = station.decode(messages[1]["content"])
    if "content" in data["data"]:
        data["data"]["digest"] = continuity.text_hash(data["data"].pop("content"))
        messages = [messages[0],dict(messages[1],content=station.encode(data))]
    with db.transaction() as connection:
        connection.execute("INSERT OR IGNORE INTO item_evaluations(item_id,stage,prompt_version,route,task_id,request_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                           (item_id, stage, version, route, task_id, station.encode(messages), db.now(), db.now()))
        return dict(connection.execute("SELECT * FROM item_evaluations WHERE item_id=? AND stage=? AND prompt_version=?", (item_id, stage, version)).fetchone())


def save_assessment(row, value):
    result = value.model_dump()
    if isinstance(value, Score):
        result["score"] = value.score
    db.execute("UPDATE item_evaluations SET status='success',score=?,reason=?,result_json=?,updated_at=? WHERE id=?",
               (result.get("score"), result.get("reason", ""), station.encode(result), db.now(), row["id"]))
    return value


def stored_response(row, result_model):
    previous = db.one("SELECT status,outputs_json FROM research_operations WHERE task_id=? AND operation_key=?", (row["task_id"], f"feed:{row['id']}"))
    if not previous or previous["status"] in {"blocked", "retry_authorized"}:
        return None
    if previous["status"] == "success":
        choice = completion_choice(station.decode(previous["outputs_json"]))
        if choice.get("finish_reason") == "length":
            raise ResearchError("模型输出达到上限，需要人工继续处理")
        return parse_assessment(row, result_model, completion_text(choice["message"]) or "")
    if previous["status"] in {"unknown", "running"}:
        raise UnknownOutcome("此前评分请求的结果未知，需要人工继续处理")
    raise ResearchError("此前模型结果未通过校验或请求失败，需要人工继续处理")


def parse_assessment(row, result_model, text):
    messages = station.decode(row["request_json"])
    context = station.decode(messages[1]["content"])["data"]
    return result_model.model_validate(structured_json(text), context=context)


async def evaluate(task_id, item_id, stage, payload, result_model, semaphore):
    route, version, messages = model_request(stage, payload, result_model)
    if "content" in payload:
        version = continuity.digest([version,payload])[:20]
    row = assessment_row(item_id, stage, version, route, task_id, messages)
    if row["status"] == "success":
        return result_model.model_validate_json(row["result_json"])
    if row["status"] == "unknown":
        raise UnknownOutcome("此前请求的计费和结果未知，请在漏斗诊断中确认后继续处理")
    if row["status"] == "failed":
        db.execute("UPDATE item_evaluations SET status='pending',reason='',updated_at=? WHERE id=?", (db.now(), row["id"]))
        db.execute("UPDATE research_operations SET status='retry_authorized',updated_at=? WHERE task_id=? AND operation_key=?",
                   (db.now(), row["task_id"], f"feed:{row['id']}"))
    try:
        saved = stored_response(row, result_model)
    except (ValueError, ResearchError, KeyError, TypeError) as error:
        record_evaluation_error(row, error)
        if isinstance(error, ResearchError):
            raise
        raise ResearchError("此前模型返回内容未通过校验") from error
    if saved is not None:
        return save_assessment(row, saved)
    async with semaphore:
        yield_to_manual()
        effective = resolve_route(route)
        gateway = Gateway(effective.profile, task_id, effective, row["id"])
        key = f"feed:{row['id']}"
        db.execute("UPDATE item_evaluations SET task_id=?,route=?,updated_at=? WHERE id=?", (task_id, route, db.now(), row["id"]))
        try:
            reply = await gateway.complete(messages, structured=True, request_key=key, operation=stage)
            with gateway.validate_result(key):
                result = parse_assessment(row, result_model, reply.text)
        except BudgetExceeded:
            raise
        except (ValueError, ResearchError, KeyError, TypeError) as error:
            record_evaluation_error(row, error)
            if isinstance(error, ResearchError):
                raise
            raise ResearchError("模型返回内容未通过校验") from error
    return save_assessment(row, result)


async def write_summary(item, content, topics, policy, call):
    payload = {"content": sample_content(content), "tier": item["tier"], "event_types": policy.event_types, "topics": topics}
    route, version, _ = model_request("write", payload, Writeup)
    model = resolve_route(route)
    namespace = "summary:" + continuity.digest([version, model.profile.provider, str(model.profile.base_url or model.profile.cli_path or ""),
                                                  model.profile.model, model.reasoning_effort, model.output_tokens,
                                                  {key: value for key, value in payload.items() if key != "content"}])
    content_hash = continuity.text_hash(content)
    cached = continuity.cache_get(namespace, content_hash)
    if cached is not None:
        return Writeup.model_validate_json(cached, context=payload)
    summary = await call("write", payload, Writeup)
    continuity.cache_put(namespace, content_hash, summary.model_dump_json())
    return summary


def reject_body(item, reason):
    db.execute("UPDATE feed_items SET state='prefiltered_out',gate_reason=?,updated_at=?,error='',next_attempt_at=NULL "
               "WHERE id=? AND state=? AND manual_score IS NULL", (reason, db.now(), item["id"], item["state"]))


def record_evaluation_error(row, error):
    status = "unknown" if isinstance(error, UnknownOutcome) else "failed"
    reason = str(error) if isinstance(error, ResearchError) else "结构化模型返回内容未通过校验"
    db.execute("UPDATE item_evaluations SET status=?,reason=?,updated_at=? WHERE id=?", (status, reason, db.now(), row["id"]))


def sample_content(content, limit=24000):
    if len(content) <= limit:
        return content
    # 覆盖目录、正文中段的表格和各章节，以及末尾的限制条件和修订记录。
    width = limit // 6
    blocks = [content[:width]]
    for i in range(1,5):
        part = content[width+(i-1)*(len(content)-2*width)//4:width+i*(len(content)-2*width)//4]
        lines = [s for s in part.splitlines() if "|" in s or any(k in s.lower() for k in
                 ("tops","pcie","compatib","support","release","deployment","采用","支持","接口","规格","部署","版本"))]
        blocks.append(("\n".join(lines)[:width//2] + "\n" + part[:width//2]) if lines else part[:width])
    return "\n…\n".join([*blocks,content[-width:]])




def assessment_payload(item, content):
    return {"title": item["title"], "url": item["canonical_url"], "published_at": item["published_at"],
            "tier": item["tier"], "category": item["category"], "content": sample_content(content)}


async def prepare_original(item, source, client, policy):
    config = source_config(source)
    resource = await article(client,config,item["canonical_url"])
    declared = await asyncio.to_thread(detail_date,resource,config)
    published = None if item["gate_reason"]=="inferred_date" else parse_date(item["published_at"])
    if declared and (not published or declared < published):
        published = declared
    with db.transaction() as c:
        current = c.execute("SELECT * FROM feed_items WHERE id=?", (item["id"],)).fetchone()
        if current["state"]!=item["state"]:
            return None
        state, reason = publication_state(c,current,published,datetime.now(timezone.utc),policy)
        if item["state"]=="selected" and state=="discovered":
            state = "selected"
        item.update(published_at=stamp(published) if published else None, state=state,gate_reason=reason)
        c.execute("UPDATE feed_items SET published_at=?,state=?,gate_reason=?,updated_at=? WHERE id=?",
                  (item["published_at"],state,reason,db.now(),item["id"]))
        if state=="gated_archive":
            return None
    canonical = continuity.canonical_url(resource.url)
    with db.transaction() as connection:
        known_publishers = publishers(connection)
        owner = publisher_for(canonical, source, known_publishers)
        effective_tier = owner["tier"]
        host = httpx.URL(canonical).host.removeprefix("www.")
        same_publisher = (source["url"] and host == httpx.URL(source["url"]).host.removeprefix("www.")) or any(matches_prefix(canonical, prefix) for prefix, _ in known_publishers)
        if effective_tier == "T1" and not same_publisher:
            effective_tier = "T2"
        publisher_key = owner["publisher_key"] if same_publisher else host
        prior = existing_item(connection, canonical, known_document(connection, canonical, resource.url))
        if prior and prior["id"] != item["id"]:
            connection.execute("INSERT OR IGNORE INTO feed_observations(source_id,item_id,seen_at) SELECT source_id,?,seen_at FROM feed_observations WHERE item_id=?", (prior["id"], item["id"]))
            connection.execute("DELETE FROM feed_observations WHERE item_id=?", (item["id"],))
            connection.execute("""
                UPDATE feed_items SET state='duplicate',gate_reason='same_document',document_id=?,version_id=(
                    SELECT v.id FROM document_versions v JOIN documents d ON d.id=v.document_id
                    WHERE v.document_id=? ORDER BY (v.content_hash=d.content_hash) DESC,v.id DESC LIMIT 1
                ),event_id=?,updated_at=? WHERE id=?
            """, (prior["document_id"], prior["document_id"], prior["event_id"], db.now(), item["id"]))
            return None
        item.update(canonical_url=canonical,tier=effective_tier,category=owner["category"],publisher_key=publisher_key,
                    owner_entity_id=owner["owner_entity_id"] if effective_tier!="T2" else None)
        connection.execute("""UPDATE feed_items SET canonical_url=:canonical_url,tier=:tier,category=:category,
            publisher_key=:publisher_key,owner_entity_id=:owner_entity_id WHERE id=:id""",item)
    return resource, owner["name"], published


async def process_item(task_id, item, client, policy, semaphore):
    from . import pipeline
    yield_to_manual()
    with db.open_database() as connection:
        source = processing_source(connection,item["id"])
    if not source or item["state"] not in {"pending_date","discovered","selected"}:
        return
    if item["version_id"]:
        version = db.one("SELECT content FROM document_versions WHERE id=?",(item["version_id"],))
        if issue := body_gate(version["content"]):
            reject_body(item,issue)
            return

    async def call(stage,payload,model):
        return await evaluate(task_id,item["id"],stage,payload,model,semaphore)

    if item["manual_score"] is None and item["summary"].strip():
        result = await call("prefilter",{"title":item["title"],"summary":item["summary"][:400]},Prefilter)
        if not result.keep:
            reject_body(item,result.reason)
            return
    original = item["canonical_url"]
    try:
        prepared = await prepare_original(item,source,client,policy)
        if not prepared:
            return
        resource,publisher,date = prepared
        await pipeline.process(resource,original,task_id,item=item,call=call,publisher=publisher,date=date)
    except (pipeline.Rejected,knowledge.EmptyBody) as error:
        reason = str(error)
        state = ("duplicate" if isinstance(error,pipeline.Duplicate) else
                 "prefiltered_out" if isinstance(error,knowledge.EmptyBody) or reason in BODY_GATE_LABELS else "scored_out")
        db.execute("""UPDATE feed_items SET state=?,gate_reason=?,updated_at=?,error='',next_attempt_at=NULL
                      WHERE id=? AND state=? AND manual_score IS ?""",
                   (state,reason,db.now(),item["id"],item["state"],item["manual_score"]))


ITEM_ERRORS = (httpx.HTTPError, OSError, ValueError, ResearchError, etree.LxmlError, PdfReadError)


def item_failure(item_id, error):
    when = datetime.now(timezone.utc) + timedelta(minutes=15)
    db.execute("UPDATE feed_items SET error=?,next_attempt_at=?,updated_at=? WHERE id=?",
               (str(error)[:500] if isinstance(error, ResearchError) or type(error) is ValueError else type(error).__name__,
                stamp(when), db.now(), item_id))
