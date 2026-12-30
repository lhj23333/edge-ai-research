import asyncio
import json
import re
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from lxml import html
from tld import get_fld

from .. import atlas_jobs, continuity, db, knowledge, station, task_state
from ..config import Limits, resolve_route, routes_fingerprint, settings
from ..providers import Gateway, ResearchError, cost_windows, usage_counts, usage_day_bounds
from . import collectors, jobs
from .funnel import ITEM_ERRORS
from .gate import body_gate, fetch_error

TARGETS = """WITH targets(kind,id,title,description) AS (
    SELECT 'entity',id,name,kind||' '||brand||' '||variant||' '||coalesce((
        SELECT group_concat(name,' ') FROM entity_aliases WHERE entity_id=entities.id),'')
    FROM entities WHERE followed AND state='active' AND canonical_entity_id IS NULL
    UNION ALL SELECT 'topic',id,title,question FROM topics WHERE research_state='active'
    UNION ALL SELECT 'industry',0,'端侧 AI 加速器','edge AI accelerators NPU 新厂商 新芯片 客户量产部署案例'
) """
LABELS = {"pending":"待确认","approved":"人工确认","automatic":"自动启用","known":"已有信源",
          "rejected":"已拒绝","disabled":"已停用","failed":"验证失败"}
TECH = re.compile(r"加速|推理|芯片|模组|客户案例|部署|兼容|\bNPU\b|TOPS|accelerat|inference|model zoo|SDK|release notes|AI processor",re.I)
SHARED = {"github.com","gitlab.com","gitee.com","bitbucket.org","huggingface.co"}
MEDIA = re.compile(r"forum|community|medium\.com|reddit\.com|新闻媒体|行业新闻|转载|投稿|论坛|discourse",re.I)


def candidates():
    rows = db.query(TARGETS+"""SELECT a.*,group_concat(t.title,'、') AS targets FROM source_candidates a
        LEFT JOIN watch_source_links l ON l.candidate_id=a.id
        LEFT JOIN targets t ON t.kind=l.target_kind AND t.id=l.target_id
        GROUP BY a.id ORDER BY a.status='pending' DESC,a.checked_at DESC,a.id DESC""")
    for row in rows:
        row.update(preview=station.decode(row["config"])["preview"],links=station.decode(row["proof"]))
    return rows


def targets():
    return db.query(TARGETS+"""SELECT t.*,s.next_check,
        (SELECT count(*) FROM feed_sources f WHERE f.enabled AND
            ((t.kind='entity' AND f.owner_entity_id=t.id) OR EXISTS (
                SELECT 1 FROM watch_source_links l JOIN source_candidates a ON l.candidate_id=a.id
                WHERE l.target_kind=t.kind AND l.target_id=t.id AND a.feed_id=f.id))) +
        (SELECT count(*) FROM watch_source_links l JOIN source_candidates a ON l.candidate_id=a.id
         JOIN industry_sources i ON i.id=a.reference_id
         WHERE l.target_kind=t.kind AND l.target_id=t.id AND i.enabled) AS coverage,
        (SELECT count(*) FROM watch_source_links l JOIN source_candidates a ON l.candidate_id=a.id
         WHERE l.target_kind=t.kind AND l.target_id=t.id AND a.status='pending') AS pending
        FROM targets t LEFT JOIN discovery_schedule s ON s.target_kind=t.kind AND s.target_id=t.id""")


def request(kind, identifier, connection=None):
    with (nullcontext(connection) if connection is not None else db.transaction()) as c:
        if not c.execute(TARGETS+"SELECT 1 FROM targets WHERE kind=? AND id=?",(kind,identifier)).fetchone():
            raise ValueError("关注对象已失效")
        c.execute("INSERT INTO discovery_schedule VALUES(?,?,'') ON CONFLICT DO UPDATE SET next_check=''",(kind,identifier))


