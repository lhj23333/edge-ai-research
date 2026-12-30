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


def search(*, q="", kind="", view="", offset=0, limit=24, predicate="", grade="", since="", related_id=None,
           date_kind="business", classification="", prefer_kind=""):
    kinds = set(atlas.KINDS)
    if kind:
        kinds &= {kind}
    if view == "compare":
        kinds &= atlas.COMPARABLE_KINDS
    with db.open_database() as c:
        vendors = atlas.vendor_names(c)
    key = station.entity_key(q)
    normalized = vendors.get(key, key)
    matches = ""
    if classification:
        matches = station.encode(sorted(
            i for i, (label, _) in atlas_catalog.classifications().items() if label == classification
        ))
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
        "related_id": related_id,
        "matches": matches,
        "date_kind": date_kind,
        "prefer_kind": prefer_kind,
    }
    where = """WITH links AS (
        SELECT subject node_id, f.* FROM display_facts f
        UNION ALL SELECT object, f.* FROM display_facts f WHERE subject!=object
    ), matches AS (
        SELECT e.id,e.kind,e.name,e.brand,e.variant,e.followed,count(l.node_id) degree
        FROM entities e LEFT JOIN links l ON e.id=l.node_id
        WHERE e.state!='archived' AND e.canonical_entity_id IS NULL
        AND e.kind IN (SELECT value FROM json_each(:kinds))
        AND (:verb='' OR l.predicate=:verb)
        AND (:related_id IS NULL OR (l.subject=e.id AND l.object=:related_id))
        AND (:matches='' OR e.id IN (SELECT value FROM json_each(:matches)))
        AND ((:grade='' AND (:since='' OR :date_kind IN ('business','updated'))) OR
             EXISTS(SELECT 1 FROM live_evidence ev WHERE (ev.fact_id=l.id OR ev.fact_id IN
               (SELECT fact_id FROM spec_group_members WHERE group_key=l.spec_key)) AND (:grade='' OR grade=:grade)
             AND (:since='' OR :date_kind='published' AND published_at>=:since
                  OR :date_kind='recorded' AND first_seen_at>=:since OR :date_kind IN ('business','updated'))))
        AND (:since='' OR :date_kind IN ('published','recorded') OR
            CASE :date_kind WHEN 'business' THEN json_extract(l.details,'$.date') ELSE l.updated_at END>=:since)
        GROUP BY e.id HAVING (:view!='missing' OR count(l.node_id)=0)
        AND (:view!='compare' OR count(l.node_id)>0)
        AND (:q='' OR :q='#'||e.id OR instr(lower(e.name||' '||e.brand||' '||e.variant),lower(:q))
        OR (e.kind='厂商' AND e.normalized_name IN (SELECT value FROM json_each(:aliases)))
        OR (e.brand!='' AND e.brand IN (SELECT value FROM json_each(:aliases)))
        OR EXISTS (SELECT 1 FROM entity_aliases a WHERE a.entity_id=e.id AND instr(lower(a.name),lower(:q)))
        OR EXISTS (SELECT 1 FROM entities a WHERE a.canonical_entity_id=e.id AND instr(lower(a.name),lower(:q)))
        OR max(instr(lower(l.source||' '||l.target||' '||l.details),lower(:q)))>0)
    ) """

    rows = db.query(
        where
        + """SELECT *,count(*) OVER() full_count FROM matches ORDER BY
        CASE WHEN :prefer_kind!='' AND kind=:prefer_kind THEN 0 ELSE 1 END,
        CASE WHEN :q!='' AND instr(lower(name),lower(:q))>0 THEN 0 ELSE 1 END,
        followed DESC,degree DESC,name,id
        LIMIT :limit OFFSET :offset""",
        params,
    )
    total = rows[0]["full_count"] if rows else (db.one(where+"SELECT count(*) n FROM matches", params)["n"] if offset else 0)
    atlas_catalog.label_versions(rows)
    for row in rows:
        del row["full_count"]
        row["comparable"] = atlas.can_compare(row["kind"], row["degree"])
    return {"items": rows, "total": total, "remaining": max(total - offset - len(rows), 0)}


