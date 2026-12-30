import re
from collections import defaultdict

from . import atlas, db, station


def upgrade(c):
    # 只追溯旧迁移实际改写过的发布关系。以原档案为单位核对所有发布方。
    grouped = defaultdict(set)
    for r in c.execute("""
        SELECT json_extract(p.snapshot,'$.object') original,f.object,f.subject
        FROM fact_revisions r JOIN fact_revisions p ON p.id=(
          SELECT max(id) FROM fact_revisions WHERE fact_id=r.fact_id AND id<r.id)
        JOIN current_facts f ON f.id=r.fact_id AND f.predicate='发布版本'
        WHERE r.action='绑定所属软件' AND f.object=json_extract(r.snapshot,'$.object')
        AND json_extract(p.snapshot,'$.status')='published'
    """):
        grouped[r["original"]].add((r["object"], r["subject"]))
    for original, releases in grouped.items():
        owners = {owner for _, owner in releases}
        versions = {version for version, _ in releases} | {original}
        if len(owners) != 1 or len(versions) < 3:
            continue
        owner = owners.pop()
        ids = station.encode(sorted(versions))
        nodes = c.execute("""SELECT * FROM entities WHERE id IN (SELECT value FROM json_each(?))
            AND kind='软件版本' AND state='active' AND canonical_entity_id IS NULL""", (ids,)).fetchall()
        if len(nodes) != len(versions) or len({(n["normalized_name"], n["brand"]) for n in nodes}) != 1:
            continue
        if c.execute("""SELECT 1 FROM fact_revisions WHERE entity_id IN (SELECT value FROM json_each(?))
                        AND action IN ('separate','distinct','merge','restore','archive')
                        UNION ALL SELECT 1 FROM software_releases WHERE version_id IN
                        (SELECT value FROM json_each(?)) AND software_id!=?""", (ids, ids, owner)).fetchone():
            continue
        target = next((n["id"] for n in nodes if n["variant"] == station.software_scope(owner)), None)
        if not target or any(not atlas.can_merge(c, i, target) for i in versions - {target}):
            continue
        for n in nodes:
            if n["id"] != target:
                atlas.merge_entity(c, n, target)
        for row in c.execute("""
            SELECT f.id FROM facts f JOIN fact_revisions r ON r.fact_id=f.id
            JOIN fact_revisions p ON p.id=(SELECT max(id) FROM fact_revisions WHERE fact_id=f.id AND id<r.id)
            WHERE f.subject=? AND f.predicate='规格' AND f.object=f.subject AND f.manual=0
            AND f.status='pending' AND f.reason='所属软件待核对' AND r.action=f.reason
            AND r.id=(SELECT max(id) FROM fact_revisions WHERE fact_id=f.id)
            AND json_extract(p.snapshot,'$.status')='published' AND json_extract(p.snapshot,'$.manual')=0
            AND f.revision=json_extract(r.snapshot,'$.revision')
            AND EXISTS(SELECT 1 FROM live_evidence WHERE fact_id=f.id)
            AND NOT EXISTS(SELECT 1 FROM active_conflicts WHERE fact=f.id)
        """, (original,)).fetchall():
            c.execute("""UPDATE facts SET status='published',revision=revision+1,updated_at=?,
                         reason='发布方别名已归入同一软件，恢复原发布状态' WHERE id=?""", (db.now(), row[0]))
            atlas.audit(c, "核实版本归属", fact=row[0])
    # 已确认的唯一发布者与完整版本号共同标识同一版本。
    unique = {}
    for row in c.execute("""SELECT e.*,s.software_id,o.name owner_name FROM software_releases s
            JOIN entities e ON e.id=s.version_id JOIN entities o ON o.id=s.software_id
            WHERE e.id NOT IN (SELECT entity_id FROM fact_revisions WHERE entity_id IS NOT NULL
                AND action IN ('distinct','separate','restore'))
            GROUP BY e.id HAVING count(DISTINCT s.software_id)=1
            ORDER BY EXISTS(SELECT 1 FROM entities alias WHERE alias.canonical_entity_id=e.id) DESC,e.id""").fetchall():
        key = station.release_key(row["name"], row["owner_name"])
        if not re.fullmatch(r"\d+(?:\.\d+)+", key):
            continue
        target = unique.setdefault((row["software_id"], row["brand"], key), row["id"])
        if target != row["id"] and atlas.can_merge(c, row["id"], target):
            atlas.merge_entity(c, row, target)
    # 旧版本的单个发布者也可能已经成为别名。
    for row in c.execute("""SELECT e.*,min(s.software_id) owner FROM software_releases s
            JOIN entities e ON e.id=s.version_id GROUP BY e.id HAVING count(DISTINCT s.software_id)=1""").fetchall():
        scope = station.software_scope(row["owner"])
        if scope != row["variant"] and re.fullmatch(r"(?:软件 #\d+)?", row["variant"]) and c.execute(
                "UPDATE OR IGNORE entities SET variant=? WHERE id=?", (scope, row["id"])).rowcount:
            atlas.audit(c, "核实版本归属", entity=row["id"])


