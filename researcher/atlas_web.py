from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import atlas, atlas_jobs, atlas_network, continuity, db
from . import atlas_queries as queries
from .web_ids import OptionalRecordId, RecordId, parse_record_id

Offset = Annotated[int, Query(ge=0, le=100000000)]
Limit = Annotated[int, Query(ge=1, le=100)]
Ids = Annotated[list[RecordId] | None, Query(alias="id")]
VIEWS = {
    "overview": "产业全景",
    "deployment": "技术部署",
    "vendor": "厂商生态",
    "market": "市场采用",
    "compare": "方案对比",
    "review": "待复核",
    "sources": "资料维护",
    "missing": "待补充",
}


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
        atlas.merge_entity(c, row, target)
        return
    elif action == "separate" and row["canonical_entity_id"]:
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

    @router.get("/search")
    def search(options=options_param):
        return queries.search(**options)

    @router.post("/network")
    def network(options: atlas_network.Network):
        if options.center:
            return atlas_network.local(options)
        return atlas_network.panorama(options)

    @router.get("/branch")
    def branch(center: RecordId):
        return atlas_network.branch(center)

    @router.get("/common")
    def common(ids: Ids = None, category: str = "", scope: str = "",
               hidden: Annotated[list[str] | None, Query()] = None, options=options_param):
        filters = {key: options[key] for key in ("grade", "since", "kind", "predicate", "group", "facet")}
        return atlas_network.common(ids or [], category, scope, atlas_network.Network(hidden=hidden or [], **filters))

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
        view: str = "overview",
        center: OptionalRecordId = None,
        ids: Ids = None,
        options=options_param,
    ):
        if view not in VIEWS:
            raise HTTPException(404, "视图不存在")
        extra = {}
        if view in {"overview", "deployment", "market", "vendor"}:
            return page(
                request, "atlas.html", title="产业地图", views=VIEWS, view=view, options=options,
                overview=overview(), catalog=atlas.CATALOG, kinds=sorted(atlas.KINDS),
                center=atlas_network.canonical(center) if center else None,
                vendors=queries.search(kind="厂商", limit=-1)["items"],
                topics=db.query("SELECT id,title FROM topics WHERE research_state='active'"),
                facets={key: queries.facets(key) for key in ("deployment", "market", "vendor")},
            )
        if view == "sources":
            extra["sources"] = db.query("SELECT * FROM industry_sources ORDER BY enabled DESC,id")
            extra["queue"] = db.query("SELECT status,count(*) n FROM industry_queue GROUP BY status")
            extra["jobs"] = db.query(
                "SELECT id,status,progress,error FROM tasks WHERE kind='industry' ORDER BY id DESC LIMIT 12"
            )
            extra["waiting"] = db.query(
                """SELECT q.*,d.title FROM industry_queue q JOIN document_versions v ON v.id=q.version_id
                JOIN documents d ON v.document_id=d.id WHERE q.status!='done' ORDER BY q.status,q.version_id LIMIT ? OFFSET ?""",
                (options["limit"], options["offset"]),
            )
        if view == "review":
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
                """SELECT f.*,a.name source,b.name target FROM review_items f
                JOIN entities a ON f.subject=a.id JOIN entities b ON f.object=b.id ORDER BY f.id DESC LIMIT ? OFFSET ?""",
                (options["limit"], options["offset"]),
            )
            extra["errors"] = db.query(
                """SELECT r.id,r.snapshot,json_extract(r.snapshot,'$.version') version,
                    v.document_id,json_extract(r.snapshot,'$.reason') reason
                    FROM fact_revisions r JOIN document_versions v ON v.id=json_extract(r.snapshot,'$.version')
                    WHERE action='提取异常' ORDER BY r.id DESC LIMIT ? OFFSET ?""",
                (options["limit"], options["offset"]),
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
            if form.get("source"):
                source = parse_record_id(form["source"])
                if not db.one("SELECT id FROM industry_sources WHERE id=?", (source,)):
                    raise ValueError("资料入口不存在")
                task = atlas_jobs.enqueue(source=source)
            elif form.get("version"):
                task = atlas_jobs.enqueue(version=parse_record_id(form["version"]))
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
    def edits(form=submitted):
        action = form.get("action")
        try:
            with db.transaction() as c:
                if action == "source":
                    url = continuity.canonical_url(text(form, "url", 2400))
                    days = parse_record_id(form.get("days"))
                    if days > 365:
                        raise ValueError("周期最多 365 天")
                    c.execute(
                        """INSERT INTO industry_sources(name,url,enabled,interval_days) VALUES(?,?,?,?)
                       ON CONFLICT(url) DO UPDATE SET name=excluded.name,enabled=excluded.enabled,
                       interval_days=excluded.interval_days,next_check=NULL""",
                        (text(form, "name", 160), url, int("enabled" in form), days),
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
                    if form.get("replace"):
                        atlas.revise(
                            c,
                            parse_record_id(form["replace"]),
                            parse_record_id(form["revision"]),
                            "rejected",
                            reason,
                        )
                    identifier = atlas.save(c, assertion, manual=True, reason=reason)
                    return redirect(f"/map/fact/{identifier}", "已保存事实")
                else:
                    identifier = parse_record_id(form.get("id"))
                    change_entity(c, form)
                    if action in {"follow", "unfollow"} and form.get("canvas"):
                        return dict(c.execute("SELECT followed,updated_at FROM entities WHERE id=?", (identifier,)).fetchone())
            if action == "term":
                return redirect("/map?view=sources", "术语已保存")
            return redirect(f"/map/entity/{identifier}", "已更新")
        except (ValueError, KeyError) as error:
            if form.get("canvas"):
                raise HTTPException(409, str(error)) from error
            return redirect("/map?view=review", error=str(error)[:400])

    app.include_router(router)