def schedule(enabled):
    config = settings()
    if not config["profiles"] or not any(p.get("search_verified") for p in config["profiles"]):
        return
    if db.one("SELECT 1 FROM tasks WHERE kind='source_discovery' AND status IN ('running','queued')"):
        return
    permitted = enabled and config["research"]["automatic_daily_requests"]>0 and bool(db.one(
        "SELECT 1 FROM station_settings WHERE watchlist_confirmed AND sources_confirmed"))
    target = db.one(TARGETS+"""SELECT t.*,s.next_check FROM targets t LEFT JOIN discovery_schedule s
        ON t.kind=s.target_kind AND t.id=s.target_id WHERE s.next_check='' OR (? AND coalesce(s.next_check,'')<=?)
        ORDER BY s.next_check='' DESC,s.next_check,t.kind='industry' DESC,t.id LIMIT 1""",(int(permitted),db.now()))
    if not target:
        return
    automatic = target["next_check"]!=""
    limits = Limits(**config["limits"])
    zone = ZoneInfo(limits.timezone)
    today = datetime.now(zone).date()
    with db.open_database() as c:
        used, scheduled = usage_counts(c,usage_day_bounds(today,zone))
        if used>=limits.daily_requests or automatic and scheduled>=config["research"]["automatic_daily_requests"]:
            return
        if any(spent>=limit for _,limit,spent in cost_windows(c,limits,today.isoformat())):
            return
    try:
        route = resolve_route("deep_plan", config=config)
        if not route.profile.search_verified or not route.profile.chat_verified:
            return
        profile_fingerprint = routes_fingerprint([route])
    except ValueError:
        # 没有兼容的规划模型或缺少密钥时保留请求，配置可用后再调度。
        return
    kind, identifier = target["kind"],target["id"]
    job = station.encode({"kind":kind,"id":identifier})
    with db.transaction() as c:
        c.execute("""INSERT INTO tasks(kind,prompt,profile_id,profile_fingerprint,provider,model,created_at,
            job_json,automatic,priority,request_limit) VALUES('source_discovery',?,?,?,?,?,?,?,?,?,?)""",
            ("发现信源 · "+target["title"],route.profile.id,profile_fingerprint,route.profile.provider,route.profile.model,db.now(),
             job,int(automatic),-12 if automatic else -2,config["research"]["ingest_requests"]))
        c.execute("""INSERT INTO discovery_schedule VALUES(?,?,?) ON CONFLICT DO UPDATE SET next_check=excluded.next_check""",
                  (kind,identifier,(datetime.now(timezone.utc)+timedelta(days=7)).isoformat()))


def site(url):
    parts = urlsplit(url)
    host = parts.hostname
    if host in SHARED:
        return host+"/"+"/".join(parts.path.strip("/").lower().split("/")[:2])
    return host.removeprefix("www.")


def trusted_sites():
    known = {}
    for row in db.query("""SELECT a.url,a.publisher FROM source_candidates a JOIN industry_sources s
            ON a.reference_id=s.id WHERE s.enabled AND a.status IN ('approved','automatic')
            AND json_extract(a.config,'$.official')=1 AND a.url=coalesce(nullif(s.alternative,''),s.url)"""):
        known[site(row["url"])] = (row["publisher"],row["url"])
    for row in db.query("SELECT * FROM feed_sources WHERE tier='T1' AND enabled AND archived_at IS NULL AND url!=''"):
        for url in [row["url"],*collectors.source_config(row).publisherUrlPrefixes]:
            known[site(url)] = (row["publisher_key"],url)
    return known