SOFTWARE_RULES = (
    ("模型库", r"model[ _-]?zoo|model library|模型库"),
    ("驱动", r"driver|dkms|驱动"),
    ("固件", r"firmware|(?:^|[_-])fw$|固件"),
    ("编译器", r"compil|编译"),
    ("量化工具", r"quantiz|量化"),
    ("BSP", r"\bbsp\b"),
    ("SDK", r"\bsdk\b|suite|toolkit"),
    ("运行时", r"runtime|(?:^|[_-])rt$"),
    ("推理框架", r"tensorflow|pytorch|openvino|tensorrt|onnx"),
    ("开发工具", r"studio|monitor|composer|plugin|debug"),
    ("系统依赖", r"^lib|^python|^glibc|^numpy|^opencv|^gstreamer|^ubuntu|^linux|^debian"),
)
MODEL_RULES = (
    ("目标检测", r"yolo|detect|ssd[-_]"),
    ("识别", r"resnet|ocr|mobilenet|efficientnet|classification"),
    ("图像分割", r"segment|deeplab|segformer"),
    ("语音处理", r"whisper|wav2vec"),
    ("多模态推理", r"^clip\b|llava|[-_]vl"),
    ("语言模型", r"llama|gemma|qwen|gpt"),
)
VENDOR_SUFFIX_RE = re.compile(
    r"(?i)(?:[\s,.-]+(?:inc\.?|ltd\.?|llc\.?|corp\.?|corporation|co\.?,?\s*ltd\.?|gmbh|"
    r"technologies|technology|semiconductors?|electronics|systems?|robotics|ai))+$"
)
# 同一案例有多条进展时，档案与地图按同一优先顺序选择阶段。
STAGES = {
    "批量量产": "商业采用", "正式销售": "商业采用", "规模部署": "商业采用",
    "产品集成": "集成项目", "联合开发": "集成项目",
    "技术验证": "技术验证", "客户试点": "技术验证", "合作意向": "技术验证",
    "开发套件": "开发示例", "目标市场": "目标市场",
}


def label_versions(rows):
    versions = {n["id"]: n for n in rows if n["kind"] == "软件版本" and not n.get("count")}
    if not versions:
        return
    for row in db.query(f"""SELECT v.version_id,min(s.name) name FROM ({station.VERSION_OWNERS}) v
            JOIN entities s ON s.id=v.software_id WHERE version_id IN (SELECT value FROM json_each(?))
            GROUP BY version_id HAVING count(DISTINCT software_id)=1""", (station.encode(list(versions)),)):
        versions[row["version_id"]]["software_name"] = row["name"]


