from fastapi import HTTPException

from . import atlas, db, station


IDENTITY_REVIEW = """SELECT e.id,e.name,e.kind,e.brand,e.variant,e.updated_at FROM entities e
    WHERE e.state!='archived' AND e.canonical_entity_id IS NULL AND EXISTS (
        SELECT 1 FROM entities b WHERE b.kind=e.kind AND b.normalized_name=e.normalized_name
        AND b.id!=e.id AND b.state!='archived' AND b.canonical_entity_id IS NULL
        AND (e.brand='' OR b.brand='' OR e.brand=b.brand)
        AND (e.variant='' OR b.variant='' OR e.variant=b.variant))
    AND NOT EXISTS (SELECT 1 FROM fact_revisions r WHERE r.entity_id=e.id AND r.action IN ('separate','distinct'))"""


def overview():
    counts = db.query("""WITH connected AS (
        SELECT subject AS id FROM current_facts UNION SELECT object FROM current_facts)
        SELECT kind,count(*) total,count(c.id) connected FROM entities e LEFT JOIN connected c USING(id)
        WHERE state!='archived' AND canonical_entity_id IS NULL GROUP BY kind""")
    by_kind = {row["kind"]: row for row in counts}
    groups = [
        {
            "name": label,
            "counts": [by_kind[k] for k in kinds if k in by_kind],
            "count": sum(by_kind[k]["connected"] for k in kinds if k in by_kind),
        }
        for label, kinds in atlas.GROUPS.items()
    ]
    return {
        "groups": groups,
        "unlinked": sum(r["total"] - r["connected"] for r in counts),
        "facts": db.one("SELECT count(*) n FROM current_facts")["n"],
        "pending": db.one(f"SELECT (SELECT count(*) FROM review_items)+count(*) n FROM ({IDENTITY_REVIEW})")["n"],
    }


def search(q="", kind="", group="", view="", offset=0, limit=24, predicate="", grade="", since="", facet=""):
    kinds = set(atlas.GROUPS.get(group, atlas.KINDS))
    if kind:
        kinds &= {kind}
    if view == "vendor":
        kinds &= {"厂商"}
    elif view == "deployment":
        kinds &= atlas.PRODUCTS | {"部署方案"}
    elif view == "market":
        kinds &= {"整机", "采用案例", "行业领域", "终端类型", "业务场景", "AI任务", "商业阶段"}
    elif view == "compare":
        kinds &= atlas.PRODUCTS | {"部署方案"}
    with db.open_database() as c:
        vendors = atlas.vendor_names(c)
    key = station.entity_key(q)
    normalized = vendors.get(key, key)
    params = {
        "aliases": station.encode(sorted({normalized} | {k for k, v in vendors.items() if v == normalized})),
        "q": q.strip(),
        "kinds": station.encode(sorted(kinds)),
        "view": view,
        "offset": offset,
        "limit": limit,
        "verb": predicate,
        "grade": grade,
        "since": since,
        "facet": facet,
    }
    where = """WITH links AS (
        SELECT subject node_id, object peer, f.* FROM current_facts f
        UNION ALL SELECT object,subject,f.* FROM current_facts f WHERE subject!=object
    ), matches AS (
        SELECT e.id,e.kind,e.name,e.brand,e.variant,e.followed,count(l.node_id) degree
        FROM entities e LEFT JOIN links l ON e.id=l.node_id
        WHERE e.state!='archived' AND e.canonical_entity_id IS NULL
        AND e.kind IN (SELECT value FROM json_each(:kinds))
        AND (:verb='' OR l.predicate=:verb)
        AND (:facet='' OR EXISTS (SELECT 1 FROM current_facts a WHERE a.subject=e.id AND a.target=:facet))
        AND (:grade='' OR EXISTS (SELECT 1 FROM fact_evidence fe JOIN claims c ON fe.claim_id=c.id
            JOIN document_versions v ON v.id=c.document_version_id JOIN documents d ON d.id=v.document_id
            WHERE fe.fact_id=l.id AND fe.grade=:grade AND fe.verdict='支持'
            AND v.content_hash=d.content_hash AND c.verification!='人工核对发现不符'))
        AND (:since='' OR coalesce(json_extract(l.details,'$.date'),l.updated_at)>=:since)
        GROUP BY e.id HAVING (:view!='missing' OR count(l.node_id)=0)
        AND (:view NOT IN ('deployment','market','compare','overview') OR count(l.node_id)>0)
        AND (:q='' OR instr(lower(e.name||' '||e.brand||' '||e.variant),lower(:q))
        OR (e.kind='厂商' AND e.normalized_name IN (SELECT value FROM json_each(:aliases)))
        OR (e.brand!='' AND e.brand IN (SELECT value FROM json_each(:aliases)))
        OR EXISTS (SELECT 1 FROM entity_aliases a WHERE a.entity_id=e.id AND instr(lower(a.name),lower(:q)))
        OR EXISTS (SELECT 1 FROM entities a WHERE a.canonical_entity_id=e.id AND instr(lower(a.name),lower(:q)))
        OR max(instr(lower(l.source||' '||l.target||' '||l.details),lower(:q)))>0)
    ) """
    total = db.one(where + "SELECT count(*) n FROM matches", params)["n"]
    rows = db.query(
        where
        + """SELECT * FROM matches ORDER BY
        CASE WHEN instr(lower(name),lower(:q))>0 THEN 0 ELSE 1 END,followed DESC,degree DESC,name,id
        LIMIT :limit OFFSET :offset""",
        params,
    )
    return {"items": rows, "total": total, "remaining": max(total - offset - len(rows), 0)}