def parse(resource):
    url = continuity.canonical_url(resource.url)
    if re.search(r"captcha|wappoc_appmsg|/challenge/|/login(?:[?/]|$)",url,re.I):
        raise ValueError("地址指向登录或访问验证页面")
    host = urlsplit(url).hostname
    mime = resource.headers.get("content-type","").lower()
    options = collectors.FeedOptions()
    links, alternates = [], []
    kind = "reference"
    if "xml" in mime and "html" not in mime or urlsplit(url).path.endswith((".rss",".atom",".xml")):
        kind = "rss"
    elif "json" in mime:
        data = json.loads(resource.body)
        if not isinstance(data,list) or not data or not isinstance(data[0],dict):
            raise ValueError("需要在信源管理中指定 JSON 列表路径")
        kind = "json_list"
        if "url" in data[0] and "title" in data[0]:
            options = collectors.FeedOptions(url="url",title="title",date="published_at",summary="summary")
    elif "html" in mime:
        root = html.fromstring(resource.body)
        for link in root.xpath("//a[@href]/@href | //link[@rel='alternate' and (contains(@type,'rss') or contains(@type,'atom'))]/@href"):
            absolute = urljoin(url,link)
            if urlsplit(absolute).scheme in {"http","https"} and urlsplit(absolute).hostname:
                links.append(absolute)
        alternates = [urljoin(url,link) for link in root.xpath(
            "//link[@rel='alternate' and (contains(@type,'rss') or contains(@type,'atom'))]/@href")][:2]
        if len(root.cssselect("article h2 a[href],article h3 a[href]"))>=2:
            kind = "web_list"
            options = collectors.FeedOptions(item="article",url="h2 a[href],h3 a[href]",date="time")
    if kind=="reference":
        source,_ = knowledge.read_resource(resource)
        if body_gate(source.content):
            raise ValueError("没有可用正文")
        title, preview = source.title or host, [source.title or host]
        sample = source.content[:5000]
    else:
        candidate = collectors.FeedConfig(key="preview",kind=kind,url=url,tier="T2",name=host,publisher=host,options=options)
        entries = collectors.parse_collection(resource,candidate)
        if not entries:
            raise ValueError("未能取得有效列表条目")
        preview = [entry.title for entry in entries[:4]]
        sample = " ".join(e.title+" "+e.summary[:120] for e in entries[:12])
        title = host+" · "+(urlsplit(url).path.strip("/") or "资讯")
        if any(site(continuity.canonical_url(e.url))!=site(url) for e in entries):
            sample = "转载 "+sample
    return dict(url=url,name=title[:150],kind=kind,options=options.model_dump(exclude_defaults=True),
                entries=[continuity.canonical_url(e.url) for e in entries[:10]] if kind!="reference" else [],
                preview=preview,links=links,alternates=alternates,sample=sample)


def decide(page, trusted, incoming):
    url = page["url"]
    domain = site(url)
    publisher, anchor = trusted.get(domain,(domain,None))
    proof = ([anchor] if anchor else [])+sorted(incoming.values())
    allowed = bool(anchor) or (len(incoming)>=2 and any(site(u) in trusted for u in incoming.values()))
    if not url.startswith("https://") or MEDIA.search(url+" "+page["name"]) or page["sample"].startswith("转载 "):
        return False,domain,proof,"媒体、社区、跨站列表或非 HTTPS 地址需人工确认"
    if not TECH.search(page["sample"]):
        return False,domain,proof,"缺少明确的技术或应用内容，需人工确认"
    if not allowed:
        return False,domain,proof,"新站点需两个独立站点的链接，其中至少一个来自已确认的一手来源"
    return True,publisher,proof,"已核对一手来源和有效内容" if anchor else "已核对两个独立站点的链接和有效内容"


def store(page, target=None, incoming=None, *, manual=False):
    trusted = trusted_sites()
    eligible,publisher,proof,reason = decide(page,trusted,incoming or {})
    url = page["url"]
    status = "pending"
    if manual:
        reason = "已读取原文或列表，请确认发布方和预览内容"
    config = station.encode(dict(options=page["options"],preview=page["preview"],official=eligible and not manual))
    with db.transaction() as c:
        row = c.execute("SELECT * FROM source_candidates WHERE url=?", (url,)).fetchone()
        if row and (row["status"] in {"approved","automatic"} or not manual and row["status"] in {"rejected","disabled"}):
            cid = row["id"]
            eligible = False
        else:
            feed = c.execute("SELECT id,enabled FROM feed_sources WHERE url=?",(url,)).fetchone()
            ref = c.execute("SELECT id,enabled FROM industry_sources WHERE url=? OR alternative=?",(url,url)).fetchone()
            if feed or ref:
                status = "known" if (feed or ref)["enabled"] else "disabled"
                reason = "已有相同地址，沿用原信源设置"
                eligible = False
            cid = c.execute("""INSERT INTO source_candidates(url,name,kind,publisher,config,proof,status,reason,checked_at,feed_id,reference_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET name=excluded.name,kind=excluded.kind,
                publisher=excluded.publisher,config=excluded.config,proof=excluded.proof,status=excluded.status,reason=excluded.reason,
                checked_at=excluded.checked_at,feed_id=excluded.feed_id,reference_id=excluded.reference_id RETURNING id""",
                (url,page["name"],page["kind"],publisher[:150],config,station.encode(proof),status,reason,db.now(),
                 feed and feed["id"],ref and ref["id"])).fetchone()[0]
        if target:
            c.execute("INSERT OR IGNORE INTO watch_source_links VALUES(?,?,?)",(target["kind"],target["id"],cid))
    return cid,eligible and not manual


