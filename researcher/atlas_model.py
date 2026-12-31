from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
import re

from fastapi import HTTPException

from . import atlas, atlas_catalog, atlas_details, atlas_queries, db, station

TOPOLOGY_KINDS = atlas.PRODUCTS | {"部署方案", "产品型号", "产品系列"}
BOARD_KINDS = {"单板计算机", "核心板", "主板", "载板"}
MODULE_KINDS = {"加速模组", "加速卡", "扩展板", "核心板"}
DEVICE_KINDS = {"整机", "开发套件", "部署方案", "单板计算机", "主板", "载板"}
ECOSYSTEM_TABS = {"厂商": "vendors", "软件": "software", "软件版本": "software", "模型": "models"}

MODULE_BUCKETS = (
    ("m2", "M.2 加速模组", "标准 M.2 Key M / B+M / A+E 加速模组"),
    ("pcie", "加速卡 / PCIe", "加速卡及明确标注 PCIe 的模组"),
    ("hat", "扩展板 / HAT", "单板计算机等设备的扩展板"),
    ("som", "核心板 SOM", "异构核心板与计算模组"),
    ("other", "其他加速模组", "其他或未标明接口形态的加速模组"),
    ("direct", "芯片直载 / 集成", "整机或套件直接板载芯片，无独立模组"),
)
MODULE_BUCKET_MAP = {k: (name, desc) for k, name, desc in MODULE_BUCKETS}

DEVICE_BUCKETS = (
    ("ipc", "边缘工控机 IPC", "明确标注为工业计算机或 AI Box 的已集成整机", "工控机"),
    ("vision", "视觉与域控整机", "已集成视频分析、安防摄像机、NVR 与车载域控", "视觉域控"),
    ("server", "边缘服务器 / 工作站", "已集成多卡边缘推理服务器与工作站", "服务器"),
    ("robot", "机器人 / 移动终端", "已集成巡检机器人、配送机器人与自主终端", "机器人"),
    ("general", "通用 / 待分类整机", "已集成芯片但暂缺显式终端类型标注的整机", "通用整机"),
    ("kit", "开发套件与集成主板", "官方评估开发套件与集成加速芯片主板", "开发套件"),
    ("scheme", "部署参考方案", "官方与社区硬件组合文档（非独立量产整机）", "参考方案"),
    ("compat", "兼容验证清单", "仅完成兼容测试的 SBC / 服务器 / 商用终端（非预集成）", "兼容清单"),
)
DEVICE_BUCKET_MAP = {k: (name, desc, short) for k, name, desc, short in DEVICE_BUCKETS}

INDUSTRY_BUCKETS = (
    ("industrial", "工业制造与质检", ("工业制造", "工业质检")),
    ("security", "视频安防与视觉", ("视频安防", "网络摄像机", "NVR")),
    ("robot", "机器人与移动终端", ("机器人", "配送", "农业与园林", "草坪维护", "割草机器人")),
    ("retail", "智慧零售与商用", ("智慧零售", "商用设备", "POS")),
    ("auto", "汽车电子与域控", ("汽车电子", "智慧交通", "车载域控")),
    ("energy", "能源与基础设施", ("能源与基础设施",)),
    ("edge_ai", "边缘计算与通用 AI", ("边缘计算", "边缘生成式AI", "个人计算", "医疗设备")),
    ("unclassified", "未标注行业 / 通用硬件", ()),
)
INDUSTRY_LOOKUP = {term: (key, label) for key, label, terms in INDUSTRY_BUCKETS for term in terms}
INDUSTRY_LABEL = {key: label for key, label, _ in INDUSTRY_BUCKETS}

CHIP_ROLE_FROM_CLASS = {
    "独立 AI 加速器": "discrete",
    "端侧 AI SoC": "edge_soc",
    "主控处理器": "host",
    "外设与连接芯片": "peripheral",
}

STAGE_PRIORITY = tuple(dict.fromkeys(atlas_catalog.STAGES.values()))

VERIFIED_GRADES = {"人工核对", "客户确认", "合作方确认"}
GENAI_TASKS = {"语言模型", "多模态推理"}
PERIPHERAL_DUTY_RE = re.compile(r"(?i)(?:wi-?fi|bluetooth|无线|蓝牙|ethernet|\bphy\b|网卡|无线模块)")
HOST_ISA_TERMS = {
    "x86": r"x86(?:_64|-64)?|x64|amd64|ia-?32",
    "ARM": r"arm(?:v\d+|64)?|aarch64|cortex-[amr]\d+",
    "RISC-V": r"risc-?v",
}
HOST_SPEC_FIELD = re.compile(
    r"(?:(?:cpu|processor|主控|(?:主机|中央)?处理器)(?:型号|架构|architecture|model)?|架构|architecture)"
)
PART_NUMBER_PATTERN = re.compile(r"^[A-Z]{2,4}\d{3,}[A-Z0-9-]*$")


# ── Union-Find & Pure Generic Normalization Utilities ────────────────────────


class _UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if str(ra) <= str(rb):
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def canonical_id(identifier: int, view: str) -> int:
    row = atlas_queries.get_entity(identifier)
    if row["canonical_entity_id"]:
        row = atlas_queries.get_entity(row["canonical_entity_id"])
    if row["state"] == "archived":
        raise HTTPException(404, "档案已归档")
    if view == "topology" and row["kind"] not in TOPOLOGY_KINDS:
        raise HTTPException(422, "请选择产品、系列或部署方案查看拓扑")
    if view == "ecosystem" and row["kind"] not in ECOSYSTEM_TABS:
        raise HTTPException(422, "请选择软件、版本、模型或厂商查看生态矩阵")
    if view not in {"topology", "ecosystem"}:
        raise HTTPException(422, "当前视图不支持按档案编号定位")
    return row["id"]


def _canon_vendor_key(raw: str, vendor_alias_map: dict[str, str]) -> str:
    if not raw:
        return ""
    key = station.entity_key(raw)
    return vendor_alias_map.get(key, key)


def _vendor_display(raw: str, vendor_alias_map: dict[str, str], vendor_titles: dict[str, str]) -> str:
    """Resolve original brand casing strictly from DB (厂商名 / 别名 / 原文提及), generic title fallback if raw is lowercase."""
    if not raw:
        return ""
    canon = _canon_vendor_key(raw, vendor_alias_map)
    found = vendor_titles.get(canon) or vendor_titles.get(station.entity_key(raw))
    if found:
        return found
    text = raw.strip()
    if text.islower() and text.isascii():
        return text.upper() if len(text) <= 3 and text.isalpha() else text.title()
    return text


def _chip_norm_token(name: str, canon_vendor: str, vendor_display: str = "") -> str:
    low = re.sub(r"\s+", " ", name.strip().lower().replace("_", "-"))
    low = re.sub(r"(?<=[a-z])\s*-\s*(?=[a-z0-9])", "-", low)
    prefixes = {p for p in (canon_vendor, canon_vendor.split()[0] if canon_vendor else "", vendor_display.lower(), vendor_display.lower().split()[0] if vendor_display else "") if p and len(p) >= 3}
    for tok in sorted(prefixes, key=len, reverse=True):
        if low.startswith(tok + " ") and len(low) > len(tok) + 2:
            low = low[len(tok) + 1:].strip()
            break
    low = re.sub(r"\s+(?:series|processor|soc|chip)$", "", low).strip()
    return low


def _chip_stem_without_grade(token: str) -> str:
    """Strip single-letter silicon grade bin suffix (e.g. X-8L -> X-8, X-15H -> X-15)."""
    m = re.match(r"^([a-z0-9][a-z0-9 -]*\d)[lhm]$", token)
    return m.group(1) if m and len(m.group(1)) >= 4 else token


def _module_generic_stem(name: str) -> str:
    """Strip generic physical form-factor/board-length/temp/memory qualifiers (no product names)."""
    low = name.strip().lower().replace("_", "-")
    low = re.sub(r"\b(?:2230|2242|2260|2280|22110)\b", "", low)
    low = re.sub(r"\bkey\s*[abem+ ]{1,5}\b", "", low)
    low = re.sub(r"\b(?:lpddr\w+|ddr\w+|\d+\s*gb|\d+\s*tops|et|industrial|standard)\b", "", low)
    low = re.sub(r"\b(?:ai\s+acceleration|acceleration|accelerator|module|card|模组|加速模组|加速卡)\b", "", low)
    low = re.sub(r"[^\w+]+", " ", low).strip()
    return low


def _hardware_term(name: str, pattern: str) -> bool:
    # 英文缩写可紧邻型号数字或中文，但不能是另一个英文单词的一部分。
    return re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", name, re.I) is not None


def _module_bucket(kind: str, name: str) -> str:
    if kind == "加速卡":
        return "pcie"
    if kind == "扩展板":
        return "hat"
    if kind in {"核心板", "主板", "载板"}:
        return "som"
    is_m2 = _hardware_term(name, r"m\.2(?!\d)")
    if kind == "加速模组" and not is_m2 and _hardware_term(name, "pcie"):
        return "pcie"
    if _hardware_term(name, "hat"):
        return "hat"
    if _hardware_term(name, "som"):
        return "som"
    return "m2" if is_m2 else "other"


def _device_bucket(kind: str, name: str, terminal_types: set[str], industries: set[str], integration_type: str) -> str:
    """Classify devices purely from DB terminal_types / entity kind / universal category nouns (zero product names)."""
    if integration_type == "兼容验证":
        return "compat"
    if kind == "部署方案":
        return "scheme"
    if kind in {"开发套件", "单板计算机", "主板", "载板"}:
        return "kit"
    if "机器人" in terminal_types:
        return "robot"
    if terminal_types & {"边缘服务器", "工作站"}:
        return "server"
    if terminal_types & {"NVR", "网络摄像机", "车载域控"}:
        return "vision"
    if terminal_types & {"工业计算机", "AI Box"}:
        return "ipc"
    if "机器人" in industries or "机器人" in name or _hardware_term(name, "robots?|robotics?"):
        return "robot"
    if "服务器" in name or "工作站" in name or _hardware_term(name, "server|workstation"):
        return "server"
    if industries & {"视频安防", "汽车电子"} or "摄像机" in name or _hardware_term(name, "nvr|camera"):
        return "vision"
    if "工控" in name or _hardware_term(name, "industrial|ai box|ipc"):
        return "ipc"
    if "套件" in name or _hardware_term(name, "kit|starter"):
        return "kit"
    return "general"


def _explicit_industries(raw_terms: set[str]) -> list[str]:
    found = []
    for term in sorted(raw_terms):
        if term in INDUSTRY_LOOKUP:
            ik = INDUSTRY_LOOKUP[term][0]
            if ik not in found:
                found.append(ik)
    return found


def _best_stage(stages: set[str]) -> str:
    mapped = {atlas_catalog.STAGES.get(s, s) for s in stages if s}
    for candidate in STAGE_PRIORITY:
        if candidate in mapped:
            return candidate
    return min(mapped, default="")


def _ordered_stages(values) -> list[str]:
    other = set(values).difference(STAGE_PRIORITY, {"", "待归类"})
    return [s for s in STAGE_PRIORITY if s in values] + sorted(other)


def _classify_chip(
    explicit_class: str,
    vendor_roles: set[str],
    archs: set[str],
    mounted_in_kinds: set[str],
    roles_in_edges: set[str],
    spec_text: str,
) -> str:
    """Classify chip role purely from DB classifications + graph topology (zero chip/vendor names)."""
    if explicit_class in CHIP_ROLE_FROM_CLASS:
        return CHIP_ROLE_FROM_CLASS[explicit_class]
    low_spec = spec_text.lower()
    if any(PERIPHERAL_DUTY_RE.search(r) for r in roles_in_edges if r):
        return "peripheral"
    if any(r in {"主控", "主机处理器"} for r in roles_in_edges if r):
        return "host"
    if "加速器厂商" in vendor_roles:
        if "CPU" in archs or re.search(r"(?i)\b(?:vision\s+processor|isp|soc)\b", spec_text):
            return "edge_soc"
        return "discrete"
    if mounted_in_kinds & {"加速模组", "加速卡", "扩展板"}:
        return "discrete"
    if "NPU" in archs and "CPU" in archs:
        return "edge_soc"
    if archs and archs <= {"NPU", "ASIC"}:
        return "discrete"
    if "CPU" in archs:
        return "host"
    if "主控芯片厂商" in vendor_roles:
        return "host"
    if re.search(r"(?i)\b(?:npu|tops)\b", low_spec) and not re.search(r"(?i)\bcpu\b", low_spec):
        return "discrete"
    if mounted_in_kinds & {"单板计算机", "主板", "核心板", "整机"} and not (mounted_in_kinds & {"加速模组", "加速卡", "扩展板"}):
        return "host"
    return "unclassified"


def _compact_spec_value(field: str, raw: str) -> str:
    val = re.sub(r"(?i)(\d)\s*tops\b", r"\1 TOPS", (raw or "").strip())
    if not val:
        return ""
    if len(val) <= 22:
        return val
    low_f = (field or "").lower()
    if "算力" in low_f or "tops" in val.lower():
        m = re.search(r"\d+(?:\.\d+)?(?:\s*[-–~]\s*\d+(?:\.\d+)?)?\s*TOPS(?:\s*\([^)]{1,12}\)|\s*INT\d+)?", val, re.I)
        if m:
            return m.group(0)
    if "功耗" in low_f or "tdp" in low_f:
        m = re.search(r"(?:[<>≤~≈]?\s*\d+(?:\.\d+)?(?:\s*[-–~]\s*\d+(?:\.\d+)?)?\s*(?:mW|W)\b)", val, re.I)
        if m:
            return m.group(0).strip()
    if "内存" in low_f or "ram" in low_f:
        m = re.search(r"(?:\d+\s*[GM]B\s+)?(?:LPDDR\w+|DDR\w+)|(?:\d+\s*[GM]B)", val, re.I)
        if m:
            return m.group(0).strip()
    if "接口" in low_f or "interface" in low_f or "m.2" in low_f or "pcie" in low_f:
        m = re.search(r"(?:PCIe(?:\s*Gen\s*\d(?:\.\d)?(?:\s*x\d+)?)?|M\.2(?:\s*Key\s*[ABEM+]+)?|USB\s*\d(?:\.\d)?)", val, re.I)
        if m:
            return m.group(0).strip()
    cut = re.split(r"[（(;,；，/]", val, maxsplit=1)[0].strip()
    if 2 <= len(cut) <= 24:
        return cut
    words = val.split()
    out = ""
    for w in words:
        if out and len(out) + 1 + len(w) > 22:
            break
        out = f"{out} {w}".strip()
    return out or val[:22]


def _summary_specs(eid, idx, rows=None):
    """只从指标摘要排除外接组件的算力，保留原始条件和完整规格依据。"""
    if rows is None:
        rows = idx["specs"][eid]
    accessories = {
        f["target"] for f in idx["by_subj"][eid]
        if f["target_kind"] in MODULE_KINDS and f["predicate"] in atlas_details.COMPONENTS | {"兼容设备"}
    }
    result = []
    for row in rows:
        if "field" not in row:
            continue
        field = row["field"]
        if atlas.metric(field) == "AI 算力" or "算力" in field or "int4" in field.casefold():
            conditions = row.get("conditions") or {}
            text = " ".join((field, *conditions, *conditions.values()))
            if any(term in text for term in ("模组", "外接", "扩展板", "加速卡", "搭配加速器")):
                continue
            if _hardware_term(text, "hat") or any(_hardware_term(text, re.escape(name)) for name in accessories):
                continue
        result.append(row)
    return result


