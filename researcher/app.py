import asyncio
import hashlib
import hmac
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import bleach
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import DictLoader, pass_context
from markdown_it import MarkdownIt
from markupsafe import Markup
from pydantic import ValidationError
from sse_starlette.sse import EventSourceResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__, archive, db, knowledge, research, task_state
from .atlas import PRODUCTS
from .atlas_web import register as register_industry
from .cli_providers import (
    CliUnavailableError,
    cached_cli_catalogs,
    discover_all_cli_catalogs,
    resolve_cli_binary,
)
from .config import (
    API_PRESETS,
    CLI_PRESETS,
    COST_PROFILES,
    EFFORT_LABELS,
    MODEL_STEPS,
    MODEL_TIERS,
    PRESETS,
    STEP_LABELS,
    CostSettings,
    Limits,
    Profile,
    active_cli_profile,
    config_lock,
    describe_routes,
    get_profile,
    is_cli_provider,
    model_routes,
    save_profile,
    settings,
    write_json,
)
from .ingest.web import register as register_ingest
from .listing import listing, task_history
from .research_web import register as register_research
from .runtime import BUILD_ID, readiness
from .scheduler import next_topic_run, pause_topic_schedule
from .service import (
    KINDS,
    STATES,
    enqueue_test,
    save_artifact,
    task_documents,
    usage_summary,
)
from .station_web import register
from .web_ids import RecordId, parse_record_id

HERE = Path(__file__).parent
STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_templates(directory):
    renderer = Jinja2Templates(directory=directory)
    loader = renderer.env.loader
    # 固定本次启动读取的模板，防止运行中的进程读取下一版本的页面和宏。
    renderer.env.loader = DictLoader({name: loader.get_source(renderer.env, name)[0] for name in loader.list_templates()})
    return renderer


templates = load_templates(HERE / "templates")
markdown = MarkdownIt("commonmark", {"html": False}).enable("table")


def render_markdown(value):
    html = markdown.render(value or "")
    clean = bleach.clean(html, tags={"p", "br", "strong", "em", "ul", "ol", "li", "blockquote", "pre", "code", "h1", "h2", "h3", "h4", "a", "table", "thead", "tbody", "tr", "th", "td", "hr", "s"}, attributes={"a": ["href", "title"], "th": ["align"], "td": ["align"]}, protocols=["http", "https"], strip=True)
    return Markup(clean)


@pass_context
def local_time(context, value):
    from zoneinfo import ZoneInfo
    if not value:
        return "尚未执行"
    config = context.get("config") or settings()
    return datetime.fromisoformat(value).astimezone(ZoneInfo(config["limits"]["timezone"])).strftime("%Y-%m-%d %H:%M")


def asset_version():
    digest = hashlib.sha256()
    root = HERE / "static"
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


TONES = {
    "queued": "neutral", "running": "running", "success": "success", "failed": "danger", "cancelled": "neutral", "interrupted": "warning",
    "complete": "success", "partial": "warning", "never": "neutral", "needs_input": "warning", "ready": "neutral", "answered": "success",
    "公开披露": "success", "厂商宣称": "warning", "分析判断": "accent", "待核实": "pending",
    "人工核对原网页摘录": "success", "人工核对发现不符": "danger",
    "初步判断": "accent", "得到加强": "success", "需要修正": "warning", "存在争议": "danger",
    "支持": "success", "反对": "danger",
}
KIND_KEYS = {**dict.fromkeys(PRODUCTS, "product"),"厂商":"company","业务场景":"scenario","计算架构":"route","软件":"software"}
NAVIGATION = (
    {"label": "Workspace", "links": (
        {"href": "/", "label": "今日简报", "icon": "overview", "match": ("/",), "children": ({"href": "/briefings", "label": "简报档案", "match": ("/briefings",)},)},
        {"href": "/updates", "label": "行业动态", "icon": "pulse", "match": ("/updates", "/events")},
        {"href": "/map", "label": "产业地图", "icon": "graph", "match": ("/map", "/knowledge")},
        {"href": "/evidence", "label": "证据管理", "icon": "evidence", "match": ("/evidence", "/documents")},
    )},
    {"label": "Research", "links": (
        {"href": "/research", "label": "探索研究", "icon": "search", "match": ("/research",)},
        {"href": "/questions", "label": "定向研究", "icon": "target", "match": ("/questions",)},
        {"href": "/personal", "label": "个人区域", "icon": "note", "match": ("/personal", "/annotations"), "children": (
            {"href": "/library", "label": "成果库", "match": ("/library", "/artifacts")},
            {"href": "/topics", "label": "历史主题", "match": ("/topics", "/briefs")},
        )},
    )},
    {"label": "System", "system": True, "links": (
        {"href": "/watchlist", "label": "关注与更新设置", "icon": "eye", "match": ("/watchlist",)},
        {"href": "/admin/sources", "label": "信源管理", "icon": "link", "match": ("/admin/sources",), "children": (
            {"href": "/admin/funnel", "label": "漏斗诊断", "match": ("/admin/funnel",)},
            {"href": "/admin/eval", "label": "SelectBench 评测", "match": ("/admin/eval",)},
        )},
        {"href": "/tasks", "label": "任务记录", "icon": "terminal", "match": ("/tasks",)},
        {"href": "/settings", "label": "模型与运行设置", "icon": "sliders", "match": ("/settings",)},
    )},
)