def edges(ids, *, predicate="", offset=0, limit=50):
    data = {
        "ids": station.encode(list(ids)),
        "verb": predicate,
        "offset": offset,
        "limit": limit,
    }
    # 先分页再按事实汇总，避免多份原文占用分页名额，或在两次读取之间变更依据。
    rows = db.query(
        """WITH page AS (
            SELECT f.*,count(*) OVER() total,
                   row_number() OVER (ORDER BY predicate='规格',coalesce(json_extract(details,'$.date'),updated_at) DESC,id) position
            FROM display_facts f
            WHERE (subject IN (SELECT value FROM json_each(:ids)) OR object IN (SELECT value FROM json_each(:ids)))
              AND (:verb='' OR predicate=:verb)
            ORDER BY position LIMIT :limit OFFSET :offset
        ), entries AS (
            SELECT id,id fact_id FROM page WHERE spec_key IS NULL
            UNION ALL SELECT p.id,m.fact_id FROM page p JOIN spec_group_members m ON p.spec_key=m.group_key
        )
        SELECT p.*,a.brand source_brand,a.variant source_variant,b.brand target_brand,b.variant target_variant,
               json_group_array(DISTINCT e.fact_id) facts,count(DISTINCT v.document_id) sources,
               json_group_array(DISTINCT d.title||' '||d.url||' V'||v.version_id) origins,
               (p.spec_conflict OR max(EXISTS(SELECT 1 FROM active_conflicts WHERE fact=e.fact_id))) conflict
        FROM page p JOIN entries e ON e.id=p.id JOIN live_evidence v ON e.fact_id=v.fact_id
        JOIN documents d ON d.id=v.document_id
        JOIN entities a ON a.id=p.subject JOIN entities b ON b.id=p.object
        GROUP BY p.id ORDER BY p.position""",
        data,
    )
    for item in rows:
        del item["position"]
        item["details"] = station.decode(item["details"])
        item["facts"] = [item["id"], *sorted(set(station.decode(item["facts"])) - {item["id"]})]
        item["origins"] = " · ".join(station.decode(item["origins"]))
    return rows


def get_entity(identifier):
    row = db.one("SELECT * FROM entities WHERE id=?", (identifier,))
    if not row:
        raise HTTPException(404, "档案不存在")
    return row


def profile(identifier, offset=0, limit=50):
    item = get_entity(identifier)
    if item["canonical_entity_id"]:
        identifier = item["canonical_entity_id"]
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
    has_facts = bool(item["facts"])
    if offset and not has_facts:
        has_facts = bool(db.one("SELECT 1 FROM display_facts WHERE ? IN (subject,object) LIMIT 1", (identifier,)))
    item["comparable"] = atlas.can_compare(item["kind"], has_facts)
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


def comparison_items(ids):
    if not ids:
        return []
    ids = list(dict.fromkeys(ids))
    if len(ids) > 3:
        raise HTTPException(422, "一次最多选择三项")
    rows = db.query("""SELECT e.id,e.kind,e.name,e.brand,e.variant,
            EXISTS(SELECT 1 FROM display_facts f WHERE e.id IN (f.subject,f.object)) connected
        FROM json_each(?) s JOIN entities a ON a.id=s.value
        JOIN entities e ON e.id=coalesce(a.canonical_entity_id,a.id) ORDER BY s.key""", (station.encode(ids),))
    if len(rows) != len(ids):
        raise HTTPException(404, "档案不存在")
    items = {}
    for row in rows:
        if not atlas.can_compare(row["kind"], row.pop("connected")):
            raise HTTPException(422, "请选择有当前事实的产品、软件、厂商或部署方案")
        items[row["id"]] = row
    return list(items.values())


def compare(ids):
    items = comparison_items(ids)
    matrix = {}
    for entry in edges([item["id"] for item in items], limit=-1):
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