def _spec_summary_pills(spec_rows: list[dict], limit: int = 3) -> list[str]:
    buckets = {}
    for row in spec_rows:
        field = atlas.metric(row.get("field", ""))
        val = re.sub(r"(?i)(\d)\s*tops\b", r"\1 TOPS", (row.get("value") or "").strip())
        if not val or len(val) > 48 or val in {"支持", "不支持", "是", "否", "无", "有", "N/A", "-"}:
            continue
        low_f = row.get("field", "").lower()
        if "int4" in low_f and "tops" in val.lower():
            c = _compact_spec_value(field, val)
            buckets.setdefault("compute", f"{c} INT4" if "int4" not in c.lower() else c)
        elif field == "AI 算力" or "算力" in low_f:
            buckets.setdefault("compute", _compact_spec_value(field, val))
        elif field in {"热设计功耗", "功耗"} or "功耗" in low_f:
            buckets.setdefault("power", _compact_spec_value(field, val))
        elif (field == "内存" or "内存" in low_f) and not any(w in low_f for w in ("硬盘", "磁盘", "存储", "容量要求")):
            m = re.search(r"(?:\d+\s*[GM]B\s+)?(?:LPDDR\w+|DDR\w+)", val, re.I)
            if m and not re.search(r"(?i)ssd|emmc|nvme|磁盘", val):
                buckets.setdefault("memory", m.group(0))
        elif field in {"主机接口", "接口"} or "接口" in low_f:
            m = re.search(r"(?:PCIe(?:\s*Gen\s*\d(?:\.\d)?(?:\s*x\d+)?)?|M\.2|USB)", val, re.I)
            if m:
                buckets.setdefault("iface", m.group(0))
    return [buckets[k] for k in ("compute", "power", "memory", "iface") if k in buckets][:limit]


def _host_architectures(eid, idx):
    # 仅使用当前证据范围中的架构关系与处理器规格。显卡或软件要求不能证明主控架构。
    for text in (
        " ".join(idx["chip_archs"][eid]),
        " ".join(
            r["value"] for r in idx["specs"][eid]
            if HOST_SPEC_FIELD.fullmatch(atlas.metric_key(r["field"]))
        ),
    ):
        matches = {name for name, pattern in HOST_ISA_TERMS.items() if _hardware_term(text, pattern)}
        if matches:
            return matches
    return set()


# ── Core Dataset Loader (100% Dynamic DB Aliases & Original Brand Casing) ────


def _load_graph_snapshot(evidence: str = "published"):
    grades = VERIFIED_GRADES if evidence == "verified" else None
    with db.open_database() as c:
        vendor_alias_map = atlas.vendor_names(c)
        entities = {
            r["id"]: dict(r)
            for r in c.execute(
                "SELECT id, kind, name, brand, variant, normalized_name, summary, followed, updated_at "
                "FROM entities WHERE state!='archived' AND canonical_entity_id IS NULL"
            ).fetchall()
        }
        raw_facts = [
            dict(r)
            for r in c.execute("""
                SELECT f.id, f.subject, f.predicate, f.object, f.details, f.source, f.source_kind,
                       f.target, f.target_kind, f.updated_at,
                       json_group_array(DISTINCT ev.grade) grades,
                       json_group_array(DISTINCT ev.document_id) FILTER (
                           WHERE :grades IS NULL OR ev.grade IN (SELECT value FROM json_each(:grades))
                       ) documents,
                       (EXISTS(SELECT 1 FROM active_conflicts ac WHERE ac.fact=f.id)
                        OR EXISTS(SELECT 1 FROM spec_group_members gm JOIN spec_groups g ON g.key=gm.group_key
                                  WHERE gm.fact_id=f.id AND g.conflict)) conflict
                FROM current_facts f
                LEFT JOIN live_evidence ev ON ev.fact_id=f.id
                GROUP BY f.id
                ORDER BY f.id
            """, {"grades": station.encode(sorted(grades)) if grades is not None else None}).fetchall()
        ]
        # Recover original-cased brand display names directly from DB (厂商名 + 别名 + entity_mentions 众数)
        mention_brand_counts = defaultdict(Counter)
        for r in c.execute("SELECT brand FROM entity_mentions WHERE brand!=''").fetchall():
            b = r["brand"].strip()
            if b:
                canon = _canon_vendor_key(b, vendor_alias_map)
                mention_brand_counts[canon][b] += 1
        alias_display = {}
        for r in c.execute("""
            SELECT a.normalized_name, a.name, m.normalized_name canon_norm, m.name canon_name
            FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
            JOIN entities m ON m.id=coalesce(e.canonical_entity_id, e.id)
            WHERE e.kind='厂商'
        """).fetchall():
            alias_display.setdefault(r["canon_norm"], r["canon_name"])
            alias_display.setdefault(r["normalized_name"], r["canon_name"])
        latest_row = c.execute("SELECT max(updated_at) latest FROM current_facts").fetchone()
        latest_updated = (latest_row["latest"] or "")[:10] if latest_row and latest_row["latest"] else ""

    facts = []
    stats = {"published": 0, "verified": 0, "conflicts": 0}
    for f in raw_facts:
        f["details"] = station.decode(f["details"])
        f["grades"] = [g for g in station.decode(f["grades"]) if g]
        f["documents"] = [d for d in station.decode(f["documents"]) if d]
        f["is_verified"] = bool(set(f["grades"]) & VERIFIED_GRADES)
        stats["published"] += 1
        if f["is_verified"]:
            stats["verified"] += 1
        if f["conflict"]:
            stats["conflicts"] += 1
        if evidence == "verified" and not f["is_verified"]:
            continue
        if evidence == "no_conflict" and f["conflict"]:
            continue
        facts.append(f)

    # Priority: active canonical 厂商 entities.name > entity_aliases > original-cased entity_mentions
    vendor_titles = {}
    for canon, counts in mention_brand_counts.items():
        cased = [(b, n) for b, n in counts.items() if not (b.islower() and b.isascii())]
        if cased:
            vendor_titles[canon] = sorted(cased, key=lambda kv: (-kv[1], kv[0]))[0][0]
    for k, v in alias_display.items():
        vendor_titles[k] = v
    for e in entities.values():
        if e["kind"] == "厂商":
            canon = _canon_vendor_key(e["normalized_name"], vendor_alias_map)
            prev = vendor_titles.get(canon)
            if not prev or (prev.islower() and not e["name"].islower()) or e["normalized_name"] == canon:
                vendor_titles[canon] = e["name"]

    # 筛选后的分类依据、变体和关系必须来自同一批事实。
    allowed = None
    if evidence != "published":
        allowed = {f["id"] for f in facts}
        linked = {f[side] for f in facts for side in ("subject", "object")}
        entities = {key: value for key, value in entities.items() if key in linked}
    classifications = atlas_catalog.classifications(allowed, grades=grades)
    prod_nodes = {i: row for i, row in entities.items() if row["kind"] in TOPOLOGY_KINDS}
    v_links = atlas_catalog.variant_links(prod_nodes, vendor_alias_map, fact_ids=allowed, grades=grades)
    return entities, facts, vendor_alias_map, vendor_titles, classifications, v_links, latest_updated, stats


def _index_facts(entities, facts):
    version_owners = defaultdict(set)
    usage_links, terminal_links = [], []
    idx = {
        "by_subj": defaultdict(list),
        "by_obj": defaultdict(list),
        "specs": defaultdict(list),
        "docs": defaultdict(set),
        "facts": defaultdict(set),
        "verified_facts": defaultdict(set),
        "conflicts": defaultdict(int),
        "vendor_roles": defaultdict(set),
        "product_vendors": defaultdict(lambda: defaultdict(set)),
        "chip_archs": defaultdict(set),
        "chip_mounted_kinds": defaultdict(set),
        "chip_edge_roles": defaultdict(set),
        "tasks": defaultdict(set),
        "software": defaultdict(set),
        "software_links": defaultdict(list),
        "stages": defaultdict(set),
        "terminals": defaultdict(set),
        "industries": defaultdict(set),
        "model_parents": defaultdict(set),
        "series_parent": defaultdict(set),
        "sw_owner_of_version": {},
    }
    for f in facts:
        s, o, p = f["subject"], f["object"], f["predicate"]
        if s not in entities or o not in entities:
            continue
        idx["facts"][s].add(f["id"])
        idx["docs"][s].update(f["documents"])
        if f["is_verified"]:
            idx["verified_facts"][s].add(f["id"])
        if f["conflict"]:
            idx["conflicts"][s] += 1
        if s != o:
            idx["facts"][o].add(f["id"])
            idx["docs"][o].update(f["documents"])
            if f["is_verified"]:
                idx["verified_facts"][o].add(f["id"])
            if f["conflict"]:
                idx["conflicts"][o] += 1
        if p == "规格":
            idx["specs"][s].append(dict(facts=[f["id"]], conflict=f["conflict"], sources=len(f["documents"]), **f["details"]))
            continue
        idx["by_subj"][s].append(f)
        idx["by_obj"][o].append(f)
        if p == "承担角色":
            idx["vendor_roles"][s].add(f["target"])
        elif p in {"提供产品", "设计制造"}:
            idx["product_vendors"][o][p].add(s)
        elif p == "品牌归属":
            idx["product_vendors"][s][p].add(o)
        elif p == "采用架构":
            idx["chip_archs"][s].add(f["target"])
        elif p in atlas_details.COMPONENTS and f["target_kind"] == "芯片":
            idx["chip_mounted_kinds"][o].add(f["source_kind"])
            if f["details"].get("role"):
                idx["chip_edge_roles"][o].add(f["details"]["role"])
        elif p == "执行任务":
            idx["tasks"][s].add(f["target"])
        elif p == "商业进展":
            idx["stages"][s].add(f["target"])
        elif p == "设备类型":
            idx["terminals"][s].add(f["target"])
            terminal_links.append((s, o))
        elif p in {"所属行业", "应用于"}:
            idx["industries"][s].add(f["target"])
            if p == "应用于" and f["target_kind"] == "业务场景":
                usage_links.append((s, o))
        elif p == "属于型号":
            idx["model_parents"][s].add(o)
        elif p == "属于系列":
            idx["series_parent"][s].add(o)
        elif p in station.VERSION_RELATIONS:
            version_owners[o].add(s)
    # 终端类型也能指向业务场景，先汇集场景信息再传给引用该终端的设备与案例。
    for links in (usage_links, terminal_links):
        for source, target in links:
            idx["industries"][source].update(idx["industries"][target])
            idx["tasks"][source].update(idx["tasks"][target])
    idx["sw_owner_of_version"] = {vid: next(iter(owners)) for vid, owners in version_owners.items() if len(owners) == 1}
    # 版本只归入唯一所属软件。提供方保留具体版本，避免多家厂商分别发布时相互覆盖。
    idx["software_profiles"] = {}
    for sid, software in entities.items():
        if software["kind"] != "软件":
            continue
        versions = defaultdict(list)
        for link in idx["by_subj"][sid]:
            vid = link["object"]
            if link["predicate"] in station.VERSION_RELATIONS and idx["sw_owner_of_version"].get(vid) == sid:
                versions[vid].append({
                    "predicate": link["predicate"], "role": link["details"].get("role", ""), "fact_id": link["id"],
                })
        providers = defaultdict(set)
        for node in (sid, *versions):
            for link in idx["by_obj"][node]:
                if link["predicate"] == "提供软件":
                    providers[link["subject"]].add(node)
        # 版本提供方只能补充缺失的归属，不能覆盖软件本身的提供方或品牌。
        candidates = {provider for provider, nodes in providers.items() if sid in nodes}
        if not candidates and not software["brand"]:
            candidates.update(providers)
        vendor = software["brand"]
        if candidates:
            vendor = entities[next(iter(candidates))]["name"] if len(candidates) == 1 else ""
        idx["software_profiles"][sid] = {"versions": versions, "providers": providers, "vendor": vendor}
    return idx


def _supported_category(classifications, eid):
    # 名称推断只用于展示，不能添加硬件能力或隐藏已发布的适配关系。
    category, source = classifications.get(eid, ("", ""))
    return category if source in {"人工分类", "原文提取", "执行任务"} else ""


def _attach_software_and_tasks(entities, facts, idx, classifications):
    for f in facts:
        s, o, p = f["subject"], f["object"], f["predicate"]
        if s not in entities or o not in entities:
            continue
        if p == "支持设备" or (p == "依赖软件" and entities[s]["kind"] in TOPOLOGY_KINDS):
            software, hardware = (s, o) if p == "支持设备" else (o, s)
            idx["software_links"][hardware].append((software, f["id"]))
            owner = idx["sw_owner_of_version"].get(software, software)
            if entities[owner]["kind"] == "软件":
                idx["software"][hardware].add(owner)
        elif p == "支持模型":
            idx["tasks"][s].update(idx["tasks"][o])
            if task := _supported_category(classifications, o):
                idx["tasks"][s].add(task)


def _product_tasks(idx, product, software_id=None):
    # 任务按实际声明支持的版本读取，只有软件筛选需要确认版本归属。
    tasks = idx["tasks"][product].copy()
    for node, _ in idx["software_links"][product]:
        if software_id is None or idx["sw_owner_of_version"].get(node, node) == software_id:
            tasks.update(idx["tasks"][node])
    if tasks & GENAI_TASKS:
        tasks.add("生成式 AI / LLM / VLM")
    return tasks


def _propagate_software_ecosystems(
    entities, idx, vendor_alias_map, vendor_titles, classifications,
    entity_to_chip_fam, chip_families, entity_to_mod_key, vendor_of, support_chips,
) -> dict[int, str]:
    profiles = idx["software_profiles"]
    owners = idx["sw_owner_of_version"]
    hardware = defaultdict(set)
    for product, links in idx["software_links"].items():
        for node, _ in links:
            sid = owners.get(node, node)
            if sid in profiles:
                hardware[sid].add(product)

    eco = {}
    for sid, profile in profiles.items():
        if profile["vendor"]:
            eco[sid] = _vendor_display(profile["vendor"], vendor_alias_map, vendor_titles)
            continue
        if profile["providers"]:
            continue

        accel_vendors = set()
        hw_vendors = set()
        for product in hardware[sid]:
            if product in entity_to_chip_fam:
                chip = chip_families[entity_to_chip_fam[product]]
                if chip["vendor"]:
                    hw_vendors.add(chip["vendor"])
                    if chip["role_cls"] in {"discrete", "edge_soc"}:
                        accel_vendors.add(chip["vendor"])
                continue
            _, vendor, _ = vendor_of(product)
            if vendor:
                hw_vendors.add(vendor)
            if product in entity_to_mod_key:
                for key in support_chips.get(product, ()):
                    if chip_families[key]["vendor"]:
                        accel_vendors.add(chip_families[key]["vendor"])
        if len(accel_vendors) == 1:
            eco[sid] = next(iter(accel_vendors))
        elif len(hw_vendors) == 1:
            eco[sid] = next(iter(hw_vendors))

    # 系统依赖和具有多家提供方的软件不能通过依赖关系传递厂商归属。
    eligible = {
        sid for sid, profile in profiles.items()
        if len(profile["providers"]) <= 1 and _supported_category(classifications, sid) != "系统依赖"
    }
    neighbors = defaultdict(set)
    for sid in eligible:
        for node in (sid, *profiles[sid]["versions"]):
            for link in idx["by_subj"][node]:
                if link["predicate"] not in {"依赖软件", "套件组件"}:
                    continue
                other = owners.get(link["object"], link["object"])
                if other in eligible and other != sid:
                    neighbors[sid].add(other)
                    neighbors[other].add(sid)

    for _ in range(2):
        updates = {}
        for sid, linked in neighbors.items():
            if sid in eco:
                continue
            vendors = {eco[other] for other in linked if other in eco}
            if len(vendors) == 1:
                updates[sid] = next(iter(vendors))
        if not updates:
            break
        eco.update(updates)
    return {sid: eco.get(sid, "通用与第三方") for sid in profiles}


