import re

from fastapi import HTTPException

from . import atlas, atlas_catalog, db, station

IDENTITY_REVIEW = """SELECT e.id,e.name,e.kind,e.brand,e.variant,e.updated_at FROM entities e
    WHERE e.state!='archived' AND e.canonical_entity_id IS NULL AND EXISTS (
        SELECT 1 FROM entities b WHERE b.kind=e.kind AND b.normalized_name=e.normalized_name
        AND b.id!=e.id AND b.state!='archived' AND b.canonical_entity_id IS NULL
        AND (e.brand='' OR b.brand='' OR e.brand=b.brand)
        AND (e.variant='' OR b.variant='' OR e.variant=b.variant))
    AND (e.kind!='软件版本' OR EXISTS(SELECT 1 FROM facts f WHERE
        (f.subject=e.id OR f.object=e.id) AND f.status!='rejected'))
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
        "facts": db.one("SELECT count(*) n FROM display_facts")["n"],
        "relations": db.one("SELECT count(*) n FROM canonical_relations")["n"],
        "pending": db.one(f"SELECT (SELECT count(*) FROM review_items)+(SELECT count(*) FROM spec_groups WHERE conflict)+count(*) n FROM ({IDENTITY_REVIEW})")["n"]
                   + sum(case["decision"] == "open" for case in atlas_catalog.cases()),
    }


def facet_ids(facet="", attr="", kind="", classification="", *, since="", date_kind="business", grade=""):
    selected = None
    if facet or attr or kind:
        target = 0
        field = ""
        if facet.startswith("id:"):
            if not 0 < len(facet[3:]) <= 19 or not facet[3:].isdecimal():
                raise HTTPException(422, "关联档案编号无效")
            target = int(facet[3:])
            if target <= 0 or target > 2**63 - 1:
                raise HTTPException(422, "关联档案编号无效")
        elif facet.partition(":")[0] in {"field","interface","role"} and ":" in facet:
            field, _, facet = facet.partition(":")
        elif facet:
            hits = db.query("""SELECT DISTINCT object FROM current_facts
                WHERE target=? AND predicate!='规格' LIMIT 2""", (facet,))
            if len(hits) > 1:
                raise HTTPException(422, "同名对象对应多个档案，请在关联对象中选择具体编号")
            if hits:
                target = hits[0]["object"]
        fields = [atlas.metric(facet)] if facet else []
        if fields:
            fields.extend(atlas.CATALOG["metrics"].get(fields[0], []))
        selected = {r["subject"] for r in db.query("""
            SELECT DISTINCT subject FROM current_facts WHERE (:attr='' OR predicate=:attr)
            AND (:kind='' OR target_kind=:kind)
            AND (:since='' OR :date_kind IN ('recorded','published') OR
                 CASE :date_kind WHEN 'business' THEN json_extract(details,'$.date') ELSE updated_at END>=:since)
            AND ((:grade='' AND (:since='' OR :date_kind IN ('business','updated'))) OR
                 id IN (SELECT fact_id FROM live_evidence WHERE (:grade='' OR grade=:grade)
                 AND (:since='' OR :date_kind IN ('business','updated') OR
                     CASE :date_kind WHEN 'recorded' THEN first_seen_at ELSE published_at END>=:since)))
            AND (object=:target OR (:target=0 AND (:facet='' OR
                (:field IN ('','field') AND json_extract(details,'$.field') IN (SELECT value FROM json_each(:fields))) OR
                (:field IN ('','role') AND json_extract(details,'$.role')=:facet) OR
                (:field IN ('','interface') AND json_extract(details,'$.interface')=:facet))))""",
            dict(attr=attr, kind=kind, target=target, field=field, facet=facet, fields=station.encode(fields),
                 since=since, date_kind=date_kind, grade=grade))}
    if classification:
        matches = {i for i, (label, _) in atlas_catalog.classifications().items() if label == classification}
        selected = matches if selected is None else selected & matches
    return station.encode(sorted(selected)) if selected is not None else ""


def search(q="", kind="", group="", view="", offset=0, limit=24, predicate="", grade="", since="", facet="",
           date_kind="business", classification=""):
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
        kinds &= atlas.PRODUCTS | {"部署方案","厂商","软件"}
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
        "matches": facet_ids(facet, classification=classification),
        "date_kind": date_kind,
    }
    where = """WITH links AS (
        SELECT subject node_id, object peer, f.* FROM display_facts f
        UNION ALL SELECT object,subject,f.* FROM display_facts f WHERE subject!=object
    ), matches AS (
        SELECT e.id,e.kind,e.name,e.brand,e.variant,e.followed,count(l.node_id) degree,
            count(*) FILTER (WHERE l.predicate NOT IN (SELECT value FROM json_each(:attributes))
                AND l.source_kind NOT IN (SELECT value FROM json_each(:hidden_kinds))
                AND l.target_kind NOT IN (SELECT value FROM json_each(:hidden_kinds))) canvas_degree
        FROM entities e LEFT JOIN links l ON e.id=l.node_id
        WHERE e.state!='archived' AND e.canonical_entity_id IS NULL
        AND e.kind IN (SELECT value FROM json_each(:kinds))
        AND (:verb='' OR l.predicate=:verb)
        AND (:matches='' OR e.id IN (SELECT value FROM json_each(:matches)))
        AND ((:grade='' AND (:since='' OR :date_kind IN ('business','updated'))) OR
             EXISTS(SELECT 1 FROM live_evidence ev WHERE (ev.fact_id=l.id OR ev.fact_id IN
               (SELECT fact_id FROM spec_group_members WHERE group_key=l.spec_key)) AND (:grade='' OR grade=:grade)
             AND (:since='' OR :date_kind='published' AND published_at>=:since
                  OR :date_kind='recorded' AND first_seen_at>=:since OR :date_kind IN ('business','updated'))))
        AND (:since='' OR :date_kind IN ('published','recorded') OR
            CASE :date_kind WHEN 'business' THEN json_extract(l.details,'$.date') ELSE l.updated_at END>=:since)
        GROUP BY e.id HAVING (:view!='missing' OR count(l.node_id)=0)
        AND (:view NOT IN ('deployment','market','compare','overview') OR count(l.node_id)>0)
        AND (:q='' OR :q='#'||e.id OR instr(lower(e.name||' '||e.brand||' '||e.variant),lower(:q))
        OR (e.kind='厂商' AND e.normalized_name IN (SELECT value FROM json_each(:aliases)))
        OR (e.brand!='' AND e.brand IN (SELECT value FROM json_each(:aliases)))
        OR EXISTS (SELECT 1 FROM entity_aliases a WHERE a.entity_id=e.id AND instr(lower(a.name),lower(:q)))
        OR EXISTS (SELECT 1 FROM entities a WHERE a.canonical_entity_id=e.id AND instr(lower(a.name),lower(:q)))
        OR max(instr(lower(l.source||' '||l.target||' '||l.details),lower(:q)))>0)
    ) """
    params.update(attributes=station.encode(sorted(atlas.ATTRIBUTE_RELATIONS)),
                  hidden_kinds=station.encode(sorted(atlas.ATTRIBUTE_KINDS)))

    rows = db.query(
        where
        + """SELECT *,count(*) OVER() full_count FROM matches ORDER BY
        CASE WHEN instr(lower(name),lower(:q))>0 THEN 0 ELSE 1 END,followed DESC,degree DESC,name,id
        LIMIT :limit OFFSET :offset""",
        params,
    )
    total = rows[0]["full_count"] if rows else (db.one(where+"SELECT count(*) n FROM matches", params)["n"] if offset else 0)
    atlas_catalog.label_versions(rows)
    for row in rows:
        del row["full_count"]
    return {"items": rows, "total": total, "remaining": max(total - offset - len(rows), 0)}


def facets(q="", kind="", offset=0, limit=40):
    rows = db.query("""SELECT e.id,e.name,e.kind,e.brand,e.variant,count(DISTINCT f.subject) n
        FROM current_facts f JOIN entities e ON e.id=f.object
        WHERE f.predicate!='规格' AND (:kind='' OR e.kind=:kind)
        AND instr(lower(e.name||' '||e.brand||' '||e.variant||' #'||e.id),lower(:q))
        GROUP BY e.id ORDER BY n DESC,e.name,e.id""", {"q":q, "kind":kind})
    atlas_catalog.label_versions(rows)
    items = [dict(value=f"id:{r['id']}", label=" · ".join(filter(None, (r["kind"], r["name"], r["brand"],
             r.get("software_name", r["variant"]), f"#{r['id']}"))), n=r["n"]) for r in rows]
    if not kind:
        seen = set()
        for row in db.query("""SELECT DISTINCT j.key,j.value FROM current_facts f,json_each(f.details) j
                WHERE j.key IN ('field','interface','role') AND j.value!='' ORDER BY j.key,j.value"""):
            key, name = row["key"], row["value"]
            name = atlas.metric(name) if key == "field" else name
            value = key + ":" + name
            if value in seen or q.casefold() not in name.casefold():
                continue
            seen.add(value)
            label = {"field":"规格", "interface":"接口", "role":"职责"}[key]
            items.append(dict(value=value, label=label+" · "+name))
    return dict(items=items[offset:offset+limit], remaining=max(0,len(items)-offset-limit))


def edges(ids, direction="both", predicate="", offset=0, limit=50):
    data = {
        "ids": station.encode(list(ids)),
        "direction": direction,
        "verb": predicate,
        "offset": offset,
        "limit": limit,
    }
    rows = db.query(
        """SELECT f.*,a.brand source_brand,a.variant source_variant,b.brand target_brand,b.variant target_variant,
        count(*) OVER() total,
        (f.spec_conflict OR EXISTS(SELECT 1 FROM active_conflicts WHERE fact=f.id)) conflict,
        (SELECT group_concat(DISTINCT d.title||' '||d.url||' V'||v.id) FROM fact_evidence ev
        JOIN document_chunks ch ON ch.id=ev.chunk_id JOIN document_versions v ON v.id=ch.version_id
        JOIN documents d ON d.id=v.document_id WHERE ev.fact_id=f.id AND v.content_hash=d.content_hash
        AND ev.verdict='支持') origins FROM display_facts f
        JOIN entities a ON a.id=f.subject JOIN entities b ON b.id=f.object
        WHERE ((:direction!='in' AND subject IN (SELECT value FROM json_each(:ids)))
           OR (:direction!='out' AND object IN (SELECT value FROM json_each(:ids))))
        AND (:verb='' OR predicate=:verb)
        ORDER BY predicate='规格',coalesce(json_extract(details,'$.date'),f.updated_at) DESC,f.id
        LIMIT :limit OFFSET :offset""",
        data,
    )
    members = {}
    keys = [item["spec_key"] for item in rows if item["spec_key"]]
    if keys:
        for r in db.query("""SELECT m.group_key,m.fact_id,v.document_id,v.version_id,v.chunk_id,d.title,d.url,
               EXISTS(SELECT 1 FROM active_conflicts WHERE fact=m.fact_id) conflict
               FROM spec_group_members m JOIN live_evidence v ON m.fact_id=v.fact_id
               JOIN documents d ON d.id=v.document_id WHERE m.group_key IN (SELECT value FROM json_each(?))
               ORDER BY m.fact_id""",(station.encode(keys),)):
            members.setdefault(r["group_key"],[]).append(r)
    for item in rows:
        item["details"] = station.decode(item["details"])
        if refs := members.get(item["spec_key"]):
            item["facts"] = list(dict.fromkeys([item["id"],*(r["fact_id"] for r in refs)]))
            item["sources"] = len({r["document_id"] for r in refs})
            item["conflict"] |= any(r["conflict"] for r in refs)
            item["origins"] = " · ".join(dict.fromkeys(f"{r['title']} {r['url']} V{r['version_id']}" for r in refs))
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
    relations = {}
    for f in facts.values():
        key = f["subject"], f["predicate"], f["object"]
        group = relations.setdefault(key, dict(f, facts=[], conditions=[]))
        group["facts"].append(f["id"])
        if f["details"] not in group["conditions"]:
            group["conditions"].append(f["details"])
        if len(group["conditions"]) > 1:
            group["details"] = {}
    page = list(relations.values())[offset : offset + limit]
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
        "remaining": max(0, len(relations) - offset - limit),
    }


def paths(center, offset=0, limit=12):
    # 组件指向采用它的设备。兼容清单不能证明某个客户已采用该组件。
    rows = db.query(
        """WITH RECURSIVE supply AS (
      SELECT id,subject start,object end FROM canonical_relations
        WHERE predicate IN ('提供产品','提供软件','设计制造','具有变体','对应料号','应用于','设备类型','所属行业','执行任务','商业进展')
      UNION ALL SELECT id,object,subject FROM canonical_relations
        WHERE predicate IN ('包含组件','搭载芯片','采用产品','采用方案','依赖软件','案例设备','属于型号','属于系列')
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
    for row in db.query("SELECT id,facts FROM canonical_relations WHERE id IN (SELECT value FROM json_each(?))",
                        (station.encode(list(links)),)):
        links[row["id"]]["facts"] = station.decode(row["facts"])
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
        """SELECT ev.*,c.verification,c.excerpt,c.label,v.id version_id,d.id document_id,ce.reason,
        d.title,d.url,v.content_hash=d.content_hash AS current,ch.page,ch.position,ch.content
        FROM fact_evidence ev JOIN claims c ON ev.claim_id=c.id JOIN document_chunks ch ON ev.chunk_id=ch.id
        LEFT JOIN claim_evidence ce ON ce.claim_id=ev.claim_id AND ce.chunk_id=ev.chunk_id
        JOIN document_versions v ON ch.version_id=v.id JOIN documents d ON d.id=v.document_id WHERE ev.fact_id=?
        ORDER BY current DESC,ev.verdict='支持' DESC,v.id DESC""",
        (identifier,),
    )
    row["mentions"] = db.query("""SELECT * FROM entity_mentions WHERE fact_id=?
        ORDER BY claim_id,chunk_id,side DESC""", (identifier,))
    row["conflict"] = [r["peer"] for r in db.query("SELECT peer FROM active_conflicts WHERE fact=?", (identifier,))]
    row["history"] = db.query("SELECT * FROM fact_revisions WHERE fact_id=? ORDER BY id DESC", (identifier,))
    if row["predicate"] == "兼容设备":
        module = get_entity(row["object"])
        row["requirements"] = [f for f in edges([module["canonical_entity_id"] or module["id"]], predicate="规格", limit=-1)
                               if "要求" in f["details"]["field"]]
    return row