def navigation(path):
    def hit(link):
        return any(path == prefix if prefix == "/" else path.startswith(prefix) for prefix in link["match"])

    groups, trail = [], []
    for group in NAVIGATION:
        links = []
        for link in group["links"]:
            children = [dict(child, current=hit(child)) for child in link.get("children", ())]
            current = hit(link)
            active_child = next((child for child in children if child["current"]), None)
            if current or active_child:
                trail = [(group["label"], None), (link["label"], link["href"])] + ([(active_child["label"], active_child["href"])] if active_child else [])
            links.append(dict(link, current=current, expanded=current or bool(active_child), children=children))
        groups.append(dict(group, links=links))
    return {"groups": groups, "trail": trail}


templates.env.filters["markdown"] = render_markdown
templates.env.filters["localtime"] = local_time
templates.env.filters["tone"] = lambda value: TONES.get(value, "neutral")
templates.env.filters["kind_key"] = lambda value: KIND_KEYS.get(value, "other")
templates.env.globals.update(states=STATES, kinds=KINDS, presets=PRESETS, api_presets=API_PRESETS, cli_presets=CLI_PRESETS, asset_version=asset_version())


@asynccontextmanager
async def lifespan(app):
    db.initialize()
    yield


app = FastAPI(title="Researcher Web", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.middleware("http")
async def security(request, call_next):
    token = request.cookies.get("researcher_csrf") or secrets.token_urlsafe(32)
    request.state.csrf = token
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != f"{request.url.scheme}://{request.headers.get('host')}"):
            return PlainTextResponse("拒绝来自其他站点的操作请求", status_code=403)
    response = await call_next(request)
    if not request.cookies.get("researcher_csrf"):
        response.set_cookie("researcher_csrf", token, httponly=True, samesite="strict")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    response.headers["Cache-Control"] = "no-store" if not request.url.path.startswith("/static/") else "public, max-age=3600"
    return response


async def form_data(request: Request):
    size = request.headers.get("content-length", "0")
    if not size.isascii() or not size.isdecimal() or len(size) > 19:
        raise HTTPException(400, "请求长度无效")
    if int(size) > 300000:
        raise HTTPException(413, "提交内容超过大小限制")
    received = 0

    async def bounded_receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > 300000:
            raise HTTPException(413, "提交内容超过大小限制")
        return message

    form = await Request(request.scope, bounded_receive).form(max_fields=100, max_files=0)
    if len(form.multi_items()) > 100:
        raise HTTPException(413, "提交字段超过数量限制")
    provided = str(form.get("csrf", ""))
    if not hmac.compare_digest(request.cookies.get("researcher_csrf", "").encode(), provided.encode()) or not provided:
        raise HTTPException(403, "操作验证已失效，请刷新页面后重试")
    return form


submitted = Depends(form_data)


def worker_alive(state=None):
    return (readiness() if state is None else state)["worker"] == "running"


def page(request, name, **values):
    if "config" not in values:
        values["config"] = settings()
    runtime = readiness()
    return templates.TemplateResponse(request=request, name=name, context={
        "worker_alive": worker_alive(runtime), "runtime": runtime,
        "csrf": request.state.csrf, "notice": request.query_params.get("notice"),
        "error": request.query_params.get("error"), "path": request.url.path, "nav": navigation(request.url.path), **values,
    })


def redirect(path, notice=None, error=None):
    if notice or error:
        url, separator, fragment = path.partition("#")
        path = url + ("&" if "?" in url else "?") + urlencode({"error" if error else "notice": error or notice}) + separator + fragment
    return RedirectResponse(path, status_code=303)