@dataclass(frozen=True)
class _HardwarePath:
    # 末项是可确认的芯片档案，前面保留路径中实际引用的型号与系列。
    chip_ids: tuple[int, ...]
    module_id: int | None = None
    device_id: int | None = None
    components: tuple[int, ...] = ()
    compatible: bool = False

    @property
    def chip_id(self):
        return self.chip_ids[-1]

    @property
    def products(self):
        return tuple(i for i in (self.device_id, *self.components, *self.chip_ids) if i is not None)


def _hardware_links(root, by_subject, *, excluded=()):
    """按安装顺序遍历各类组件。兼容关系只属于声明它的设备，不沿该关系继续安装。"""
    pending = deque([(root, (), ())])
    while pending:
        eid, via, facts = pending.popleft()
        branches = defaultdict(list)
        for link in by_subject[eid]:
            if link["id"] in excluded:
                continue
            if link["predicate"] == "兼容设备" and not via:
                yield link, via, facts
                continue
            if link["predicate"] not in atlas_details.COMPONENTS:
                continue
            if link["target_kind"] in atlas.COMPONENTS:
                child = link["object"]
                # 同一分支的重复依据合并，其他分支仍可经过该组件。
                if child == root or child in via:
                    continue
                branches[child].append(link["id"])
            yield link, via, facts
        for child, ids in branches.items():
            pending.append((child, (*via, child), (*facts, *ids)))


def _installation_paths(root, by_subject, chip_refs, modules):
    # 同一物理分支可用芯片、型号或系列表述。只有经证据唯一解析到同一档案才能合并。
    direct = defaultdict(lambda: defaultdict(set))
    carried = set()
    device_id = None if root in modules else root
    for link, via, facts in _hardware_links(root, by_subject):
        ref = link["object"]
        if ref not in chip_refs:
            continue
        components = (root, *via) if root in modules else via
        chip = chip_refs[ref][-1]
        direct[components, chip][ref].update((*facts, link["id"]))
        if any(i in modules for i in components):
            carried.update((components[:depth], chip) for depth in range(len(components)))

    paths = {}
    for (components, chip), links in direct.items():
        if (components, chip) in carried:
            continue
        # 上级设备对同一芯片的型号说明仍可提供软件依据，不能再计一次直载。
        for depth in range(len(components)):
            parent = (components[:depth], chip)
            if parent in carried:
                for ref, evidence in direct.get(parent, {}).items():
                    if ref != chip:
                        links.setdefault(ref, evidence)
        refs = (*sorted(links.keys() - {chip}), chip)
        module = next((i for i in reversed(components) if i in modules), None)
        path = _HardwarePath(refs, module, device_id, components)
        paths[path] = set().union(*links.values())
    return paths


def _path_hosts(paths, idx, entities, core):
    """主控按所属组件分别索引。加速芯片只查询同一分支最近的主控。"""
    hosts = defaultdict(set)
    for path in paths:
        key = core["entity_to_chip_fam"][path.chip_id]
        if not path.compatible and core["chip_families"][key]["role_cls"] == "host":
            hosts[path.components].add(path.chip_ids)

    result = {}
    for path in paths:
        options = defaultdict(set)
        parts = () if path.compatible else path.components
        nearest_board = ""
        # 在同一层先查具体主控，再查平台规格。上级设备的主控不能覆盖本层的信息。
        for depth in range(len(parts), -1, -1):
            product = parts[depth - 1] if depth else path.device_id
            platform = entities[product]
            arches = set()
            if platform["kind"] in BOARD_KINDS | DEVICE_KINDS:
                arches = _host_architectures(product, idx)
                if depth and not nearest_board:
                    nearest_board = platform["name"]
            refs = hosts.get(parts[:depth], set())
            if path.chip_ids in refs:
                refs = {path.chip_ids}
            for chip_ids in refs:
                own = set().union(*(_host_architectures(i, idx) for i in chip_ids))
                for arch in own or arches or {""}:
                    options[arch].add(entities[chip_ids[-1]]["name"])
            if not refs:
                for arch in arches:
                    options[arch].add(platform["name"] if depth else "")
            if options:
                break
        if not options and nearest_board:
            options[""].add(nearest_board)
        result[path] = options
    return result


def _display_groups(products, idx, links, vendor_of, paths_by_product):
    """明确的变体关系优先。名称归组受品牌、形态、型号、系列和安装依据限制。"""
    groups = _UnionFind()
    vendors = {eid: vendor_of(eid)[2] for eid in products}
    unbranded_links = []
    for (parent, child), (predicate, _, _) in links.items():
        if parent not in products or child not in products or predicate not in {"具有变体", "对应料号"}:
            continue
        kind = products[parent]["kind"]
        if kind != products[child]["kind"]:
            continue
        # 变体仍可相互跳转，但不同物理形态必须分别统计流向。
        if kind in MODULE_KINDS and (
            _module_bucket(kind, products[parent]["name"]) != _module_bucket(kind, products[child]["name"])
        ):
            continue
        if vendors[parent] == vendors[child]:
            groups.union(parent, child)
        elif not vendors[parent]:
            unbranded_links.append((parent, child))
        elif not vendors[child]:
            unbranded_links.append((child, parent))

    # 先收齐整组无品牌变体相邻的厂商，再决定是否归组，避免录入顺序决定品牌。
    neighbors = defaultdict(list)
    for unknown, known in unbranded_links:
        neighbors[groups.find(unknown)].append(known)
    for unknown, known_items in neighbors.items():
        if len({vendors[i] for i in known_items}) == 1:
            for known in known_items:
                groups.union(unknown, known)

    representatives = {}
    systems = {}
    for eid, entity in products.items():
        vendor = vendors[eid]
        if not vendor:
            continue
        kind, name = entity["kind"], entity["normalized_name"]
        identity = (vendor, kind, frozenset(idx["model_parents"][eid]), frozenset(idx["series_parent"][eid]))
        paths = paths_by_product.get(eid, {})
        if kind in MODULE_KINDS:
            chips = frozenset(p.chip_id for p in paths if not p.compatible)
            stem = _module_generic_stem(name) if chips else ""
            key = (identity, stem or name, _module_bucket(kind, name), chips)
        else:
            key = (identity, name)
        groups.union(representatives.setdefault(key, eid), eid)
        if kind == "整机":
            for path in paths:
                if not path.compatible:
                    systems[identity, name, path.module_id or path.chip_id] = eid

    # 部分整机在原型号后追加订货编号。至少还要共享一种已安装组件，才归入同一张卡片。
    for (identity, name, component), eid in systems.items():
        for match in re.finditer(r"(?=-[a-z0-9]{3,}(?:-[a-z0-9]+)?$)", name, re.I):
            parent = systems.get((identity, name[:match.start()], component))
            if parent:
                groups.union(parent, eid)
                break

    members = defaultdict(list)
    for eid in products:
        members[groups.find(eid)].append(eid)
    return members.values()


def _build_ontology_core(entities, facts, vendor_alias_map, vendor_titles, classifications, v_links):
    idx = _index_facts(entities, facts)
    _attach_software_and_tasks(entities, facts, idx, classifications)

    vendor_roles_by_key = defaultdict(set)
    vendor_id_by_key = {}
    for eid, e in entities.items():
        if e["kind"] == "厂商":
            vk = _canon_vendor_key(e["normalized_name"], vendor_alias_map)
            vendor_roles_by_key[vk].update(idx["vendor_roles"][eid])
            if vk not in vendor_id_by_key or len(idx["facts"][eid]) > len(idx["facts"][vendor_id_by_key[vk]]):
                vendor_id_by_key[vk] = eid

    def _entity_vendor(eid: int) -> tuple[int | None, str, str]:
        e = entities[eid]
        vendors = idx["product_vendors"].get(eid, {})
        owners = vendors.get("品牌归属")
        if not owners and e["brand"]:
            name = e["brand"]
        else:
            # 代工与供货只在缺少品牌依据时参考，同一来源类型有多家厂商则保留未知。
            owners = owners or vendors.get("设计制造") or vendors.get("提供产品")
            if not owners or len(owners) != 1:
                return None, "", ""
            name = entities[next(iter(owners))]["name"]
        vk = _canon_vendor_key(name, vendor_alias_map)
        return vendor_id_by_key.get(vk), _vendor_display(name, vendor_alias_map, vendor_titles), vk

    # ── 1. Ontology & Topology Chip Family Normalization ─────────────────────
    chip_meta = {}
    chip_groups = defaultdict(list)

    def related_vendor(related_ids):
        vendors = {}
        for related_id in related_ids:
            vendor = _entity_vendor(related_id)
            if vendor[2]:
                vendors[vendor[2]] = vendor
        return next(iter(vendors.values())) if len(vendors) == 1 else (None, "", "")

    for eid, e in entities.items():
        if e["kind"] != "芯片":
            continue
        models = idx["model_parents"][eid]
        series = idx["series_parent"][eid]
        vid, v_name, vk = _entity_vendor(eid)
        if not vk:
            vid, v_name, vk = related_vendor(models | series)
        explicit_class = classifications.get(eid, ("待分类", ""))[0]
        spec_text = " ".join(f"{r.get('field','')} {r.get('value','')}" for r in idx["specs"][eid])
        role_cls = _classify_chip(
            explicit_class, vendor_roles_by_key[vk], idx["chip_archs"][eid],
            idx["chip_mounted_kinds"][eid], idx["chip_edge_roles"][eid], spec_text,
        )
        if role_cls == "peripheral":
            continue
        tok = _chip_norm_token(e["name"], vk, v_name)
        chip_meta[eid] = (vid, v_name, tok)

        # 同名变体不能跨型号、厂商或芯片定位连接两个家族。只有缺少型号时才按同厂商的等级名称分组。
        if len(models) == 1:
            identity = ("model", next(iter(models)))
        elif not models and vk:
            identity = ("name", _chip_stem_without_grade(tok), frozenset(series))
        else:
            identity = ("chip", eid)
        chip_groups[vk, role_cls, identity].append(eid)

    chip_families = {}
    entity_to_chip_fam = {}

    for (vk, role_cls, _), member_ids in chip_groups.items():
        member_ids.sort(key=lambda i: (bool(entities[i]["variant"]), -len(idx["facts"][i]), len(entities[i]["name"]), i))
        primary_id = member_ids[0]
        vid, v_name, _ = chip_meta[primary_id]
        base_stem = min((chip_meta[i][2] for i in member_ids), key=lambda token: (len(token), token))
        distinct_clean = []
        seen_low = set()
        for i in sorted(member_ids, key=lambda x: (len(entities[x]["name"]), -len(idx["facts"][x]), x)):
            nm = re.sub(r"\s+", " ", entities[i]["name"].strip())
            if v_name and nm.lower().startswith(v_name.lower() + " ") and any(not entities[j]["name"].lower().startswith(v_name.lower() + " ") for j in member_ids):
                nm = nm[len(v_name) + 1:].strip()
            if nm.lower() not in seen_low:
                seen_low.add(nm.lower())
                distinct_clean.append(nm)
        fam_name = distinct_clean[0]
        if len(distinct_clean) == 2 and distinct_clean[1].lower().startswith(distinct_clean[0].lower()):
            tail = distinct_clean[1][len(distinct_clean[0]):].lstrip("- ")
            if len(tail) == 1 and re.search(r"\d$", distinct_clean[0]):
                part_after_dash = distinct_clean[1].rsplit("-", 1)[-1]
                fam_name = f"{distinct_clean[0]} / {part_after_dash}"

        fam_key = f"{vk}:{base_stem}" if vk else base_stem
        if fam_key in chip_families:
            fam_key = f"{fam_key}:{primary_id}"

        fam = {
            "key": fam_key,
            "id": primary_id,
            "name": fam_name,
            "vendor": v_name,
            "vendor_id": vid,
            "vk": vk,
            "role_cls": role_cls,
            "member_ids": list(member_ids),
            "variants": [{"id": i, "name": entities[i]["name"], "kind": entities[i]["kind"], "variant": entities[i]["variant"]} for i in member_ids],
            "is_series_platform": False,
        }
        chip_families[fam_key] = fam
        for i in member_ids:
            entity_to_chip_fam[i] = fam_key

    # 设备按型号或系列引用芯片时，只接受能唯一确定芯片家族且品牌一致的归属。
    parent_families = defaultdict(set)
    parent_members = defaultdict(set)
    membership_facts = defaultdict(set)
    for cid, fk in entity_to_chip_fam.items():
        for link in idx["by_subj"][cid]:
            if link["predicate"] in {"属于型号", "属于系列"}:
                parent_families[link["object"]].add(fk)
                parent_members[link["object"]].add(cid)
                membership_facts[link["object"]].add(link["id"])

    for eid, e in entities.items():
        if e["kind"] not in {"产品型号", "产品系列"}:
            continue
        series_cat = classifications.get(eid, ("待分类", ""))[0]
        if series_cat in {"模组与板卡系列", "整机与设备系列", "软件系列"}:
            continue
        vid, v_name, vk = _entity_vendor(eid)
        linked_fams = parent_families[eid]
        if len(linked_fams) == 1:
            fk = next(iter(linked_fams))
            fam = chip_families[fk]
            if vk and vk != fam["vk"]:
                continue
            entity_to_chip_fam[eid] = fk
            fam["variants"].append({"id": eid, "name": e["name"], "kind": e["kind"], "variant": e["variant"]})
            continue
        if linked_fams or e["kind"] == "产品型号":
            continue
        # 未分类系列需要有设备引用它作为平台。仅有同名档案或模组归属无法证明芯片搭载。
        if series_cat != "芯片系列":
            if any(f["predicate"] == "属于系列" and f["source_kind"] in {"整机", "开发套件", "部署方案"}
                   for f in idx["by_obj"][eid]):
                continue
            if not any(f["predicate"] == "基于平台" for f in idx["by_obj"][eid]):
                continue

        if not vk:
            vid, v_name, vk = related_vendor(f["subject"] for f in idx["by_obj"][eid] if f["predicate"] == "属于系列")
        tok = _chip_norm_token(e["name"], vk, v_name)

        spec_text = " ".join(f"{r.get('field','')} {r.get('value','')}" for r in idx["specs"][eid])
        mounted_kinds = {f["source_kind"] for f in idx["by_obj"][eid] if f["predicate"] in {"基于平台", "属于系列"}}
        # Series used by 加速卡/加速模组 -> discrete; series explicitly classified 芯片系列 with 0 links -> discrete/edge_soc
        inferred_role = _classify_chip(
            "独立 AI 加速器" if (mounted_kinds & {"加速卡", "加速模组"}) else ("端侧 AI SoC" if (mounted_kinds & {"整机", "开发套件"}) else "待分类"),
            vendor_roles_by_key[vk], idx["chip_archs"][eid], mounted_kinds, set(), spec_text,
        )
        if inferred_role == "peripheral":
            continue
        if inferred_role == "unclassified" and series_cat == "芯片系列":
            inferred_role = "discrete"

        fam_key = f"{vk}:{tok}" if vk else tok
        if fam_key in chip_families:
            fam_key = f"{fam_key}:{eid}"
        chip_families[fam_key] = {
            "key": fam_key,
            "id": eid,
            "name": e["name"].strip(),
            "vendor": v_name,
            "vendor_id": vid,
            "vk": vk,
            "role_cls": inferred_role,
            "member_ids": [eid],
            "variants": [{"id": eid, "name": e["name"], "kind": e["kind"], "variant": e["variant"]}],
            "is_series_platform": True,
        }
        entity_to_chip_fam[eid] = fam_key

    # 先保留每个原始产品的安装关系，再决定哪些档案共用一张展示卡片。
    mod_entities = {eid: e for eid, e in entities.items() if e["kind"] in MODULE_KINDS}
    dev_entities = {eid: e for eid, e in entities.items() if e["kind"] in DEVICE_KINDS}
    chip_refs = {eid: (eid,) for eid in entity_to_chip_fam}
    for parent, members in parent_members.items():
        if parent in chip_refs and len(members) == 1:
            chip_refs[parent] = (parent, next(iter(members)))

    paths_by_product = {cid: {_HardwarePath(refs): set()} for cid, refs in chip_refs.items()}
    for root in (*mod_entities, *dev_entities):
        paths_by_product[root] = _installation_paths(root, idx["by_subj"], chip_refs, mod_entities)
    for paths in paths_by_product.values():
        for path, evidence in paths.items():
            for ref in path.chip_ids:
                evidence.update(membership_facts.get(ref, ()))

    # 兼容设备可查询模组上的加速芯片，不能据此推断主控、实际采用或下游支持。
    unlinked_devices = []
    for did, entity in (dev_entities | mod_entities).items():
        paths = paths_by_product[did]
        mounted = {i for path in paths for i in path.components}
        for link in idx["by_subj"][did]:
            target = link["object"]
            if link["predicate"] != "兼容设备" or target in mounted:
                continue
            for path, evidence in paths_by_product.get(target, {}).items():
                if chip_families[entity_to_chip_fam[path.chip_id]]["role_cls"] != "host":
                    compat = replace(path, module_id=target, device_id=did, compatible=True)
                    paths.setdefault(compat, set()).update((*evidence, link["id"]))
        if not paths and entity["kind"] in {"整机", "开发套件", "部署方案"} and idx["facts"][did]:
            unlinked_devices.append({
                "id": did, "name": entity["name"], "kind": entity["kind"], "vendor": _entity_vendor(did)[1],
                "fact_count": len(idx["facts"][did]), "source_count": len(idx["docs"][did]),
                "reason": "暂缺上游芯片或模组关联边",
            })

    modules_by_key = {}
    entity_to_mod_key = {}
    for members in _display_groups(mod_entities, idx, v_links, _entity_vendor, paths_by_product):
        if not any(idx["facts"][i] for i in members):
            continue
        members.sort(key=lambda i: (
            not paths_by_product[i],
            bool(PART_NUMBER_PATTERN.match(entities[i]["name"])),
            bool(entities[i]["variant"]),
            -len(idx["facts"][i]),
            len(entities[i]["name"]),
            i,
        ))
        primary_id = members[0]
        pe = entities[primary_id]
        m_name = pe["name"].strip()
        bucket_id = _module_bucket(pe["kind"], m_name)
        m_key = f"mod:{primary_id}"
        mod = {
            "key": m_key,
            "id": primary_id,
            "name": m_name,
            "kind": pe["kind"],
            "bucket_id": bucket_id,
            "bucket_name": MODULE_BUCKET_MAP[bucket_id][0],
            "member_ids": list(members),
            "variants": [{"id": i, "name": entities[i]["name"], "kind": entities[i]["kind"], "variant": entities[i]["variant"]} for i in members],
            "is_virtual_direct": False,
        }
        modules_by_key[m_key] = mod
        for m in members:
            entity_to_mod_key[m] = m_key

    devices_by_key = {}
    entity_to_dev_key = {}
    for members in _display_groups(dev_entities, idx, v_links, _entity_vendor, paths_by_product):
        members.sort(key=lambda i: (
            not paths_by_product[i], bool(entities[i]["variant"]),
            -len(idx["facts"][i]), i,
        ))
        primary_id = members[0]
        if not any(idx["facts"][i] for i in members):
            continue
        pe = entities[primary_id]

        d_key = f"dev:{primary_id}"
        dev = {
            "key": d_key,
            "id": primary_id,
            "name": pe["name"].strip(),
            "kind": pe["kind"],
            "member_ids": list(members),
            "variants": [{"id": i, "name": entities[i]["name"], "kind": entities[i]["kind"], "variant": entities[i]["variant"]} for i in members],
        }
        devices_by_key[d_key] = dev
        for m in members:
            entity_to_dev_key[m] = d_key

    # ── 4. Connect Cases Honestly & Compute Software Ecosystems by Graph ─────
    cases_out = {}
    cases_by_product = defaultdict(set)
    unlinked_cases = []
    for eid, e in entities.items():
        if e["kind"] != "采用案例" or not idx["facts"][eid]:
            continue
        # 这里只记录案例明确采用的产品，设备安装了哪些组件要在筛选后再确定。
        products = set()
        compatible_only = False
        case_vendors, case_vendor_ids, unlinked_dev_refs = [], [], []
        case_stages = set(idx["stages"][eid])
        case_tasks = set(idx["tasks"][eid])
        cat_label = classifications.get(eid, ("", ""))[0]
        if cat_label and cat_label != "待分类":
            case_stages.add(cat_label)

        for f in idx["by_subj"][eid]:
            p, o = f["predicate"], f["object"]
            if p in {"案例设备", "采用产品", "采用方案"}:
                paths = paths_by_product.get(o, ())
                if any(not path.compatible for path in paths):
                    products.add(o)
                elif paths:
                    compatible_only = True
                elif o in dev_entities:
                    unlinked_dev_refs.append(entities[o]["name"])
            elif p == "参与方" and o in entities:
                v_disp = _vendor_display(entities[o]["name"], vendor_alias_map, vendor_titles)
                if v_disp not in case_vendors:
                    case_vendors.append(v_disp)
                    case_vendor_ids.append(o)

        for product in products:
            cases_by_product[product].add(eid)
        explicit_inds = _explicit_industries(idx["industries"][eid] | idx["terminals"][eid])
        industry_ids = explicit_inds or ["unclassified"]
        stage_val = _best_stage(case_stages) or "待归类"

        case_record = {
            "id": eid,
            "name": e["name"],
            "industry_ids": industry_ids,
            "industry_name": "、".join(INDUSTRY_LABEL[key] for key in industry_ids),
            "has_explicit_industry": bool(explicit_inds),
            "stage": stage_val,
            "vendors": case_vendors,
            "vendor_ids": case_vendor_ids,
            "tasks": sorted(case_tasks),
            "fact_count": len(idx["facts"][eid]),
            "verified_fact_count": len(idx["verified_facts"][eid]),
            "source_count": len(idx["docs"][eid]),
        }
        cases_out[eid] = case_record

        if not products:
            if unlinked_dev_refs:
                reason = f"关联设备 {', '.join(unlinked_dev_refs)} 暂缺上游芯片边"
            elif compatible_only:
                reason = "关联设备仅有兼容清单，未确认搭载芯片"
            elif case_vendors:
                reason = f"仅关联参与方 {', '.join(case_vendors)}，暂缺具体芯片/设备边"
            else:
                reason = "暂缺上游产品关联边"
            unlinked_cases.append({**case_record, "reason": reason})

    # 直接点名的芯片可以作为支持对象。经整机或模组推导时仅承认已安装的加速芯片。
    support_chips = {}
    for product, paths in paths_by_product.items():
        support_chips[product] = defaultdict(set)
        for path, evidence in paths.items():
            key = entity_to_chip_fam[path.chip_id]
            if path.compatible or (product not in path.chip_ids and chip_families[key]["role_cls"] == "host"):
                continue
            support_chips[product][key].update(evidence)
    sw_ecosystems = _propagate_software_ecosystems(
        entities, idx, vendor_alias_map, vendor_titles, classifications,
        entity_to_chip_fam, chip_families, entity_to_mod_key, _entity_vendor, support_chips,
    )
    unlinked_devices.sort(key=lambda d: (-d["fact_count"], d["name"]))
    unlinked_cases.sort(key=lambda c: (-c["fact_count"], c["name"]))

    return {
        "idx": idx,
        "vendor_id_by_key": vendor_id_by_key,
        "entity_vendor": _entity_vendor,
        "chip_families": chip_families,
        "entity_to_chip_fam": entity_to_chip_fam,
        "modules_by_key": modules_by_key,
        "entity_to_mod_key": entity_to_mod_key,
        "devices_by_key": devices_by_key,
        "entity_to_dev_key": entity_to_dev_key,
        "paths_by_product": paths_by_product,
        "support_chips": support_chips,
        "cases_by_product": cases_by_product,
        "cases_out": cases_out,
        "unlinked_devices": unlinked_devices,
        "unlinked_cases": unlinked_cases,
        "sw_ecosystems": sw_ecosystems,
    }