def activate(identifier, *, automatic=False, scheduled=False, confirm_official=False):
    with db.transaction() as c:
        row = c.execute("SELECT * FROM source_candidates WHERE id=?", (identifier,)).fetchone()
        if not row or row["status"]!="pending":
            raise ValueError("请核对当前候选状态")
        info = station.decode(row["config"])
        if automatic and not info["official"]:
            raise ValueError("当前信源需要人工确认")
        if confirm_official and not row["url"].startswith("https://"):
            raise ValueError("确认一手来源需要 HTTPS 地址")
        info["official"] = automatic or confirm_official
        feed = ref = None
        if row["kind"]=="reference":
            ref = c.execute("""INSERT INTO industry_sources(name,url,enabled,next_check) VALUES(?,?,1,?)
                ON CONFLICT(url) DO NOTHING RETURNING id""",(row["name"],row["url"],db.now())).fetchone()
            if not ref:
                raise ValueError("请在已有资料入口中管理该地址")
            ref = ref[0]
        else:
            key = "verified-"+continuity.digest(row["url"])[:24]
            if c.execute("SELECT 1 FROM feed_sources WHERE url=? OR source_key=?", (row["url"],key)).fetchone():
                raise ValueError("已有相同信源，请直接管理已有配置")
            source = collectors.FeedConfig(key=key,url=row["url"],name=row["name"],kind=row["kind"],enabled=True,
                tier="T1" if info["official"] else "T2",publisher=row["publisher"],category="设备与生态",options=info["options"])
            feed = collectors.save_source(source,transaction=c)
        c.execute("UPDATE source_candidates SET status=?,config=?,reason=?,feed_id=?,reference_id=? WHERE id=?",
                  ("automatic" if automatic else "approved",station.encode(info),
                   row["reason"] if automatic else "人工确认一手来源" if info["official"] else "人工确认采集",
                   feed,ref,identifier))
    return collect([identifier],scheduled)


def collect(identifiers,scheduled):
    config = settings()
    rows = db.query("""SELECT f.id AS feed,i.id AS ref FROM source_candidates a
        LEFT JOIN feed_sources f ON f.id=a.feed_id AND f.enabled AND f.kind!='external'
        LEFT JOIN industry_sources i ON i.id=a.reference_id AND i.enabled
        WHERE a.id IN (SELECT value FROM json_each(?))""",(station.encode(identifiers),))
    tasks = []
    feeds = [r["feed"] for r in rows if r["feed"]]
    if feeds:
        with db.transaction() as c:
            tasks.append(jobs.queue_task(c,feeds,True,scheduled,config["research"]["ingest_requests"],scoped=True))
    if config["profiles"] and resolve_route("deep_write").profile.chat_verified:
        tasks.extend(atlas_jobs.enqueue(source=r["ref"],automatic=scheduled) for r in rows if r["ref"])
    return tasks