def required(sql, parameters):
    item = db.one(sql, parameters)
    if not item:
        raise HTTPException(404, "内容不存在")
    return item


def text(form, name, maximum, default=""):
    value = str(form.get(name, default)).strip()
    if not value or len(value) > maximum:
        raise ValueError(f"{name} 不能为空，且不能超过 {maximum} 个字符")
    return value


@app.exception_handler(HTTPException)
async def http_error(request, error):
    return templates.TemplateResponse(request=request, name="error.html", context={"message": str(error.detail), "status": error.status_code}, status_code=error.status_code)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    from .station_web import home_context
    return page(request, "home.html", title="今日简报", **home_context())


@app.get("/topics", response_class=HTMLResponse)
def topic_list(request: Request):
    topics = db.query("SELECT t.*,(SELECT count(*) FROM briefs WHERE topic_id=t.id) AS brief_count FROM topics t ORDER BY t.id DESC")
    return page(request, "topics.html", title="关注主题", topics=topics)


@app.get("/briefings", response_class=HTMLResponse)
def briefing_history(request: Request, q: str = "", p: RecordId = 1):
    q = q.strip()[:200]
    from .ingest.briefing import BRIEFING_ARCHIVE
    source = BRIEFING_ARCHIVE
    if q:
        source += " WHERE instr(day,:q) OR instr(lower(title),:q) OR instr(lower(body),:q) OR instr(lower(polished),:q)"
    params = {"q": q.lower(), "zone": settings()["limits"]["timezone"]}
    issues, pager = listing("/briefings", p, {"q": q}, "*", source, params, "created_at DESC,archive_key", size=10)
    for issue in issues:
        issue["events"] = json.loads(issue["event_ids_json"])
        issue["revisions"] = json.loads(issue["revision_ids_json"])
        issue["background"] = json.loads(issue["background_ids_json"])
    return page(request, "briefings.html", title="简报档案", issues=issues, q=q, pager=pager)


@app.post("/briefings")
def save_daily_briefing(form=submitted):
    from .ingest.briefing import compose
    issue = compose()
    return redirect(f"/briefings#day-{issue['day']}", "今日简报已按当前归档资料更新")


@app.get("/briefings/{key}/export")
def export_briefing(key: str):
    from .ingest.briefing import BRIEFING_ARCHIVE
    issue = required("SELECT * " + BRIEFING_ARCHIVE + " WHERE archive_key=:key",
                     {"key": key, "zone": settings()["limits"]["timezone"]})
    parts = [f"{issue['title']} · {issue['day']}", f"生成时间 {issue['created_at']}", issue["polished"], issue["body"]]
    if issue["task_id"]:
        parts.append(f"原任务 /tasks/{issue['task_id']}")
    if issue["until_time"]:
        parts.append(f"检索范围 {issue['since'] or '起始日期未知'} 至 {issue['until_time']}")
    if not issue["body"]:
        parts.append("本期只保存了关联记录，未保留简报正文。")
    for field, title, path in (("event_ids_json", "关联事件", "/events/"), ("background_ids_json", "背景资料", "/admin/funnel?item_id=")):
        links = [path + str(identifier) for identifier in json.loads(issue[field])]
        if links:
            parts.append(title + "\n" + "\n".join(links))
    return PlainTextResponse("\n\n".join(part for part in parts if part) + "\n",
                             headers={"Content-Disposition": f'attachment; filename="briefing-{key}.txt"'})


@app.post("/topics")
def create_topic(form=submitted):
    try:
        title = text(form, "title", 160)
        question = text(form, "question", 3000)
        kind = str(form.get("kind", "专题"))
        if kind not in ("领域", "厂商", "产品", "专题"):
            raise ValueError("请选择有效的主题类别")
        topic_id = db.execute("INSERT INTO topics(title,question,kind,created_at,research_state) VALUES(?,?,?,?,'active')", (title, question, kind, db.now()))
        from .ingest import discovery
        discovery.request("topic",topic_id)
        return redirect(f"/topics/{topic_id}", "主题已保存，可以开始研究")
    except ValueError as error:
        return redirect("/topics", error=str(error))