def facets(view):
    categories = {
        "vendor": ["产业角色"],
        "market": ["终端类型", "行业领域", "商业阶段", "业务场景", "AI任务"],
        "deployment": ["芯片", "核心板", "加速卡", "加速模组", "软件", "计算架构"],
    }
    if view not in categories:
        return []
    return db.query(
        """SELECT target,target_kind,count(DISTINCT subject) n FROM current_facts
        WHERE target_kind IN (SELECT value FROM json_each(?)) AND predicate!='规格'
        GROUP BY target,target_kind ORDER BY target_kind,n DESC,target""",
        (station.encode(categories[view]),),
    )


def edges(ids, direction="both", predicate="", offset=0, limit=50):
    data = {
        "ids": station.encode(list(ids)),
        "direction": direction,
        "verb": predicate,
        "offset": offset,
        "limit": limit,
    }
    rows = db.query(
        """SELECT f.*,count(*) OVER() total FROM current_facts f
        WHERE ((:direction!='in' AND subject IN (SELECT value FROM json_each(:ids)))
           OR (:direction!='out' AND object IN (SELECT value FROM json_each(:ids))))
        AND (:verb='' OR predicate=:verb)
        ORDER BY predicate='规格',coalesce(json_extract(details,'$.date'),updated_at) DESC,id
        LIMIT :limit OFFSET :offset""",
        data,
    )
    for item in rows:
        item["details"] = station.decode(item["details"])
    return rows


def get_entity(identifier):
    row = db.one("SELECT * FROM entities WHERE id=?", (identifier,))
    if not row:
        raise HTTPException(404, "档案不存在")
    return row


def graph(center, depth=1, direction="both", predicate="", offset=0, limit=24):
    root = get_entity(center)
    center = root["canonical_entity_id"] or center
    found = {center: 0}
    frontier = {center}
    facts = {}
    for level in range(1, depth + 1):
        if not frontier:
            break
        batch = edges(frontier, direction, predicate, limit=-1)
        frontier = set()
        for edge in batch:
            if edge["subject"] == edge["object"] or edge["id"] in facts:
                continue
            facts[edge["id"]] = dict(edge, level=level)
            for node in (edge["subject"], edge["object"]):
                if node not in found:
                    found[node] = level
                    frontier.add(node)
    page = list(facts.values())[offset : offset + limit]
    visible = {center} | {e[k] for e in page for k in ("subject", "object")}
    nodes = db.query(
        "SELECT id,kind,name,brand,variant FROM entities WHERE id IN (SELECT value FROM json_each(?))",
        (station.encode(list(visible)),),
    )
    specs = {i: [] for i in visible}
    if not predicate or predicate == "规格":
        for item in edges(visible, predicate="规格", limit=-1):
            specs[item["subject"]].append({"id": item["id"], **item["details"]})
    return {
        "center": center,
        "nodes": [dict(n, level=found[n["id"]], specs=specs[n["id"]]) for n in nodes],
        "edges": page,
        "remaining": max(0, len(facts) - offset - limit),
    }


def paths(center, offset=0, limit=12):
    # 组件指向采用它的设备。兼容清单不能证明某个客户已采用该组件。
    rows = db.query(
        """WITH RECURSIVE supply AS (
      SELECT id,subject start,object end FROM current_facts
        WHERE predicate IN ('提供产品','提供软件','应用于','设备类型','所属行业','执行任务','商业进展')
      UNION ALL SELECT id,object,subject FROM current_facts
        WHERE predicate IN ('包含组件','搭载芯片','采用产品','采用方案','依赖软件')
    ), upstream(node,depth) AS (
      SELECT :center,0
      UNION SELECT s.start,u.depth+1 FROM upstream u JOIN supply s ON u.node=s.end WHERE u.depth<4
    ), route(last,nodes,links,seen) AS (
      SELECT DISTINCT node,json_array(node),json_array(),node=:center FROM upstream
      UNION ALL SELECT s.end,json_insert(r.nodes,'$[#]',s.end),json_insert(r.links,'$[#]',s.id),r.seen OR s.end=:center
        FROM route r JOIN supply s ON r.last=s.start WHERE json_array_length(r.links)<4
          AND s.end NOT IN (SELECT value FROM json_each(r.nodes))
          AND (r.seen OR s.end IN (SELECT node FROM upstream))
    )
    SELECT nodes,links,count(*) OVER() total FROM route WHERE seen AND json_array_length(links)>1
      ORDER BY json_array_length(links) DESC,nodes,links LIMIT :limit OFFSET :offset""",
        {"center": center, "limit": limit, "offset": offset},
    )
    if not rows:
        return {"items": [], "remaining": 0}
    ids = {i for row in rows for i in station.decode(row["nodes"])}
    nodes = {
        r["id"]: r
        for r in db.query(
            """SELECT id,name,brand,variant,kind FROM entities
        WHERE id IN (SELECT value FROM json_each(?))""",
            (station.encode(sorted(ids)),),
        )
    }
    links = {f["id"]: f for f in edges(ids, limit=-1)}
    return {
        "items": [
            {
                "nodes": [nodes[i] for i in station.decode(r["nodes"])],
                "links": [links[i] for i in station.decode(r["links"])],
            }
            for r in rows
        ],
        "remaining": max(0, rows[0]["total"] - offset - limit),
    }