def reject(identifier):
    with db.transaction() as c:
        row = c.execute("SELECT * FROM source_candidates WHERE id=?",(identifier,)).fetchone()
        if not row or row["status"]=="known":
            raise ValueError("请直接管理已有信源")
        if row["status"] in {"automatic","approved"}:
            c.execute("UPDATE feed_sources SET enabled=0,revision=revision+1 WHERE id=?",(row["feed_id"],))
            c.execute("UPDATE industry_sources SET enabled=0 WHERE id=?",(row["reference_id"],))
            for task in c.execute("""SELECT id FROM tasks WHERE status IN ('queued','running') AND
                ((kind='industry' AND json_extract(job_json,'$.source')=?)
                OR (kind='feed' AND json_extract(job_json,'$.scoped') AND json_extract(job_json,'$.source_ids[0]')=?
                    AND json_array_length(job_json,'$.source_ids')=1))""",(row["reference_id"],row["feed_id"])).fetchall():
                task_state.cancel(c,task["id"])
        c.execute("UPDATE source_candidates SET status='rejected',reason='人工拒绝，不再自动启用' WHERE id=?",(identifier,))


async def inspect(client,url):
    resource = await knowledge.get_resource(client,continuity.canonical_url(url))
    return await asyncio.to_thread(parse,resource)


async def perform(task):
    job = station.decode(task["job_json"])
    target = db.one(TARGETS+"SELECT * FROM targets WHERE kind=? AND id=?",(job["kind"],job["id"]))
    if not target:
        raise ResearchError("关注对象已失效")
    route = resolve_route("deep_plan")
    if routes_fingerprint([route])!=task["profile_fingerprint"] or not route.profile.search_verified:
        raise ResearchError("联网模型配置已变化，请重新查找信源")
    gateway = Gateway(route.profile,task["id"],route)
    gateway.preflight()
    query = target["title"]+" "+target["description"][:250]+" 官方网站 产品手册 SDK GitHub releases RSS 合作伙伴 客户案例"
    gateway.checkpoint("搜索公开的产品、技术与客户资料")
    sources = await gateway.search(query,request_key="discover:search",max_results=6)
    urls = list(dict.fromkeys(s.url for s in sources))
    pages, errors, tasks, candidates = {}, [], [], []
    async with httpx.AsyncClient(timeout=httpx.Timeout(25,connect=8),trust_env=False) as client:
        for url in urls:
            gateway.checkpoint("验证信源 · "+url[:100])
            try:
                page = await inspect(client,url)
                pages[page["url"]] = page
                if len(urls)<12:
                    extra = page["alternates"]
                    if urlsplit(page["url"]).hostname=="github.com" and len(site(page["url"]).split("/"))==3:
                        extra = [f"https://{site(page['url'])}/releases.atom",*extra]
                    urls.extend(u for u in extra if u not in urls)
            except ITEM_ERRORS as error:
                errors.append(url+" · "+fetch_error(error))
    incoming = defaultdict(dict)
    trusted = trusted_sites()
    for url,page in pages.items():
        domain = get_fld(url,fail_silently=True)
        for link in page["links"]:
            if domain and get_fld(link,fail_silently=True)!=domain and link.startswith("https://"):
                prior = incoming[site(link)].get(domain)
                if not prior or site(url) in trusted:
                    incoming[site(link)][domain] = url
    lists = set()
    for page in pages.values():
        gateway.checkpoint()
        if not db.one(TARGETS+"SELECT 1 FROM targets WHERE kind=? AND id=?",(job["kind"],job["id"])):
            raise ResearchError("关注对象已失效")
        if page["entries"]:
            signature = (site(page["url"]),tuple(sorted(page["entries"])))
            if signature in lists:
                continue
            lists.add(signature)
        cid,eligible = store(page,target,incoming[site(page["url"])])
        candidates.append(cid)
        if eligible:
            tasks.extend(activate(cid,automatic=True,scheduled=bool(task["automatic"])))
        elif db.one("SELECT id FROM source_candidates WHERE id=? AND status IN ('known','automatic','approved')",(cid,)):
            if not task["automatic"]:
                tasks.extend(collect([cid],False))
    with db.transaction() as c:
        summary = f"验证 {len(candidates)} 个入口，安排 {len(set(tasks))} 个采集任务，{len(errors)} 个入口读取失败"
        task_state.complete(c,task["id"],summary,body="\n".join([summary,*errors]),
            status="partial" if errors or not candidates else "success",
            result=dict(candidates=candidates,tasks=tasks,errors=errors))