@app.get("/topics/{topic_id}", response_class=HTMLResponse)
def topic_detail(request: Request, topic_id: RecordId):
    topic = required("SELECT * FROM topics WHERE id=?", (topic_id,))
    return page(request, "topic.html", title=topic["title"], topic=topic,
        plan=db.one("SELECT * FROM topic_research_schedules WHERE topic_id=?", (topic_id,)),
        automation=db.one("SELECT auto_enabled,watchlist_confirmed,sources_confirmed FROM station_settings WHERE id=1"),
        briefs=db.query("SELECT * FROM briefs WHERE topic_id=? ORDER BY id DESC", (topic_id,)),
        messages=db.query("SELECT m.*,t.status AS task_status,t.error AS task_error FROM messages m LEFT JOIN tasks t ON t.id=m.task_id WHERE m.topic_id=? ORDER BY m.id", (topic_id,)),
        artifacts=db.query("SELECT * FROM artifacts WHERE topic_id=? ORDER BY id DESC", (topic_id,)),
        tasks=db.query("SELECT * FROM tasks WHERE topic_id=? ORDER BY id DESC LIMIT 6", (topic_id,)))


@app.post("/topics/{topic_id}/tasks")
def topic_task(topic_id: RecordId, form=submitted):
    topic = required("SELECT * FROM topics WHERE id=?", (topic_id,))
    try:
        kind = form.get("kind", "research")
        if kind not in {"research", "chat", "summary"}:
            raise ValueError("任务类型无效")
        brief_id = parse_record_id(form["brief_id"]) if form.get("brief_id") else None
        if brief_id and not db.one("SELECT id FROM briefs WHERE id=? AND topic_id=?", (brief_id, topic_id)):
            raise ValueError("简报与当前专题不匹配")
        job = research.topic_job(topic)
        if kind == "chat" or form.get("prompt"):
            job["main_question"] = text(form, "prompt", 10000)
        elif kind == "research":
            job["main_question"] = f"定向研究《{topic['title']}》：{topic['question']}。先查阅已有原文，仅针对证据缺口补充核验。"
        task_id = research.enqueue("revise" if kind == "summary" else "interactive", job, brief_id=brief_id)
        return redirect(f"/tasks/{task_id}")
    except ValueError as error:
        return redirect(f"/topics/{topic_id}", error=str(error))


@app.post("/topics/{topic_id}/schedule")
def topic_schedule(topic_id: RecordId, form=submitted):
    destination = f"/topics/{topic_id}"
    required("SELECT id FROM topics WHERE id=?", (topic_id,))
    frequency = form.get("schedule")
    action = form.get("action", "pause" if frequency == "manual" else "enable")
    try:
        if action == "pause":
            with db.transaction() as connection:
                pause_topic_schedule(connection, topic_id)
            return redirect(destination, "专题定向更新计划已停用")
        clock = str(form.get("schedule_time", "09:00"))
        weekday = int(str(form.get("weekday", "0")))
        if action not in {"save", "enable"} or frequency not in {"daily", "weekly"} or weekday not in range(7):
            raise ValueError("请选择有效的更新频率和星期")
        if len(clock) != 5 or datetime.strptime(clock, "%H:%M").strftime("%H:%M") != clock:
            raise ValueError("请按 HH:MM 格式填写更新时间")
        upcoming = next_topic_run(frequency, clock, weekday, settings()["limits"]["timezone"])
        with db.transaction() as connection:
            if connection.execute("SELECT research_state FROM topics WHERE id=?", (topic_id,)).fetchone()["research_state"] == "archived":
                raise ValueError("已归档专题无法设置定向更新计划")
            current = connection.execute("SELECT next_run FROM topic_research_schedules WHERE topic_id=?", (topic_id,)).fetchone()
            enabled = action == "enable" or bool(current and current["next_run"])
            connection.execute("""
                INSERT INTO topic_research_schedules(topic_id,frequency,schedule_time,weekday,next_run) VALUES(?,?,?,?,?)
                ON CONFLICT(topic_id) DO UPDATE SET frequency=excluded.frequency,schedule_time=excluded.schedule_time,
                                                   weekday=excluded.weekday,next_run=excluded.next_run
            """, (topic_id, frequency, clock, weekday, upcoming if enabled else None))
        return redirect(destination, "专题定向更新计划已启用" if action == "enable" else "专题定向更新计划已保存")
    except ValueError as error:
        return redirect(destination, error=str(error))


@app.post("/topics/{topic_id}/edit")
def edit_topic(topic_id: RecordId, form=submitted):
    required("SELECT * FROM topics WHERE id=?", (topic_id,))
    try:
        db.execute("UPDATE topics SET title=?,question=? WHERE id=?", (text(form, "title", 160), text(form, "question", 3000), topic_id))
        if db.one("SELECT id FROM topics WHERE id=? AND research_state='active'",(topic_id,)):
            from .ingest import discovery
            discovery.request("topic",topic_id)
        return redirect(f"/topics/{topic_id}", "关注方向已更新")
    except ValueError as error:
        return redirect(f"/topics/{topic_id}", error=str(error))