CONDITION_NAMES = {
    "模型": ("模型","model","モデル"), "精度": ("精度","precision","数据精度","量化精度"),
    "批量": ("批量","batch","batch size","バッチサイズ"), "主机": ("系统","主机","host","system","ホスト","测试平台","主机平台"),
    "功耗": ("功耗","功率","power","消費電力"),
}
UNITS = re.compile(r"(?<![a-z])(?:tops/w|tops|tflops|gflops|fps|ms|μs|ns|mw|kw|w|mv|v|ma|a|mm|cm|m|kg|g|gb/s|gbps|mbps|gb|gib|mb|tb|kb|ghz|mhz|hz|°c|°f|瓦|毫米|伏)(?![a-z])",re.IGNORECASE)


def comparison_reason(field, cells):
    records = [f for cell in cells for f in cell]
    if any(r["conflict"] for r in records):
        return "存在冲突"
    measured = re.search("算力|吞吐|延迟|时延|耗时|能效|帧率|响应速度|推理速度|推理性能|转录性能|throughput|latency|fps|tops|performance|レイテンシ",field,re.IGNORECASE)
    missing, contexts, units = set(), set(), set()
    for entry in records:
        d = entry["details"]
        values = {station.entity_key(k):station.normalized(v) for k,v in d.get("conditions",{}).items()}
        if measured:
            for key,aliases in CONDITION_NAMES.items():
                value = next((values.pop(k) for k in aliases if k in values), "")
                if value in {"","未知","未提供","n/a","unknown","未说明"}:
                    missing.add(key)
                values[key] = value
        contexts.add((tuple(sorted(values.items())),d.get("role"),d.get("interface"),d.get("date")))
        if field not in {"软件版本","类型","操作系统","支持模型","主机接口","接口","支持框架","兼容主板"}:
            value = station.normalized(d.get("value","")).replace("℃","°c").replace("° c","°c")
            units.add(tuple(sorted({"瓦":"w","伏":"v","毫米":"mm"}.get(u,u) for u in set(UNITS.findall(value)))))
    if missing:
        return "缺少" + "、".join(k for k in CONDITION_NAMES if k in missing)
    if len(cells)<2 or not all(cells):
        return "缺少参数"
    if len(contexts)>1:
        return "条件不同"
    if len(units)>1:
        return "单位不同"
    if () in units and (measured or field in {"输入电压","热设计功耗","功耗","尺寸","工作温度","存储温度"}):
        return "缺少单位"
    return ""