def profile(identifier, offset=0, limit=50):
    item = get_entity(identifier)
    identifier = item["canonical_entity_id"] or identifier
    item = get_entity(identifier)
    item["similar"] = db.query(
        """SELECT id,name,brand,variant FROM entities
        WHERE kind=? AND id!=? AND canonical_entity_id IS NULL AND state!='archived'
        AND (normalized_name=? OR instr(normalized_name,?) OR instr(?,normalized_name))
        ORDER BY name LIMIT 12""",
        (item["kind"], identifier, *[item["normalized_name"]] * 3),
    )
    item["aliases"] = db.query(
        """SELECT id,name,updated_at FROM entities WHERE canonical_entity_id=?""", (identifier,)
    )
    item["facts"] = edges([identifier], offset=offset, limit=limit)
    item["notes"] = db.query(
        """SELECT body FROM annotations WHERE target_kind='entity' AND archived=0
        AND target_id IN (SELECT id FROM entities WHERE coalesce(canonical_entity_id,id)=?)""",
        (identifier,),
    )
    item["events"] = db.query(
        """SELECT DISTINCT e.id,e.title FROM events e JOIN event_entities l ON e.id=l.event_id
        JOIN entities n ON l.entity_id=n.id WHERE coalesce(n.canonical_entity_id,n.id)=? AND e.state='active'
        ORDER BY e.id DESC""",
        (identifier,),
    )
    item["alternatives"] = db.query(
        """SELECT DISTINCT r.object id,r.target name,r.source platform FROM current_facts l
        JOIN current_facts r ON l.subject=r.subject AND l.predicate=r.predicate
        WHERE l.object=? AND r.object!=? AND l.predicate='兼容设备' AND l.target_kind=r.target_kind""",
        (identifier, identifier),
    )
    return item


def evidence(identifier):
    row = db.one(
        """SELECT f.*,a.name source,a.kind source_kind,b.name target,b.kind target_kind,
        a.brand source_brand,b.brand target_brand,a.variant source_variant,b.variant target_variant
        FROM facts f JOIN entities a ON f.subject=a.id JOIN entities b ON f.object=b.id WHERE f.id=?""",
        (identifier,),
    )
    if not row:
        raise HTTPException(404, "事实不存在")
    row["details"] = station.decode(row["details"])
    row["references"] = db.query(
        """SELECT ev.*,c.verification,c.excerpt,c.label,v.id version_id,d.id document_id,
        d.title,d.url,v.content_hash=d.content_hash AS current,ch.page,ch.position,ch.content
        FROM fact_evidence ev JOIN claims c ON ev.claim_id=c.id JOIN document_chunks ch ON ev.chunk_id=ch.id
        JOIN document_versions v ON ch.version_id=v.id JOIN documents d ON d.id=v.document_id WHERE ev.fact_id=?""",
        (identifier,),
    )
    row["history"] = db.query("SELECT * FROM fact_revisions WHERE fact_id=? ORDER BY id DESC", (identifier,))
    return row


def compare(ids):
    if len(set(ids)) > 3:
        raise HTTPException(422, "一次最多选择三项")
    ids = list(dict.fromkeys(get_entity(i)["canonical_entity_id"] or i for i in ids))
    items = [get_entity(i) for i in ids]
    if len({i["kind"] for i in items}) > 1 or any(
        i["kind"] not in atlas.PRODUCTS | {"部署方案"} or i["state"] == "archived" for i in items
    ):
        raise HTTPException(422, "请选择同一形态的产品或部署方案")
    matrix = {}
    for entry in edges(ids, limit=-1):
        for index, node in enumerate(items):
            if node["id"] not in (entry["subject"], entry["object"]):
                continue
            title = entry["details"].get("field") or entry["predicate"]
            matrix.setdefault(title, [[] for _ in items])[index].append(entry)
    # 只有同一字段的各项测量条件完整且完全相同时才允许横向比较。
    comparable = {}
    required = {"模型", "精度", "批量", "系统", "功耗"}
    for field, cells in matrix.items():
        if not any(f["predicate"] == "规格" for cell in cells for f in cell):
            continue
        conditions = [f["details"].get("conditions", {}) for cell in cells for f in cell]
        comparable[field] = (
            len(items) > 1
            and all(cells)
            and all(x == conditions[0] and required.issubset(x) and all(x.values()) for x in conditions)
        )
    return {"items": items, "matrix": matrix, "comparable": comparable}