@app.post("/topics/{topic_id}/observations")
def observation(topic_id: RecordId, form=submitted):
    required("SELECT * FROM topics WHERE id=?", (topic_id,))
    try:
        body = text(form, "body", 20000)
        with db.transaction() as connection:
            cursor = connection.execute("INSERT INTO annotations(target_kind,target_id,body,created_at,updated_at) VALUES('topic',?,?,?,?)", (topic_id, body, db.now(), db.now()))
            connection.execute("INSERT INTO annotation_versions(annotation_id,version,body,created_at) VALUES(?,?,?,?)", (cursor.lastrowid, 1, body, db.now()))
        return redirect(f"/topics/{topic_id}", "个人观察已保存到个人区域")
    except ValueError as error:
        return redirect(f"/topics/{topic_id}", error=str(error))


@app.get("/briefs/{brief_id}", response_class=HTMLResponse)
def brief_page(request: Request, brief_id: RecordId):
    brief = required("SELECT b.*,t.title AS topic_title FROM briefs b JOIN topics t ON t.id=b.topic_id WHERE b.id=?", (brief_id,))
    return page(request, "brief.html", title=brief["title"], brief=brief, sources=task_documents(brief["task_id"]))


@app.post("/briefs/{brief_id}/save")
def save_brief(brief_id: RecordId, form=submitted):
    brief = required("SELECT * FROM briefs WHERE id=?", (brief_id,))
    sources = task_documents(brief["task_id"])
    appendix = "\n\n## 来源记录\n" + "\n".join(f"- [{source['title']}]({source['url']})；发布日期：{source['published_at'] or '未提供'}；获取时间：{source['fetched_at']}；{source['extent']}" for source in sources)
    artifact_id = save_artifact(brief["topic_id"], brief["title"], brief["body"] + appendix, brief["task_id"])
    return redirect(f"/artifacts/{artifact_id}", "已保存为新的成果版本")


@app.get("/library", response_class=HTMLResponse)
def library(request: Request, q: str = "", p: RecordId = 1):
    q = q.strip()[:200]
    source = "FROM artifacts a LEFT JOIN topics t ON t.id=a.topic_id"
    if q:
        source += " WHERE instr(lower(a.title),:q) OR instr(lower(t.title),:q) OR instr(lower(a.body),:q)"
    results, pager = listing("/library", p, {"q": q},
                             "a.id,a.title,a.created_at,a.version,substr(a.body,1,141) AS body,t.title AS topic_title",
                             source, {"q": q.lower()}, "a.id DESC", size=24)
    return page(request, "library.html", title="成果库", artifacts=results, q=q, pager=pager)


@app.get("/artifacts/{artifact_id}", response_class=HTMLResponse)
def artifact_page(request: Request, artifact_id: RecordId):
    artifact = required("SELECT a.*,t.title AS topic_title FROM artifacts a LEFT JOIN topics t ON t.id=a.topic_id WHERE a.id=?", (artifact_id,))
    return page(request, "artifact.html", title=artifact["title"], artifact=artifact, versions=db.query("SELECT id,title,version,created_at FROM artifacts WHERE topic_id IS ? AND (topic_id IS NOT NULL OR origin_task=?) ORDER BY id DESC", (artifact["topic_id"],artifact["origin_task"])))