def classifications(fact_ids=None):
    """人工分类优先，其余结果随有效证据变化，不作为新事实发布。"""
    params = {"ids": station.encode(sorted(fact_ids)) if fact_ids is not None else None}
    result = {r["entity_id"]: (r["category"], "人工分类") for r in db.query("SELECT * FROM entity_classifications")}
    for row in db.query("""SELECT CASE m.side WHEN 'subject' THEN f.subject ELSE f.object END node,
        min(category) category FROM entity_mentions m JOIN current_facts f ON f.id=m.fact_id
        JOIN live_evidence v USING(fact_id,claim_id,chunk_id) WHERE category!=''
        AND (:ids IS NULL OR f.id IN (SELECT value FROM json_each(:ids)))
        GROUP BY node HAVING count(DISTINCT category)=1""", params):
        result.setdefault(row["node"], (row["category"], "原文提取"))
    stages = defaultdict(set)
    for row in db.query("""SELECT subject,predicate,target FROM current_facts
            WHERE (:ids IS NULL OR id IN (SELECT value FROM json_each(:ids))) AND (
            (source_kind='采用案例' AND predicate='商业进展') OR
            (source_kind='模型' AND predicate='执行任务'))""", params):
        if row["predicate"] == "执行任务":
            result.setdefault(row["subject"], (row["target"], "执行任务"))
        else:
            stages[row["subject"]].add(row["target"])
    for node, values in stages.items():
        for stage, category in STAGES.items():
            if stage in values:
                result.setdefault(node, (category, "商业进展 · " + stage))
                break
    for row in db.query("""SELECT f.subject FROM current_facts f JOIN live_evidence v ON f.id=v.fact_id
            JOIN documents d ON d.id=v.document_id WHERE f.source_kind='采用案例'
            AND (:ids IS NULL OR f.id IN (SELECT value FROM json_each(:ids)))
            GROUP BY f.subject HAVING min(lower(d.title) LIKE '%manual%' OR d.title LIKE '%教程%')""", params):
        result.setdefault(row["subject"], ("开发示例", "手册来源推断"))
    for row in db.query("""SELECT id,kind,name FROM entities WHERE state='active' AND kind IN ('软件','模型','采用案例','芯片','产品系列')"""):
        rules = {"软件": SOFTWARE_RULES, "模型": MODEL_RULES}.get(row["kind"], ())
        for label, pattern in rules:
            if re.search(pattern, row["name"], re.I):
                result.setdefault(row["id"], (label, "名称推断"))
                break
        result.setdefault(row["id"], ("待分类", "缺少分类依据"))
    for row in db.query(f"""SELECT version_id,min(software_id) owner FROM ({station.VERSION_OWNERS})
            WHERE :ids IS NULL OR fact_id IN (SELECT value FROM json_each(:ids))
            GROUP BY version_id HAVING count(DISTINCT software_id)=1""", params):
        if row["owner"] in result:
            result[row["version_id"]] = (result[row["owner"]][0], f"所属软件 #{row['owner']}")
    for r in db.query("SELECT entity_id FROM entity_identifiers WHERE kind='软件版本'"):
        result.setdefault(r["entity_id"], ("待分类","所属软件待核实"))
    return result


def products():
    rows = db.query("""SELECT e.*,e.entity_id id FROM entity_identifiers e WHERE
        kind IN (SELECT value FROM json_each(?)) AND entity_id IN (
            SELECT subject FROM current_facts UNION SELECT object FROM current_facts)""",
        (station.encode(sorted(atlas.PRODUCTS | {"产品型号", "产品系列"})),))
    return {n["id"]: n for n in rows}


def model_key(node, vendor_map=None):
    brand = node["brand"]
    if vendor_map is None:
        with db.open_database() as c:
            vendor_map = atlas.vendor_names(c)
    return vendor_map.get(brand, brand), node["kind"], node["normalized_name"]


