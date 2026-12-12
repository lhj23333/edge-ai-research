from collections import Counter, defaultdict, deque
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import atlas, atlas_queries, db, station
from .web_ids import RecordId

LAYERS = {kind: layer for layer, kinds in atlas.GROUPS.items() for kind in kinds}
REVERSE = {
    "搭载芯片": "搭载于", "包含组件": "装入", "基于平台": "用于平台",
    "采用产品": "被采用", "采用方案": "被采用", "依赖软件": "被依赖",
    "属于系列": "系列成员", "采用架构": "用于计算",
}
SUPPORT = {"兼容设备", "支持设备", "支持模型", "依赖软件"}
PARTNERS = {"联合开发", "分销代理"}
MARKET = set(atlas.GROUPS["下游市场"])
SOFTWARE = set(atlas.GROUPS["软件与模型"])


class Network(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: Literal["overview", "deployment", "vendor", "market"] = "overview"
    level: int = Field(default=0, ge=0, le=3)
    center: RecordId | None = None
    selected: list[RecordId] = Field(default_factory=list, max_length=3)
    # 手动选择优先于随缩放级别变化的自动展开。
    kinds: dict[str, bool] = Field(default_factory=dict)
    branches: dict[RecordId, dict[str, bool]] = Field(default_factory=dict)
    hidden: set[str] = Field(default_factory=set)
    kind: str = ""
    group: str = ""
    predicate: str = ""
    grade: str = ""
    since: str = ""
    facet: str = ""


def canonical(identifier):
    row = atlas_queries.get_entity(identifier)
    return row["canonical_entity_id"] or identifier


def facts(options, roots=()):
    rows = db.query("""
        SELECT f.*,json_group_array(DISTINCT ev.grade) grades FROM current_facts f
        JOIN fact_evidence ev ON ev.fact_id=f.id JOIN claims c ON c.id=ev.claim_id
        JOIN document_versions v ON v.id=c.document_version_id JOIN documents d ON d.id=v.document_id
        WHERE ev.verdict='支持' AND v.content_hash=d.content_hash AND c.verification!='人工核对发现不符'
        AND (:roots='[]' OR subject IN (SELECT value FROM json_each(:roots))
            OR object IN (SELECT value FROM json_each(:roots)))
        AND (:grade='' OR ev.grade=:grade) AND (:verb='' OR predicate=:verb)
        AND (:since='' OR coalesce(json_extract(f.details,'$.date'),f.updated_at)>=:since)
        AND (:facet='' OR f.target=:facet OR EXISTS (
            SELECT 1 FROM current_facts g WHERE g.target=:facet AND g.subject IN (f.subject,f.object)))
        GROUP BY f.id ORDER BY f.id
    """, {"roots": station.encode(list(roots)), "grade": options.grade, "verb": options.predicate,
          "since": options.since, "facet": options.facet})
    for row in rows:
        kinds = {row["source_kind"], row["target_kind"]}
        layers = {LAYERS[k] for k in kinds}
        if layers & options.hidden or options.group and options.group not in layers:
            continue
        if options.kind and options.kind not in kinds:
            continue
        row["details"] = station.decode(row["details"])
        row["grades"] = station.decode(row["grades"])
        yield row


def peer(f, owner):
    return f["object"] if owner == f["subject"] else f["subject"]


def branch_name(f, owner):
    verb = f["predicate"]
    outgoing = f["subject"] == owner
    kind = f["target_kind"] if outgoing else f["source_kind"]
    if verb == "兼容设备":
        return "兼容平台" if not outgoing else "兼容组件"
    if kind in SOFTWARE:
        return "软件关联"
    if verb in {"提供产品", "提供软件"}:
        return kind if outgoing else "提供方"
    if verb == "包含组件":
        return kind if outgoing else "集成设备"
    return verb if outgoing else REVERSE.get(verb, "关联" + verb)


def branch(identifier):
    item = atlas_queries.profile(identifier, limit=-1)
    item["layer"] = LAYERS[item["kind"]]
    item["comparable"] = item["kind"] in atlas.PRODUCTS | {"部署方案"}
    for f in item["facts"]:
        f["branch"] = branch_name(f, item["id"])
    return item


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
            nodes[n["id"]] = dict(n, layer=LAYERS[n["kind"]], specs=[], degree=0,
                                  comparable=n["kind"] in atlas.PRODUCTS | {"部署方案"})
    mapping = {}
    for key, (name, members, owner) in clusters.items():
        for node, kind in members.items():
            if node in individual or node in mapping:
                continue
            mapping[node] = key
            cluster = nodes.setdefault(key, dict(id=key, name=name, kind=kind, layer=LAYERS[kind],
                                                  owner=owner, count=0, degree=0))
            cluster["count"] += 1
    edges = {}
    for f in rows:
        a, b = (mapping.get(f[k], f[k]) for k in ("subject", "object"))
        if a not in nodes or b not in nodes:
            continue
        verb = f["predicate"]
        if verb == "规格":
            if a in individual:
                nodes[a]["specs"].append({"id": f["id"], **f["details"], "grades": f["grades"]})
            continue
        if a == b:
            continue
        if verb in REVERSE:
            a, b = b, a
        for node in (a, b):
            nodes[node]["degree"] += 1
        edge = edges.setdefault((a, b, verb), {
            "source": a, "target": b, "predicate": verb, "label": REVERSE.get(verb, verb),
            "style": edge_style(verb), "facts": [], "grades": [], "details": {},
        })
        edge["facts"].append(f["id"])
        if a in individual and b in individual and len(edge["facts"]) == 1:
            edge["details"] = f["details"]
        else:
            edge["details"] = {}
        edge["grades"] = sorted(set(edge["grades"]) | set(f["grades"]))
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


def expand(options, owner, group, default):
    choices = options.branches.get(owner, {})
    return choices.get(group, choices.get("*", default))


def panorama(options):
    rows = list(facts(options))
    if options.view == "deployment":
        rows = [f for f in rows if f["source_kind"] not in MARKET | {"厂商"}
                and f["target_kind"] not in MARKET | {"产业角色"}]
    elif options.view in {"market", "vendor"}:
        seeds = MARKET | {"整机"} if options.view == "market" else {"厂商"}
        seen = {f[side] for f in rows for side, kind in (("subject", "source_kind"), ("object", "target_kind"))
                if f[kind] in seeds}
        kept = {}
        for _ in range(3):
            for f in rows:
                if f["subject"] in seen or f["object"] in seen:
                    kept[f["id"]] = f
            seen.update(i for f in kept.values() for i in (f["subject"], f["object"]))
        rows = list(kept.values())
    degree = Counter()
    by_kind = defaultdict(dict)
    individual = set()
    for f in rows:
        for owner, kind in {(f["subject"], f["source_kind"]), (f["object"], f["target_kind"])}:
            by_kind[kind][owner] = kind
            degree[owner] += 1
            if owner in options.selected:
                individual.add(owner)
            if expand(options, owner, branch_name(f, owner), False):
                individual.update((owner, peer(f, owner)))
    clusters = {}
    for kind, members in by_kind.items():
        auto = options.level >= 2 or (options.level == 1 and kind in {"产品系列", "厂商", "计算架构"})
        auto |= options.view == "vendor" and kind in {"厂商", "产业角色"}
        auto |= options.view == "market" and kind in MARKET
        if len(members) == 1 or options.kinds.get(kind, auto):
            individual.update(members)
            continue
        if kind not in options.kinds and (kind == "厂商" or options.level == 1 and kind in {"芯片", "单板计算机"}):
            individual.update(sorted(members, key=lambda i: (-degree[i], i))[:2])
        clusters["kind-" + kind] = (kind, members, None)
    return project(rows, individual, clusters)


def local(options):
    center = canonical(options.center)
    roots = {center, *options.branches}
    records = {f["id"]: f for f in facts(options, roots)}
    # 套件中的主控与加速组件、市场的上游、厂商的直接产品可继续追溯。
    automatic = set()
    for f in records.values():
        if f["subject"] == center and f["predicate"] in {"包含组件", "采用方案", "采用产品"}:
            automatic.add(f["object"])
        if options.view == "market" and f["object"] == center and f["target_kind"] in MARKET:
            automatic.add(f["subject"])
        if options.view == "vendor" and f["subject"] == center and f["predicate"] in {"提供产品", "提供软件"}:
            automatic.add(f["object"])
        if options.view == "deployment" and f["object"] == center and f["predicate"] in {"搭载芯片", "包含组件"}:
            automatic.add(f["subject"])
    if automatic - roots:
        records.update((f["id"], f) for f in facts(options, automatic - roots))
    adjacent = defaultdict(lambda: defaultdict(list))
    for f in records.values():
        if f["predicate"] != "规格":
            for owner in (f["subject"], f["object"]):
                adjacent[owner][branch_name(f, owner)].append(f)
    queue = deque([center])
    visited, visible, kept, clusters, groups = set(), {center}, {}, {}, []
    collapsed = []
    while queue:
        owner = queue.popleft()
        if owner in visited:
            continue
        visited.add(owner)
        for name, links in adjacent[owner].items():
            members = {peer(f, owner): f["target_kind"] if f["subject"] == owner else f["source_kind"]
                       for f in links}
            default = owner == center and (
                len(members) == 1 or options.level >= 2 or name in {"核心板", "加速卡", "加速模组"}
                or options.view == "vendor" and links[0]["source_kind"] == "厂商"
                or options.view == "deployment" and name in {"搭载于", "集成设备"}
                or options.view == "market" and links[0]["target_kind"] in MARKET
            )
            if owner in automatic:
                default = (options.view in {"market", "vendor"} or name in {"搭载芯片", "软件关联"}
                           or options.view == "deployment" and name in {"兼容组件", "集成设备"})
            opened = expand(options, owner, name, default)
            if owner == center:
                groups.append(dict(name=name, count=len(members), opened=opened))
            if opened:
                visible.update(members)
                queue.extend(i for i in members if i in automatic or i in options.branches)
                kept.update((f["id"], f) for f in links)
            elif owner == center and len(members) > 1:
                clusters["branch-" + name] = (name, members, owner)
                collapsed.extend(links)
    # 其他分支仍引用的对象保留原位置，收起的分支仅连接尚未显示的聚合成员。
    kept.update((f["id"], f) for f in collapsed if peer(f, center) not in visible)
    specs = []
    if options.predicate in {"", "规格"}:
        specs = list(facts(options.model_copy(update={"predicate": "规格"}), visible))
    return dict(project([*kept.values(), *specs], visible, clusters), center=center, groups=groups)


def common(ids, category="", scope="", options=None):
    if not 2 <= len(ids) <= 3:
        raise HTTPException(422, "请选择两到三个对象")
    selected = {canonical(i) for i in ids}
    if len(selected) != len(ids):
        raise HTTPException(422, "请选择不同档案")
    options = options or Network()
    grouped = defaultdict(dict)
    adoption = defaultdict(list)
    for f in facts(options, selected):
        for owner in selected.intersection((f["subject"], f["object"])):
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
    rows, visible, matches = {}, set(selected), []
    for (other, verb, _, name), owners in grouped.items():
        status = "共同" if len(owners) == len(selected) else "独有" if len(owners) == 1 else "部分共有"
        links = {f["id"]: f for records in owners.values() for f in records}
        matches.append(dict(id=other, category=name, owners=sorted(owners), scope=status, predicate=verb,
                            facts=list(links)))
        if (category and name != category) or (scope and scope != status):
            continue
        visible.update(i for f in links.values() for i in (f["subject"], f["object"]))
        rows.update(links)
    return dict(project(rows.values(), visible, {}), matches=matches)