@app.post("/artifacts/{artifact_id}")
def edit_artifact(artifact_id: RecordId, form=submitted):
    artifact = required("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
    try:
        new_id = save_artifact(artifact["topic_id"], text(form, "title", 180), text(form, "body", 100000), artifact["origin_task"])
        return redirect(f"/artifacts/{new_id}", "已保存新版本，之前的版本仍可查阅")
    except ValueError as error:
        return redirect(f"/artifacts/{artifact_id}", error=str(error))


@app.get("/artifacts/{artifact_id}/export")
def export_artifact(artifact_id: RecordId):
    artifact = required("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
    body = f"# {artifact['title']}\n\n版本：{artifact['version']}\n保存时间：{artifact['created_at']}\n\n{artifact['body']}\n"
    return PlainTextResponse(body, headers={"Content-Disposition": f'attachment; filename="research-{artifact_id}-v{artifact["version"]}.md"'}, media_type="text/markdown")


@app.get("/tasks", response_class=HTMLResponse)
def task_list(request: Request, q: str = "", status: str = "", kind: str = "", p: RecordId = 1):
    if status not in {"", "active", *STATES} or (kind and kind not in KINDS):
        raise HTTPException(422, "任务类型或状态无效")
    return page(request, "tasks.html", title="研究任务", usage=usage_summary(),
                scheduler_error=db.one("SELECT value FROM runtime WHERE name='scheduler_error'"),
                **task_history(q.strip()[:200], status, kind, p))


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_page(request: Request, task_id: RecordId):
    task = required("SELECT x.*,t.title AS topic_title FROM tasks x LEFT JOIN topics t ON t.id=x.topic_id WHERE x.id=?", (task_id,))
    operations = db.query("SELECT id,operation_key,kind,status,error,elapsed_ms,updated_at FROM research_operations WHERE task_id=? AND status!='success' AND kind!='request_inputs' ORDER BY id DESC LIMIT 20", (task_id,))
    exportable = archive.can_export(task)
    return page(request, "task.html", title=KINDS.get(task["kind"], "研究任务"), task=task,
        exportable=exportable, private=bool(json.loads(task["job_json"]).get("selected_note_ids")),
        topics=db.query("SELECT id,title FROM topics ORDER BY id DESC") if exportable else [],
        hits=knowledge.ranked_chunks(json.loads(task["result_json"])["chunk_ids"]) if exportable and task["kind"] == "local_search" else [],
        brief=db.one("SELECT id FROM briefs WHERE task_id=?", (task_id,)),
        artifact=db.one("SELECT id FROM artifacts WHERE origin_task=? ORDER BY id DESC LIMIT 1", (task_id,)),
        calls=db.query("SELECT * FROM usage WHERE task_id=? ORDER BY id", (task_id,)),
        steps=db.query("SELECT * FROM task_steps WHERE task_id=? ORDER BY id", (task_id,)),
        operations=operations,
        industry_facts=db.query("""SELECT DISTINCT f.id,a.name source,f.predicate,b.name target,f.status
            FROM fact_evidence e JOIN facts f ON f.id=e.fact_id JOIN entities a ON a.id=f.subject
            JOIN entities b ON b.id=f.object WHERE e.task_id=? ORDER BY f.id""",(task_id,)) if task["kind"]=="industry" else [],
        coverage=db.query("SELECT c.* FROM coverage_checks c JOIN collection_runs r ON r.id=c.run_id WHERE r.task_id=? ORDER BY c.id", (task_id,)),
        feed_runs=db.query("SELECT r.*,s.name FROM feed_runs r JOIN feed_sources s ON s.id=r.source_id WHERE r.task_id=? ORDER BY r.id", (task_id,)),
        documents=task_documents(task_id))


@app.get("/tasks/{task_id}/events")
async def task_events(request: Request, task_id: RecordId):
    required("SELECT id FROM tasks WHERE id=?", (task_id,))

    async def stream():
        last = None
        for _ in range(1200):
            if await request.is_disconnected():
                return
            task = db.one("SELECT status,progress,result_text,error FROM tasks WHERE id=?", (task_id,))
            payload = json.dumps(task, ensure_ascii=False)
            if payload != last:
                yield {"event": "task", "data": payload}
                last = payload
            if task["status"] not in ("queued", "running"):
                return
            await asyncio.sleep(1)

    return EventSourceResponse(stream(), ping=15)


@app.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: RecordId, form=submitted):
    required("SELECT id FROM tasks WHERE id=?", (task_id,))
    return redirect(f"/tasks/{task_id}", task_state.request_cancel(task_id))


def _saved_cli_profiles(config):
    cli_profiles = {}
    for item in config["profiles"]:
        if item.get("transport") == "cli":
            # 同一服务商有多个历史配置时优先使用激活项，否则保留首项。
            if item["provider"] not in cli_profiles or item["id"] == config["active_profile"]:
                cli_profiles[item["provider"]] = item
    return cli_profiles


@app.get("/api/cli/catalog")
def cli_catalog_api(refresh: int = 0):
    cli_profiles = _saved_cli_profiles(settings())
    cli_paths = {provider: item.get("cli_path", "") for provider, item in cli_profiles.items()}
    return {
        "catalogs": discover_all_cli_catalogs(cli_paths=cli_paths, force_refresh=bool(refresh)),
        "effort_labels": EFFORT_LABELS,
    }


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    config = settings()
    api_profiles = [item for item in config["profiles"] if item.get("transport", "api") != "cli"]
    cli_profiles = _saved_cli_profiles(config)
    active_cli = active_cli_profile(config)
    cli_paths = {provider: item.get("cli_path", "") for provider, item in cli_profiles.items()}
    catalogs = cached_cli_catalogs(cli_paths)
    workbench_data = {
        "catalogs": catalogs,
        "profiles": cli_profiles,
        "active_profile_id": config["active_profile"],
        "active_cli_provider": active_cli.provider if active_cli else (next(iter(cli_profiles), "cli_codex")),
        "effort_labels": EFFORT_LABELS,
    }
    return page(request, "settings.html", title="模型与运行设置", config=config, usage=usage_summary(),
                cost_profiles=COST_PROFILES, model_tiers=MODEL_TIERS, step_labels=STEP_LABELS,
                effort_labels=EFFORT_LABELS,
                routes=list(describe_routes(config)), route_usage={row["route"]: row for row in usage_summary(by_route=True)},
                api_profiles=api_profiles, cli_profiles=cli_profiles, cli_catalogs=catalogs,
                active_cli=active_cli, cli_workbench_data=workbench_data)


@app.post("/settings/cli")
def cli_profile_save(form=submitted):
    try:
        provider = text(form, "provider", 30)
        if not is_cli_provider(provider):
            raise ValueError("请选择有效的本机 CLI Agent")
        cli_path = str(form.get("cli_path", "")).strip()
        if len(cli_path) > 500:
            raise ValueError("CLI 可执行文件路径不能超过 500 个字符")
        if cli_path:
            resolve_cli_binary(provider, cli_path)
        model = str(form.get("model", "")).strip()
        if len(model) > 120:
            raise ValueError("模型名称不能超过 120 个字符")
        effort = str(form.get("reasoning_effort", "default")).strip() or "default"
        current_config = settings()
        existing = next((p for p in current_config["profiles"] if p["id"] == str(form.get("id") or "") and p["provider"] == provider), None)
        if existing is None:
            existing = next((p for p in current_config["profiles"] if p["provider"] == provider), None)
        profile_id = existing["id"] if existing else secrets.token_hex(8)
        name = str(form.get("name", "")).strip() or CLI_PRESETS[provider]["name"]
        profile = Profile(
            id=profile_id,
            name=name[:80],
            provider=provider,
            transport="cli",
            base_url=None,
            model=model,
            cli_path=cli_path,
            tier="primary",
            reasoning_effort=effort,
        )
        save_profile(profile, "")
        if form.get("activate", "yes") == "yes":
            with config_lock():
                updated = settings()
                updated["active_profile"] = profile.id
                write_json("config.json", updated)
            return redirect("/settings", f"已保存并启用 {CLI_PRESETS[provider]['name']}（单 CLI 统一接管全槽位）")
        return redirect("/settings", f"已保存 {CLI_PRESETS[provider]['name']} 配置")
    except ValidationError:
        return redirect("/settings", error="CLI 配置格式无效，请检查模型、推理强度与路径设置")
    except (ValueError, CliUnavailableError) as error:
        return redirect("/settings", error=str(error))


@app.post("/settings/profiles")
def profile_save(form=submitted):
    try:
        profile_id = str(form.get("id") or secrets.token_hex(8))
        provider = text(form, "provider", 30)
        cli_mode = is_cli_provider(provider)
        if cli_mode:
            cli_path = str(form.get("cli_path", "")).strip()
            if len(cli_path) > 500:
                raise ValueError("CLI 可执行文件路径不能超过 500 个字符")
            if cli_path:
                resolve_cli_binary(provider, cli_path)
            model = str(form.get("model", "")).strip()
            if len(model) > 120:
                raise ValueError("模型名称不能超过 120 个字符")
            base_url = None
            key = ""
        else:
            cli_path = ""
            base_url = text(form, "base_url", 500)
            model = text(form, "model", 120)
            key = str(form.get("api_key", "")).strip()
            if len(key) > 2000 or "\n" in key or "\r" in key:
                raise ValueError("API 密钥格式无效")
        profile = Profile(
            id=profile_id,
            name=text(form, "name", 80),
            provider=provider,
            transport="cli" if cli_mode else "api",
            base_url=base_url,
            model=model,
            cli_path=cli_path,
            tier=form.get("tier", "primary"),
            reasoning_effort=str(form.get("reasoning_effort", "low")),
            input_price=float(form["input_price"]) if form.get("input_price") else None,
            output_price=float(form["output_price"]) if form.get("output_price") else None,
            price_note=str(form.get("price_note", "")),
            search_price=float(form["search_price"]) if form.get("search_price") else None,
        )
        save_profile(profile, key)
        notice = "CLI 配置已保存；修改 CLI、路径或模型后需要重新测试" if cli_mode else "模型配置已保存；修改模型、地址或密钥后需要重新测试"
        return redirect("/settings", notice)
    except ValidationError:
        return redirect("/settings", error="配置格式无效，请检查名称、地址、CLI 路径、模型和价格设置")
    except (ValueError, CliUnavailableError) as error:
        return redirect("/settings", error=str(error))


@app.post("/settings/active")
def active_profile(form=submitted):
    try:
        profile = get_profile(str(form.get("profile_id")))
        with config_lock():
            config = settings()
            config["active_profile"] = profile.id
            write_json("config.json", config)
        return redirect("/settings", "当前使用的模型已更新")
    except ValueError as error:
        return redirect("/settings", error=str(error))


@app.post("/settings/test")
def test_profile(form=submitted):
    try:
        mode = str(form.get("mode"))
        if mode not in ("test_chat", "test_search", "test_tools"):
            raise ValueError("测试类型无效")
        task_id = enqueue_test(mode, str(form.get("profile_id")))
        return redirect(f"/tasks/{task_id}")
    except ValueError as error:
        return redirect("/settings", error=str(error))


def save_cost_profile(form):
    try:
        with config_lock():
            config = settings()
            polish = (form.get("briefing_polish") or None) if "briefing_polish" in form else config["briefing_polish"]
            options = CostSettings(cost_profile=form.get("cost_profile", config["cost_profile"]), briefing_polish=polish)
            config.update(options.model_dump())
            write_json("config.json", config)
        return redirect("/settings", "运行档位已保存")
    except ValidationError:
        return redirect("/settings", error="请选择有效的运行档位与简报选项")


def limits_save(form):
    try:
        with config_lock():
            config = settings()
            values = {key: form.get(key, value) for key, value in config["limits"].items()}
            for key in ("daily_cost", "monthly_cost"):
                if key in form:
                    values[key] = str(form[key]).strip() or None
            config["limits"] = Limits(**values).model_dump()
            write_json("config.json", config)
        return redirect("/settings", "调用额度已保存，后续任务使用新设置")
    except ValidationError as error:
        if any(issue["loc"] == ("timezone",) for issue in error.errors(include_input=False)):
            return redirect("/settings", error="时区无效，请填写有效的 IANA 时区名称")
        return redirect("/settings", error="额度格式无效，请检查请求次数与全局费用红线")


def save_routes(form):
    try:
        with config_lock():
            config = settings()
            entries = {}
            for step in MODEL_STEPS:
                fields = {key: form.get(f"{step}_{key}") or None for key in ("profile_id", "reasoning_effort", "output_tokens")}
                if "override_switches" in form:
                    fields["enabled"] = f"{step}_enabled" in form
                if fields["profile_id"]:
                    get_profile(fields["profile_id"], config)
                entries[step] = fields
            config["model_routes"] = model_routes(entries)
            write_json("config.json", config)
        return redirect("/settings#routes", "模型步骤路由已保存")
    except ValidationError:
        return redirect("/settings#routes", error="请检查步骤的模型、思考强度与输出上限")
    except ValueError as error:
        return redirect("/settings#routes", error=str(error))


@app.post("/settings")
def settings_save(form=submitted):
    handlers = {"cost": save_cost_profile, "limits": limits_save, "routes": save_routes}
    handler = handlers.get(form.get("section"))
    if handler is None:
        return redirect("/settings", error="请选择要保存的设置")
    return handler(form)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return RedirectResponse("/static/favicon.svg")


@app.get("/health")
def health():
    runtime = readiness()
    return {
        "status": "ok", "version": __version__, "build_id": BUILD_ID, "started_at": STARTED_AT,
        "schema_version": runtime["schema_version"], "worker": runtime["worker"],
    }


@app.get("/ready")
def ready():
    state = readiness()
    return JSONResponse(state, status_code=200 if state["status"] == "ready" else 503)


register(app, page, submitted, redirect, required, text)
archive.register(app, submitted, redirect, required, text)
register_research(app, page, submitted, redirect, required, text)
register_ingest(app, page, submitted, redirect, required, text)
register_industry(app, page, submitted, redirect, text)