def variant_links(nodes):
    """目录关联保留双方证据，与明确发布的关系分开。"""
    with db.open_database() as c:
        vendor_map = atlas.vendor_names(c)
    links = {}
    for r in db.query("SELECT * FROM product_variants"):
        links[r["parent_id"], r["child_id"]] = (r["predicate"], [r["fact_id"]], "已发布")
    sizes = defaultdict(dict)
    parts = defaultdict(list)
    for r in db.query("""SELECT f.id,f.subject,json_extract(details,'$.field') field,
            json_extract(details,'$.value') value,v.chunk_id,v.excerpt,v.version_id
            FROM current_facts f JOIN live_evidence v ON f.id=v.fact_id
            WHERE f.predicate='规格' AND json_extract(details,'$.field') IN
            ('模组规格','板长','外形规格','内存容量','内存','可订购料号')"""):
        n = nodes.get(r["subject"])
        if not n or not n["brand"]:
            continue
        if r["field"] in {"内存容量", "内存"}:
            if (re.search(r"(?<![a-z0-9])"+re.escape(n["name"])+r"(?![a-z0-9])", r["excerpt"], re.I)
                    and re.search(r"[A-Za-z]", n["name"]) and re.search(r"\d", n["name"]) and len(n["name"]) >= 6):
                parts[n["id"]].append(r)
        else:
            for size in re.findall(r"(?<!\d)22(?:30|42|60|80|110)(?!\d)", r["value"]):
                sizes[n["id"]].setdefault(size, []).append(r)
    for i, entries in sizes.items():
        parent = nodes[i]
        for size, evidence in entries.items():
            if not parent["variant"] and len(entries) > 1:
                for j, child in nodes.items():
                    if model_key(parent, vendor_map) == model_key(child, vendor_map) and child["variant"] == size and size in sizes.get(j, {}):
                        links.setdefault((i,j), ("具有变体", [evidence[0]["id"], sizes[j][size][0]["id"]], "规格对应"))
            if parent["variant"] != size:
                continue
            for j, part in parts.items():
                if i == j or model_key(parent, vendor_map)[:2] != model_key(nodes[j], vendor_map)[:2]:
                    continue
                for board in evidence:
                    for sku in sizes.get(j, {}).get(size, []):
                        if board["chunk_id"] != sku["chunk_id"]:
                            continue
                        for cap in part:
                            if (cap["version_id"] == board["version_id"] and size in cap["excerpt"]
                                    and re.sub(r"\s+", "", cap["value"].casefold()) in
                                    re.sub(r"\s+", "", cap["excerpt"].casefold())):
                                nodes[j]["capacity"] = cap["value"]
                                links.setdefault((i,j), ("对应料号", [board["id"], sku["id"], cap["id"]], "同版原文对应"))
    return links


def directory(center):
    nodes = products()
    links = variant_links(nodes)
    node = nodes.get(center)
    vendor = db.one("SELECT * FROM entities WHERE id=? AND kind='厂商'", (center,))
    with db.open_database() as c:
        names = atlas.vendor_names(c)
    if vendor:
        key = names.get(vendor["normalized_name"], vendor["normalized_name"])
        members = {i for i, n in nodes.items() if names.get(n["brand"], n["brand"]) == key}
        supplied = {r["object"] for r in db.query(
            "SELECT object FROM current_facts WHERE subject=? AND predicate='提供产品'", (center,))}
        members.update(supplied.intersection(nodes))
        members.update(r["subject"] for r in db.query(
            "SELECT subject FROM current_facts WHERE object=? AND predicate='品牌归属'", (center,))
            if r["subject"] in nodes)
    elif node:
        supplied = set()
        key = model_key(node, names)
        members = {i for i,n in nodes.items() if model_key(n, names) == key} if node["brand"] else {center}
        # 展示同一产品下的全部板长和料号，不跨系列引入其他型号。
        while True:
            prior = len(members)
            for (a,b), (verb, _, _) in links.items():
                if verb != "属于系列" and (a in members or b in members):
                    members.update((a,b))
            if len(members) == prior:
                break
        members.update(i for pair in links if center in pair for i in pair)
    else:
        return []
    groups = defaultdict(list)
    for i in sorted(members):
        n = nodes[i]
        n["supply"] = i in supplied
        n["related"] = []
        for (a,b), (verb, facts, basis) in links.items():
            if i in (a,b):
                other = nodes[b if i == a else a]
                n["related"].append(dict(id=other["id"], name=other["name"], variant=other["variant"],
                                         basis=basis, predicate=verb, outgoing=i==a, facts=facts))
        groups[model_key(n, names) if n["brand"] else (i,)].append(n)
    return sorted(groups.values(), key=lambda g: (not any(n["supply"] for n in g),g[0]["kind"],g[0]["name"]))