# ── Mode 1 & Mode 2 Unified Atlas Payload ────────────────────────────────────


def build_atlas(
    *,
    chip_role: str = "discrete",
    scope: str = "all",
    evidence: str = "published",
    include_pending: bool = False,
    task: str = "",
    software_id: int | None = None,
    stage: str = "",
    host: str = "",
    q: str = "",
) -> dict:
    entities, facts, vendor_alias_map, vendor_titles, classifications, v_links, latest_updated, ev_stats = _load_graph_snapshot(evidence)
    core = _build_ontology_core(entities, facts, vendor_alias_map, vendor_titles, classifications, v_links)
    chip_families = core["chip_families"]
    modules_by_key = core["modules_by_key"]
    devices_by_key = core["devices_by_key"]
    cases_out = core["cases_out"]
    idx = core["idx"]

    def _chip_role_match(fam: dict) -> bool:
        if chip_role == "all":
            return True
        if chip_role == "host":
            return fam["role_cls"] == "host"
        return fam["role_cls"] in {"discrete", "edge_soc"}

    selected_chip_keys = {k for k, fam in chip_families.items() if _chip_role_match(fam)}

    # 后续所有筛选都在同一个产品、同一条安装路径上完成。
    q_norm = q.strip().casefold()
    standalone = scope in {"all", "hardware_and_scheme"}
    tasks, stages, hosts = set(), set(), set()
    sw_chip_map, sw_dev_map = defaultdict(set), defaultdict(set)
    case_links = defaultdict(lambda: {"device_keys": set(), "module_keys": set(), "chip_keys": set()})
    matched_chips = defaultdict(set)
    matched_modules = defaultdict(lambda: defaultdict(dict))
    device_paths = defaultdict(list)
    pending_chips = set()

    def device_context(product, ids, case_ids, installed):
        industry_terms = set().union(*(idx["industries"][i] for i in ids | case_ids))
        terminals = set().union(*(idx["terminals"][i] for i in ids | case_ids))
        integration = "已集成" if installed else "兼容验证"
        bucket = _device_bucket(product["kind"], product["name"], terminals, industry_terms, integration)
        industries = _explicit_industries(industry_terms | terminals)
        if not industries or any(not cases_out[cid]["has_explicit_industry"] for cid in case_ids):
            industries.append("unclassified")
        case_stages = {cases_out[cid]["stage"] for cid in case_ids} - {"待归类"}
        own_stages = set().union(*(idx["stages"][i] for i in ids))
        return {
            "bucket_id": bucket, "bucket_name": DEVICE_BUCKET_MAP[bucket][0],
            "integration_type": integration,
            "stage": stage or _best_stage(case_stages | own_stages),
            "industry_ids": industries,
            "has_explicit_industry": any(key != "unclassified" for key in industries),
        }

    for product_id, paths in core["paths_by_product"].items():
        if not paths:
            continue
        dk = core["entity_to_dev_key"].get(product_id)
        did = product_id if dk else None
        case_ids = core["cases_by_product"][product_id] if did or scope == "all" else set()
        if did:
            kind = entities[did]["kind"]
            own_stage = _best_stage(idx["stages"][did])
            if scope == "integrated" and kind == "部署方案":
                continue
            if scope == "commercial" and (kind != "整机" or (
                own_stage != "商业采用" and not any(cases_out[i]["stage"] == "商业采用" for i in case_ids)
            )):
                continue
            path_hosts = _path_hosts(paths, idx, entities, core)
        elif not standalone:
            continue

        for path in paths:
            ck = core["entity_to_chip_fam"][path.chip_id]
            if ck not in selected_chip_keys:
                continue
            if path.compatible and (not did or scope not in {"all", "compat"}):
                continue
            if not path.compatible and scope == "compat":
                continue
            if not did and not path.module_id and not case_ids and not include_pending:
                continue
            host_options = path_hosts[path] if did else {}
            products = path.products
            available = set().union(*(idx["software"][i] for i in products))
            abilities = set().union(*(_product_tasks(idx, i, software_id) for i in products))
            related = () if path.compatible else case_ids
            tasks.update(abilities)
            for cid in related:
                tasks.update(cases_out[cid]["tasks"])
                stages.add(cases_out[cid]["stage"])
            for sw in available:
                if any(sw in idx["software"][i] for i in products if (
                    i in core["entity_to_chip_fam"] or i in core["entity_to_mod_key"]
                )):
                    sw_chip_map[sw].add(ck)
                if did:
                    sw_dev_map[sw].add(dk)
            if did:
                stages.add(own_stage)
                hosts.update(arch for arch in host_options if arch)

            if (software_id is not None and software_id not in available) or (host and host not in host_options):
                continue
            task_match = not task or task in abilities
            product_match = not q_norm or any(
                q_norm in entities[i]["name"].casefold() or q_norm in core["entity_vendor"](i)[1].casefold()
                for i in products
            )
            matches = {
                cid for cid in related
                if (not stage or cases_out[cid]["stage"] == stage)
                and (task_match or task in cases_out[cid]["tasks"])
                and (product_match or q_norm in cases_out[cid]["name"].casefold())
            }
            if not matches and not (task_match and product_match and (not stage or did and own_stage == stage)):
                continue

            matched_chips[ck].update(path.chip_ids)
            mk = core["entity_to_mod_key"].get(path.module_id)
            for cid in matches:
                links = case_links[cid]
                links["chip_keys"].add(ck)
                if mk:
                    links["module_keys"].add(mk)
                if dk:
                    links["device_keys"].add(dk)
            if not mk and not did:
                if include_pending and not stage:
                    pending_chips.add(ck)
                continue
            if not mk:
                # 直载芯片只在展示时经过模组列，案例仍然直接归属于芯片。
                mk = f"mod:direct:{ck}"
            module_link = matched_modules[mk][ck].setdefault(path.module_id, {"devices": set(), "cases": set()})
            module_link["cases"].update(matches)
            if did:
                module_link["devices"].add(did)
                host_arch = host or " / ".join(sorted(a for a in host_options if a))
                names = host_options[host] if host else set().union(*host_options.values())
                host_chip = " / ".join(sorted(n for n in names if n))
                device_paths[dk].append({
                    "device_id": did, "component_ids": list(path.components), "module_id": path.module_id,
                    "chip_id": path.chip_id, "module_key": mk, "chip_key": ck, "compatible": path.compatible,
                    "facts": sorted(paths[path]),
                    "case_ids": sorted(matches), "host_arch": host_arch, "host_chip": host_chip,
                    **device_context(entities[did], {did}, matches, not path.compatible),
                })

    def selected_group(group, ids):
        # 家族编号保持稳定，卡片跳转、规格和统计只使用筛选命中的档案。
        variants = [v for v in group["variants"] if v["id"] in ids]
        primary = variants[0]
        eid = primary["id"]
        if "role_cls" in group:
            vendor_id, vendor = group["vendor_id"], group["vendor"]
        else:
            vendor_id, vendor, _ = core["entity_vendor"](eid)
        name = group["name"] if ids.issuperset(group["member_ids"]) else primary["name"]
        return {
            **group, "id": eid, "name": name, "kind": primary["kind"], "variants": variants,
            "vendor_id": vendor_id, "vendor": vendor,
            "specs": _summary_specs(eid, idx),
            "fact_ids": set().union(*(idx["facts"][i] for i in ids)),
            "verified_fact_ids": set().union(*(idx["verified_facts"][i] for i in ids)),
            "doc_ids": set().union(*(idx["docs"][i] for i in ids)),
        }

    chip_cards = {}
    family_overview = scope == "all" and not (q_norm or software_id or host or stage or task)
    for ck, ids in matched_chips.items():
        family = chip_families[ck]
        chip_cards[ck] = {
            **selected_group(family, ids),
            "software": set().union(*(idx["software"][i] for i in ids)),
            "tasks": set().union(*(_product_tasks(idx, i) for i in ids)),
            "followed": any(entities[i]["followed"] for i in ids),
        }
        # 总览保留整个家族的名称与导航。卡片的规格和能力只从命中的档案获取。
        if family_overview:
            chip_cards[ck].update(name=family["name"], variants=family["variants"])

    filtered_modules = {}
    for mk, links in matched_modules.items():
        if mk in modules_by_key:
            ids = {mid for members in links.values() for mid in members}
            filtered_modules[mk] = selected_group(modules_by_key[mk], ids)
        else:
            ck, = links
            fam = chip_cards[ck]
            filtered_modules[mk] = {
                **fam, "key": mk, "name": f"{fam['name']} 芯片直载", "kind": "芯片直载",
                "bucket_id": "direct", "bucket_name": MODULE_BUCKET_MAP["direct"][0],
                "variants": [], "specs": [], "is_virtual_direct": True,
            }

    filtered_devices = {}
    for dk, selected in device_paths.items():
        ids = {p["device_id"] for p in selected}
        dev = selected_group(devices_by_key[dk], ids)
        case_ids = {cid for p in selected for cid in p["case_ids"]}
        mounted = {p["module_key"] for p in selected if not p["compatible"]}
        compatible = {p["module_key"] for p in selected if p["compatible"]}
        filtered_devices[dk] = {
            **dev, **device_context(dev, ids, case_ids, mounted), "paths": selected,
            "active_chip_keys": {p["chip_key"] for p in selected},
            "active_mod_keys": mounted, "active_compat_mods": compatible,
            "installed": {p["chip_key"] for p in selected if not p["compatible"]},
            "case_ids": case_ids,
            "host_chip": " / ".join(sorted({p["host_chip"] for p in selected if p["host_chip"]})),
            "host_arch": " / ".join(sorted({p["host_arch"] for p in selected if p["host_arch"]})),
            "own_fact_ids": idx["facts"][dev["id"]],
            "doc_ids": dev["doc_ids"].union(*(idx["docs"][i] for i in case_ids)),
            "conflicts": sum(idx["conflicts"][i] for i in ids),
        }

    cases_list = [
        {**cases_out[cid], **{key: sorted(values) for key, values in links.items()}}
        for cid, links in case_links.items()
    ]

    sw_by_group = defaultdict(list)
    for sid in sw_chip_map.keys() | sw_dev_map.keys():
        sw = entities[sid]
        if _supported_category(classifications, sid) == "系统依赖":
            continue
        chip_count = len(sw_chip_map[sid])
        label = " · ".join(filter(None, (sw["name"], sw["variant"])))
        sw_by_group[core["sw_ecosystems"][sid]].append({
            "id": sid, "name": sw["name"],
            "label": f"{label} ({chip_count} 芯片)" if chip_count else label,
            "chip_count": chip_count,
            "direct_device_count": len(sw_dev_map[sid]),
            "facts": len(idx["facts"][sid]),
        })

    software_groups = []
    for grp_name, items in sorted(sw_by_group.items(), key=lambda kv: (-sum(i["facts"] for i in kv[1]), kv[0])):
        items.sort(key=lambda i: (-i["chip_count"], -i["facts"], i["label"], i["id"]))
        software_groups.append({"group": f"{grp_name} 生态", "items": items})

    filtered_chips = []
    for ck, fam in chip_cards.items():
        c_mods = [m for mk, m in filtered_modules.items() if ck in matched_modules[mk]]
        c_devs = [d for d in filtered_devices.values() if ck in d["active_chip_keys"]]
        c_cases = [cs for cs in cases_list if ck in cs["chip_keys"]]
        is_pending = not (c_mods or c_devs or c_cases)
        if is_pending and ck not in pending_chips:
            continue
        if (stage or host) and not c_devs and not c_cases:
            continue
        if scope in {"commercial", "compat"} and not c_devs:
            continue

        role_label = (
            "GenAI NPU"
            if fam["role_cls"] == "discrete" and "生成式 AI / LLM / VLM" in fam["tasks"]
            else "端侧 SoC/NPU"
            if fam["role_cls"] == "edge_soc"
            else "主控 CPU/SoC"
            if fam["role_cls"] == "host"
            else "待归类芯片"
            if fam["role_cls"] == "unclassified"
            else "独立 NPU"
        )
        pills = _spec_summary_pills(fam["specs"], limit=3)
        c_ind_ids = {
            ind for d in c_devs for p in d["paths"] if p["chip_key"] == ck
            for ind in p["industry_ids"] if ind != "unclassified"
        } | {
            ind for cs in c_cases for ind in cs["industry_ids"] if ind != "unclassified"
        }
        mod_buckets = sorted({m["bucket_id"] for m in c_mods})
        filtered_chips.append({
            "key": ck,
            "id": fam["id"],
            "name": fam["name"],
            "kind": entities[fam["id"]]["kind"],
            "vendor": fam["vendor"],
            "vendor_id": fam["vendor_id"],
            "role_cls": fam["role_cls"],
            "role_label": role_label,
            "is_pending": is_pending,
            "is_series_platform": fam["is_series_platform"],
            "comparable": atlas.can_compare(entities[fam["id"]]["kind"], idx["facts"][fam["id"]]),
            "badges": pills,
            "headline_spec": " · ".join(pills[:2]) if pills else role_label,
            "folded_count": max(0, len(fam["variants"]) - 1),
            "variants": fam["variants"],
            "module_bucket_count": len(mod_buckets),
            "module_count": len([m for m in c_mods if not m.get("is_virtual_direct")]),
            "device_count": len(c_devs),
            "integrated_device_count": sum(ck in d["installed"] and d["bucket_id"] != "scheme" for d in c_devs),
            "case_count": len(c_cases),
            "industry_count": len(c_ind_ids),
            "fact_count": len(fam["fact_ids"]),
            "verified_fact_count": len(fam["verified_fact_ids"]),
            "source_count": len(fam["doc_ids"]),
            "software": sorted({entities[sid]["name"] for sid in fam["software"]}),
            "tasks": sorted(fam["tasks"]),
            "followed": fam["followed"],
        })

    filtered_chips.sort(key=lambda c: (c["is_pending"], -(c["device_count"] * 3 + c["module_count"] * 2 + c["case_count"]), -c["fact_count"], c["name"]))

    def variant_card(variant):
        eid = variant["id"]
        pills = _spec_summary_pills(_summary_specs(eid, idx))
        vendor_id, vendor, _ = core["entity_vendor"](eid)
        return {
            **variant, "vendor": vendor, "vendor_id": vendor_id, "badges": pills,
            "ai_compute": next((p for p in pills if "tops" in p.lower()), ""),
            "fact_count": len(idx["facts"][eid]), "verified_fact_count": len(idx["verified_facts"][eid]),
            "source_count": len(idx["docs"][eid]), "conflict_count": idx["conflicts"][eid],
            "comparable": atlas.can_compare(variant["kind"], idx["facts"][eid]),
        }

    # ── Serialize Modules, Devices, Cases, Buckets & Sankey Flows ────────────
    modules_list = []
    for mk, m in filtered_modules.items():
        c_keys = sorted(matched_modules[mk])
        m_devs = [d for d in filtered_devices.values() if mk in d["active_mod_keys"] or mk in d["active_compat_mods"]]
        pills = _spec_summary_pills(m["specs"], limit=3)
        modules_list.append({
            "key": mk,
            "id": m["id"],
            "name": m["name"],
            "kind": m["kind"],
            "bucket_id": m["bucket_id"],
            "bucket_name": m["bucket_name"],
            "vendor": m["vendor"],
            "vendor_id": m["vendor_id"],
            "is_virtual_direct": bool(m.get("is_virtual_direct")),
            "comparable": atlas.can_compare(entities[m["id"]]["kind"], idx["facts"][m["id"]]),
            "chip_keys": c_keys,
            "paths": [
                {
                    "chip_key": ck, "module_id": mid,
                    "is_first_party": bool(mid and chip_families[ck]["vk"]
                                           and core["entity_vendor"](mid)[2] == chip_families[ck]["vk"]),
                    "case_ids": sorted(link["cases"]), "device_variant_count": len(link["devices"]),
                }
                for ck, members in matched_modules[mk].items() for mid, link in members.items()
            ],
            "folded_count": max(0, len(m["variants"]) - 1),
            "variants": [variant_card(v) for v in m["variants"]],
            "badges": pills,
            "device_count": len(m_devs),
            "fact_count": len(m["fact_ids"]),
            "verified_fact_count": len(m["verified_fact_ids"]),
            "source_count": len(m["doc_ids"]),
        })
    modules_list.sort(key=lambda m: (m["is_virtual_direct"], -m["device_count"], -m["fact_count"], m["name"]))
    mod_by_key = {m["key"]: m for m in modules_list}

    devices_list = []
    for dk, d in filtered_devices.items():
        c_keys = sorted(d["active_chip_keys"])
        m_keys = sorted(d["active_mod_keys"] | d["active_compat_mods"])
        m_buckets = sorted({mod_by_key[mk]["bucket_id"] for mk in m_keys})
        pills = _spec_summary_pills(d["specs"], limit=3)
        ai_compute = next((p for p in pills if "tops" in p.lower()), "")
        devices_list.append({
            "key": dk,
            "id": d["id"],
            "name": d["name"],
            "kind": d["kind"],
            "comparable": atlas.can_compare(d["kind"], d["own_fact_ids"]),
            "vendor": d["vendor"],
            "vendor_id": d["vendor_id"],
            "bucket_id": d["bucket_id"],
            "bucket_name": d["bucket_name"],
            "chip_keys": c_keys,
            "module_keys": m_keys,
            "module_bucket_ids": m_buckets,
            "paths": d["paths"],
            "integrated_chip_keys": sorted(d["installed"]),
            "compat_module_keys": sorted(d["active_compat_mods"]),
            "industry_ids": d["industry_ids"],
            "has_explicit_industry": d["has_explicit_industry"],
            "case_ids": sorted(d["case_ids"]),
            "host_chip": d["host_chip"],
            "host_arch": d["host_arch"],
            "ai_compute": ai_compute,
            "stage": d["stage"],
            "integration_type": d["integration_type"],
            "badges": pills,
            "folded_count": max(0, len(d["variants"]) - 1),
            "variants": [variant_card(v) for v in d["variants"]],
            "own_fact_count": len(d["own_fact_ids"]),
            "fact_count": len(d["fact_ids"]),
            "verified_fact_count": len(d["verified_fact_ids"]),
            "source_count": len(d["doc_ids"]),
            "conflict_count": d["conflicts"],
        })
    devices_list.sort(key=lambda d: (
        not d["integrated_chip_keys"], d["kind"] != "整机", d["kind"] == "部署方案",
        -len(d["case_ids"]), -d["source_count"], -d["fact_count"], d["name"], d["id"],
    ))

    cases_list.sort(key=lambda c: (-c["fact_count"], c["name"]))

    mod_bucket_cards = []
    for bk, bname, bdesc in MODULE_BUCKETS:
        b_mods = [m for m in modules_list if m["bucket_id"] == bk]
        b_devs = [d for d in devices_list if bk in d["module_bucket_ids"]]
        if not b_mods and not b_devs:
            continue
        mod_bucket_cards.append({
            "id": bk, "name": bname, "desc": bdesc,
            "module_count": len([m for m in b_mods if not m["is_virtual_direct"]]),
            "device_count": len(b_devs),
            "folded_skus": sum(m["folded_count"] for m in b_mods),
            "representatives": [m["name"] for m in b_mods if not m["is_virtual_direct"]][:2],
        })

    def bucket_devices(matches):
        # 每个家族计一次，代表档案必须实际属于该类别。
        result = []
        for d in devices_list:
            ids = {p["device_id"] for p in d["paths"] if matches(p)}
            if ids:
                result.append(next(v for v in d["variants"] if v["id"] in ids))
        return result

    dev_bucket_cards = []
    for bk, bname, bdesc, bshort in DEVICE_BUCKETS:
        b_devs = bucket_devices(lambda p: p["bucket_id"] == bk)
        if not b_devs:
            continue
        dev_bucket_cards.append({
            "id": bk, "name": bname, "short": bshort, "desc": bdesc,
            "device_count": len(b_devs),
            "is_reference": bk in {"scheme", "compat"},
            "vendors": list(dict.fromkeys(d["vendor"] for d in b_devs if d["vendor"]))[:4],
            "representatives": [d["name"] for d in b_devs[:2]],
        })

    ind_bucket_cards = []
    for ik, iname, _ in INDUSTRY_BUCKETS:
        i_cases = [c for c in cases_list if ik in c["industry_ids"]]
        i_devs = bucket_devices(lambda p: ik in p["industry_ids"])
        if not i_cases and not i_devs:
            continue
        ind_bucket_cards.append({
            "id": ik, "name": iname, "is_unclassified": ik == "unclassified",
            "case_count": len(i_cases), "device_count": len(i_devs),
            "weight": max(len(i_cases), len(i_devs)),
            "representatives": [c["name"] for c in i_cases[:2]] or [d["name"] for d in i_devs[:2]],
        })
    ind_bucket_cards.sort(key=lambda x: (x["is_unclassified"], -x["case_count"], -x["device_count"]))

    c2m = defaultdict(lambda: {"modules": set(), "devices": set()})
    m2d = defaultdict(lambda: {"devices": set(), "chips": set()})
    d2i = defaultdict(lambda: {"devices": set(), "cases": set(), "chips": set()})

    for m in modules_list:
        for ck in m["chip_keys"]:
            c2m[(ck, m["bucket_id"])]["modules"].add(m["key"])
    for d in devices_list:
        for path in d["paths"]:
            ck = path["chip_key"]
            mb = mod_by_key[path["module_key"]]["bucket_id"]
            dbk = path["bucket_id"]
            c2m[(ck, mb)]["devices"].add(d["key"])
            m2d[(mb, dbk)]["devices"].add(d["key"])
            m2d[(mb, dbk)]["chips"].add(ck)
            for ik in path["industry_ids"]:
                flow = d2i[(dbk, ik)]
                flow["devices"].add(d["key"])
                flow["chips"].add(ck)
                flow["cases"].update(cid for cid in path["case_ids"] if ik in cases_out[cid]["industry_ids"])

    flows = {
        "chip_to_module": [
            {"source": ck, "target": mb, "weight": max(len(v["devices"]), len(v["modules"]), 1),
             "device_count": len(v["devices"]), "module_count": len(v["modules"])}
            for (ck, mb), v in c2m.items() if v["devices"] or v["modules"]
        ],
        "module_to_device": [
            {"source": mb, "target": dbk, "weight": max(len(v["devices"]), 1),
             "device_count": len(v["devices"]), "chips": sorted(v["chips"])}
            for (mb, dbk), v in m2d.items() if v["devices"]
        ],
        "device_to_industry": [
            {"source": dbk, "target": ik, "weight": max(len(v["devices"]), len(v["cases"]), 1),
             "device_count": len(v["devices"]), "case_count": len(v["cases"]), "chips": sorted(v["chips"])}
            for (dbk, ik), v in d2i.items() if v["devices"] or v["cases"]
        ],
    }

    active_chips = [c for c in filtered_chips if not c["is_pending"]]
    non_virtual_mods = [m for m in modules_list if not m["is_virtual_direct"]]
    top_vendors = list(dict.fromkeys(c["vendor"] for c in filtered_chips if c["vendor"]))[:5]
    mod_share_parts = []
    if non_virtual_mods:
        for bk, label in (("m2", "M.2"), ("pcie", "加速卡"), ("hat", "扩展板"), ("som", "核心板"), ("other", "其他")):
            cnt = sum(1 for m in non_virtual_mods if m["bucket_id"] == bk)
            if cnt:
                mod_share_parts.append(f"{label} {round(cnt * 100 / len(non_virtual_mods))}%")

    n_commercial = sum(1 for d in devices_list if d["bucket_id"] in {"ipc", "vision", "server", "robot", "general"})
    n_kits = sum(1 for d in devices_list if d["bucket_id"] == "kit")
    n_schemes = sum(1 for d in devices_list if d["bucket_id"] == "scheme")
    n_compat = sum(1 for d in devices_list if d["bucket_id"] == "compat")
    dev_sub_parts = [p for p in (
        f"整机 {n_commercial}" if n_commercial else "",
        f"套件 {n_kits}" if n_kits else "",
        f"方案 {n_schemes}" if n_schemes else "",
        f"兼容 {n_compat}" if n_compat else "",
    ) if p]
    unclassified_dev_count = sum(1 for d in devices_list if not d["has_explicit_industry"])
    stage_counts = Counter(cs["stage"] for cs in cases_list)
    case_sub_parts = [f"{s} {stage_counts[s]}" for s in _ordered_stages(stage_counts)[:3]]
    if core["unlinked_cases"]:
        case_sub_parts.append(f"另 {len(core['unlinked_cases'])} 项缺少上游关联")

    return {
        "kpis": {
            "chips": len(active_chips),
            "chips_total": len(filtered_chips),
            "chips_sub": ("覆盖 " + " · ".join(top_vendors)) if top_vendors else "暂无已关联芯片",
            "modules": len(non_virtual_mods),
            "modules_sub": " · ".join(mod_share_parts) if mod_share_parts else "按物理形态归拢",
            "devices": len(devices_list),
            "devices_integrated": n_commercial + n_kits,
            "devices_sub": " · ".join(dev_sub_parts) if dev_sub_parts else "逐级承接模组",
            "cases": len(cases_list),
            "cases_sub": " · ".join(case_sub_parts) if case_sub_parts else "仅统计原文实证",
            "updated_at": latest_updated,
        },
        "filter_options": {
            "tasks": sorted(tasks),
            "software_groups": software_groups,
            "stages": _ordered_stages(stages),
            "hosts": sorted(hosts),
        },
        "chips": filtered_chips,
        "modules": modules_list,
        "devices": devices_list,
        "cases": cases_list,
        "buckets": {
            "modules": mod_bucket_cards,
            "devices": dev_bucket_cards,
            "industries": ind_bucket_cards,
        },
        "flows": flows,
        "gaps": {
            "unlinked_cases": core["unlinked_cases"],
            "unlinked_devices": core["unlinked_devices"],
            "unclassified_device_count": unclassified_dev_count,
            "evidence_stats": ev_stats,
        },
    }


