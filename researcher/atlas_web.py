import sqlite3
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import atlas, atlas_catalog, atlas_jobs, atlas_model, atlas_network, continuity, db, station
from . import atlas_queries as queries
from .web_ids import OptionalRecordId, RecordId, parse_record_id

Offset = Annotated[int, Query(ge=0, le=100000000)]
Limit = Annotated[int, Query(ge=1, le=100)]
Ids = Annotated[list[RecordId] | None, Query(alias="id")]
VIEWS = {
    "overview": "产业全景",
    "deployment": "技术部署",
    "vendor": "厂商生态",
    "software": "软件与模型",
    "market": "市场采用",
    "compare": "方案对比",
    "review": "待复核",
    "sources": "资料维护",
    "missing": "待补充",
}


class EcosystemQuery(atlas.Strict):
    evidence: Literal["published", "verified", "no_conflict"] = "published"
    q: str = ""


class AtlasQuery(EcosystemQuery):
    chip_role: Literal["discrete", "all", "host"] = "discrete"
    scope: Literal["all", "integrated", "hardware_and_scheme", "commercial", "compat"] = "all"
    include_pending: bool = False
    task: str = ""
    software: str = ""
    stage: str = ""
    host: str = ""


def parameters(
    q: str = "",
    kind: str = "",
    group: str = "",
    offset: Offset = 0,
    limit: Limit = 24,
    predicate: str = "",
    grade: str = "",
    since: str = "",
    facet: str = "",
    classification: str = "",
    date_kind: Literal["business","published","recorded","updated"] = "business",
):
    return {
        "q": q,
        "kind": kind,
        "group": group,
        "offset": offset,
        "limit": limit,
        "predicate": predicate,
        "grade": grade,
        "since": since,
        "facet": facet,
        "classification": classification,
        "date_kind": date_kind,
    }


def change_entity(c, form):
    identifier = parse_record_id(form.get("id"))
    row = c.execute("SELECT * FROM entities WHERE id=?", (identifier,)).fetchone()
    if not row or row["updated_at"] != form.get("stamp"):
        raise ValueError("对象已更新，请重新读取")
    action = form["action"]
    if row["canonical_entity_id"] and action != "separate":
        raise ValueError("请在主档案中操作")
    if action in {"follow", "unfollow", "archive", "restore"}:
        c.execute(
            "UPDATE entities SET followed=?,state=? WHERE id=?",
            (int(action == "follow"), "archived" if action == "archive" else "active", identifier),
        )
        if action=="follow":
            from .ingest import discovery
            discovery.request("entity",identifier,c)
    elif action == "merge":
        target = parse_record_id(form.get("target"))
        names = atlas.vendor_names(c)
        other = c.execute(
            "SELECT * FROM entities WHERE id=? AND state!='archived' AND canonical_entity_id IS NULL", (target,)
        ).fetchone()
        if (
            not other
            or target == identifier
            or row["canonical_entity_id"]
            or row["kind"] != other["kind"]
            or (row["variant"] and other["variant"] and row["variant"] != other["variant"])
            or (row["brand"] and other["brand"] and
                names.get(row["brand"], row["brand"]) != names.get(other["brand"], other["brand"]))
        ):
            raise ValueError("对象身份冲突或目标不可用")
        if not atlas.can_merge(c, identifier, target):
            raise ValueError("请先分离已有别名并核对两个档案间的关系")
        for record in c.execute("""SELECT DISTINCT d.url FROM facts f JOIN fact_evidence e ON f.id=e.fact_id
                JOIN claims cl ON cl.id=e.claim_id JOIN documents d ON d.id=cl.document_id
                WHERE ? IN (f.subject,f.object)""",(identifier,)).fetchall():
            c.execute("""INSERT OR IGNORE INTO entity_aliases(normalized_name,name,entity_id,brand,origin)
                       VALUES(?,?,?,?,?)""",(row["normalized_name"],row["name"],target,row["brand"],urlsplit(record[0]).hostname or ""))
        atlas.merge_entity(c, row, target)
        return
    elif action == "separate" and row["canonical_entity_id"]:
        c.execute("DELETE FROM entity_aliases WHERE entity_id=? AND normalized_name=? AND origin!=''",
                  (row["canonical_entity_id"],row["normalized_name"]))
        c.execute("UPDATE entities SET canonical_entity_id=NULL,state='active' WHERE id=?", (identifier,))
    elif action == "distinct":
        if not c.execute(queries.IDENTITY_REVIEW + " AND e.id=?", (identifier,)).fetchone():
            raise ValueError("没有待核对的同名档案")
    else:
        raise ValueError("无效的档案操作")
    c.execute("UPDATE entities SET updated_at=? WHERE id=?", (db.now(timespec="microseconds"), identifier))
    atlas.audit(c, action, entity=identifier)


