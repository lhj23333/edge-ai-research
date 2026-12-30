from collections import defaultdict, deque
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import atlas, atlas_catalog, atlas_details, atlas_queries, db, station
from .web_ids import RecordId

LAYERS = {kind: layer for layer, kinds in atlas.GROUPS.items() for kind in kinds}
REVERSE = {
    "搭载芯片": "搭载于", "包含组件": "装入", "基于平台": "用于平台",
    "采用产品": "被采用", "采用方案": "被采用", "依赖软件": "被依赖",
    "属于系列": "系列成员", "属于型号": "产品形态", "品牌归属": "品牌产品", "案例设备": "关联案例",
}
SUPPORT = {"兼容设备", "支持设备", "支持模型", "依赖软件"}
PARTNERS = {"联合开发", "分销代理"}
MARKET = set(atlas.GROUPS["下游市场"])
SOFTWARE = set(atlas.GROUPS["软件与模型"])


class Network(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: Literal["overview", "deployment", "vendor", "market", "software"] = "overview"
    level: int = Field(default=0, ge=0, le=3)
    center: RecordId | None = None
    selected: list[RecordId] = Field(default_factory=list, max_length=3)
    kinds: dict[str, bool] = Field(default_factory=dict)
    branches: dict[RecordId, dict[str, bool]] = Field(default_factory=dict)
    hidden: set[str] = Field(default_factory=set)
    kind: str = ""
    group: str = ""
    predicate: str = ""
    grade: str = ""
    since: str = ""
    facet: str = ""
    date_kind: Literal["business", "recorded", "published", "updated"] = "business"
    classification: str = ""
    pages: dict[str, int] = Field(default_factory=dict, max_length=200)


def canonical(identifier):
    row = atlas_queries.get_entity(identifier)
    return row["canonical_entity_id"] or identifier


def facts(options, roots=()):
    # 属性条件筛选档案，画布只显示这些档案参与的对象关系。
    software = (options.view == "software" or options.kind == "软件版本" or options.predicate in station.VERSION_RELATIONS
                or options.group == "软件与模型" or options.center and
                atlas_queries.get_entity(options.center)["kind"] in SOFTWARE)
    attribute = options.predicate in atlas.ATTRIBUTE_RELATIONS and options.predicate not in station.VERSION_RELATIONS
    kind = options.kind if options.kind in atlas.ATTRIBUTE_KINDS - {"软件版本"} else ""
    conditions = attribute or bool(kind)
    matches = atlas_queries.facet_ids(options.facet, options.predicate if attribute else "", kind,
                                     options.classification, since=options.since if conditions else "",
                                     grade=options.grade if conditions else "", date_kind=options.date_kind)
    rows = db.query("""
        SELECT f.*,json_group_array(DISTINCT ev.grade) grades,
            json_group_array(DISTINCT ev.document_id) documents
        FROM current_facts f JOIN live_evidence ev ON ev.fact_id=f.id
        WHERE predicate!='规格' AND (:roots='[]' OR subject IN (SELECT value FROM json_each(:roots))
            OR object IN (SELECT value FROM json_each(:roots)))
        AND (:grade='' OR ev.grade=:grade) AND (:verb='' OR predicate=:verb)
        AND (:since='' OR CASE :date_kind WHEN 'business' THEN json_extract(f.details,'$.date')
            WHEN 'recorded' THEN ev.first_seen_at WHEN 'published' THEN ev.published_at
            WHEN 'updated' THEN f.updated_at END>=:since)
        AND (:matches='' OR f.subject IN (SELECT value FROM json_each(:matches))
             OR f.object IN (SELECT value FROM json_each(:matches)))
        GROUP BY f.id ORDER BY f.id
    """, {"roots": station.encode(list(roots)), "grade": "" if conditions else options.grade,
          "verb": "" if attribute else options.predicate, "since": "" if conditions else options.since, "date_kind": options.date_kind, "matches": matches})
    for row in rows:
        kinds = {row["source_kind"], row["target_kind"]}
        if not atlas.on_canvas(row) and not (software and "软件版本" in kinds):
            continue
        if options.view == "software" and not kinds & SOFTWARE:
            continue
        layers = {LAYERS[k] for k in kinds}
        if layers & options.hidden or options.group and options.group not in layers:
            continue
        if options.kind and not kind and options.kind not in kinds:
            continue
        row["details"] = station.decode(row["details"])
        row["grades"] = station.decode(row["grades"])
        row["documents"] = station.decode(row["documents"])
        yield row


def peer(f, owner):
    return f["object"] if owner == f["subject"] else f["subject"]


def branch_name(f, owner):
    verb = f["predicate"]
    outgoing = f["subject"] == owner
    kind = f["target_kind"] if outgoing else f["source_kind"]
    if verb == "兼容设备":
        return "兼容平台" if not outgoing else "兼容组件"
    if verb in {"提供产品", "提供软件"}:
        if not outgoing:
            return "供应厂商"
        return "软件产品" if verb == "提供软件" else "供应产品"
    if verb == "案例设备":
        return "案例设备" if outgoing else "采用案例"
    if verb in station.VERSION_RELATIONS:
        return verb if outgoing else "所属软件"
    if kind == "模型":
        return "支持模型" if outgoing else "模型"
    if verb == "依赖软件":
        return "依赖软件" if outgoing else "依赖方"
    if kind in SOFTWARE:
        return "软件生态"
    if verb in {"包含组件", "搭载芯片", "基于平台"}:
        return "核心组件" if outgoing else "集成设备"
    if kind == "采用案例":
        return f.get("case_category", kind)
    if kind in MARKET:
        return "下游市场"
    if verb in PARTNERS:
        return "合作与分销"
    if verb in SUPPORT:
        return "支持设备"
    return verb if outgoing else REVERSE.get(verb, "关联" + verb)


def label_cases(records):
    projects = [f for f in records if "采用案例" in (f["source_kind"], f["target_kind"])]
    if projects:
        labels = atlas_catalog.classifications()
        for f in projects:
            case = f["subject"] if f["source_kind"] == "采用案例" else f["object"]
            category = labels.get(case, ("待分类", ""))[0]
            f["case_category"] = "案例待分类" if category == "待分类" else category


def branch(identifier):
    item = atlas_queries.profile(identifier, limit=-1)
    item["layer"] = LAYERS[item["kind"]]
    item["comparable"] = item["kind"] in atlas.PRODUCTS | {"部署方案","厂商","软件"}
    if any(f["predicate"] == "包含组件" and f["subject"] == item["id"] for f in item["facts"]):
        records = {f["id"]: f for f in item["facts"]}
        for base, child in atlas_catalog.component_overlaps():
            if base["decision"] != "dismissed" and base["subject"] == item["id"]:
                records[base["id"]]["shown_with"] = child["id"]
                records[child["id"]]["related_fact"] = base["id"]
                records[child["id"]]["variant_confirmed"] = base["decision"] == "confirmed"
    label_cases(item["facts"])
    for f in item["facts"]:
        f["branch"] = branch_name(f, item["id"])
    if item["kind"] in atlas.PRODUCTS | {"厂商", "产品型号", "产品系列"}:
        item["directory"] = atlas_catalog.directory(item["id"])
    if item["kind"] in SOFTWARE | {"采用案例"}:
        item["classification"] = atlas_catalog.classifications().get(item["id"], ("待分类", "所属软件待核实"))
    return atlas_details.organize(item)


def edge_style(verb):
    if verb in SUPPORT:
        return "support"
    if verb in PARTNERS:
        return "partner"
    if verb == "应用于":
        return "application"
    return "direct"


def project(rows, individual, clusters):
    # 仅替换显示端点，保留每条原始事实的编号和方向。
    nodes = {}
    if individual:
        for n in db.query("""SELECT id,name,kind,brand,variant,followed FROM entities
            WHERE id IN (SELECT value FROM json_each(?)) AND state!='archived'""", (station.encode(sorted(individual)),)):
            nodes[n["id"]] = dict(n, layer=LAYERS[n["kind"]], degree=0,
                                  comparable=n["kind"] in atlas.PRODUCTS | {"部署方案","厂商","软件"})
        for row in db.query(atlas_queries.IDENTITY_REVIEW + " AND e.id IN (SELECT value FROM json_each(?))",
                            (station.encode(sorted(individual)),)):
            nodes[row["id"]]["identity_review"] = True
    classes = atlas_catalog.classifications() if any(n["kind"] in SOFTWARE | {"采用案例"} for n in nodes.values()) else {}
    atlas_catalog.label_versions(nodes.values())
    for n in nodes.values():
        if n["id"] in classes:
            n["category"], n["category_basis"] = classes[n["id"]]
    mapping = {}
    for key, (name, members, owner) in clusters.items():
        for node, kind in members.items():
            if node in individual or node in mapping:
                continue
            mapping[node] = key
            cluster = nodes.setdefault(key, {"id": key, "name": name, "kind": kind, "layer": LAYERS[kind],
                                              "owner": owner, "count": 0, "degree": 0})
            cluster["count"] += 1
    edges = {}
    counted = set()
    for f in rows:
        a, b = (mapping.get(f[k], f[k]) for k in ("subject", "object"))
        if a not in nodes or b not in nodes:
            continue
        verb = f["predicate"]
        if a == b and a in individual:
            continue
        if verb in REVERSE:
            a, b = b, a
        edge = edges.setdefault((a, b, verb), {
            "source": a, "target": b, "predicate": verb, "label": REVERSE.get(verb, verb),
            "style": edge_style(verb), "facts": [], "grades": [], "details": {},
        })
        key = f["subject"], verb, f["object"]
        if key not in counted:
            counted.add(key)
            for node in {a, b}:
                nodes[node]["degree"] += 1
            edge["relations"] = edge.get("relations", 0) + 1
        edge.setdefault("documents", set()).update(f["documents"])
        edge.setdefault("conditions", {}).setdefault(station.encode(f["details"]), []).append(f["id"])
        edge["facts"].append(f["id"])
        if extra := f.get("related"):
            edge["facts"].append(extra["id"])
            edge["documents"].update(extra["documents"])
            edge["conditions"][station.encode(f["details"])].append(extra["id"])
            edge["grades"].extend(extra["grades"])
            if not f["variant_confirmed"]:
                edge["label"] = "装入 · 变体待核对"
            edge.setdefault("related_facts", []).append(extra["id"])
        if a in individual and b in individual and len(edge["facts"]) == 1:
            edge["details"] = f["details"]
        else:
            edge["details"] = {}
        edge["grades"] = sorted(set(edge["grades"]) | set(f["grades"]))
    for edge in edges.values():
        edge["sources"] = len(edge.pop("documents"))
        edge["conditions"] = [{"details": station.decode(k), "facts": v} for k,v in edge["conditions"].items()]
        if len(edge["conditions"]) == 1:
            edge["details"] = edge["conditions"][0]["details"]
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


def expand(options, owner, group, default):
    choices = options.branches.get(owner, {})
    return choices.get(group, choices.get("*", default))


def categorized(rows, options, fixed=()):
    by_kind = defaultdict(dict)
    individual = set(fixed)
    software = options.view == "software" and not fixed
    # 软件总览按对象职责聚合。选定分类后才显示该分类涉及的具体产品形态。
    def category(kind):
        if software and not options.classification and kind in atlas.PRODUCTS | {"产品系列","产品型号","部署方案"}:
            return "设备与部署"
        return kind
    for f in rows:
        for owner, kind in ((f["subject"], f["source_kind"]), (f["object"], f["target_kind"])):
            if owner not in fixed:
                by_kind[category(kind)][owner] = kind
    clusters = {}
    pages = []
    focus = set()
    other_pages = set()
    for kind, members in by_kind.items():
        if len(members) == 1 or options.kinds.get(kind):
            if len(members) > 12 and options.view == "software":
                key = "分类:" + kind
                start = page_start(options, key, len(members))
                pages.append(dict(key=key, name=kind, start=start, count=len(members)))
                page = list(members)[start:start+12]
                # 同类依赖可能跨页，保留当前页与这些对象之间的事实和证据。
                cluster = "other-" + kind
                other_pages.add(cluster)
                clusters[cluster] = ("其他页的" + kind, {i:k for i,k in members.items() if i not in page}, None)
                members = page
            individual.update(members)
            if software and options.kinds.get(kind):
                focus.update(members)
        else:
            clusters["kind-" + kind] = (kind, members, None)
    if focus:
        rows = [r for r in rows if r["subject"] in focus or r["object"] in focus]
        present = {r[side] for r in rows for side in ("subject","object")}
        individual.intersection_update(present)
        clusters = {k:(name, {i:v for i,v in group.items() if i in present}, owner)
                    for k,(name,group,owner) in clusters.items()}
    result = project(rows, individual, clusters)
    if pages:
        result["pages"] = pages
    for n in result["nodes"]:
        if n.get("count"):
            if n["id"] in other_pages:
                n["related_facts"] = [fid for edge in result["edges"]
                                      if n["id"] in (edge["source"],edge["target"]) for fid in edge["facts"]]
            else:
                n["expand_key"] = n["name"]
            if n["name"] == "设备与部署":
                counts = defaultdict(int)
                for kind in clusters[n["id"]][1].values():
                    counts[LAYERS[kind]] += 1
                n.update(kind="设备与部署", layer="系统与设备", layer_counts=dict(counts))
    return result


def combine_components(records, roots=()):
    # 两条依据必须同时满足筛选条件，并且不能移除用户正在查看的通用型号。
    if not any(f["predicate"] == "包含组件" for f in records.values()):
        return
    for base, child in atlas_catalog.component_overlaps():
        if (base["decision"] != "dismissed" and base["id"] in records and child["id"] in records
                and base["object"] not in roots and (roots or base["decision"] == "confirmed")):
            records[child["id"]]["related"] = records.pop(base["id"])
            records[child["id"]]["variant_confirmed"] = base["decision"] == "confirmed"


def panorama(options):
    records = {f["id"]: f for f in facts(options)}
    if options.view in {"deployment", "market"}:
        combine_components(records)
    rows = list(records.values())
    if options.view == "deployment":
        rows = [f for f in rows if f["source_kind"] not in MARKET | {"厂商"}
                and f["target_kind"] not in MARKET | {"产业角色"}]
    elif options.view == "vendor":
        supply = [f for f in rows if f["predicate"] in {"提供产品", "设计制造"}]
        vendors = defaultdict(set)
        for f in supply:
            vendors[f["subject"]].add(f["object"])
        order = sorted(vendors, key=lambda i: (-len(vendors[i]), i))
        start = page_start(options, "厂商", len(order))
        fixed = set(order[start:start+12])
        result = categorized([f for f in supply if f["subject"] in fixed], options, fixed)
        result["pages"] = [dict(name="厂商", key="厂商", start=start, count=len(order))]
        return result
    elif options.view == "market":
        seeds = MARKET | {"整机"}
        seen = {f[side] for f in rows for side, kind in (("subject", "source_kind"), ("object", "target_kind"))
                if f[kind] in seeds}
        kept = {}
        for _ in range(3):
            for f in rows:
                if f["subject"] in seen or f["object"] in seen:
                    kept[f["id"]] = f
            seen.update(i for f in kept.values() for i in (f["subject"], f["object"]))
        rows = list(kept.values())
    return categorized(rows, options)


def page_start(options, key, count):
    return min(max(0, options.pages.get(key, 0)), max(0, (count-1)//12))*12


def local(options):
    center = canonical(options.center)
    roots = {center, *options.branches}
    records = {f["id"]: f for f in facts(options, roots)}
    if not any(center in (f["subject"], f["object"]) for f in records.values()):
        return {"nodes": [], "edges": [], "center": center, "groups": []}
    # 套件中的主控与加速组件、市场的上游、厂商的直接产品可继续追溯。
    automatic = set()
    for f in records.values():
        if options.view in {"vendor", "software"}:
            continue
        if f["subject"] == center and f["predicate"] in {"包含组件", "采用方案", "采用产品"}:
            automatic.add(f["object"])
        if options.view == "market" and f["object"] == center and f["target_kind"] in MARKET:
            automatic.add(f["subject"])
        if options.view == "deployment" and f["object"] == center and f["predicate"] in {"搭载芯片", "包含组件"}:
            automatic.add(f["subject"])
    if automatic - roots:
        records.update((f["id"], f) for f in facts(options, automatic - roots))
    combine_components(records, roots)
    label_cases(records.values())
    adjacent = defaultdict(lambda: defaultdict(list))
    for f in records.values():
        for owner in (f["subject"], f["object"]):
            adjacent[owner][branch_name(f, owner)].append(f)
    queue = deque([center])
    visited, visible, kept, clusters, groups = set(), {center}, {}, {}, []
    collapsed, pages = [], []
    while queue:
        owner = queue.popleft()
        if owner in visited:
            continue
        visited.add(owner)
        for name, links in adjacent[owner].items():
            members = {peer(f, owner): f["target_kind"] if f["subject"] == owner else f["source_kind"]
                       for f in links}
            default = owner == center and len(set(members.values())) == len(members)
            if owner in automatic:
                default = (options.view in {"market", "vendor"} or name in {"核心组件", "软件生态"}
                           or options.view == "deployment" and name in {"兼容组件", "集成设备"})
            if options.view in {"vendor","software"}:
                default = owner == center
            opened = expand(options, owner, name, default)
            optional = options.view == "vendor" and (set(members.values()) <= SOFTWARE or name == "开发示例")
            if optional and options.group != "软件与模型":
                opened = options.branches.get(owner, {}).get(name, False)
            if owner == center:
                groups.append({"name": name, "count": len(members), "opened": opened})
            if opened:
                if len(members) > 12:
                    key = f"{owner}:{name}"
                    start = page_start(options, key, len(members))
                    pages.append(dict(name=name, key=key, start=start, count=len(members)))
                    ids = list(members)[start:start+12]
                    members = {i: members[i] for i in ids}
                    links = [f for f in links if peer(f, owner) in members]
                visible.update(members)
                queue.extend(i for i in members if i in automatic or i in options.branches)
                kept.update((f["id"], f) for f in links)
            elif owner == center and len(members) > 1 and options.view not in {"vendor","software"}:
                collapsed.append((name, members, links))
    # 其他分支仍引用的对象保留原位置，收起的分支仅连接尚未显示的聚合成员。
    branches = {}
    for name, members, links in collapsed:
        by_kind = defaultdict(dict)
        remaining = members.keys() - visible
        for node, kind in members.items():
            if node in remaining:
                by_kind[kind][node] = kind
        for kind, nodes in by_kind.items():
            if len(nodes) == 1:
                visible.update(nodes)
                continue
            label = name if len(by_kind) == 1 else name + " · " + kind
            key = "branch-" + label
            clusters[key] = (label, nodes, center)
            branches[key] = name
        kept.update((f["id"], f) for f in links if peer(f, center) in remaining)
    model_clusters = {}
    if options.view == "vendor" and not options.branches.get(center, {}).get("*"):
        products = {f["object"] for f in kept.values() if f["subject"]==center and f["predicate"]=="提供产品"}
        models = defaultdict(list)
        for n in db.query("SELECT * FROM entity_identifiers WHERE entity_id IN (SELECT value FROM json_each(?))",
                          (station.encode(sorted(products)),)):
            if n["brand"]:
                models[atlas_catalog.model_key(n)].append(n)
        for group in models.values():
            if len(group) < 2:
                continue
            members = {n["entity_id"]: n["kind"] for n in group}
            key = f"型号 {group[0]['name']} #{min(members)}"
            if options.kinds.get(key) or members.keys() & roots:
                continue
            visible.difference_update(members)
            clusters[key] = (group[0]["name"], members, None)
            model_clusters[key] = group[0]["brand"]
    result = project(kept.values(), visible, clusters)
    for node in result["nodes"]:
        if node["id"] in model_clusters:
            node["expand_key"] = node["id"]
            node["brand"] = model_clusters[node["id"]]
            node["model_group"] = True
        if node["id"] in branches:
            node["branch"] = branches[node["id"]]
    return dict(result, center=center, groups=groups, pages=pages)


def common(ids, category="", scope="", options=None, hops=1):
    if not 2 <= len(ids) <= 3:
        raise HTTPException(422, "请选择两到三个对象")
    selected = {canonical(i) for i in ids}
    if len(selected) != len(ids):
        raise HTTPException(422, "请选择不同档案")
    options = options or Network()
    grouped = defaultdict(dict)
    adoption = defaultdict(list)
    eligible = set()
    for f in facts(options, selected):
        for owner in selected.intersection((f["subject"], f["object"])):
            eligible.add(owner)
            other = peer(f, owner)
            if other in selected:
                continue
            # 共享同一邻居仍需区分关系方向和含义。
            key = (other, f["predicate"], f["subject"] == owner, branch_name(f, owner))
            grouped[key].setdefault(owner, []).append(f)
            if f["source_kind"] == "采用案例" and f["object"] == owner and f["predicate"] in {"采用产品", "采用方案"}:
                adoption[other].append(f)
    # 跨案例的共同客户只认明确的客户角色，展示时保留案例中间节点和两条依据。
    if adoption:
        for f in facts(options, adoption):
            if f["subject"] not in adoption or f["predicate"] != "参与方":
                continue
            if f["details"].get("role") not in {"客户", "最终客户", "采购方", "终端客户"}:
                continue
            key = (f["object"], "参与方", True, "客户")
            for product in adoption[f["subject"]]:
                grouped[key].setdefault(product["object"], []).extend([product, f])
    paths = defaultdict(list)
    if hops==2:
        via = defaultdict(list)
        for (middle,verb,_,_),owners in grouped.items():
            for owner,records in owners.items():
                for link in records:
                    if verb in {"提供产品","提供软件","包含组件","搭载芯片","采用产品","基于平台","兼容设备","采用方案"}:
                        via[middle].append((owner,link))
        for link in facts(options, via) if via else []:
            for middle in set(via).intersection((link["subject"],link["object"])):
                other = peer(link,middle)
                if other in selected:
                    continue
                verb = link["predicate"]
                if verb=="参与方" or middle==other:
                    continue
                role = ("供应商或 OEM" if verb=="提供产品" and link["subject"]==other else
                        "兼容平台" if verb in {"兼容设备","基于平台","支持设备"} else branch_name(link,middle))
                label = "两跳 · "+role
                key = (other,verb,link["subject"]==middle,label)
                for owner,first in via[middle]:
                    grouped[key].setdefault(owner,[]).extend([first,link])
                    paths[key].append({"owner":owner,"via":middle,"role":role,
                        "steps":[{"id":f["id"],"label":f"{f['source']} → {f['predicate']} → {f['target']}"} for f in (first,link)]})
    rows, matches = {}, []
    for (other, verb, outgoing, name), owners in grouped.items():
        status = "共同" if len(owners) == len(selected) else "独有" if len(owners) == 1 else "部分共有"
        links = {f["id"]: f for records in owners.values() for f in records}
        record = next(f for f in links.values() if other in (f["subject"], f["object"]))
        title = record["source"] if record["subject"] == other else record["target"]
        matches.append({
            "id": other, "name": title, "category": name, "owners": sorted(owners), "scope": status,
            "predicate": verb, "facts": list(links), "paths": paths.get((other, verb, outgoing, name), []),
        })
        if (category and name != category) or (scope and scope != status):
            continue
        rows.update(links)
    return dict(categorized(list(rows.values()), options, eligible), matches=matches)