def compare(ids):
    if len(set(ids)) > 3:
        raise HTTPException(422, "一次最多选择三项")
    ids = list(dict.fromkeys(get_entity(i)["canonical_entity_id"] or i for i in ids))
    items = [get_entity(i) for i in ids]
    if any(i["kind"] not in atlas.PRODUCTS | {"部署方案","厂商","软件"} or i["state"]=="archived" for i in items):
        raise HTTPException(422, "请选择有效的产品、软件、厂商或部署方案")
    matrix = {}
    for entry in edges(ids, limit=-1):
        for index, node in enumerate(items):
            if node["id"] not in (entry["subject"], entry["object"]):
                continue
            title = atlas.metric(entry["details"]["field"]) if entry["predicate"]=="规格" else entry["predicate"]
            if node["kind"]=="厂商" and entry["predicate"] in {"提供产品","提供软件"}:
                title = "提供 · " + entry["target_kind"]
            matrix.setdefault(title, [[] for _ in items])[index].append(entry)
    reasons = {field:comparison_reason(field,cells) for field,cells in matrix.items()
               if all(f["predicate"]=="规格" for cell in cells for f in cell)}
    return {"items":items,"matrix":matrix,"reasons":reasons,
            "comparable":{key:not reason for key,reason in reasons.items()}}