OVERLAP = "同一设备同时引用通用型号和明确变体"
VENDOR_REVIEW = "疑似重复厂商待核对合并"


def decide(c, case, decision, reason):
    if (not reason.strip() or decision not in {"open", "dismissed", "confirmed"}
            or decision == "confirmed" and not case["can_confirm"]):
        raise ValueError("请核对线索类型并填写理由")
    owner, key = case["node"]["entity_id"], case["key"]
    stamp = db.now(timespec="microseconds")
    c.execute("INSERT OR REPLACE INTO review_cases VALUES(?,?,?,?,?)", (key,owner,decision,reason,stamp))
    snapshot = dict(case_key=key, previous=case["decision"], decision=decision, reason=reason)
    c.execute("INSERT INTO fact_revisions(entity_id,action,snapshot,created_at) VALUES(?,?,?,?)",
              (owner, "review_case", station.encode(snapshot), stamp))


def component_overlaps():
    """只有同一设备、同一片段且原文明示变体时才合并展示。"""
    groups = defaultdict(list)
    with db.open_database() as c:
        names = atlas.vendor_names(c)
    for r in db.query("""SELECT f.id,f.subject,f.object,e.brand,e.kind,e.normalized_name,e.variant,
            v.chunk_id,v.excerpt,f.details FROM current_facts f JOIN entities e ON f.object=e.id
            JOIN live_evidence v ON v.fact_id=f.id WHERE f.predicate='包含组件' AND e.brand!=''"""):
        groups[r["subject"], model_key(r, names), r["chunk_id"], r["details"]].append(r)
    seen = set()
    decisions = {r["case_key"]: r["decision"] for r in db.query("SELECT case_key,decision FROM review_cases")}
    for records in groups.values():
        specific = {r["object"] for r in records if r["variant"]}
        if len(specific) != 1:
            continue
        for base in records:
            if base["variant"]:
                continue
            for child in records:
                key = base["id"], child["id"]
                if child["variant"] and key not in seen and all(
                        child["variant"] in station.entity_key(r["excerpt"]) for r in (base,child)):
                    seen.add(key)
                    case_key = station.encode([OVERLAP, base["subject"], child["object"], sorted(key)])
                    yield dict(base, decision=decisions.get(case_key, "open")), child