def register(app, page, submitted, redirect, text):
    router = APIRouter(prefix="/api/industry")
    options_param = Depends(parameters)

    @router.get("/overview")
    def overview():
        return queries.overview()

    @router.get("/atlas")
    def atlas_data(query: Annotated[AtlasQuery, Query()]):
        return atlas_model.build_atlas(**query.model_dump())

    @router.get("/ecosystem")
    def ecosystem_data(query: Annotated[EcosystemQuery, Query()]):
        return atlas_model.build_ecosystem(**query.model_dump())

    @router.get("/search")
    def search(options=options_param):
        return queries.search(**options)

    @router.get("/facets")
    def facets(q: str = "", kind: str = "", offset: Offset = 0, limit: Limit = 40):
        return queries.facets(q, kind, offset, limit)

    @router.get("/quality")
    def quality():
        return atlas_catalog.quality()

    @router.get("/variants")
    def variants(center: RecordId):
        return atlas_catalog.directory(atlas_network.canonical(center))

    @router.get("/releases")
    def releases(center: RecordId):
        return db.query("""SELECT e.id,e.name,e.variant,group_concat(DISTINCT s.fact_id) evidence
              FROM software_releases s JOIN entities e ON e.id=s.version_id
              WHERE software_id=? GROUP BY e.id ORDER BY e.name""", (atlas_network.canonical(center),))

    @router.post("/network")
    def network(options: atlas_network.Network):
        if options.center:
            return atlas_network.local(options)
        return atlas_network.panorama(options)

    @router.get("/branch")
    def branch(center: RecordId):
        return atlas_network.branch(center)

    @router.get("/common")
    def common(ids: Ids = None, category: str = "", scope: str = "", hops: int = Query(1,ge=1,le=2),
               kinds: Annotated[list[str] | None, Query()] = None,
               hidden: Annotated[list[str] | None, Query()] = None, options=options_param):
        filters = {key: options[key] for key in ("grade", "since", "kind", "predicate", "group", "facet", "date_kind", "classification")}
        return atlas_network.common(ids or [], category, scope, atlas_network.Network(
            hidden=hidden or [], kinds=dict.fromkeys(kinds or [], True), **filters), hops=hops)

    @router.get("/graph")
    def graph(
        center: RecordId,
        depth: Annotated[int, Query(ge=1, le=4)] = 1,
        direction: Literal["in", "out", "both"] = "both",
        predicate: str = "",
        offset: Offset = 0,
        limit: Limit = 24,
    ):
        return queries.graph(center, depth, direction, predicate, offset, limit)

    @router.get("/paths")
    def paths(center: RecordId, offset: Offset = 0, limit: Limit = 12):
        root = queries.get_entity(center)
        return queries.paths(root["canonical_entity_id"] or center, offset, limit)

    @router.get("/entities/{identifier}")
    def profile(identifier: RecordId, offset: Offset = 0):
        return queries.profile(identifier, offset)

    @router.get("/facts/{identifier}")
    def evidence(identifier: RecordId):
        return queries.evidence(identifier)

    @router.get("/compare")
    def compare(ids: Ids = None):
        return queries.compare(ids or [])

    @router.get("/deployments")
    def deployments(options=options_param):
        return records("deployment", options)

    @router.get("/vendors")
    def vendors(options=options_param):
        return records("vendor", options)

    @router.get("/adoptions")
    def adoptions(options=options_param):
        return records("market", options)

    def records(view, options):
        result = queries.search(view=view, **options)
        if view in {"deployment", "market", "vendor"}:
            for item in result["items"]:
                item["links"] = queries.edges([item["id"]], limit=8)
        return result

    @app.get("/map")
    def home(
        request: Request,
        view: str = "vendor",
        center: OptionalRecordId = None,
        ids: Ids = None,
        status: str = "", source: str = "", issue: str = "open",
        options=options_param,
    ):
        if view not in VIEWS:
            raise HTTPException(404, "视图不存在")
        extra = {"status":status,"source":source,"issue":issue}
        if view in {"overview", "deployment", "market", "vendor", "software"}:
            return page(
                request, "atlas.html", title="产业地图", views=VIEWS, view=view, options=options,
                overview=overview(), catalog=atlas.catalog(), kinds=sorted(atlas.KINDS),
                center=atlas_network.canonical(center) if center else None,
                vendors=queries.search(kind="厂商", limit=-1)["items"],
                topics=db.query("SELECT id,title FROM topics WHERE research_state='active'"),

            )
        if view == "sources":
            extra["sources"] = db.query("SELECT * FROM industry_sources ORDER BY enabled DESC,id")
            extra["queue"] = db.query("SELECT status,count(*) n FROM industry_queue GROUP BY status")
            extra["jobs"] = db.query(
                "SELECT id,status,prompt,progress,error,model,(SELECT group_concat(DISTINCT u.model) FROM usage u WHERE u.task_id=tasks.id) actual FROM tasks WHERE kind='industry' ORDER BY id DESC LIMIT 12"
            )
            extra["waiting"] = db.query(
                """SELECT q.*,d.id document_id,d.title,d.url,d.publisher,
                (SELECT count(*) FROM document_chunks WHERE version_id=q.version_id) chunks
                FROM industry_queue q JOIN document_versions v ON v.id=q.version_id
                JOIN documents d ON v.document_id=d.id
                WHERE ((:status='' AND q.status!='history') OR q.status=:status)
                AND (:status='history' OR v.content_hash=d.content_hash)
                AND (:source='' OR instr(lower(d.publisher||' '||d.url),lower(:source)))
                AND (:q='' OR instr(lower(d.title||' '||d.url||' '||q.version_id),lower(:q)))
                ORDER BY CASE q.status WHEN 'failed' THEN 0 WHEN 'ready' THEN 1 ELSE 2 END,q.version_id DESC
                LIMIT :limit OFFSET :offset""",dict(options,status=status,source=source))
            for entry in extra["waiting"]:
                count = entry["chunks"]
                entry["requests"] = 2*((count+1)//2 + (0 if entry["rules"].startswith("spec:") else (count+7)//8))
        if view == "review":
            candidates = atlas_catalog.cases()
            if key := request.query_params.get("candidate"):
                case = next((r for r in candidates if r["key"] == key and r["predicate"]), None)
                if not case:
                    raise HTTPException(409, "线索已变化，请重新查看待复核列表")
                source, target = case["node"], case["other"]
                if case["predicate"] != "案例设备":
                    source, target = target, source
                draft = {"predicate":case["predicate"]}
                if case["predicate"] == "发布版本":
                    draft["release_id"] = target["entity_id"]
                for side, node in (("source",source or {"kind":"软件"}),("target",target)):
                    draft.update({side+"_"+k:node.get(k,"") for k in ("name","brand","variant","kind")})
                extra["draft"] = draft
            extra["case_count"] = sum(c["decision"] == "open" for c in candidates)
            visible = [c for c in candidates if c["decision"] == issue]
            extra["cases"] = visible[options["offset"]:options["offset"]+options["limit"]]
            extra["identities"] = db.query(
                queries.IDENTITY_REVIEW + " ORDER BY e.name,e.id LIMIT ? OFFSET ?",
                (options["limit"], options["offset"]),
            )
            extra["archived"] = db.query(
                """SELECT id,name FROM entities WHERE state='archived'
                AND canonical_entity_id IS NULL ORDER BY id DESC LIMIT ? OFFSET ?""",
                (options["limit"], options["offset"]),
            )
            extra["reviews"] = db.query(
                """SELECT f.*,a.name source,b.name target FROM facts f
                JOIN entities a ON f.subject=a.id JOIN entities b ON f.object=b.id
                WHERE f.status='pending' OR f.id IN (SELECT representative FROM spec_groups WHERE conflict)
                ORDER BY f.id DESC LIMIT ? OFFSET ?""",
                (options["limit"], options["offset"]),
            )
            extra["open_count"] = db.one("SELECT count(*) n FROM fact_revisions WHERE state=\'open\'")["n"]
            extra["errors"] = db.query(
                """SELECT r.id,r.snapshot,r.fact_id,r.state,json_extract(r.snapshot,'$.version') version,
                    v.document_id,json_extract(r.snapshot,'$.reason') reason
                    FROM fact_revisions r JOIN document_versions v ON v.id=json_extract(r.snapshot,'$.version')
                    WHERE action='提取异常' AND r.state=? ORDER BY r.id DESC LIMIT ? OFFSET ?""",
                (issue,options["limit"], options["offset"]),
            )
        data = records(view, options) if view not in {"review", "sources"} else None
        return page(
            request,
            "map.html",
            title="产业地图",
            views=VIEWS,
            view=view,
            options=options,
            overview=overview(),
            data=data,
            catalog=atlas.catalog(),
            kinds=sorted(atlas.KINDS),
            comparison=compare(ids) if view == "compare" else None,
            **extra,
        )

    @app.get("/map/entity/{identifier}")
    def entity(request: Request, identifier: RecordId, offset: Offset = 0):
        item = profile(identifier, offset)
        if item["kind"] in atlas.CATEGORIES:
            item["categories"] = atlas.catalog()["terms"][atlas.CATEGORIES[item["kind"]]]
            item["classification"] = atlas_catalog.classifications().get(item["id"])
        item["candidates"] = db.query("""SELECT n.id,n.name,n.brand,n.variant,n.canonical_entity_id,
             (SELECT count(*) FROM facts f WHERE n.id IN (f.subject,f.object)) affected,
             (SELECT count(*) FROM active_conflicts x JOIN facts f ON x.fact=f.id WHERE n.id IN (f.subject,f.object)) conflicts,
             (SELECT substr(c.excerpt,1,130) FROM facts f JOIN fact_evidence e ON f.id=e.fact_id
              JOIN claims c ON c.id=e.claim_id WHERE n.id IN (f.subject,f.object) LIMIT 1) example
             FROM entities n WHERE n.kind=? AND (n.state!='archived' OR n.canonical_entity_id=?) ORDER BY n.name""",
             (item["kind"],item["id"]))
        item["owners"] = db.query("""SELECT f.id,f.predicate,b.name,json_extract(f.details,'$.field') field,v.id version,
              substr(c.excerpt,1,90) quote FROM facts f JOIN entities b ON b.id=f.object
              JOIN fact_evidence e ON e.fact_id=f.id JOIN claims c ON c.id=e.claim_id
              JOIN document_versions v ON v.id=c.document_version_id JOIN documents d ON d.id=v.document_id
              WHERE f.subject=? AND v.content_hash=d.content_hash AND f.status!='rejected'
              GROUP BY f.id,v.id ORDER BY v.id DESC,f.id""",(item["id"],))
        item["alias_records"] = db.query(
            """SELECT DISTINCT name,normalized_name FROM entity_aliases WHERE origin='' AND entity_id IN
               (SELECT id FROM entities WHERE coalesce(canonical_entity_id,id)=?) ORDER BY name""", (item["id"],)
        )
        return page(
            request, "industry_entity.html", title=item["name"], item=item, offset=offset, products=atlas.PRODUCTS
        )

    @app.get("/map/fact/{identifier}")
    def fact(request: Request, identifier: RecordId):
        return page(
            request,
            "industry_fact.html",
            title="核对事实",
            fact=evidence(identifier),
            catalog=atlas.CATALOG,
            kinds=sorted(atlas.KINDS),
        )

    @router.post("/research")
    def research(form=submitted):
        try:
            if form.getlist("batch"):
                tasks = []
                for choice in dict.fromkeys(form.getlist("batch")):
                    stage,version = choice.split("/",1)
                    tasks.append(atlas_jobs.enqueue(version=parse_record_id(version),specs_only=stage=="spec"))
                return redirect("/tasks?kind=industry","关联任务 " + ", ".join(map(str,tasks)))
            if form.get("source"):
                source = parse_record_id(form["source"])
                if not db.one("SELECT id FROM industry_sources WHERE id=?", (source,)):
                    raise ValueError("资料入口不存在")
                task = atlas_jobs.enqueue(source=source)
            elif form.get("version"):
                task = atlas_jobs.enqueue(version=parse_record_id(form["version"]), specs_only=bool(form.get("specs")))
            else:
                task = atlas_jobs.enqueue(question=text(form, "question", 600))
            return redirect(f"/tasks/{task}")
        except ValueError as error:
            return redirect("/map?view=sources", error=str(error))

    @router.post("/reviews/{identifier}")
    def review(identifier: RecordId, form=submitted):
        try:
            with db.transaction() as c:
                atlas.revise(
                    c,
                    identifier,
                    parse_record_id(form.get("revision")),
                    form.get("action"),
                    text(form, "reason", 600),
                    parse_record_id(form["chunk"]) if form.get("action") == "published" else None,
                )
            return redirect(f"/map/fact/{identifier}", "已记录复核结果")
        except ValueError as error:
            return redirect(f"/map/fact/{identifier}", error=str(error))

    @router.post("/edits")
    def edits(request: Request, form=submitted):
        action = form.get("action")
        try:
            with db.transaction() as c:
                if action in {"alias", "remove_alias"}:
                    identifier = parse_record_id(form.get("id"))
                    atlas.edit_vendor_alias(c, identifier, text(form, "alias", 120),
                                            remove=action == "remove_alias", stamp=form.get("stamp"))
                    return redirect(f"/map/entity/{identifier}", "厂商别名已更新")
                if action in {"classify", "review_case"}:
                    identifier = parse_record_id(form.get("id"))
                    reason = text(form, "reason", 600)
                    stamp = db.now(timespec="microseconds")
                    if action == "classify":
                        row = c.execute("SELECT * FROM entities WHERE id=? AND state='active'", (identifier,)).fetchone()
                        category = form.get("category", "")
                        if not row or row["updated_at"] != form.get("stamp") or not c.execute(
                            "SELECT 1 FROM taxonomy_terms WHERE category=? AND term=?",
                            (atlas.CATEGORIES.get(row["kind"]), category)).fetchone():
                            raise ValueError("分类无效或档案已更新")
                        c.execute("INSERT OR REPLACE INTO entity_classifications VALUES(?,?,?,?)",
                                  (identifier, category, reason, stamp))
                        c.execute("UPDATE entities SET updated_at=? WHERE id=?", (stamp,identifier))
                        url = f"/map/entity/{identifier}"
                    else:
                        key, decision = form.get("case_key"), form.get("decision")
                        case = next((r for r in atlas_catalog.cases() if r["key"] == key), None)
                        if (not case or case["node"]["entity_id"] != identifier
                                or case["decision"] != form.get("previous")):
                            raise ValueError("待核对记录已变化，请重新读取")
                        atlas_catalog.decide(c, case, decision, reason)
                        return redirect("/map?view=review", "已保存人工核对记录")
                    c.execute("INSERT INTO fact_revisions(entity_id,action,snapshot,created_at) VALUES(?,?,?,?)",
                              (identifier,action,station.encode({k:form[k] for k in
                               ("category","case_key","decision","reason") if k in form}),stamp))
                    return redirect(url, "已保存人工核对记录")
                if action=="issue":
                    state = form.get("state")
                    if state not in {"dismissed","open"} or not c.execute(
                            "UPDATE fact_revisions SET state=? WHERE id=? AND action='提取异常'",
                            (state,parse_record_id(form.get("issue_id")))).rowcount:
                        raise ValueError("提取异常记录无效")
                    return redirect("/map?view=review","异常状态已更新")
                if action=="transfer":
                    target,source,version = (parse_record_id(form.get(k)) for k in ("target","id","version"))
                    selected = set(map(parse_record_id,form.getlist("fact_id")))
                    reason = text(form,"reason",600)
                    if not selected or target==source or not c.execute("""SELECT 1 FROM entities a JOIN entities b
                        ON a.kind=b.kind WHERE a.id=? AND b.id=? AND b.state!='archived'""",(source,target)).fetchone():
                        raise ValueError("请选择同类别的另一份档案和待迁移的事实")
                    for fid in selected:
                        atlas.transfer(c,fid,source,target,version,reason)
                    return redirect(f"/map/entity/{target}",f"已迁移 {len(selected)} 条事实")
                if action == "source":
                    url = continuity.canonical_url(text(form, "url", 2400))
                    alternate = continuity.canonical_url(form["alternative"]) if form.get("alternative") else ""
                    if alternate and not form.get("same_publisher"):
                        raise ValueError("请确认替代资料与原网址属于同一发布方")
                    days = parse_record_id(form.get("days"))
                    if days > 365:
                        raise ValueError("周期最多 365 天")
                    c.execute(
                        """INSERT INTO industry_sources(name,url,enabled,interval_days,alternative) VALUES(?,?,?,?,?)
                       ON CONFLICT(url) DO UPDATE SET name=excluded.name,enabled=excluded.enabled,
                       interval_days=excluded.interval_days,alternative=excluded.alternative,next_check=NULL""",
                        (text(form, "name", 160), url, int("enabled" in form), days, alternate),
                    )
                    return redirect("/map?view=sources", "资料入口已保存")
                if action == "term":
                    category = text(form, "category", 40)
                    if category not in atlas.CATALOG["terms"]:
                        raise ValueError("分类无效")
                    c.execute(
                        "INSERT OR IGNORE INTO taxonomy_terms(category,term) VALUES(?,?)",
                        (category, text(form, "term", 80)),
                    )
                elif action == "fact":

                    def node(side):
                        return atlas.Node(
                            **{k: form.get(side + "_" + k, "") for k in ("name", "kind", "brand", "variant")}
                        )

                    assertion = atlas.Assertion(
                        source=node("source"),
                        target=node("target"),
                        predicate=form["predicate"],
                        chunk_id=parse_record_id(form.get("chunk_id")),
                        quote=text(form, "quote", 1800),
                        details=atlas.Details.model_validate_json(form.get("details") or "{}"),
                    )
                    reason = text(form, "reason", 600)
                    if form.get("release_id"):
                        release = parse_record_id(form["release_id"])
                        row = c.execute(f"""SELECT * FROM entity_identifiers WHERE entity_id=? AND kind='软件版本'
                            AND NOT EXISTS(SELECT 1 FROM ({station.VERSION_OWNERS}) WHERE version_id=?)""", (release,release)).fetchone()
                        if (not row or assertion.predicate not in station.VERSION_RELATIONS or assertion.source.kind != "软件"
                                or any(row[k] != getattr(assertion.target,k) for k in ("kind","name","variant","brand"))):
                            raise ValueError("版本档案已变化，请重新核对")
                        owner = atlas.identify(c, assertion.source)
                        scope = station.software_scope(owner)
                        if row["variant"] not in {"", scope} or station.release_match(
                                c, row["normalized_name"], row["brand"], owner):
                            raise ValueError("软件版本已存在或归属冲突，请先核对档案")
                        atlas.audit(c, "人工绑定前", entity=release)
                        c.execute("UPDATE entities SET variant=?,updated_at=? WHERE id=?",
                                  (scope,db.now(timespec="microseconds"),release))
                        atlas.audit(c, "人工绑定所属软件", entity=release)
                    if form.get("replace"):
                        atlas.revise(
                            c,
                            parse_record_id(form["replace"]),
                            parse_record_id(form["revision"]),
                            "rejected",
                            reason,
                        )
                    identifier = atlas.save(c, assertion, manual=True, reason=reason)
                    if form.get("release_id") and not c.execute(
                            f"SELECT 1 FROM ({station.VERSION_OWNERS}) WHERE fact_id=? AND version_id=? AND software_id=?",
                            (identifier, release, owner)).fetchone():
                        raise ValueError("未能确认原档案的所属软件，请核对来源和软件别名")
                    if form.get("issue_id") and not c.execute("""UPDATE fact_revisions SET state='resolved',fact_id=?
                        WHERE id=? AND state='open' AND json_extract(snapshot,'$.version')=
                        (SELECT version_id FROM document_chunks WHERE id=?)""",
                        (identifier,parse_record_id(form["issue_id"]),assertion.chunk_id)).rowcount:
                        raise ValueError("请选择该异常所属版本的片段并确认异常仍待处理")
                    return redirect(f"/map/fact/{identifier}", "已保存事实")
                else:
                    identifier = parse_record_id(form.get("id"))
                    change_entity(c, form)
                    if action in {"follow", "unfollow"} and form.get("canvas"):
                        return dict(c.execute("SELECT followed,updated_at FROM entities WHERE id=?", (identifier,)).fetchone())
            if action == "term":
                return redirect("/map?view=sources", "术语已保存")
            return redirect(f"/map/entity/{identifier}", "已更新")
        except (ValueError, KeyError, sqlite3.IntegrityError) as error:
            if action=="fact":
                values = {"draft": dict(form), "error": str(error)[:400], "catalog": atlas.CATALOG, "kinds": sorted(atlas.KINDS)}
                if form.get("replace") and str(form["replace"]).isdigit():
                    response = page(request,"industry_fact.html",title="核对事实",fact=evidence(parse_record_id(form["replace"])),**values)
                else:
                    response = page(request,"map.html",title="补充事实",views=VIEWS,view="review",overview=overview(),
                                    options=parameters(),errors=[],reviews=[],archived=[],identities=[],**values)
                return response
            if form.get("canvas"):
                raise HTTPException(409, str(error)) from error
            return redirect("/map?view=review", error=str(error)[:400])

    app.include_router(router)