# ── Mode 3: Adaptive Convergent BOM Topology & Reconstructed Inspector ───────


def _software_link_facts(idx, fact_id, *node_ids):
    # 显示所属软件时，只有本条关系涉及的版本能为归属提供依据。
    facts = {fact_id}
    for node_id in node_ids:
        owner = idx["sw_owner_of_version"].get(node_id)
        if owner is not None:
            relations = idx["software_profiles"][owner]["versions"][node_id]
            facts.update(link["fact_id"] for link in relations)
    return facts


def _software_dependencies(idx, node_id):
    owners = idx["sw_owner_of_version"]
    owner = owners.get(node_id, node_id)
    for link in idx["by_subj"][node_id] + idx["by_obj"][node_id]:
        if link["predicate"] != "依赖软件":
            continue
        outgoing = link["subject"] == node_id
        peer = link["object"] if outgoing else link["subject"]
        other = owners.get(peer, peer)
        if other != owner and other in idx["software_profiles"]:
            yield other, outgoing, _software_link_facts(idx, link["id"], node_id, peer)


def build_topology(identifier: int) -> dict:
    cid = canonical_id(identifier, "topology")
    entities, facts, vendor_alias_map, vendor_titles, classifications, v_links, _, _ = _load_graph_snapshot("published")
    core = _build_ontology_core(entities, facts, vendor_alias_map, vendor_titles, classifications, v_links)
    idx = core["idx"]
    facts_by_id = {f["id"]: f for f in facts}
    raw_profile = atlas_queries.profile(cid, limit=-1)
    records = {f["id"]: f for f in raw_profile["facts"]}
    if any(f["subject"] == cid and f["predicate"] == "包含组件" for f in records.values()):
        for base, child in atlas_catalog.component_overlaps():
            if (base["decision"] != "dismissed" and base["subject"] == cid
                    and base["id"] in records and child["id"] in records):
                records[base["id"]]["shown_with"] = child["id"]
                records[child["id"]]["related_fact"] = base["id"]
                records[child["id"]]["variant_confirmed"] = base["decision"] == "confirmed"
    organized = atlas_details.organize(raw_profile)

    ent = entities.get(cid) or raw_profile
    kind = ent["kind"]
    _vendor_of = core["entity_vendor"]

    if kind == "芯片" or cid in core["entity_to_chip_fam"]:
        subject_role = "chip"
    elif kind in MODULE_KINDS:
        subject_role = "module"
    elif kind in DEVICE_KINDS:
        subject_role = "device"
    else:
        subject_role = "other"

    peer_ids = {cid}
    folded_variants = []
    if cid in core["entity_to_dev_key"]:
        dev_fam = core["devices_by_key"][core["entity_to_dev_key"][cid]]
        peer_ids.update(dev_fam["member_ids"])
        folded_variants.extend(v for v in dev_fam["variants"] if v["id"] != cid)
    elif cid in core["entity_to_mod_key"]:
        mod_fam = core["modules_by_key"][core["entity_to_mod_key"][cid]]
        peer_ids.update(mod_fam["member_ids"])
        folded_variants.extend(v for v in mod_fam["variants"] if v["id"] != cid)
    elif cid in core["entity_to_chip_fam"]:
        chip_fam = core["chip_families"][core["entity_to_chip_fam"][cid]]
        peer_ids.update(chip_fam["member_ids"])
        folded_variants.extend(v for v in chip_fam["variants"] if v["id"] != cid)

    # 复用当前查询的品牌与变体关系，同名的不同档案仍按编号区分。
    variants = {v["id"]: v for v in folded_variants}
    products = {i: e for i, e in entities.items() if e["kind"] in TOPOLOGY_KINDS and idx["facts"].get(i)}
    for i in atlas_catalog.variant_ids(cid, products, v_links, vendor_alias_map):
        item = products[i]
        variants.setdefault(i, {
            "id": i, "name": item["name"], "kind": item["kind"],
            "variant": item["variant"] or item.get("capacity", ""),
        })
    dedup_variants = list(variants.values())

    chip_roles = {
        eid: core["chip_families"][key]["role_cls"]
        for eid, key in core["entity_to_chip_fam"].items()
    }

    host_nodes, npu_chips, npu_modules = {}, {}, {}
    downstream_cases, downstream_industries, downstream_modules, downstream_devices = {}, {}, {}, {}
    track_a_facts, track_b_facts = [], []
    # 同系档案参与变体导航与总数统计，具体配置、案例和适配关系只取当前档案。
    all_scope_ids = {cid}

    def record_hardware(nodes, eid, evidence, *, compatible=False):
        item = entities[eid]
        node = nodes.setdefault(eid, {
            "id": eid, "name": item["name"], "kind": item["kind"], "compat": compatible,
            "facts": [], "docs": set(),
        })
        node["facts"].extend(sorted(set(evidence).difference(node["facts"])))
        node["docs"].update(doc for fid in evidence for doc in facts_by_id[fid]["documents"])

    def record_chip(path, evidence):
        host = chip_roles[path.chip_id] == "host"
        record_hardware(host_nodes if host else npu_chips, path.chip_id, evidence, compatible=path.compatible)
        (track_a_facts if host else track_b_facts).extend(sorted(evidence))

    # 与地图使用同一条安装路径。中间组件可以提供软件支持，不能替代直接承载芯片的板卡。
    hidden = {fid for fid, record in records.items() if record.get("shown_with")}
    module_chips = defaultdict(list)
    for path, evidence in core["paths_by_product"].get(cid, {}).items():
        if hidden.intersection(evidence):
            continue
        if not path.compatible:
            all_scope_ids.update(path.products)
        if cid in path.chip_ids:
            continue
        carrier = path.module_id
        if not carrier and path.components and entities[path.components[-1]]["kind"] in BOARD_KINDS:
            carrier = path.components[-1]
        if not carrier or carrier == cid or chip_roles[path.chip_id] == "host":
            record_chip(path, evidence)
        else:
            module_chips[carrier].append((path, evidence))

    for f, via, via_facts in _hardware_links(cid, idx["by_subj"], excluded=hidden):
        o = f["object"]
        oe = entities[o]
        if oe["kind"] not in atlas.COMPONENTS:
            continue
        compat = f["predicate"] == "兼容设备"
        if not compat:
            all_scope_ids.add(o)
        if oe["kind"] not in BOARD_KINDS | MODULE_KINDS:
            continue
        evidence = [*via_facts, f["id"]]
        if related := records.get(f["id"], {}).get("related_fact"):
            evidence.append(related)
        docs = {doc for fid in evidence for doc in facts_by_id[fid]["documents"]}
        if oe["kind"] in BOARD_KINDS and o not in module_chips:
            record_hardware(host_nodes, o, evidence)
            track_a_facts.extend(evidence)
            continue

        # 同款板卡既有安装依据又列于兼容清单时，只展示安装路径。
        mod = npu_modules.get(o)
        if mod and not mod["compat"] and compat:
            continue
        if not mod or mod["compat"] != compat:
            _, vendor, _ = _vendor_of(o)
            mod = npu_modules[o] = {
                "id": o, "name": oe["name"], "kind": oe["kind"], "vendor": vendor,
                "compat": compat, "via": via, "facts": [], "docs": set(),
                "interface": f["details"].get("interface", ""), "quantity": f["details"].get("quantity"),
            }
        mod["facts"].extend(evidence)
        mod["docs"].update(docs)

    for f in idx["by_subj"][cid]:
        o = f["object"]
        oe = entities[o]
        if f["predicate"] in {"应用于", "所属行业"}:
            downstream_industries.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
            downstream_industries[o]["facts"].append(f["id"])
            downstream_industries[o]["docs"].update(f["documents"])

    def record_carrier(eid, evidence):
        kind = entities[eid]["kind"]
        if kind in MODULE_KINDS:
            record_hardware(downstream_modules, eid, evidence)
        if kind in DEVICE_KINDS or kind == "核心板":
            record_hardware(downstream_devices, eid, evidence)

    # 反向查询也只经唯一归属的型号或系列寻找直接引用它的产品。
    platform_links = {}
    for link in idx["by_subj"][cid]:
        if link["predicate"] not in {"属于型号", "属于系列"}:
            continue
        ref = link["object"]
        for path, membership in core["paths_by_product"].get(ref, {}).items():
            if path.chip_id != cid:
                continue
            for f in idx["by_obj"][ref]:
                if f["predicate"] not in atlas_details.COMPONENTS or f["subject"] in peer_ids:
                    continue
                proof = membership | {f["id"]}
                record_carrier(f["subject"], proof)
                platform_links[f["id"]] = proof

    installed_by = {f["subject"] for f in idx["by_obj"][cid] if f["predicate"] in atlas_details.COMPONENTS}
    for f in idx["by_obj"][cid]:
        p, s = f["predicate"], f["subject"]
        se = entities[s]
        if p in {"案例设备", "采用产品", "采用方案"} and se["kind"] == "采用案例":
            cat = classifications.get(s, ("", ""))[0]
            stage_val = _best_stage({r["target"] for r in idx["by_subj"][s] if r["predicate"] == "商业进展"} | ({cat} if cat != "待分类" else set()))
            downstream_cases.setdefault(s, {"id": s, "name": se["name"], "stage": stage_val or "待归类", "facts": [], "docs": set()})
            downstream_cases[s]["facts"].append(f["id"])
            downstream_cases[s]["docs"].update(f["documents"])
            for cf in idx["by_subj"][s]:
                if cf["predicate"] in {"所属行业", "应用于"}:
                    ind_e = entities[cf["object"]]
                    downstream_industries.setdefault(ind_e["id"], {"id": ind_e["id"], "name": ind_e["name"], "kind": ind_e["kind"], "facts": [], "docs": set()})
                    downstream_industries[ind_e["id"]]["facts"].append(cf["id"])
                    downstream_industries[ind_e["id"]]["docs"].update(cf["documents"])
        elif p in atlas_details.COMPONENTS and s not in peer_ids:
            record_carrier(s, {f["id"]})
        elif p == "兼容设备" and subject_role == "module" and s not in peer_ids:
            if s in installed_by or any(
                not path.compatible and cid in path.components for path in core["paths_by_product"].get(s, ())
            ):
                continue
            if se["kind"] in BOARD_KINDS:
                record_hardware(host_nodes, s, {f["id"]}, compatible=True)
                track_a_facts.append(f["id"])
            elif se["kind"] in {"整机", "开发套件"}:
                record_hardware(downstream_devices, s, {f["id"]}, compatible=True)
    # 先选有安装依据和芯片关系的路径，避免未知板卡遮盖已知芯片。
    primary_npu_mod = min(npu_modules.values(), default=None, key=lambda m: (
        m["compat"], m["id"] not in module_chips, bool(m["via"]), -len(m["facts"]), m["name"], m["id"]))
    if primary_npu_mod and npu_chips and (
        primary_npu_mod["compat"] or primary_npu_mod["id"] not in module_chips
    ):
        primary_npu_mod = None
    module_edge = "芯片直载"
    if primary_npu_mod:
        if primary_npu_mod["compat"]:
            module_edge, module_role = "兼容扩展", "兼容加速模组"
        elif primary_npu_mod["via"]:
            module_edge = "经主板装入" if any(entities[i]["kind"] in BOARD_KINDS for i in primary_npu_mod["via"]) else "经组件装入"
            module_role = f"中游加速模组（{module_edge}）"
        else:
            module_edge, module_role = "模组装入", "中游加速模组（直接装入）"
        npu_chips.clear()
        track_b_facts = list(primary_npu_mod["facts"])
        for path, evidence in module_chips[primary_npu_mod["id"]]:
            record_chip(path, evidence)

    host_list = sorted(host_nodes.values(), key=lambda h: (
        h.get("compat", False), h["kind"] != "芯片", -len(h["facts"]), h["name"], h["id"]))
    primary_host = host_list[0] if host_list else None
    host_vendor = None
    if primary_host:
        hvid, hvname, _ = _vendor_of(primary_host["id"])
        if hvname:
            host_vendor = {"id": hvid, "name": hvname, "subtitle": "主控芯片原厂" if primary_host["kind"] == "芯片" else "主控平台厂商"}

    npu_chip_list = sorted(npu_chips.values(), key=lambda x: (-len(x["facts"]), x["name"]))
    primary_npu_chip = npu_chip_list[0] if npu_chip_list else None

    npu_vendor = None
    if primary_npu_chip:
        nvid, nvname, _ = _vendor_of(primary_npu_chip["id"])
        if not nvname and primary_npu_chip["id"] in core["entity_to_chip_fam"]:
            cf = core["chip_families"][core["entity_to_chip_fam"][primary_npu_chip["id"]]]
            nvid, nvname = cf["vendor_id"], cf["vendor"]
        if nvname:
            npu_vendor = {"id": nvid, "name": nvname, "subtitle": "独立加速器原厂"}
    elif subject_role == "chip":
        nvid, nvname, _ = _vendor_of(cid)
        if not nvname and cid in core["entity_to_chip_fam"]:
            cf = core["chip_families"][core["entity_to_chip_fam"][cid]]
            nvid, nvname = cf["vendor_id"], cf["vendor"]
        if nvname:
            npu_vendor = {"id": nvid, "name": nvname, "subtitle": "芯片原厂"}

    ent_vid, ent_vname, _ = _vendor_of(cid)
    if not ent_vname and subject_role == "chip" and cid in core["entity_to_chip_fam"]:
        cf = core["chip_families"][core["entity_to_chip_fam"][cid]]
        ent_vid, ent_vname = cf["vendor_id"], cf["vendor"]

    # 只沿已安装组件和明确的适配关系查找模型。同系芯片和软件依赖不提供模型支持依据。
    dock_software, dock_models = {}, {}
    software_nodes = set()

    def add_models(source_id, hardware_facts=()):
        for link in idx["by_subj"][source_id]:
            if link["predicate"] != "支持模型":
                continue
            mid = link["object"]
            task = classifications.get(mid, ("", ""))[0]
            evidence = dock_models.setdefault(mid, {
                "id": mid, "name": entities[mid]["name"], "task": "" if task == "待分类" else task, "facts": set(),
            })["facts"]
            evidence.update(hardware_facts)
            evidence.add(link["id"])

    for tid in sorted(all_scope_ids):
        add_models(tid)
        for sid, fid in idx["software_links"][tid]:
            link_facts = _software_link_facts(idx, fid, sid)
            add_models(sid, link_facts)
            sw_id = idx["sw_owner_of_version"].get(sid, sid)
            if entities[sw_id]["kind"] != "软件":
                continue
            software_nodes.add(sid)
            cat = classifications.get(sw_id, ("", ""))[0]
            dock_software.setdefault(sw_id, {
                "id": sw_id, "name": entities[sw_id]["name"], "category": "" if cat == "待分类" else cat,
                "link_type": "direct", "facts": set(),
            })["facts"].update(link_facts)

    for sid in sorted(software_nodes):
        for other, _, link_facts in _software_dependencies(idx, sid):
            if other in dock_software and dock_software[other]["link_type"] == "direct":
                continue
            if _supported_category(classifications, other) == "系统依赖":
                continue
            cat = classifications.get(other, ("", ""))[0]
            dock_software.setdefault(other, {
                "id": other, "name": entities[other]["name"], "category": "" if cat == "待分类" else cat,
                "link_type": "dep", "facts": set(),
            })["facts"].update(link_facts)
    for item in (*dock_software.values(), *dock_models.values()):
        item["facts"] = sorted(item["facts"])

    all_spec_rows = _summary_specs(cid, idx, (
        row for section in organized["specifications"] for row in section["rows"]
    ))
    can_inherit = not (primary_npu_mod and primary_npu_mod["compat"])
    npu_specs = _summary_specs(primary_npu_chip["id"], idx) if can_inherit and primary_npu_chip else []
    mod_specs = _summary_specs(primary_npu_mod["id"], idx) if can_inherit and primary_npu_mod else []

    def _find_spec(rows, keys):
        for k in keys:
            for r in rows:
                if k in r.get("field", "").lower() or atlas.metric(r.get("field", "")).lower() == k:
                    return r
        return None

    ai_row = _find_spec(all_spec_rows, ("ai 算力", "int4", "算力", "ai性能"))
    ai_src = ""
    if not ai_row and npu_specs:
        ai_row = _find_spec(npu_specs, ("ai 算力", "int4", "算力", "ai性能"))
        if ai_row:
            ai_src = f"源自 {primary_npu_chip['name']}"
    if not ai_row and mod_specs:
        ai_row = _find_spec(mod_specs, ("ai 算力", "int4", "算力", "ai性能"))
        if ai_row:
            ai_src = f"源自 {primary_npu_mod['name']}"

    pwr_row = _find_spec(all_spec_rows, ("热设计功耗", "功耗", "tdp")) or _find_spec(npu_specs, ("热设计功耗", "功耗", "tdp"))
    iface_row = _find_spec(all_spec_rows, ("主机接口", "接口", "m.2", "pcie")) or _find_spec(mod_specs, ("主机接口", "接口", "形态", "外形"))
    mem_row = _find_spec(all_spec_rows, ("内存", "ram")) or _find_spec(npu_specs, ("内存",))

    own_fact_ids = set(idx["facts"][cid])
    family_fact_ids = set(own_fact_ids)
    for pid in peer_ids:
        family_fact_ids.update(idx["facts"][pid])
    doc_ids_total = set()
    verified_total = conflict_total = 0
    for f in facts:
        if f["id"] in family_fact_ids:
            doc_ids_total.update(f["documents"])
            if f["is_verified"]:
                verified_total += 1
            if f["conflict"]:
                conflict_total += 1

    host_kpi_val = " / ".join(h["name"] for h in host_list[:2]) if host_list else (
        _compact_spec_value(pwr_row["field"], pwr_row["value"]) if pwr_row else "—"
    )
    host_kpi_full = " / ".join(h["name"] for h in host_list) if host_list else (pwr_row["value"] if pwr_row else "")
    iface_raw = (primary_npu_mod["interface"] if primary_npu_mod and primary_npu_mod.get("interface") else "") or (
        iface_row["value"] if iface_row else (primary_npu_mod["kind"] if primary_npu_mod else (mem_row["value"] if mem_row else ""))
    )
    iface_val = _compact_spec_value("接口" if (primary_npu_mod or iface_row) else "内存", iface_raw) or "—"

    fact_val = f"{len(family_fact_ids)} 条" if len(peer_ids) > 1 else f"{len(own_fact_ids)} 条"
    fact_sub_parts = []
    if len(peer_ids) > 1 and len(family_fact_ids) != len(own_fact_ids):
        fact_sub_parts.append(f"本档 {len(own_fact_ids)} + 变体")
    fact_sub_parts.append(f"{len(doc_ids_total)} 份原文")
    if verified_total:
        fact_sub_parts.append(f"核对 {verified_total}")
    if conflict_total:
        fact_sub_parts.append(f"{conflict_total} 冲突")

    def spec_facts(row):
        if not row:
            return []
        return row["facts"]

    interface_from_module = primary_npu_mod and (primary_npu_mod.get("interface") or not iface_row)
    interface_facts = primary_npu_mod["facts"] if interface_from_module else spec_facts(iface_row or mem_row)
    kpi_cards = [
        {
            "label": "AI 算力",
            "facts": spec_facts(ai_row),
            "value": _compact_spec_value("AI 算力", ai_row["value"]) if ai_row else "待核对",
            "full_value": ai_row["value"] if ai_row else "",
            "sub": ai_src or (ai_row["field"] if ai_row else "暂无已确认算力规格"),
        },
        {
            "label": "主控计算平台" if host_list else "功耗",
            "facts": sorted({fid for h in host_list for fid in h["facts"]}) if host_list else spec_facts(pwr_row),
            "value": host_kpi_val,
            "full_value": host_kpi_full,
            "sub": (
                f"{host_vendor['name']} · 共 {len(host_list)} 项配置" if host_vendor and len(host_list) > 1
                else (host_vendor["name"] if host_vendor else primary_host["kind"])
            ) if host_list else (pwr_row["field"] if pwr_row else "暂无功耗数据"),
        },
        {
            "label": "扩展接口" if (primary_npu_mod or iface_row) else "内存配置",
            "facts": sorted(set(interface_facts)),
            "value": iface_val,
            "full_value": iface_raw,
            "sub": primary_npu_mod["name"] if primary_npu_mod else (iface_row["field"] if iface_row else (mem_row["field"] if mem_row else "待核对")),
        },
        {
            "label": "事实与证据规模",
            "facts": sorted(family_fact_ids),
            "value": fact_val,
            "full_value": f"主档 {len(own_fact_ids)} 条 / 合并变体共 {len(family_fact_ids)} 条 / 人工核对与确认 {verified_total} 条",
            "sub": " · ".join(fact_sub_parts),
        },
    ]

    structure = []
    if ent_vname:
        v_facts = [f["id"] for f in idx["by_obj"][cid]
                   if f["predicate"] in {"提供产品", "设计制造"} and f["subject"] == ent_vid]
        v_facts.extend(f["id"] for f in idx["by_subj"][cid]
                       if f["predicate"] == "品牌归属" and f["object"] == ent_vid)
        v_docs = {d for fid in v_facts for d in facts_by_id[fid]["documents"]}
        structure.append({
            "role": "芯片原厂" if subject_role == "chip" else ("模组/板卡厂商" if subject_role == "module" else "制造与品牌厂商"),
            "tone": "indigo" if subject_role == "chip" else ("emerald" if subject_role == "module" else "amber"),
            "name": ent_vname, "entity_id": ent_vid, "sources": len(v_docs), "facts": v_facts,
            "badge": f"{len(v_docs)} 来源 · {len(v_facts)} 依据" if v_facts else "品牌归属",
        })
    if primary_npu_chip and subject_role != "chip":
        structure.append({
            "role": "兼容模组的芯片" if not can_inherit else "上游加速芯片", "tone": "indigo",
            "name": f"{primary_npu_chip['name']}" + (f" · {npu_vendor['name']}" if npu_vendor else ""),
            "entity_id": primary_npu_chip["id"], "sources": len(primary_npu_chip["docs"]),
            "facts": list(dict.fromkeys(primary_npu_chip["facts"])),
            "badge": f"{len(primary_npu_chip['docs'])} 来源 · {len(set(primary_npu_chip['facts']))} 依据",
        })
    if primary_npu_mod and subject_role != "module":
        mod_label = primary_npu_mod["name"] + (f" · {primary_npu_mod['vendor']}" if primary_npu_mod.get("vendor") else "")
        structure.append({
            "role": module_role,
            "tone": "emerald", "name": mod_label, "entity_id": primary_npu_mod["id"],
            "sources": len(primary_npu_mod["docs"]), "facts": list(dict.fromkeys(primary_npu_mod["facts"])),
            "badge": f"{len(primary_npu_mod['docs'])} 来源 · {len(set(primary_npu_mod['facts']))} 依据",
        })
    for idx_h, h in enumerate(host_list[:3]):
        structure.append({
            "role": "主控平台（Host CPU / SBC）" if idx_h == 0 else "可选主控配置", "tone": "cyan",
            "name": h["name"], "entity_id": h["id"], "sources": len(h["docs"]),
            "facts": list(dict.fromkeys(h["facts"])),
            "badge": f"{len(h['docs'])} 来源 · {len(set(h['facts']))} 依据",
        })
    if downstream_modules:
        all_m_facts = [fid for m in downstream_modules.values() for fid in m["facts"]]
        first_m = next(iter(downstream_modules.values()))
        structure.append({
            "role": "下游承载模组与板卡", "tone": "emerald",
            "name": f"{first_m['name']}" + (f" 等 {len(downstream_modules)} 款模组" if len(downstream_modules) > 1 else ""),
            "entity_id": first_m["id"], "sources": len({d for m in downstream_modules.values() for d in m["docs"]}),
            "facts": all_m_facts, "badge": f"{len(downstream_modules)} 款模组",
        })
    if downstream_cases:
        all_c_facts = [fid for cs in downstream_cases.values() for fid in cs["facts"]]
        first_case = next(iter(downstream_cases.values()))
        structure.append({
            "role": "下游关联案例", "tone": "rose",
            "name": f"{first_case['name']}" + (f" 等 {len(downstream_cases)} 项案例" if len(downstream_cases) > 1 else ""),
            "entity_id": first_case["id"], "sources": len({d for cs in downstream_cases.values() for d in cs["docs"]}),
            "facts": all_c_facts, "badge": first_case["stage"], "is_ok": True,
        })
    if downstream_devices:
        all_d_facts = [fid for dv in downstream_devices.values() for fid in dv["facts"]]
        first_dev = next(iter(downstream_devices.values()))
        structure.append({
            "role": "下游搭载设备", "tone": "amber",
            "name": f"{first_dev['name']}" + (f" 等 {len(downstream_devices)} 款设备" if len(downstream_devices) > 1 else ""),
            "entity_id": first_dev["id"], "sources": len({d for dv in downstream_devices.values() for d in dv["docs"]}),
            "facts": all_d_facts, "badge": f"{len(downstream_devices)} 款设备",
        })

    for item in structure:
        item["entity_kind"] = entities.get(item["entity_id"], {}).get("kind", "")

    upstream_rels, downstream_rels, cross_rels = [], [], []
    for r in organized["relations"]:
        m = r["peer"]
        if m["id"] in peer_ids:
            continue
        if r["predicate"] in {"属于型号", "属于系列", "具有变体", "对应料号"}:
            continue
        item = {
            "peer_id": m["id"], "peer_name": m["name"], "peer_kind": m["kind"],
            "peer_brand": m.get("brand") or "", "predicate": r["predicate"], "label": r["label"],
            "facts": r["facts"], "sources": r["sources"], "conflict": bool(r["conflict"]),
            "details": r["details"], "review": r.get("review", ""),
        }
        if r["predicate"] in {"支持设备", "支持模型", "依赖软件", "发布版本", "关联版本"} or m["kind"] in {"软件", "软件版本", "模型"}:
            cross_rels.append(item)
        elif (r["outgoing"] and r["predicate"] in atlas_details.COMPONENTS | {"品牌归属"}) or (
            not r["outgoing"] and r["predicate"] in {"提供产品", "设计制造", "提供软件"}
        ):
            upstream_rels.append(item)
        else:
            downstream_rels.append(item)

    for fid, proof in platform_links.items():
        link = facts_by_id[fid]
        source = entities[link["subject"]]
        downstream_rels.append({
            "peer_id": source["id"], "peer_name": source["name"], "peer_kind": source["kind"],
            "peer_brand": source["brand"], "predicate": link["predicate"], "label": f"经{link['target_kind']}引用",
            "facts": sorted(proof), "sources": len({d for i in proof for d in facts_by_id[i]["documents"]}),
            "conflict": any(facts_by_id[i]["conflict"] for i in proof),
            "details": link["details"], "review": "",
        })

    def _clean_node(node: dict | None):
        if not node:
            return None
        return {
            "id": node["id"], "name": node["name"], "kind": node["kind"],
            "vendor": node.get("vendor", ""),
            "specs": _spec_summary_pills(_summary_specs(node["id"], idx), limit=2),
            "facts": list(dict.fromkeys(node.get("facts", []))),
            "sources": len(node.get("docs", set())),
            "interface": node.get("interface", ""),
            "quantity": node.get("quantity"),
            "compat": bool(node.get("compat")),
        }

    def downstream_rows(nodes):
        ordered = sorted(nodes.values(), key=lambda node: (bool(node.get("compat")), -len(node["facts"]), node["id"]))
        return [
            {**{k: v for k, v in node.items() if k != "docs"}, "sources": len(node["docs"])}
            for node in ordered
        ]

    return {
        "entity": {
            "id": cid, "name": ent["name"], "kind": kind, "subject_role": subject_role,
            "brand": ent.get("brand") or "", "variant": ent.get("variant") or "",
            "vendor": ent_vname, "vendor_id": ent_vid, "summary": ent.get("summary") or "",
            "followed": bool(ent.get("followed")), "updated_at": raw_profile["updated_at"],
            "own_fact_count": len(own_fact_ids), "fact_count": len(family_fact_ids),
            "verified_fact_count": verified_total, "source_count": len(doc_ids_total),
            "conflict_count": conflict_total, "comparable": raw_profile["comparable"],
            "specs": _spec_summary_pills(all_spec_rows, limit=3),
        },
        "track_a": {
            "vendor": host_vendor, "host": _clean_node(primary_host),
            "others": [_clean_node(n) for n in host_list[1:]],
            "edge_label": "兼容平台" if (primary_host and primary_host.get("compat")) else "主控搭载",
            "facts": list(dict.fromkeys(track_a_facts)),
        },
        "track_b": {
            "vendor": npu_vendor, "chip": _clean_node(primary_npu_chip), "module": _clean_node(primary_npu_mod),
            "folded_sku_count": max(0, len([v for v in dedup_variants if v["kind"] == (primary_npu_mod["kind"] if primary_npu_mod else kind)])),
            "edge_label": module_edge,
            "facts": list(dict.fromkeys(track_b_facts)),
        },
        "downstream": {
            "modules": downstream_rows(downstream_modules),
            "cases": downstream_rows(downstream_cases),
            "industries": downstream_rows(downstream_industries),
            "devices": downstream_rows(downstream_devices),
        },
        "dock": {
            "software": sorted(dock_software.values(), key=lambda x: (x["link_type"] != "direct", -len(x["facts"]), x["name"])),
            "models": sorted(dock_models.values(), key=lambda x: (-len(x["facts"]), x["name"])),
        },
        "inspector": {
            "kpi_cards": kpi_cards,
            "structure": structure,
            "relations": {"upstream": upstream_rels, "downstream": downstream_rels, "cross": cross_rels},
            "specifications": organized["specifications"],
            "variants": dedup_variants,
            "events": raw_profile["events"],
            "alternatives": raw_profile["alternatives"],
        },
    }