def cases():
    decisions = {r["case_key"]: r for r in db.query("SELECT * FROM review_cases")}
    nodes = {r["entity_id"]: r for r in db.query("SELECT * FROM entity_identifiers")}
    result = []

    def record(reason, owner, other=None, facts=(), predicate=""):
        key = station.encode([reason, owner, other, sorted(facts)])
        decision = decisions.get(key, {})
        result.append(dict(key=key, issue=reason, can_confirm=reason == OVERLAP, node=nodes[owner], other=nodes.get(other), facts=facts, predicate=predicate,
                           decision=decision.get("decision", "open"), reason=decision.get("reason", "")))

    for base, child in component_overlaps():
        record(OVERLAP, base["subject"], child["object"], [base["id"],child["id"]])
    # 同一产品表可以有多台整机共用组件。案例与某一行引文完全一致时，排除只在其他行出现的设备。
    seen = set()
    for r in db.query("""WITH refs AS (
            SELECT f.id,f.subject,f.source,f.object,f.predicate,v.chunk_id,v.excerpt FROM current_facts f
            JOIN live_evidence v ON v.fact_id=f.id
            WHERE (f.source_kind='采用案例' AND f.predicate='采用产品')
               OR (f.source_kind='整机' AND f.predicate IN ('包含组件','搭载芯片')))
            SELECT a.subject project,b.subject device,a.id a,b.id b FROM refs a
            JOIN refs b ON a.chunk_id=b.chunk_id AND a.object=b.object
            WHERE a.predicate='采用产品' AND b.predicate!='采用产品'
            AND NOT EXISTS(SELECT 1 FROM current_facts x WHERE x.subject=a.subject
                AND x.predicate IN ('案例设备','采用产品') AND x.object=b.subject)
            AND NOT EXISTS (
                SELECT 1 FROM refs peer WHERE peer.chunk_id=a.chunk_id AND peer.object=a.object
                AND peer.predicate!='采用产品' AND peer.subject!=b.subject AND peer.excerpt=a.excerpt
                AND instr(lower(a.excerpt),lower(peer.source))>0
                AND instr(lower(a.excerpt),lower(b.source))=0 AND instr(lower(b.excerpt),lower(b.source))>0)
            ORDER BY project,device,a.id,b.id"""):
        pair = r["project"], r["device"]
        if pair not in seen:
            seen.add(pair)
            record("同一片段中的案例与设备待核实", *pair, [r["a"],r["b"]], "案例设备")
    for r in db.query(f"""WITH used AS (SELECT subject id FROM current_facts UNION SELECT object FROM current_facts)
            SELECT e.id,count(DISTINCT s.software_id) owners FROM entities e JOIN used u ON u.id=e.id
            LEFT JOIN ({station.VERSION_OWNERS}) s ON s.version_id=e.id
            WHERE e.kind='软件版本' GROUP BY e.id HAVING owners!=1"""):
        record("版本存在多个所属软件" if r["owners"] else "缺少所属软件", r["id"], predicate="" if r["owners"] else "发布版本")
    for r in db.query("""WITH used AS (SELECT subject id FROM current_facts UNION SELECT object FROM current_facts)
            SELECT DISTINCT a.id series,b.id other FROM entities a JOIN entities b
            ON b.normalized_name=a.normalized_name AND a.id!=b.id AND b.kind IN ('芯片','加速卡','加速模组')
            AND (a.brand=b.brand OR a.brand='' OR b.brand='') AND b.state='active'
            WHERE a.kind='产品系列' AND a.state='active'
            AND a.id IN (SELECT id FROM used) AND b.id IN (SELECT id FROM used)
            AND NOT EXISTS (SELECT 1 FROM facts f WHERE f.predicate='属于系列' AND f.object=a.id AND f.subject=b.id
                AND f.manual=1 AND f.status='rejected')
            AND NOT EXISTS
            (SELECT 1 FROM current_facts f WHERE f.predicate='属于系列' AND f.object=a.id AND f.subject=b.id)
            AND NOT EXISTS (SELECT 1 FROM fact_revisions WHERE entity_id=a.id AND action IN ('distinct','separate'))"""):
        record("同名系列与具体产品的归属待核实", r["series"], r["other"], predicate="属于系列")
    # 名称相似只提示复核，不能据此自动合并。
    vendor_stems = defaultdict(list)
    distinct = {row["entity_id"] for row in db.query(
        "SELECT DISTINCT entity_id FROM fact_revisions WHERE action IN ('distinct','separate')")}
    for n in nodes.values():
        if n["kind"] == "厂商" and n["entity_id"] not in distinct:
            stem = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", VENDOR_SUFFIX_RE.sub("", n["name"]).lower())
            if len(stem) >= 2:
                vendor_stems[stem].append(n["entity_id"])
    for vids in vendor_stems.values():
        if len(vids) > 1:
            vids.sort()
            for other in vids[1:]:
                record(VENDOR_REVIEW, vids[0], other)
    return result


def quality():
    counts = defaultdict(int)
    for r in cases():
        if r["decision"] == "open":
            counts[r["issue"]] += 1
    stats = db.one("""SELECT count(*) relations,sum(fact_count) facts,
            count(*) FILTER (WHERE fact_count>1) multiple,
            count(*) FILTER (WHERE condition_count>1) qualified FROM canonical_relations""")
    stats["reviews"] = counts
    return stats