# ── Mode 4: Software/Versions, Model Matrix & Full Vendor Panorama ───────────


def build_ecosystem(*, evidence: str = "published", q: str = "") -> dict:
    entities, facts, vendor_alias_map, vendor_titles, classifications, v_links, latest_updated, ev_stats = _load_graph_snapshot(evidence)
    core = _build_ontology_core(entities, facts, vendor_alias_map, vendor_titles, classifications, v_links)
    idx = core["idx"]
    q_norm = q.strip().lower()

    profiles = idx["software_profiles"]
    owners = idx["sw_owner_of_version"]

    def software_name(node_id):
        name = entities[node_id]["name"]
        if node_id in owners:
            owner = entities[owners[node_id]]["name"]
            if not name.casefold().startswith(owner.casefold()):
                return f"{owner} {name}"
        return name

    # 软件卡片汇总全部版本，模型矩阵只联结同一版本的设备和模型依据。
    sw_to_chips = defaultdict(lambda: defaultdict(set))
    hardware_by_software = defaultdict(dict)
    for hardware_id, links in idx["software_links"].items():
        hardware = entities[hardware_id]
        for node_id, fact_id in links:
            sid = owners.get(node_id, node_id)
            link_facts = _software_link_facts(idx, fact_id, node_id)
            if sid in profiles:
                hardware_by_software[sid].setdefault(hardware_id, {
                    "id": hardware_id, "name": hardware["name"], "kind": hardware["kind"], "facts": set(),
                })["facts"].update(link_facts)
            for key, path_facts in core["support_chips"].get(hardware_id, {}).items():
                sw_to_chips[node_id][key].update(link_facts, path_facts)

    software_items = []
    v_sw = defaultdict(list)
    for eid, profile in profiles.items():
        e = entities[eid]
        vendor_id = core["vendor_id_by_key"].get(_canon_vendor_key(profile["vendor"], vendor_alias_map))
        vendor_name = _vendor_display(profile["vendor"], vendor_alias_map, vendor_titles)
        ver_ids = profile["versions"].keys()
        ver_list = [
            {"id": vid, "name": entities[vid]["name"], "relations": links, "fact_count": len(idx["facts"][vid])}
            for vid, links in profile["versions"].items()
        ]
        ver_list.sort(key=lambda x: (-x["fact_count"], x["name"]))

        supp_hw = hardware_by_software[eid]
        supp_models, dep_on, dep_by = {}, {}, {}
        for node_id in (eid, *ver_ids):
            for f in idx["by_subj"][node_id]:
                if f["predicate"] != "支持模型":
                    continue
                target = f["object"]
                task = classifications.get(target, ("", ""))[0]
                supp_models.setdefault(target, {
                    "id": target, "name": entities[target]["name"], "task": "" if task == "待分类" else task, "facts": set(),
                })["facts"].update(_software_link_facts(idx, f["id"], node_id))
            for other, outgoing, link_facts in _software_dependencies(idx, node_id):
                dependencies = dep_on if outgoing else dep_by
                dependencies.setdefault(other, {
                    "id": other, "name": entities[other]["name"], "facts": set(),
                })["facts"].update(link_facts)

        eco = core["sw_ecosystems"][eid]
        cat = classifications.get(eid, ("待分类", ""))[0]

        # 厂商卡片使用完整的提供关系，不能因搜索条件只匹配厂商而丢掉软件。
        provided = defaultdict(set)
        for provider, nodes in profile["providers"].items():
            provided[_canon_vendor_key(entities[provider]["name"], vendor_alias_map)].update(nodes)
        if e["brand"] and not any(eid in nodes for nodes in provided.values()):
            provided[_canon_vendor_key(e["brand"], vendor_alias_map)].add(eid)
        for key, nodes in provided.items():
            v_sw[key].append({
                "id": eid, "name": e["name"], "category": cat,
                "version_count": len(ver_list) if eid in nodes else len(nodes),
            })

        if q_norm and not (
            q_norm in e["name"].lower() or q_norm in eco.lower() or q_norm in cat.lower()
            or any(q_norm in software_name(vid).lower() for vid in ver_ids)
            or any(q_norm in entities[provider]["name"].lower() for provider in profile["providers"])
            or any(q_norm in h["name"].lower() for h in supp_hw.values())
            or any(q_norm in m["name"].lower() for m in supp_models.values())
        ):
            continue

        for relations in (supp_hw, supp_models, dep_on, dep_by):
            for item in relations.values():
                item["facts"] = sorted(item["facts"])
        total_facts = set().union(*(idx["facts"][i] for i in [eid, *ver_ids]))
        total_docs = set().union(*(idx["docs"][i] for i in [eid, *ver_ids]))
        software_items.append({
            "id": eid, "name": e["name"], "category": cat, "vendor": vendor_name, "vendor_id": vendor_id,
            "ecosystem": eco, "version_count": len(ver_list), "versions": ver_list,
            "supported_hardware": sorted(supp_hw.values(), key=lambda x: -len(x["facts"])),
            "supported_models": sorted(supp_models.values(), key=lambda x: -len(x["facts"])),
            "depends_on": sorted(dep_on.values(), key=lambda x: x["name"]),
            "depended_by": sorted(dep_by.values(), key=lambda x: x["name"]),
            "fact_count": len(total_facts), "own_fact_count": len(idx["facts"][eid]),
            "source_count": len(total_docs), "conflict_count": idx["conflicts"][eid],
        })
    software_items.sort(key=lambda x: (-x["fact_count"], -x["version_count"], x["name"]))

    # AI Model Matrix
    model_cells = defaultdict(lambda: defaultdict(lambda: {"via": set(), "facts": [], "direct": False}))
    model_devices = defaultdict(list)

    for eid, e in entities.items():
        if e["kind"] != "模型":
            continue
        for f in idx["by_obj"][eid]:
            if f["predicate"] != "支持模型" or f["subject"] not in entities:
                continue
            s = f["subject"]
            se = entities[s]
            if s in core["support_chips"]:
                if se["kind"] in DEVICE_KINDS:
                    model_devices[eid].append({"id": s, "name": se["name"], "facts": [f["id"]]})
                for fk, path_facts in core["support_chips"][s].items():
                    cell = model_cells[eid][fk]
                    cell["facts"].extend(sorted(path_facts))
                    if s in core["entity_to_chip_fam"]:
                        cell["direct"] = True
                    else:
                        cell["via"].add(se["name"])
                    cell["facts"].append(f["id"])
            elif se["kind"] in {"软件", "软件版本"}:
                sw_name = software_name(s)
                for fk, hw_facts in sw_to_chips[s].items():
                    cell = model_cells[eid][fk]
                    cell["via"].add(sw_name)
                    cell["facts"].append(f["id"])
                    cell["facts"].extend(sorted(hw_facts))

    model_rows = []
    chip_model_counts = Counter()
    for eid, e in entities.items():
        if e["kind"] != "模型":
            continue
        task_label = classifications.get(eid, ("待分类", ""))[0]
        cells = model_cells[eid]
        if q_norm and not (
            q_norm in e["name"].lower() or q_norm in task_label.lower()
            or any(q_norm in via.lower() for cell in cells.values() for via in cell["via"])
        ):
            continue
        support = {
            key: {"direct": cell["direct"], "via": sorted(cell["via"]), "facts": list(dict.fromkeys(cell["facts"]))}
            for key, cell in cells.items()
        }
        chip_model_counts.update(support.keys())
        model_rows.append({
            "id": eid, "name": e["name"], "task": task_label, "support": support,
            "chip_count": len(support), "devices": model_devices[eid],
            "fact_count": len(idx["facts"][eid]), "source_count": len(idx["docs"][eid]),
        })
    model_rows.sort(key=lambda x: (-x["chip_count"], -x["fact_count"], x["name"]))
    chip_columns = [
        {"key": key, "id": core["chip_families"][key]["id"], "name": core["chip_families"][key]["name"],
         "vendor": core["chip_families"][key]["vendor"], "model_count": count}
        for key, count in chip_model_counts.items()
    ]
    chip_columns.sort(key=lambda c: (-c["model_count"], c["name"]))

    # Full Vendor Panorama
    vendor_groups = defaultdict(list)
    for eid, e in entities.items():
        if e["kind"] != "厂商":
            continue
        vendor_groups[_canon_vendor_key(e["normalized_name"], vendor_alias_map)].append(eid)

    v_chips, v_mods, v_devs, v_cases = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for cf in core["chip_families"].values():
        if cf["vk"]:
            fact_ids = set().union(*(idx["facts"][v["id"]] for v in cf["variants"]))
            v_chips[cf["vk"]].append({"id": cf["id"], "name": cf["name"], "role_cls": cf["role_cls"], "fact_count": len(fact_ids)})
    # 厂商清单只能使用有厂商依据的成员，即使地图上的代表型号另有选择。
    for groups, inventory in ((core["modules_by_key"], v_mods), (core["devices_by_key"], v_devs)):
        for group in groups.values():
            for eid in group["member_ids"]:
                vk = core["entity_vendor"](eid)[2]
                if not vk:
                    continue
                entity = entities[eid]
                item = {"id": eid, "name": entity["name"], "kind": entity["kind"]}
                if entity["kind"] in DEVICE_KINDS:
                    item["unlinked"] = not core["paths_by_product"][eid]
                inventory[vk].append(item)
                break
    for cs in core["cases_out"].values():
        for vid in cs["vendor_ids"]:
            if vid in entities:
                v_cases[_canon_vendor_key(entities[vid]["normalized_name"], vendor_alias_map)].append({"id": cs["id"], "name": cs["name"], "stage": cs["stage"], "industry_name": cs["industry_name"]})

    vendor_cards = []
    for vk, vids in vendor_groups.items():
        vids.sort(key=lambda i: (-len(idx["facts"][i]), i))
        primary_id = vids[0]
        display_name = _vendor_display(entities[primary_id]["name"], vendor_alias_map, vendor_titles)

        roles = set().union(*(idx["vendor_roles"][i] for i in vids))
        partners = []
        for i in vids:
            for f in idx["by_subj"][i] + idx["by_obj"][i]:
                if f["predicate"] in {"联合开发", "分销代理"}:
                    other = f["object"] if f["subject"] == i else f["subject"]
                    if other in entities:
                        partners.append({"id": other, "name": entities[other]["name"], "predicate": f["predicate"], "facts": [f["id"]]})

        chips_l, mods_l, devs_l, sw_l = v_chips[vk], v_mods[vk], v_devs[vk], v_sw[vk]
        cases_l = list({c["id"]: c for c in v_cases[vk]}.values())

        if "加速器厂商" in roles or "主控芯片厂商" in roles or chips_l:
            tier = "芯片与加速器原厂"
        elif "模组厂商" in roles or "主板厂商" in roles or "核心板厂商" in roles or mods_l:
            tier = "模组与板卡厂商"
        elif "整机厂商" in roles or "OEM" in roles or "ODM" in roles or devs_l:
            tier = "整机与系统厂商"
        elif cases_l or partners or roles:
            tier = "应用与生态合作方"
        else:
            tier = "待补充追踪厂商"

        if q_norm and not (
            q_norm in display_name.lower() or any(q_norm in entities[i]["name"].lower() for i in vids)
            or q_norm in tier.lower() or any(q_norm in c["name"].lower() for c in cases_l)
        ):
            continue

        vendor_cards.append({
            "key": vk, "id": primary_id, "ids": vids, "name": display_name,
            "roles": sorted(roles), "tier": tier, "review_candidates": [],
            "chips": chips_l, "modules": mods_l, "devices": devs_l, "software": sw_l, "cases": cases_l,
            "partners": partners, "fact_count": len(set().union(*(idx["facts"][i] for i in vids))),
            "followed": any(bool(entities[i]["followed"]) for i in vids),
            "footprint": len(chips_l) * 4 + len(mods_l) * 3 + len(devs_l) * 2 + len(sw_l) + len(cases_l) * 2,
        })
    vendor_cards.sort(key=lambda x: (-x["footprint"], -x["fact_count"], x["name"]))

    # 证据口径决定哪些档案可见。搜索命中其中一家时，保留整组待复核关系。
    visible = {i: card for card in vendor_cards for i in card["ids"]}
    pending = defaultdict(list)
    for case in atlas_catalog.cases():
        if case["issue"] != atlas_catalog.VENDOR_REVIEW or case["decision"] != "open":
            continue
        owner, other = case["node"]["entity_id"], case["other"]["entity_id"]
        if owner in entities and other in entities:
            pending[owner].append(other)
    unmerged_vendor_dups = []
    for owner, others in pending.items():
        ids = [owner, *others]
        if not any(i in visible for i in ids):
            continue
        rows = [{"id": i, "name": entities[i]["name"], "facts": len(idx["facts"][i])} for i in ids]
        unmerged_vendor_dups.append({"entities": rows})
        for i in ids:
            if i in visible:
                visible[i]["review_candidates"] = [r for r in rows if r["id"] != i]

    def matching_gaps(records, fields):
        return [row for row in records if not q_norm or any(q_norm in row[key].lower() for key in fields)]

    cases = matching_gaps(core["unlinked_cases"], ("name", "stage", "industry_name", "reason"))
    devices = matching_gaps(core["unlinked_devices"], ("name", "kind", "vendor", "reason"))
    active_version_count = sum(item["version_count"] for item in software_items)
    eco_counts, cat_counts = defaultdict(int), defaultdict(int)
    for sw in software_items:
        eco_counts[sw["ecosystem"]] += 1
        cat_counts[sw["category"]] += 1

    return {
        "kpis": {
            "software_count": len(software_items), "version_count": active_version_count,
            "model_count": len(model_rows), "vendor_count": len(vendor_cards),
            "raw_vendor_records": sum(len(v["ids"]) for v in vendor_cards),
            "unlinked_case_count": len(cases),
            "unlinked_device_count": len(devices),
            "duplicate_vendor_groups": len(unmerged_vendor_dups), "updated_at": latest_updated,
        },
        "software": {
            "items": software_items,
            "ecosystems": [{"name": k, "count": v} for k, v in sorted(eco_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
            "categories": [{"name": k, "count": v} for k, v in sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
        },
        "models": {"chip_columns": chip_columns, "rows": model_rows},
        "vendors": {"items": vendor_cards},
        "gaps": {
            "unlinked_cases": cases,
            "unlinked_devices": devices,
            "unmerged_vendors": unmerged_vendor_dups,
            "evidence_stats": ev_stats,
        },
    }
