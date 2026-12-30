from collections import Counter, defaultdict
import re

from fastapi import HTTPException

from . import atlas, atlas_catalog, atlas_details, atlas_queries, db, station

TOPOLOGY_KINDS = atlas.PRODUCTS | {"部署方案", "产品型号", "产品系列"}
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
GENAI_TASKS = {"语言模型", "多模态推理", "语音处理"}
PERIPHERAL_DUTY_RE = re.compile(r"(?i)(?:wi-?fi|bluetooth|无线|蓝牙|ethernet|\bphy\b|网卡|无线模块)")
ISA_X86_RE = re.compile(r"(?i)\b(?:x86(?:_64|-64)?|x64|amd64|ia-?32)\b")
ISA_ARM_RE = re.compile(r"(?i)\b(?:arm(?:v\d|64)?|aarch64|cortex-[amr]\d+)\b")
ISA_RISCV_RE = re.compile(r"(?i)\brisc-?v\b")
PART_NUMBER_PATTERN = re.compile(r"^[A-Z]{2,4}\d{3,}[A-Z0-9-]*$")
GENERIC_OS_NAMES = {"linux", "windows", "ubuntu", "debian", "raspberry pi os", "android", "yocto", "macos"}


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
    low = re.sub(r"[^a-z0-9\u4e00-\u9fff+]+", " ", low).strip()
    return low


def _module_bucket(kind: str, name: str) -> str:
    low = name.lower()
    if kind == "加速卡" or ("pcie" in low and kind == "加速模组" and "m.2" not in low):
        return "pcie"
    if kind == "扩展板" or "hat" in low:
        return "hat"
    if kind in {"核心板", "主板", "载板"} or "som" in low:
        return "som"
    return "m2" if re.search(r"\bm\.2\b", low) else "other"


def _device_bucket(kind: str, name: str, terminal_types: set[str], industries: set[str], integration_type: str) -> str:
    """Classify devices purely from DB terminal_types / entity kind / universal category nouns (zero product names)."""
    if integration_type == "兼容验证":
        return "compat"
    if kind == "部署方案":
        return "scheme"
    if kind in {"开发套件", "单板计算机", "主板", "载板"}:
        return "kit"
    low = name.lower()
    if "机器人" in terminal_types or "机器人" in industries or any(w in low for w in ("robot", "机器人")):
        return "robot"
    if (
        terminal_types & {"边缘服务器", "工作站"}
        or any(w in low for w in ("server", "workstation", "服务器", "工作站"))
    ):
        return "server"
    if (
        terminal_types & {"NVR", "网络摄像机", "车载域控"}
        or industries & {"视频安防", "汽车电子"}
        or any(w in low for w in ("nvr", "camera", "摄像机"))
    ):
        return "vision"
    if terminal_types & {"工业计算机", "AI Box"} or any(w in low for w in ("industrial", "ai box", "ipc", "工控")):
        return "ipc"
    if any(w in low for w in ("kit", "starter", "套件")):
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


def _spec_summary_pills(spec_rows: list[dict], limit: int = 3) -> list[str]:
    buckets = {}
    for row in spec_rows:
        field = atlas.metric(row.get("field", ""))
        val = re.sub(r"(?i)(\d)\s*tops\b", r"\1 TOPS", (row.get("value") or "").strip())
        if not val or len(val) > 48 or val in {"支持", "不支持", "是", "否", "无", "有", "N/A", "-"}:
            continue
        cond = row.get("conditions") or {}
        if any(k in str(cond) for k in ("外接", "搭配", "模组")) and field == "AI 算力":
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


def _summary_specs(sections, kind, accelerator_names):
    # 规格表由 display_facts 按角色和条件分组。外接设备的算力保留在表中，不计入主板自身指标。
    names = {name.casefold() for name in accelerator_names if len(name) >= 3}
    rows = []
    for section in sections:
        for row in section["rows"]:
            if "field" not in row:
                continue
            if kind == "单板计算机" and atlas.metric(row["field"]) == "AI 算力":
                conditions = station.encode(row.get("conditions", {})).casefold()
                if any(token in conditions for token in ("模组", "hat", "外接", "搭配", "扩展", "加速卡", *names)):
                    continue
            rows.append(row)
    return rows


def _host_arch_from_specs(host_chip_ids: list[int], specs_by_ent: dict[int, list[dict]], entities: dict[int, dict]) -> str:
    """Detect standardized ISA (x86 / ARM / RISC-V) strictly from DB specs & entity texts (zero model hardcoding)."""
    corpus_parts = []
    for eid in host_chip_ids:
        for row in specs_by_ent.get(eid, []):
            corpus_parts.append(f"{row.get('field', '')} {row.get('value', '')}")
        if eid in entities:
            corpus_parts.append(entities[eid].get("summary", ""))
    corpus = " ".join(corpus_parts)
    if not corpus.strip():
        return ""
    if ISA_X86_RE.search(corpus):
        return "x86"
    if ISA_ARM_RE.search(corpus):
        return "ARM"
    if ISA_RISCV_RE.search(corpus):
        return "RISC-V"
    return ""


# ── Core Dataset Loader (100% Dynamic DB Aliases & Original Brand Casing) ────


def _load_graph_snapshot(evidence: str = "published"):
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
                       f.target, f.target_kind, f.manual, f.updated_at,
                       json_group_array(DISTINCT ev.grade) grades,
                       json_group_array(DISTINCT ev.document_id) documents,
                       (EXISTS(SELECT 1 FROM active_conflicts ac WHERE ac.fact=f.id)
                        OR EXISTS(SELECT 1 FROM spec_group_members gm JOIN spec_groups g ON g.key=gm.group_key
                                  WHERE gm.fact_id=f.id AND g.conflict)) conflict
                FROM current_facts f
                LEFT JOIN live_evidence ev ON ev.fact_id=f.id
                GROUP BY f.id
                ORDER BY f.id
            """).fetchall()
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
        f["is_verified"] = bool(f["manual"]) or bool(set(f["grades"]) & VERIFIED_GRADES)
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
    classifications = atlas_catalog.classifications(allowed)
    prod_nodes = {i: row for i, row in entities.items() if row["kind"] in TOPOLOGY_KINDS}
    v_links = atlas_catalog.variant_links(prod_nodes, vendor_alias_map)
    if allowed is not None:
        v_links = {pair: link for pair, link in v_links.items() if allowed.issuperset(link[1])}
    return entities, facts, vendor_alias_map, vendor_titles, classifications, v_links, latest_updated, stats


def _index_facts(entities, facts):
    version_owners = defaultdict(set)
    idx = {
        "by_subj": defaultdict(list),
        "by_obj": defaultdict(list),
        "specs": defaultdict(list),
        "docs": defaultdict(set),
        "facts": defaultdict(set),
        "verified_facts": defaultdict(set),
        "conflicts": defaultdict(int),
        "vendor_roles": defaultdict(set),
        "vendor_by_product": {},
        "chip_archs": defaultdict(set),
        "chip_mounted_kinds": defaultdict(set),
        "chip_edge_roles": defaultdict(set),
        "tasks": defaultdict(set),
        "direct_software": defaultdict(set),
        "software": defaultdict(set),
        "models": defaultdict(set),
        "stages": defaultdict(set),
        "terminals": defaultdict(set),
        "industries": defaultdict(set),
        "model_parent": {},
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
        elif p == "提供产品":
            idx["vendor_by_product"].setdefault(o, s)
        elif p == "设计制造":
            idx["vendor_by_product"][o] = s
        elif p == "品牌归属":
            idx["vendor_by_product"][s] = o
        elif p == "采用架构":
            idx["chip_archs"][s].add(f["target"])
        elif p == "搭载芯片" or (p == "包含组件" and f["target_kind"] == "芯片"):
            idx["chip_mounted_kinds"][o].add(f["source_kind"])
            if f["details"].get("role"):
                idx["chip_edge_roles"][o].add(f["details"]["role"])
        elif p == "执行任务":
            idx["tasks"][s].add(f["target"])
        elif p == "商业进展":
            idx["stages"][s].add(f["target"])
        elif p == "设备类型":
            idx["terminals"][s].add(f["target"])
        elif p in {"所属行业", "应用于"}:
            idx["industries"][s].add(f["target"])
        elif p == "属于型号":
            idx["model_parent"][s] = o
        elif p == "属于系列":
            idx["series_parent"][s].add(o)
        elif p in station.VERSION_RELATIONS:
            version_owners[o].add(s)
    idx["sw_owner_of_version"] = {vid: next(iter(owners)) for vid, owners in version_owners.items() if len(owners) == 1}
    return idx


def _attach_software_and_models(entities, facts, idx, classifications):
    for f in facts:
        s, o, p = f["subject"], f["object"], f["predicate"]
        if s not in entities or o not in entities:
            continue
        if p == "支持设备":
            sw_id = idx["sw_owner_of_version"].get(s, s) if entities[s]["kind"] == "软件版本" else s
            if sw_id in entities and entities[sw_id]["kind"] == "软件":
                sw_name = entities[sw_id]["name"]
                idx["direct_software"][o].add(sw_name)
                idx["software"][o].add(sw_name)
                idx["tasks"][o].update(idx["tasks"][sw_id])
        elif p == "依赖软件":
            sw_id = idx["sw_owner_of_version"].get(o, o) if entities[o]["kind"] == "软件版本" else o
            if sw_id in entities and entities[sw_id]["kind"] == "软件":
                sw_name = entities[sw_id]["name"]
                idx["direct_software"][s].add(sw_name)
                idx["software"][s].add(sw_name)
        elif p == "支持模型":
            m_name = entities[o]["name"]
            m_task = classifications.get(o, ("", ""))[0]
            idx["models"][s].add(m_name)
            if m_task and m_task != "待分类":
                idx["tasks"][s].add(m_task)
            if entities[s]["kind"] in {"软件", "软件版本"}:
                for sf in idx["by_subj"][s]:
                    if sf["predicate"] == "支持设备":
                        idx["models"][sf["object"]].add(m_name)
                        if m_task and m_task != "待分类":
                            idx["tasks"][sf["object"]].add(m_task)


def _propagate_software_ecosystems(entities, idx, vendor_alias_map, vendor_titles, classifications, entity_to_chip_fam, chip_families, entity_to_mod_key, modules_by_key) -> dict[int, str]:
    """Infer software vendor ecosystem strictly by graph propagation (zero hardcoded SDK prefixes)."""
    direct_owner = {}
    sw_ids = [eid for eid, e in entities.items() if e["kind"] == "软件"]

    # Pass 1: explicit 提供软件 edge or entity.brand
    for sid in sw_ids:
        for f in idx["by_obj"][sid]:
            if f["predicate"] == "提供软件" and f["subject"] in entities:
                direct_owner[sid] = _vendor_display(entities[f["subject"]]["name"], vendor_alias_map, vendor_titles)
                break
        if sid not in direct_owner and entities[sid]["brand"]:
            direct_owner[sid] = _vendor_display(entities[sid]["brand"], vendor_alias_map, vendor_titles)

    # Pass 2: unique hardware vendor from 支持设备 or incoming hardware 依赖软件 (including via versions)
    sw_versions = defaultdict(list)
    for vid, owner in idx["sw_owner_of_version"].items():
        sw_versions[owner].append(vid)

    hw_kinds = TOPOLOGY_KINDS
    for sid in sw_ids:
        if sid in direct_owner:
            continue
        accel_vendors = set()
        hw_vendors = set()
        for node_id in [sid, *sw_versions[sid]]:
            linked_hw = [
                f["object"] for f in idx["by_subj"][node_id]
                if f["predicate"] == "支持设备" and f["object"] in entities
            ] + [
                f["subject"] for f in idx["by_obj"][node_id]
                if f["predicate"] == "依赖软件" and f["subject"] in entities and entities[f["subject"]]["kind"] in hw_kinds
            ]
            for o in linked_hw:
                if o in entity_to_chip_fam:
                    cf = chip_families[entity_to_chip_fam[o]]
                    if cf["vendor"]:
                        hw_vendors.add(cf["vendor"])
                        if cf["role_cls"] in {"discrete", "edge_soc"}:
                            accel_vendors.add(cf["vendor"])
                elif o in entity_to_mod_key:
                    mod = modules_by_key[entity_to_mod_key[o]]
                    if mod["vendor"]:
                        hw_vendors.add(mod["vendor"])
                    for ck in mod["accel_chip_keys"]:
                        if ck in chip_families and chip_families[ck]["vendor"]:
                            accel_vendors.add(chip_families[ck]["vendor"])
                elif entities[o]["brand"]:
                    hw_vendors.add(_vendor_display(entities[o]["brand"], vendor_alias_map, vendor_titles))
        if len(accel_vendors) == 1:
            direct_owner[sid] = next(iter(accel_vendors))
        elif len(hw_vendors) == 1:
            direct_owner[sid] = next(iter(hw_vendors))

    # Pass 3: 2-hop dependency graph propagation (excluding generic OS / system dependencies)
    adj = defaultdict(set)
    for sid in sw_ids:
        for node_id in [sid, *sw_versions[sid]]:
            for f in idx["by_subj"][node_id] + idx["by_obj"][node_id]:
                if f["predicate"] not in {"依赖软件", "套件组件"}:
                    continue
                other = f["object"] if f["subject"] == node_id else f["subject"]
                if other in entities:
                    o_sw = idx["sw_owner_of_version"].get(other, other) if entities[other]["kind"] == "软件版本" else other
                    if o_sw in entities and entities[o_sw]["kind"] == "软件" and o_sw != sid:
                        adj[sid].add(o_sw)
                        adj[o_sw].add(sid)

    eco = dict(direct_owner)
    for _ in range(2):
        updates = {}
        for sid in sw_ids:
            if sid in eco:
                continue
            cat = classifications.get(sid, ("", ""))[0]
            if cat == "系统依赖" or entities[sid]["name"].lower() in GENERIC_OS_NAMES:
                continue
            nbr_ecos = {eco[n] for n in adj[sid] if n in eco}
            if len(nbr_ecos) == 1:
                updates[sid] = next(iter(nbr_ecos))
        if not updates:
            break
        eco.update(updates)

    return {sid: eco.get(sid, "通用与第三方") for sid in sw_ids}


def _build_ontology_core(entities, facts, vendor_alias_map, vendor_titles, classifications, v_links):
    idx = _index_facts(entities, facts)
    _attach_software_and_models(entities, facts, idx, classifications)

    vendor_roles_by_key = defaultdict(set)
    vendor_id_by_key = {}
    for eid, e in entities.items():
        if e["kind"] == "厂商":
            vk = _canon_vendor_key(e["normalized_name"], vendor_alias_map)
            vendor_roles_by_key[vk].update(idx["vendor_roles"][eid])
            if vk not in vendor_id_by_key or len(idx["facts"][eid]) > len(idx["facts"][vendor_id_by_key[vk]]):
                vendor_id_by_key[vk] = eid

    def _entity_vendor(eid: int) -> tuple[int | None, str, str]:
        """Resolve vendor purely from DB relations & entity.brand (zero prefix guessing)."""
        e = entities[eid]
        vid = idx["vendor_by_product"].get(eid)
        if vid and vid in entities:
            vk = _canon_vendor_key(entities[vid]["normalized_name"], vendor_alias_map)
            return vendor_id_by_key.get(vk, vid), _vendor_display(entities[vid]["name"], vendor_alias_map, vendor_titles), vk
        if e["brand"]:
            vk = _canon_vendor_key(e["brand"], vendor_alias_map)
            return vendor_id_by_key.get(vk), _vendor_display(e["brand"], vendor_alias_map, vendor_titles), vk
        return None, "", ""

    # ── 1. Ontology & Topology Chip Family Normalization ─────────────────────
    chip_meta = {}
    for eid, e in entities.items():
        if e["kind"] != "芯片":
            continue
        vid, v_name, vk = _entity_vendor(eid)
        # Inherit vendor from explicit 属于型号 / 属于系列 parent if chip itself lacks brand
        if not vk:
            parents = [p for p in ([idx["model_parent"].get(eid)] + sorted(idx["series_parent"][eid])) if p and p in entities]
            for pid in parents:
                pvid, pvname, pvk = _entity_vendor(pid)
                if pvk:
                    vid, v_name, vk = pvid, pvname, pvk
                    break
        explicit_class = classifications.get(eid, ("待分类", ""))[0]
        spec_text = " ".join(f"{r.get('field','')} {r.get('value','')}" for r in idx["specs"][eid])
        role_cls = _classify_chip(
            explicit_class, vendor_roles_by_key[vk], idx["chip_archs"][eid],
            idx["chip_mounted_kinds"][eid], idx["chip_edge_roles"][eid], spec_text,
        )
        if role_cls == "peripheral":
            continue
        tok = _chip_norm_token(e["name"], vk, v_name)
        chip_meta[eid] = {
            "id": eid, "name": e["name"], "vendor": v_name, "vendor_id": vid, "vk": vk,
            "role_cls": role_cls, "tok": tok, "stem": _chip_stem_without_grade(tok),
        }

    chip_uf = _UnionFind()
    for cid in chip_meta:
        chip_uf.find(cid)

    by_model_parent = defaultdict(list)
    for cid in chip_meta:
        mp = idx["model_parent"].get(cid)
        if mp:
            by_model_parent[mp].append(cid)
    for members in by_model_parent.values():
        for other in members[1:]:
            chip_uf.union(members[0], other)

    by_vk_tok = defaultdict(list)
    for cid, m in chip_meta.items():
        by_vk_tok[(m["vk"], m["tok"])].append(cid)
    for members in by_vk_tok.values():
        for other in members[1:]:
            chip_uf.union(members[0], other)

    # Fold single-letter grade bins within the same vendor (e.g. X-8L -> X-8)
    by_vk_stem = defaultdict(list)
    for cid, m in chip_meta.items():
        if m["vk"]:
            by_vk_stem[(m["vk"], m["stem"])].append(cid)
    for (_, stem), members in by_vk_stem.items():
        if len(members) > 1:
            has_base = any(chip_meta[c]["tok"] == stem for c in members)
            if has_base or len({chip_meta[c]["tok"] for c in members}) >= 2:
                for other in members[1:]:
                    chip_uf.union(members[0], other)

    chip_groups = defaultdict(list)
    for cid in chip_meta:
        chip_groups[chip_uf.find(cid)].append(cid)

    chip_families = {}
    entity_to_chip_fam = {}

    for _, member_ids in chip_groups.items():
        member_ids.sort(key=lambda i: (bool(entities[i]["variant"]), -len(idx["facts"][i]), len(entities[i]["name"]), i))
        primary_id = member_ids[0]
        vk = next((chip_meta[i]["vk"] for i in member_ids if chip_meta[i]["vk"]), "")
        v_name = next((chip_meta[i]["vendor"] for i in member_ids if chip_meta[i]["vendor"]), "")
        vid = next((chip_meta[i]["vendor_id"] for i in member_ids if chip_meta[i]["vendor_id"]), None)
        explicit_roles = {
            CHIP_ROLE_FROM_CLASS[classifications[i][0]]
            for i in member_ids
            if i in classifications and classifications[i][0] in CHIP_ROLE_FROM_CLASS
        }
        roles = explicit_roles or {chip_meta[i]["role_cls"] for i in member_ids}
        role_cls = "discrete" if "discrete" in roles else ("edge_soc" if "edge_soc" in roles else ("host" if "host" in roles else "unclassified"))

        stems = sorted({chip_meta[i]["stem"] for i in member_ids}, key=len)
        base_stem = stems[0]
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
            "specs": [r for i in member_ids for r in idx["specs"][i]],
            "fact_ids": set().union(*(idx["facts"][i] for i in member_ids)),
            "verified_fact_ids": set().union(*(idx["verified_facts"][i] for i in member_ids)),
            "doc_ids": set().union(*(idx["docs"][i] for i in member_ids)),
            "direct_software": set().union(*(idx["direct_software"][i] for i in member_ids)),
            "software": set().union(*(idx["software"][i] for i in member_ids)),
            "tasks": set().union(*(idx["tasks"][i] for i in member_ids)),
            "models": set().union(*(idx["models"][i] for i in member_ids)),
            "industries": set().union(*(idx["industries"][i] for i in member_ids)),
            "followed": any(bool(entities[i]["followed"]) for i in member_ids),
            "is_series_platform": False,
        }
        chip_families[fam_key] = fam
        for i in member_ids:
            entity_to_chip_fam[i] = fam_key

    # 型号和系列只通过已有关系关联到芯片。
    series_chip_fams = defaultdict(set)
    for cid, fk in list(entity_to_chip_fam.items()):
        mp = idx["model_parent"].get(cid)
        if mp and mp not in entity_to_chip_fam and mp in entities and entities[mp]["kind"] == "产品型号":
            entity_to_chip_fam[mp] = fk
            fam = chip_families[fk]
            fam["variants"].append({"id": mp, "name": entities[mp]["name"], "kind": entities[mp]["kind"], "variant": entities[mp]["variant"]})
            fam["direct_software"].update(idx["direct_software"][mp])
            fam["software"].update(idx["software"][mp])
            fam["tasks"].update(idx["tasks"][mp])
            fam["models"].update(idx["models"][mp])
            fam["fact_ids"].update(idx["facts"][mp])
            fam["verified_fact_ids"].update(idx["verified_facts"][mp])
            fam["doc_ids"].update(idx["docs"][mp])
        for sp in idx["series_parent"][cid]:
            series_chip_fams[sp].add(fk)

    for eid, e in entities.items():
        if e["kind"] != "产品系列" or eid in entity_to_chip_fam:
            continue
        series_cat = classifications.get(eid, ("待分类", ""))[0]
        if series_cat in {"模组与板卡系列", "整机与设备系列", "软件系列"}:
            continue
        linked_fams = series_chip_fams.get(eid, set())
        if len(linked_fams) == 1:
            fk = next(iter(linked_fams))
            entity_to_chip_fam[eid] = fk
            fam = chip_families[fk]
            fam["variants"].append({"id": eid, "name": e["name"], "kind": e["kind"], "variant": e["variant"]})
            fam["direct_software"].update(idx["direct_software"][eid])
            fam["software"].update(idx["software"][eid])
            fam["tasks"].update(idx["tasks"][eid])
            fam["models"].update(idx["models"][eid])
            fam["fact_ids"].update(idx["facts"][eid])
            fam["verified_fact_ids"].update(idx["verified_facts"][eid])
            fam["doc_ids"].update(idx["docs"][eid])
            continue
        if len(linked_fams) > 1:
            continue

        vid, v_name, vk = _entity_vendor(eid)
        tok = _chip_norm_token(e["name"], vk, v_name)
        # 未分类系列需要有设备引用它作为平台。仅有同名档案或模组归属无法证明芯片搭载。
        if series_cat != "芯片系列":
            if any(f["predicate"] == "属于系列" and f["source_kind"] in {"整机", "开发套件", "部署方案"}
                   for f in idx["by_obj"][eid]):
                continue
            if not any(f["predicate"] == "基于平台" for f in idx["by_obj"][eid]):
                continue

        # 只有明确的系列成员才能提供品牌信息。
        if not vk:
            for f in idx["by_obj"][eid]:
                if f["predicate"] == "属于系列":
                    cvid, cvname, cvk = _entity_vendor(f["subject"])
                    if cvk:
                        vid, v_name, vk = cvid, cvname, cvk
                        break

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
            "specs": list(idx["specs"][eid]),
            "fact_ids": set(idx["facts"][eid]),
            "verified_fact_ids": set(idx["verified_facts"][eid]),
            "doc_ids": set(idx["docs"][eid]),
            "direct_software": set(idx["direct_software"][eid]),
            "software": set(idx["software"][eid]),
            "tasks": set(idx["tasks"][eid]),
            "models": set(idx["models"][eid]),
            "industries": set(idx["industries"][eid]),
            "followed": bool(e["followed"]),
            "is_series_platform": True,
        }
        entity_to_chip_fam[eid] = fam_key

    # Derive generative AI capability strictly from DB AI任务 facts (zero chip/model hardcoding!)
    for fam in chip_families.values():
        if fam["tasks"] & GENAI_TASKS:
            fam["tasks"].add("生成式 AI / LLM / VLM")

    # ── 2. Ontology-Driven Module & Board Normalization ──────────────────────
    module_kinds = {"加速模组", "加速卡", "扩展板", "核心板"}
    mod_entities = {eid: e for eid, e in entities.items() if e["kind"] in module_kinds}

    mod_accel_chips = defaultdict(set)
    mod_host_chips = defaultdict(set)

    def _add_chip_to_mod(mid: int, fk: str):
        if fk not in chip_families:
            return
        if chip_families[fk]["role_cls"] == "host":
            mod_host_chips[mid].add(fk)
        else:
            mod_accel_chips[mid].add(fk)

    for mid in mod_entities:
        for f in idx["by_subj"][mid]:
            if f["predicate"] in {"搭载芯片", "包含组件", "基于平台", "属于型号", "属于系列"} and f["object"] in entity_to_chip_fam:
                _add_chip_to_mod(mid, entity_to_chip_fam[f["object"]])
        if mid in idx["model_parent"] and idx["model_parent"][mid] in entity_to_chip_fam:
            _add_chip_to_mod(mid, entity_to_chip_fam[idx["model_parent"][mid]])
        for sp in idx["series_parent"][mid]:
            if sp in entity_to_chip_fam:
                _add_chip_to_mod(mid, entity_to_chip_fam[sp])

    mod_uf = _UnionFind()
    for mid in mod_entities:
        mod_uf.find(mid)

    for (a, b), (pred, _, _) in v_links.items():
        if a in mod_entities and b in mod_entities and pred in {"具有变体", "对应料号", "属于型号"}:
            if mod_entities[a]["kind"] == mod_entities[b]["kind"]:
                mod_uf.union(a, b)

    by_mkey = defaultdict(list)
    for mid, e in mod_entities.items():
        _, _, vk = _entity_vendor(mid)
        chips = frozenset(mod_accel_chips[mid] | mod_host_chips[mid])
        by_mkey[(vk, e["kind"], e["normalized_name"], chips)].append(mid)
    for members in by_mkey.values():
        for other in members[1:]:
            mod_uf.union(members[0], other)

    mod_pre_groups = defaultdict(list)
    for mid in mod_entities:
        mod_pre_groups[mod_uf.find(mid)].append(mid)

    for members in mod_pre_groups.values():
        acc = set().union(*(mod_accel_chips[m] for m in members))
        hst = set().union(*(mod_host_chips[m] for m in members))
        for m in members:
            mod_accel_chips[m].update(acc)
            mod_host_chips[m].update(hst)

    by_mod_sig = defaultdict(list)
    for mid, e in mod_entities.items():
        _, _, vk = _entity_vendor(mid)
        chips = frozenset(mod_accel_chips[mid] | mod_host_chips[mid])
        g_stem = _module_generic_stem(e["name"])
        if chips and g_stem:
            by_mod_sig[(vk, e["kind"], chips, g_stem)].append(mid)
    for members in by_mod_sig.values():
        for other in members[1:]:
            mod_uf.union(members[0], other)

    by_third_party_chip = defaultdict(list)
    for mid, e in mod_entities.items():
        _, _, vk = _entity_vendor(mid)
        chips = frozenset(mod_accel_chips[mid])
        if vk and len(chips) == 1 and e["kind"] == "加速模组":
            only_fk = next(iter(chips))
            if vk != chip_families[only_fk]["vk"]:
                g_stem = _chip_stem_without_grade(_module_generic_stem(e["name"]))
                if g_stem:
                    by_third_party_chip[(vk, e["kind"], chips, g_stem)].append(mid)
    for members in by_third_party_chip.values():
        for other in members[1:]:
            mod_uf.union(members[0], other)

    mod_final_groups = defaultdict(list)
    for mid in mod_entities:
        mod_final_groups[mod_uf.find(mid)].append(mid)

    modules_by_key = {}
    entity_to_mod_key = {}
    for _, members in mod_final_groups.items():
        acc_chips = set().union(*(mod_accel_chips[m] for m in members))
        hst_chips = set().union(*(mod_host_chips[m] for m in members))
        if not acc_chips and not hst_chips:
            continue
        members.sort(key=lambda i: (
            bool(PART_NUMBER_PATTERN.match(entities[i]["name"])),
            bool(entities[i]["variant"]),
            -len(idx["facts"][i]),
            len(entities[i]["name"]),
            i,
        ))
        primary_id = members[0]
        pe = entities[primary_id]
        vid, v_name, vk = next((_entity_vendor(i) for i in members if _entity_vendor(i)[1]), (None, "", ""))

        shared_series = set.intersection(*(idx["series_parent"][m] for m in members)) if len(members) > 1 else set()
        shared_series = {sp for sp in shared_series if sp in entities and sp not in entity_to_chip_fam}
        is_code_name = bool(PART_NUMBER_PATTERN.match(pe["name"]) or re.search(r"-\d{3,}$", pe["name"]))
        if shared_series and is_code_name:
            m_name = entities[sorted(shared_series)[0]]["name"]
        else:
            m_name = pe["name"].strip()
            if v_name and vk and acc_chips and not m_name.lower().startswith(v_name.lower()):
                cf = chip_families[sorted(acc_chips)[0]]
                tok_m = _chip_norm_token(m_name, "")
                if vk != cf["vk"] and tok_m in {cf["key"].split(":")[-1], _chip_stem_without_grade(tok_m)} and len(tok_m) <= 10:
                    m_name = f"{v_name} {m_name}"

        bucket_id = _module_bucket(pe["kind"], m_name)
        m_key = f"mod:{primary_id}"
        mod = {
            "key": m_key,
            "id": primary_id,
            "name": m_name,
            "kind": pe["kind"],
            "bucket_id": bucket_id,
            "bucket_name": MODULE_BUCKET_MAP[bucket_id][0],
            "vendor": v_name,
            "vendor_id": vid,
            "vk": vk,
            "accel_chip_keys": acc_chips,
            "host_chip_keys": hst_chips,
            "member_ids": list(members),
            "variants": [{"id": i, "name": entities[i]["name"], "kind": entities[i]["kind"], "variant": entities[i]["variant"]} for i in members],
            "specs": [r for i in members for r in idx["specs"][i]],
            "fact_ids": set().union(*(idx["facts"][i] for i in members)),
            "verified_fact_ids": set().union(*(idx["verified_facts"][i] for i in members)),
            "doc_ids": set().union(*(idx["docs"][i] for i in members)),
            "direct_software": set().union(*(idx["direct_software"][i] for i in members)),
            "software": set().union(*(idx["software"][i] for i in members)),
            "tasks": set().union(*(idx["tasks"][i] for i in members)),
            "models": set().union(*(idx["models"][i] for i in members)),
            "industries": set().union(*(idx["industries"][i] for i in members)),
            "stages": set().union(*(idx["stages"][i] for i in members)),
            "is_virtual_direct": False,
        }
        modules_by_key[m_key] = mod
        for m in members:
            entity_to_mod_key[m] = m_key
        for ck in acc_chips | hst_chips:
            if ck in chip_families:
                mod["software"].update(chip_families[ck]["software"])
                mod["tasks"].update(chip_families[ck]["tasks"])
                mod["models"].update(chip_families[ck]["models"])

    # ── 3. Ontology-Driven Device Normalization ──────────────────────────────
    device_kinds = {"整机", "开发套件", "部署方案", "单板计算机", "主板", "载板"}
    dev_entities = {eid: e for eid, e in entities.items() if e["kind"] in device_kinds}

    dev_uf = _UnionFind()
    for did in dev_entities:
        dev_uf.find(did)

    for (a, b), (pred, _, _) in v_links.items():
        if a in dev_entities and b in dev_entities and pred in {"具有变体", "对应料号", "属于型号"}:
            dev_uf.union(a, b)

    by_dev_mkey = defaultdict(list)
    for did, e in dev_entities.items():
        _, _, vk = _entity_vendor(did)
        by_dev_mkey[(vk, e["kind"], e["normalized_name"])].append(did)
    for members in by_dev_mkey.values():
        for other in members[1:]:
            dev_uf.union(members[0], other)

    systems_only = [did for did, e in dev_entities.items() if e["kind"] == "整机"]
    for base_id in systems_only:
        base_name = dev_entities[base_id]["name"].strip()
        if len(base_name) < 4:
            continue
        _, _, base_vk = _entity_vendor(base_id)
        pat = re.compile(r"^" + re.escape(base_name) + r"-[A-Z0-9]{3,}(?:-[A-Z0-9]+)?$", re.I)
        for cand_id in systems_only:
            if cand_id == base_id:
                continue
            _, _, cand_vk = _entity_vendor(cand_id)
            if not base_vk or base_vk != cand_vk:
                continue
            if pat.match(dev_entities[cand_id]["name"].strip()):
                dev_uf.union(base_id, cand_id)

    dev_groups = defaultdict(list)
    for did in dev_entities:
        dev_groups[dev_uf.find(did)].append(did)

    devices_by_key = {}
    entity_to_dev_key = {}
    unlinked_devices = []

    for _, members in dev_groups.items():
        accel_mods, host_mods, compat_mods = set(), set(), set()
        direct_accel_chips, direct_host_chips = set(), set()
        accel_chips, host_chips = set(), set()
        host_chips_display, host_chip_ids, host_boards_display = [], [], []

        for did in members:
            for f in idx["by_subj"][did]:
                p, o = f["predicate"], f["object"]
                if p in {"包含组件", "基于平台"}:
                    if o in entity_to_mod_key:
                        mk = entity_to_mod_key[o]
                        mod = modules_by_key[mk]
                        if mod["accel_chip_keys"]:
                            accel_mods.add(mk)
                            accel_chips.update(mod["accel_chip_keys"])
                        if mod["host_chip_keys"]:
                            host_mods.add(mk)
                            host_chips.update(mod["host_chip_keys"])
                            for hck in mod["host_chip_keys"]:
                                cf = chip_families[hck]
                                if cf["name"] not in host_chips_display:
                                    host_chips_display.append(cf["name"])
                                host_chip_ids.extend(cf["member_ids"])
                    elif o in entity_to_chip_fam:
                        cf = chip_families[entity_to_chip_fam[o]]
                        if cf["role_cls"] == "host":
                            direct_host_chips.add(cf["key"])
                            host_chips.add(cf["key"])
                            if cf["name"] not in host_chips_display:
                                host_chips_display.append(cf["name"])
                            host_chip_ids.extend(cf["member_ids"])
                        else:
                            direct_accel_chips.add(cf["key"])
                            accel_chips.add(cf["key"])
                    elif entities[o]["kind"] in {"单板计算机", "核心板", "主板", "载板"}:
                        if entities[o]["name"] not in host_boards_display:
                            host_boards_display.append(entities[o]["name"])
                        host_chip_ids.append(o)
                        for hf in idx["by_subj"][o]:
                            if hf["predicate"] == "搭载芯片" and hf["object"] in entity_to_chip_fam:
                                hcf = chip_families[entity_to_chip_fam[hf["object"]]]
                                if hcf["role_cls"] == "host":
                                    direct_host_chips.add(hcf["key"])
                                    host_chips.add(hcf["key"])
                                    if hcf["name"] not in host_chips_display:
                                        host_chips_display.append(hcf["name"])
                                    host_chip_ids.extend(hcf["member_ids"])
                                else:
                                    direct_accel_chips.add(hcf["key"])
                                    accel_chips.add(hcf["key"])
                elif p == "搭载芯片" and o in entity_to_chip_fam:
                    cf = chip_families[entity_to_chip_fam[o]]
                    if cf["role_cls"] == "host":
                        direct_host_chips.add(cf["key"])
                        host_chips.add(cf["key"])
                        if cf["name"] not in host_chips_display:
                            host_chips_display.append(cf["name"])
                        host_chip_ids.extend(cf["member_ids"])
                    else:
                        direct_accel_chips.add(cf["key"])
                        accel_chips.add(cf["key"])
                elif p == "兼容设备" and o in entity_to_mod_key:
                    mk = entity_to_mod_key[o]
                    compat_mods.add(mk)
                    accel_chips.update(modules_by_key[mk]["accel_chip_keys"])

        members.sort(key=lambda i: (entities[i]["kind"] != "整机", bool(entities[i]["variant"]), -len(idx["facts"][i]), i))
        primary_id = members[0]
        pe = entities[primary_id]
        vid, v_name, vk = next((_entity_vendor(i) for i in members if _entity_vendor(i)[1]), (None, "", ""))

        if not accel_chips and not host_chips:
            if pe["kind"] in {"整机", "开发套件", "部署方案"} and any(idx["facts"][i] for i in members):
                unlinked_devices.append({
                    "id": primary_id, "name": pe["name"], "kind": pe["kind"], "vendor": v_name,
                    "fact_count": len(set().union(*(idx["facts"][i] for i in members))),
                    "source_count": len(set().union(*(idx["docs"][i] for i in members))),
                    "reason": "暂缺上游芯片或模组关联边",
                })
            continue

        direct_accel_chips -= {ck for mk in accel_mods for ck in modules_by_key[mk]["accel_chip_keys"]}
        direct_host_chips -= {ck for mk in host_mods for ck in modules_by_key[mk]["host_chip_keys"]}
        compat_mods -= accel_mods | host_mods
        integrated_chips = direct_accel_chips | {ck for mk in accel_mods for ck in modules_by_key[mk]["accel_chip_keys"]}

        d_key = f"dev:{primary_id}"
        best_kind = "整机" if any(entities[m]["kind"] == "整机" for m in members) else pe["kind"]
        dev = {
            "key": d_key,
            "id": primary_id,
            "name": pe["name"].strip(),
            "kind": best_kind,
            "vendor": v_name,
            "vendor_id": vid,
            "vk": vk,
            "member_ids": list(members),
            "variants": [{"id": i, "name": entities[i]["name"], "kind": entities[i]["kind"], "variant": entities[i]["variant"]} for i in members],
            "accel_chip_keys": accel_chips,
            "integrated_chip_keys": integrated_chips,
            "host_chip_keys": host_chips,
            "accel_mod_keys": accel_mods,
            "host_mod_keys": host_mods,
            "compat_mod_keys": compat_mods,
            "direct_accel_chips": direct_accel_chips,
            "direct_host_chips": direct_host_chips,
            "host_chips": host_chips_display,
            "host_chip_ids": list(dict.fromkeys([*host_chip_ids, *members])),
            "host_boards": host_boards_display,
            "specs": [r for i in members for r in idx["specs"][i]],
            "own_fact_ids": set(idx["facts"][primary_id]),
            "fact_ids": set().union(*(idx["facts"][i] for i in members)),
            "verified_fact_ids": set().union(*(idx["verified_facts"][i] for i in members)),
            "doc_ids": set().union(*(idx["docs"][i] for i in members)),
            "conflicts": sum(idx["conflicts"][i] for i in members),
            "direct_software": set().union(*(idx["direct_software"][i] for i in members)),
            "software": set().union(*(idx["software"][i] for i in members)),
            "tasks": set().union(*(idx["tasks"][i] for i in members)),
            "models": set().union(*(idx["models"][i] for i in members)),
            "stages": set().union(*(idx["stages"][i] for i in members)),
            "terminals": set().union(*(idx["terminals"][i] for i in members)),
            "industries": set().union(*(idx["industries"][i] for i in members)),
            "case_ids": set(),
        }
        devices_by_key[d_key] = dev
        for m in members:
            entity_to_dev_key[m] = d_key

    # ── 4. Connect Cases Honestly & Compute Software Ecosystems by Graph ─────
    cases_out = {}
    unlinked_cases = []
    for eid, e in entities.items():
        if e["kind"] != "采用案例" or not idx["facts"][eid]:
            continue
        case_devs, case_mods, case_accel_chips, case_host_chips = set(), set(), set(), set()
        case_vendors, case_vendor_ids, unlinked_dev_refs = [], [], []
        case_industries = set(idx["industries"][eid])
        case_terminals = set(idx["terminals"][eid])
        case_stages = set(idx["stages"][eid])
        case_tasks = set(idx["tasks"][eid])
        cat_label = classifications.get(eid, ("", ""))[0]
        if cat_label and cat_label != "待分类":
            case_stages.add(cat_label)

        for f in idx["by_subj"][eid]:
            p, o = f["predicate"], f["object"]
            if p in {"案例设备", "采用产品", "采用方案"}:
                if o in entity_to_dev_key:
                    case_devs.add(entity_to_dev_key[o])
                elif o in entity_to_mod_key:
                    case_mods.add(entity_to_mod_key[o])
                elif o in entity_to_chip_fam:
                    fk = entity_to_chip_fam[o]
                    if chip_families[fk]["role_cls"] == "host":
                        case_host_chips.add(fk)
                    else:
                        case_accel_chips.add(fk)
                elif entities[o]["kind"] in {"整机", "开发套件", "部署方案"}:
                    unlinked_dev_refs.append(entities[o]["name"])
            elif p == "参与方" and o in entities:
                v_disp = _vendor_display(entities[o]["name"], vendor_alias_map, vendor_titles)
                if v_disp not in case_vendors:
                    case_vendors.append(v_disp)
                    case_vendor_ids.append(o)

        for dk in case_devs:
            dev = devices_by_key[dk]
            if not dev["integrated_chip_keys"] and not dev["host_chip_keys"]:
                continue
            dev["case_ids"].add(eid)
            dev["industries"].update(case_industries)
            dev["terminals"].update(case_terminals)
            dev["stages"].update(case_stages)
            dev["tasks"].update(case_tasks)
            dev["doc_ids"].update(idx["docs"][eid])
            case_mods.update(dev["accel_mod_keys"])
            case_accel_chips.update(dev["integrated_chip_keys"])
            case_host_chips.update(dev["host_chip_keys"])

        for mk in case_mods:
            case_accel_chips.update(modules_by_key[mk]["accel_chip_keys"])
            case_host_chips.update(modules_by_key[mk]["host_chip_keys"])
            modules_by_key[mk]["industries"].update(case_industries)
            modules_by_key[mk]["stages"].update(case_stages)

        explicit_inds = _explicit_industries(case_industries | case_terminals)
        ind_id = explicit_inds[0] if explicit_inds else "unclassified"
        stage_val = _best_stage(case_stages) or "待归类"

        case_record = {
            "id": eid,
            "name": e["name"],
            "industry_id": ind_id,
            "industry_name": INDUSTRY_LABEL[ind_id],
            "has_explicit_industry": bool(explicit_inds),
            "stage": stage_val,
            "device_keys": sorted(case_devs),
            "module_keys": sorted(case_mods),
            "accel_chip_keys": sorted(case_accel_chips),
            "host_chip_keys": sorted(case_host_chips),
            "vendors": case_vendors,
            "vendor_ids": case_vendor_ids,
            "tasks": sorted(case_tasks),
            "fact_count": len(idx["facts"][eid]),
            "verified_fact_count": len(idx["verified_facts"][eid]),
            "source_count": len(idx["docs"][eid]),
        }
        cases_out[eid] = case_record

        if not case_accel_chips and not case_host_chips:
            if unlinked_dev_refs:
                reason = f"关联设备 {', '.join(unlinked_dev_refs)} 暂缺上游芯片边"
            elif case_devs:
                reason = "关联设备仅有兼容清单，未确认搭载芯片"
            elif case_vendors:
                reason = f"仅关联参与方 {', '.join(case_vendors)}，暂缺具体芯片/设备边"
            else:
                reason = "暂缺上游产品关联边"
            unlinked_cases.append({**case_record, "reason": reason})

    sw_ecosystems = _propagate_software_ecosystems(
        entities, idx, vendor_alias_map, vendor_titles, classifications,
        entity_to_chip_fam, chip_families, entity_to_mod_key, modules_by_key,
    )
    unlinked_devices.sort(key=lambda d: (-d["fact_count"], d["name"]))
    unlinked_cases.sort(key=lambda c: (-c["fact_count"], c["name"]))

    return {
        "idx": idx,
        "vendor_roles_by_key": vendor_roles_by_key,
        "vendor_id_by_key": vendor_id_by_key,
        "entity_vendor": _entity_vendor,
        "chip_families": chip_families,
        "entity_to_chip_fam": entity_to_chip_fam,
        "modules_by_key": modules_by_key,
        "entity_to_mod_key": entity_to_mod_key,
        "devices_by_key": devices_by_key,
        "entity_to_dev_key": entity_to_dev_key,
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
    software: str = "",
    stage: str = "",
    host: str = "",
    q: str = "",
) -> dict:
    entities, facts, vendor_alias_map, vendor_titles, classifications, v_links, latest_updated, ev_stats = _load_graph_snapshot(evidence)
    core = _build_ontology_core(entities, facts, vendor_alias_map, vendor_titles, classifications, v_links)
    chip_families = core["chip_families"]
    modules_by_key = dict(core["modules_by_key"])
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

    def _mod_active_chips(mod: dict) -> set[str]:
        if chip_role == "host":
            return mod["host_chip_keys"] & selected_chip_keys
        if chip_role == "all":
            return (mod["accel_chip_keys"] | mod["host_chip_keys"]) & selected_chip_keys
        return mod["accel_chip_keys"] & selected_chip_keys

    prepared_devices = {}
    for dk, dev in devices_by_key.items():
        if chip_role == "host":
            c_keys = dev["host_chip_keys"] & selected_chip_keys
            m_keys = {mk for mk in dev["host_mod_keys"] if _mod_active_chips(modules_by_key[mk])}
            compat_m = set()
            direct_c = dev["direct_host_chips"] & selected_chip_keys
        elif chip_role == "all":
            c_keys = (dev["accel_chip_keys"] | dev["host_chip_keys"]) & selected_chip_keys
            m_keys = {mk for mk in (dev["accel_mod_keys"] | dev["host_mod_keys"]) if _mod_active_chips(modules_by_key[mk])}
            compat_m = {mk for mk in dev["compat_mod_keys"] if _mod_active_chips(modules_by_key[mk])}
            direct_c = (dev["direct_accel_chips"] | dev["direct_host_chips"]) & selected_chip_keys
        else:
            c_keys = dev["accel_chip_keys"] & selected_chip_keys
            m_keys = {mk for mk in dev["accel_mod_keys"] if _mod_active_chips(modules_by_key[mk])}
            compat_m = {mk for mk in dev["compat_mod_keys"] if _mod_active_chips(modules_by_key[mk])}
            direct_c = dev["direct_accel_chips"] & selected_chip_keys

        if scope in {"integrated", "commercial", "hardware_and_scheme"}:
            compat_m.clear()
            c_keys &= dev["integrated_chip_keys"] | dev["host_chip_keys"]
        elif scope == "compat":
            c_keys = {ck for mk in compat_m for ck in _mod_active_chips(modules_by_key[mk])}
            m_keys.clear()
            direct_c.clear()
        if not c_keys:
            continue

        integration_type = "已集成" if (m_keys or direct_c) else "兼容验证"
        bucket_id = _device_bucket(dev["kind"], dev["name"], dev["terminals"], dev["industries"], integration_type)

        if scope == "integrated" and bucket_id in {"scheme", "compat"}:
            continue
        if scope == "hardware_and_scheme" and bucket_id == "compat":
            continue
        if scope == "commercial" and (dev["kind"] != "整机" or integration_type != "已集成"
                                      or _best_stage(dev["stages"]) != "商业采用"):
            continue
        if scope == "compat" and integration_type != "兼容验证":
            continue

        explicit_inds = _explicit_industries(dev["industries"] | dev["terminals"])
        for cid in dev["case_ids"]:
            cs_ind = cases_out[cid]["industry_id"]
            if cs_ind != "unclassified" and cs_ind not in explicit_inds:
                explicit_inds.append(cs_ind)
        has_explicit_ind = bool(explicit_inds)
        ind_ids = explicit_inds if explicit_inds else ["unclassified"]

        sw_set = set(dev["direct_software"])
        task_set = set(dev["tasks"])
        for mk in m_keys | compat_m:
            sw_set.update(modules_by_key[mk]["software"])
            task_set.update(modules_by_key[mk]["tasks"])
        for ck in c_keys:
            sw_set.update(chip_families[ck]["software"])
            task_set.update(chip_families[ck]["tasks"])

        host_chip_label = " / ".join(dev["host_chips"][:2]) if dev["host_chips"] else (dev["host_boards"][0] if dev["host_boards"] else "")
        host_arch = _host_arch_from_specs(dev["host_chip_ids"], idx["specs"], entities)

        prepared_devices[dk] = {
            **dev,
            "active_chip_keys": c_keys,
            "active_mod_keys": m_keys,
            "active_compat_mods": compat_m,
            "active_direct_chips": direct_c,
            "integration_type": integration_type,
            "bucket_id": bucket_id,
            "bucket_name": DEVICE_BUCKET_MAP[bucket_id][0],
            "industry_ids": ind_ids,
            "has_explicit_industry": has_explicit_ind,
            "stage": _best_stage(dev["stages"]),
            "all_software": sw_set,
            "all_tasks": task_set,
            "host_chip": host_chip_label,
            "host_arch": host_arch,
        }

    for ck in sorted(selected_chip_keys):
        fam = chip_families[ck]
        direct_devs = [d for d in prepared_devices.values() if ck in d["active_direct_chips"]]
        if direct_devs:
            m_key = f"mod:direct:{ck}"
            modules_by_key[m_key] = {
                "key": m_key,
                "id": fam["id"],
                "name": f"{fam['name']} 芯片直载",
                "kind": "芯片直载",
                "bucket_id": "direct",
                "bucket_name": MODULE_BUCKET_MAP["direct"][0],
                "vendor": fam["vendor"],
                "vendor_id": fam["vendor_id"],
                "vk": fam["vk"],
                "accel_chip_keys": {ck} if fam["role_cls"] != "host" else set(),
                "host_chip_keys": {ck} if fam["role_cls"] == "host" else set(),
                "member_ids": [fam["id"]],
                "variants": [],
                "specs": [],
                "fact_ids": set(fam["fact_ids"]),
                "verified_fact_ids": set(fam["verified_fact_ids"]),
                "doc_ids": set(fam["doc_ids"]),
                "direct_software": set(fam["direct_software"]),
                "software": set(fam["software"]),
                "tasks": set(fam["tasks"]),
                "models": set(fam["models"]),
                "industries": set(),
                "stages": set(),
                "is_virtual_direct": True,
            }
            for d in direct_devs:
                d["active_mod_keys"].add(m_key)

    # ── Balanced Cross-Cutting Filter Options (Graph-Derived Software Groups) ─
    all_tasks = sorted(
        {t for ck in selected_chip_keys for t in chip_families[ck]["tasks"]}
        | {t for d in prepared_devices.values() for t in d["all_tasks"]}
    )

    sw_chip_map = defaultdict(set)
    sw_dev_map = defaultdict(set)
    for ck in selected_chip_keys:
        for sw in chip_families[ck]["software"]:
            sw_chip_map[sw].add(ck)
    for dk, d in prepared_devices.items():
        for sw in d["all_software"]:
            sw_dev_map[sw].add(dk)
        for mk in d["active_mod_keys"] | d["active_compat_mods"]:
            mod = modules_by_key[mk]
            for sw in mod["direct_software"]:
                sw_chip_map[sw].update(_mod_active_chips(mod))

    sw_fact_vol = {}
    sw_eco_by_name = {}
    for eid, e in entities.items():
        if e["kind"] == "软件":
            sw_fact_vol[e["name"]] = len(idx["facts"][eid])
            sw_eco_by_name[e["name"]] = core["sw_ecosystems"].get(eid, "通用与第三方")

    sw_by_group = defaultdict(list)
    for sw_name in sorted(set(sw_chip_map) | set(sw_dev_map)):
        if sw_name.lower() in GENERIC_OS_NAMES:
            continue
        chip_cnt = len(sw_chip_map[sw_name])
        vnd = sw_eco_by_name.get(sw_name, "通用与第三方")
        sw_by_group[vnd].append({
            "value": sw_name,
            "label": f"{sw_name} ({chip_cnt} 芯片)" if chip_cnt else sw_name,
            "chip_count": chip_cnt,
            "direct_device_count": len(sw_dev_map[sw_name]),
            "facts": sw_fact_vol.get(sw_name, 0),
        })

    software_groups = []
    for grp_name, items in sorted(sw_by_group.items(), key=lambda kv: (-sum(i["facts"] for i in kv[1]), kv[0])):
        items.sort(key=lambda i: (-i["chip_count"], -i["facts"], i["value"]))
        software_groups.append({"group": f"{grp_name} 生态", "items": items})

    all_stages = [
        s for s in STAGE_PRIORITY
        if any(d["stage"] == s for d in prepared_devices.values()) or any(c["stage"] == s for c in cases_out.values())
    ]
    all_hosts = sorted({d["host_arch"] for d in prepared_devices.values() if d["host_arch"]})

    # ── Apply Active Cross-Cutting Filters Strictly ──────────────────────────
    q_norm = q.strip().lower()

    filtered_devices = {}
    for dk, d in prepared_devices.items():
        if task and task not in d["all_tasks"]:
            continue
        if software and software not in d["all_software"]:
            continue
        if stage and d["stage"] != stage:
            continue
        if host and d["host_arch"] != host:
            continue
        if q_norm and not (
            q_norm in d["name"].lower()
            or q_norm in d["vendor"].lower()
            or any(q_norm in chip_families[ck]["name"].lower() for ck in d["active_chip_keys"])
            or any(q_norm in modules_by_key[mk]["name"].lower() for mk in (d["active_mod_keys"] | d["active_compat_mods"]) if mk in modules_by_key)
        ):
            continue
        # 软件或任务可能只属于一个模组，不能沿共享的芯片传到另一款模组。
        active_modules = d["active_mod_keys"] | d["active_compat_mods"]
        for criterion, field, direct in ((software, "software", "direct_software"), (task, "tasks", "tasks")):
            if criterion and criterion not in d[direct]:
                active_modules = {mk for mk in active_modules if criterion in modules_by_key[mk][field]}
        eff_chips = {ck for mk in active_modules for ck in _mod_active_chips(modules_by_key[mk])} & d["active_chip_keys"]
        if not eff_chips:
            continue
        mounted = d["active_mod_keys"] & active_modules
        compatible = d["active_compat_mods"] & active_modules
        filtered_devices[dk] = {
            **d, "active_chip_keys": eff_chips, "active_mod_keys": mounted, "active_compat_mods": compatible,
            "installed": {ck for mk in mounted for ck in _mod_active_chips(modules_by_key[mk])} & eff_chips,
        }
        if not mounted:
            filtered_devices[dk].update(bucket_id="compat", bucket_name=DEVICE_BUCKET_MAP["compat"][0],
                                        integration_type="兼容验证")

    filtered_modules = {}
    for mk, m in modules_by_key.items():
        c_keys = _mod_active_chips(m)
        if not c_keys:
            continue
        mod_devs = [
            d for d in filtered_devices.values()
            if mk in (d["active_mod_keys"] | d["active_compat_mods"]) and (c_keys & d["active_chip_keys"])
        ]
        if (stage or host or scope in {"integrated", "commercial", "compat"}) and not mod_devs:
            continue
        if task and task not in m["tasks"] and not mod_devs:
            continue
        if software and software not in m["software"] and not mod_devs:
            continue
        if q_norm and not mod_devs and not (
            q_norm in m["name"].lower()
            or q_norm in m["vendor"].lower()
            or any(q_norm in chip_families[ck]["name"].lower() for ck in c_keys)
        ):
            continue
        if m.get("is_virtual_direct") and not mod_devs:
            continue
        filtered_modules[mk] = m

    filtered_cases = {}
    for cid, cs in cases_out.items():
        cs_chips = (
            set(cs["host_chip_keys"]) if chip_role == "host"
            else (set(cs["accel_chip_keys"]) | set(cs["host_chip_keys"])) if chip_role == "all"
            else set(cs["accel_chip_keys"])
        ) & selected_chip_keys
        if not cs_chips:
            continue
        if scope == "compat":
            continue
        if scope in {"integrated", "commercial", "hardware_and_scheme"} and cs["device_keys"] and not any(dk in filtered_devices for dk in cs["device_keys"]):
            continue
        if stage and cs["stage"] != stage:
            continue
        if task and task not in cs["tasks"] and not any(dk in filtered_devices for dk in cs["device_keys"]):
            continue
        if (software or host) and not any(dk in filtered_devices for dk in cs["device_keys"]):
            if host or not any(software in chip_families[ck]["software"] for ck in cs_chips):
                continue
        if q_norm and not (
            q_norm in cs["name"].lower()
            or any(dk in filtered_devices for dk in cs["device_keys"])
            or any(q_norm in chip_families[ck]["name"].lower() for ck in cs_chips)
        ):
            continue
        filtered_cases[cid] = {**cs, "chip_keys": sorted(cs_chips)}

    filtered_chips = []
    for ck in selected_chip_keys:
        fam = chip_families[ck]
        c_mods = [m for m in filtered_modules.values() if ck in _mod_active_chips(m)]
        c_devs = [d for d in filtered_devices.values() if ck in d["active_chip_keys"]]
        c_cases = [cs for cs in filtered_cases.values() if ck in cs["chip_keys"]]
        is_pending = (len(c_mods) == 0 and len(c_devs) == 0 and len(c_cases) == 0)
        if is_pending and not include_pending:
            continue
        if (stage or host) and not c_devs and not c_cases:
            continue
        if task and not c_devs and not c_mods and task not in fam["tasks"]:
            continue
        if software and not c_devs and not c_mods and software not in fam["software"]:
            continue
        if scope in {"commercial", "compat"} and not c_devs:
            continue
        if q_norm and not c_devs and not c_mods and q_norm not in fam["name"].lower() and q_norm not in fam["vendor"].lower():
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
        c_ind_ids = {ind for d in c_devs for ind in d["industry_ids"] if ind != "unclassified"} | {
            cs["industry_id"] for cs in c_cases if cs["industry_id"] != "unclassified"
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
            "software": sorted(fam["software"])[:12],
            "tasks": sorted(fam["tasks"]),
            "followed": fam["followed"],
        })

    filtered_chips.sort(key=lambda c: (c["is_pending"], -(c["device_count"] * 3 + c["module_count"] * 2 + c["case_count"]), -c["fact_count"], c["name"]))
    chip_by_key = {c["key"]: c for c in filtered_chips}

    # ── Serialize Modules, Devices, Cases, Buckets & Sankey Flows ────────────
    modules_list = []
    for mk, m in filtered_modules.items():
        c_keys = [ck for ck in sorted(_mod_active_chips(m)) if ck in chip_by_key]
        if not c_keys:
            continue
        m_devs = [
            d for d in filtered_devices.values()
            if mk in (d["active_mod_keys"] | d["active_compat_mods"]) and (set(c_keys) & d["active_chip_keys"])
        ]
        chip_vendor = chip_by_key[c_keys[0]]["vendor"]
        is_first_party = bool(m["vendor"] and chip_vendor and _canon_vendor_key(m["vendor"], vendor_alias_map) == _canon_vendor_key(chip_vendor, vendor_alias_map))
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
            "is_first_party": is_first_party,
            "is_virtual_direct": bool(m.get("is_virtual_direct")),
            "comparable": atlas.can_compare(entities[m["id"]]["kind"], idx["facts"][m["id"]]),
            "chip_keys": c_keys,
            "folded_count": max(0, len(m["variants"]) - 1),
            "variants": m["variants"],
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
        c_keys = [ck for ck in sorted(d["active_chip_keys"]) if ck in chip_by_key]
        if not c_keys:
            continue
        m_keys = [
            mk for mk in sorted(d["active_mod_keys"] | d["active_compat_mods"])
            if mk in mod_by_key and (set(mod_by_key[mk]["chip_keys"]) & set(c_keys))
        ]
        m_buckets = sorted({mod_by_key[mk]["bucket_id"] for mk in m_keys}) or ["direct"]
        pills = _spec_summary_pills(d["specs"], limit=3)
        ai_compute = next((p for p in pills if "tops" in p.lower()), "")
        tier_bonus = 240 if d["bucket_id"] in {"ipc", "vision", "server", "robot", "general"} else (140 if d["bucket_id"] == "kit" else (40 if d["bucket_id"] == "scheme" else 0))
        score = tier_bonus + len(d["case_ids"]) * 18 + len(d["doc_ids"]) * 4 + len(d["fact_ids"])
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
            "integrated_chip_keys": sorted(d["installed"].intersection(c_keys)),
            "compat_module_keys": sorted(d["active_compat_mods"].intersection(m_keys)),
            "industry_ids": d["industry_ids"],
            "has_explicit_industry": d["has_explicit_industry"],
            "case_ids": sorted(d["case_ids"] & filtered_cases.keys()),
            "host_chip": d["host_chip"],
            "host_arch": d["host_arch"],
            "ai_compute": ai_compute,
            "stage": d["stage"],
            "integration_type": d["integration_type"],
            "badges": pills,
            "folded_count": max(0, len(d["variants"]) - 1),
            "variants": d["variants"],
            "own_fact_count": len(d["own_fact_ids"]),
            "fact_count": len(d["fact_ids"]),
            "verified_fact_count": len(d["verified_fact_ids"]),
            "source_count": len(d["doc_ids"]),
            "conflict_count": d["conflicts"],
            "score": score,
        })
    devices_list.sort(key=lambda d: (-d["score"], -d["fact_count"], d["name"]))

    cases_list = sorted(filtered_cases.values(), key=lambda c: (-c["fact_count"], c["name"]))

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

    dev_bucket_cards = []
    for bk, bname, bdesc, bshort in DEVICE_BUCKETS:
        b_devs = [d for d in devices_list if d["bucket_id"] == bk or (bk == "compat" and d["compat_module_keys"])]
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
        i_cases = [c for c in cases_list if c["industry_id"] == ik]
        i_devs = [d for d in devices_list if ik in d["industry_ids"]]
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
        for mk in d["module_keys"]:
            mod = mod_by_key[mk]
            mb = mod["bucket_id"]
            dbk = "compat" if mk in d["compat_module_keys"] else d["bucket_id"]
            for ck in set(mod["chip_keys"]).intersection(d["chip_keys"]):
                c2m[(ck, mb)]["devices"].add(d["key"])
                m2d[(mb, dbk)]["devices"].add(d["key"])
                m2d[(mb, dbk)]["chips"].add(ck)
        for ik in d["industry_ids"]:
            d2i[(d["bucket_id"], ik)]["devices"].add(d["key"])
            d2i[(d["bucket_id"], ik)]["chips"].update(d["integrated_chip_keys"] or d["chip_keys"])
    for cs in cases_list:
        for dk in cs["device_keys"]:
            if dk not in filtered_devices:
                continue
            d = filtered_devices[dk]
            linked_chips = d["installed"].intersection(cs["chip_keys"])
            if linked_chips:
                d2i[(d["bucket_id"], cs["industry_id"])]["cases"].add(cs["id"])
                d2i[(d["bucket_id"], cs["industry_id"])]["chips"].update(linked_chips)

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
    stage_counts = defaultdict(int)
    for cs in cases_list:
        stage_counts[cs["stage"]] += 1
    case_sub_parts = [f"{s} {stage_counts[s]}" for s in STAGE_PRIORITY if stage_counts[s]][:3]
    if core["unlinked_cases"]:
        case_sub_parts.append(f"另 {len(core['unlinked_cases'])} 项仅连厂商")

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
            "tasks": all_tasks,
            "software_groups": software_groups,
            "stages": all_stages,
            "hosts": all_hosts,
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
    elif kind in {"加速模组", "加速卡", "扩展板", "核心板"}:
        subject_role = "module"
    elif kind in {"整机", "开发套件", "部署方案", "单板计算机", "主板", "载板"}:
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

    def _chip_role(eid: int) -> str:
        if eid in core["entity_to_chip_fam"]:
            return core["chip_families"][core["entity_to_chip_fam"][eid]]["role_cls"]
        _, _, vk = _vendor_of(eid)
        explicit_cls = classifications.get(eid, ("待分类", ""))[0]
        spec_text = " ".join(f"{r.get('field','')} {r.get('value','')}" for r in idx["specs"][eid])
        return _classify_chip(
            explicit_cls, core["vendor_roles_by_key"][vk], idx["chip_archs"][eid],
            idx["chip_mounted_kinds"][eid], idx["chip_edge_roles"][eid], spec_text,
        )

    host_nodes, npu_chips, npu_modules = {}, {}, {}
    downstream_cases, downstream_industries, downstream_modules, downstream_devices = {}, {}, {}, {}
    track_a_facts, track_b_facts = [], []
    all_scope_ids = set(peer_ids)

    def _trace_module_to_chip(mid: int, *, compat=False):
        found = False
        for mf in idx["by_subj"][mid]:
            mc = mf["object"]
            if mf["predicate"] not in {"搭载芯片", "包含组件", "基于平台", "属于型号", "属于系列"}:
                continue
            if mc not in core["entity_to_chip_fam"]:
                continue
            host = _chip_role(mc) == "host"
            if host and compat:
                continue
            nodes = host_nodes if host else npu_chips
            node = nodes.setdefault(mc, {"id": mc, "name": entities[mc]["name"], "kind": entities[mc]["kind"],
                                         "facts": [], "docs": set()})
            node["facts"].append(mf["id"])
            node["docs"].update(mf["documents"])
            (track_a_facts if host else track_b_facts).append(mf["id"])
            if not compat:
                all_scope_ids.add(mc)
            if not host:
                found = True
        if not found and mid in core["entity_to_mod_key"]:
            mod_fam = core["modules_by_key"][core["entity_to_mod_key"][mid]]
            for fk in sorted(mod_fam["accel_chip_keys"]):
                cf = core["chip_families"][fk]
                mc = cf["id"]
                sibling_links = [
                    mf for sib in mod_fam["member_ids"] for mf in idx["by_subj"][sib]
                    if mf["predicate"] in {"搭载芯片", "包含组件", "基于平台", "属于型号", "属于系列"}
                    and mf["object"] in cf["member_ids"]
                ]
                npu_chips.setdefault(mc, {
                    "id": mc, "name": cf["name"], "kind": entities[mc]["kind"], "inferred": True,
                    "facts": [mf["id"] for mf in sibling_links],
                    "docs": {d for mf in sibling_links for d in mf["documents"]},
                })

    for pid in [cid, *sorted(peer_ids - {cid})]:
        for f in idx["by_subj"][pid]:
            if records.get(f["id"], {}).get("shown_with"):
                continue
            p, o = f["predicate"], f["object"]
            oe = entities[o]
            if p == "搭载芯片":
                rc = _chip_role(o)
                if rc == "peripheral":
                    continue
                if rc == "host":
                    host_nodes.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
                    host_nodes[o]["facts"].append(f["id"])
                    host_nodes[o]["docs"].update(f["documents"])
                    track_a_facts.append(f["id"])
                else:
                    npu_chips.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
                    npu_chips[o]["facts"].append(f["id"])
                    npu_chips[o]["docs"].update(f["documents"])
                    track_b_facts.append(f["id"])
                all_scope_ids.add(o)
            elif p in {"包含组件", "基于平台"}:
                if oe["kind"] in {"加速模组", "加速卡", "扩展板"}:
                    _, mv, _ = _vendor_of(o)
                    npu_modules.setdefault(o, {
                        "id": o, "name": oe["name"], "kind": oe["kind"], "vendor": mv,
                        "facts": [], "docs": set(), "interface": f["details"].get("interface", ""),
                        "quantity": f["details"].get("quantity"),
                    })
                    mod = npu_modules[o]
                    mod["compat"] = False
                    mod["facts"].append(f["id"])
                    mod["docs"].update(f["documents"])
                    if related := records.get(f["id"], {}).get("related_fact"):
                        mod["facts"].append(related)
                        mod["docs"].update(facts_by_id[related]["documents"])
                    all_scope_ids.add(o)
                elif oe["kind"] in {"单板计算机", "核心板", "主板", "载板"}:
                    has_disc = any(
                        mf["predicate"] in {"搭载芯片", "包含组件", "基于平台"}
                        and mf["object"] in core["entity_to_chip_fam"]
                        and _chip_role(mf["object"]) in {"discrete", "edge_soc"}
                        for mf in idx["by_subj"][o]
                    )
                    if not has_disc:
                        _trace_module_to_chip(o)
                        host_nodes.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
                        host_nodes[o]["facts"].append(f["id"])
                        host_nodes[o]["docs"].update(f["documents"])
                        track_a_facts.append(f["id"])
                    else:
                        _, mv, _ = _vendor_of(o)
                        npu_modules.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "vendor": mv, "facts": [], "docs": set(), "interface": f["details"].get("interface", ""), "quantity": f["details"].get("quantity")})
                        npu_modules[o]["facts"].append(f["id"])
                        npu_modules[o]["docs"].update(f["documents"])
                        track_b_facts.append(f["id"])
                    all_scope_ids.add(o)
                elif oe["kind"] in {"芯片", "产品系列"} and o in core["entity_to_chip_fam"]:
                    rc = _chip_role(o)
                    if rc == "host":
                        host_nodes.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
                        host_nodes[o]["facts"].append(f["id"])
                        host_nodes[o]["docs"].update(f["documents"])
                        track_a_facts.append(f["id"])
                    elif rc != "peripheral":
                        npu_chips.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
                        npu_chips[o]["facts"].append(f["id"])
                        npu_chips[o]["docs"].update(f["documents"])
                        track_b_facts.append(f["id"])
                    all_scope_ids.add(o)
            elif p == "兼容设备" and oe["kind"] in {"加速模组", "加速卡", "扩展板"}:
                _, mv, _ = _vendor_of(o)
                npu_modules.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "vendor": mv, "facts": [], "docs": set(), "interface": f["details"].get("interface", ""), "compat": True})
                npu_modules[o]["facts"].append(f["id"])
                npu_modules[o]["docs"].update(f["documents"])
            elif p in {"应用于", "所属行业"}:
                downstream_industries.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": [], "docs": set()})
                downstream_industries[o]["facts"].append(f["id"])
                downstream_industries[o]["docs"].update(f["documents"])

        for f in idx["by_obj"][pid]:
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
            elif p in {"包含组件", "搭载芯片", "基于平台"} and s not in peer_ids:
                if se["kind"] in {"加速模组", "加速卡", "扩展板", "核心板"} and subject_role == "chip":
                    downstream_modules.setdefault(s, {"id": s, "name": se["name"], "kind": se["kind"], "facts": [], "docs": set()})
                    downstream_modules[s]["facts"].append(f["id"])
                    downstream_modules[s]["docs"].update(f["documents"])
                    if se["kind"] == "核心板":
                        downstream_devices.setdefault(s, {"id": s, "name": se["name"], "kind": se["kind"], "facts": [], "docs": set()})
                        downstream_devices[s]["compat"] = False
                        downstream_devices[s]["facts"].append(f["id"])
                        downstream_devices[s]["docs"].update(f["documents"])
                elif se["kind"] in {"整机", "开发套件", "部署方案", "单板计算机", "核心板", "主板", "载板"}:
                    downstream_devices.setdefault(s, {"id": s, "name": se["name"], "kind": se["kind"], "facts": [], "docs": set()})
                    downstream_devices[s]["compat"] = False
                    downstream_devices[s]["facts"].append(f["id"])
                    downstream_devices[s]["docs"].update(f["documents"])
            elif p == "兼容设备" and subject_role == "module" and s not in peer_ids:
                if se["kind"] in {"单板计算机", "主板", "核心板"}:
                    host_nodes.setdefault(s, {"id": s, "name": se["name"], "kind": se["kind"], "facts": [], "docs": set(), "compat": True})
                    host_nodes[s]["facts"].append(f["id"])
                    host_nodes[s]["docs"].update(f["documents"])
                    track_a_facts.append(f["id"])
                elif se["kind"] in {"整机", "开发套件"}:
                    downstream_devices.setdefault(s, {"id": s, "name": se["name"], "kind": se["kind"], "facts": [], "docs": set(), "compat": True})
                    downstream_devices[s]["facts"].append(f["id"])
                    downstream_devices[s]["docs"].update(f["documents"])

    # 先选择模组再沿该模组查芯片，避免把其他兼容模组的芯片画在当前路径上。
    primary_npu_mod = min(npu_modules.values(), default=None, key=lambda m: (
        bool(m.get("compat")), -len(m["facts"]), m["name"], m["id"]))
    if primary_npu_mod and primary_npu_mod.get("compat") and npu_chips:
        primary_npu_mod = None
    if primary_npu_mod:
        npu_chips.clear()
        track_b_facts = list(primary_npu_mod["facts"])
        _trace_module_to_chip(primary_npu_mod["id"], compat=primary_npu_mod.get("compat", False))
    elif subject_role == "module" and not npu_chips and not host_nodes:
        _trace_module_to_chip(cid)

    dedup_hosts = {}
    for h in sorted(host_nodes.values(), key=lambda x: (x["kind"] != "芯片", -len(x["facts"]), x["name"])):
        k = (h["kind"], h["name"].strip().lower())
        if k not in dedup_hosts:
            dedup_hosts[k] = h
    host_list = list(dedup_hosts.values())
    primary_host = host_list[0] if host_list else None
    host_vendor = None
    if primary_host:
        hvid, hvname, _ = _vendor_of(primary_host["id"])
        if hvname:
            host_vendor = {"id": hvid, "name": hvname, "subtitle": "主控芯片原厂" if primary_host["kind"] == "芯片" else "主控平台厂商"}

    npu_chip_list = sorted(npu_chips.values(), key=lambda x: (bool(x.get("inferred")), -len(x["facts"]), x["name"]))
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

    # Bottom Horizontal Software & Model Dock
    dock_software, dock_models = {}, {}
    dock_targets = set(all_scope_ids)
    for sid in list(dock_targets):
        if sid in core["entity_to_chip_fam"]:
            cf = core["chip_families"][core["entity_to_chip_fam"][sid]]
            dock_targets.update(v["id"] for v in cf["variants"])

    for tid in dock_targets:
        for f in idx["by_obj"][tid]:
            if f["predicate"] == "支持设备":
                sid = f["subject"]
                sw_id = idx["sw_owner_of_version"].get(sid, sid) if entities[sid]["kind"] == "软件版本" else sid
                if sw_id in entities and entities[sw_id]["kind"] == "软件":
                    sw_e = entities[sw_id]
                    cat = classifications.get(sw_id, ("工具链", ""))[0]
                    dock_software.setdefault(sw_id, {
                        "id": sw_id, "name": sw_e["name"], "category": "" if cat == "待分类" else cat,
                        "link_type": "direct", "facts": [],
                    })["facts"].append(f["id"])
                    for mf in idx["by_subj"][sid]:
                        if mf["predicate"] == "支持模型" and mf["object"] in entities:
                            me = entities[mf["object"]]
                            mtask = classifications.get(me["id"], ("", ""))[0]
                            dock_models.setdefault(me["id"], {
                                "id": me["id"], "name": me["name"], "task": "" if mtask == "待分类" else mtask, "facts": []
                            })["facts"].extend([f["id"], mf["id"]])
        for f in idx["by_subj"][tid]:
            if f["predicate"] == "依赖软件":
                oid = f["object"]
                sw_id = idx["sw_owner_of_version"].get(oid, oid) if entities[oid]["kind"] == "软件版本" else oid
                if sw_id in entities and entities[sw_id]["kind"] == "软件":
                    sw_e = entities[sw_id]
                    cat = classifications.get(sw_id, ("软件", ""))[0]
                    dock_software.setdefault(sw_id, {
                        "id": sw_id, "name": sw_e["name"], "category": "" if cat == "待分类" else cat,
                        "link_type": "direct", "facts": [],
                    })["facts"].append(f["id"])
            elif f["predicate"] == "支持模型" and f["object"] in entities:
                me = entities[f["object"]]
                mtask = classifications.get(me["id"], ("", ""))[0]
                dock_models.setdefault(me["id"], {
                    "id": me["id"], "name": me["name"], "task": "" if mtask == "待分类" else mtask, "facts": []
                })["facts"].append(f["id"])

    for sw_id in list(dock_software):
        for f in idx["by_subj"][sw_id] + idx["by_obj"][sw_id]:
            if f["predicate"] != "依赖软件":
                continue
            other = f["object"] if f["subject"] == sw_id else f["subject"]
            if other in entities and entities[other]["kind"] == "软件" and other not in dock_software:
                cat = classifications.get(other, ("", ""))[0]
                if cat == "系统依赖" or entities[other]["name"].lower() in GENERIC_OS_NAMES:
                    continue
                dock_software[other] = {
                    "id": other, "name": entities[other]["name"], "category": "" if cat == "待分类" else cat,
                    "link_type": "dep", "facts": [f["id"]],
                }

    linked_accel_names = {n["name"] for n in [*npu_chips.values(), *npu_modules.values()]}
    if npu_vendor:
        linked_accel_names.add(npu_vendor["name"])
    all_spec_rows = _summary_specs(organized["specifications"], kind, linked_accel_names)
    can_inherit = not (primary_npu_mod and primary_npu_mod.get("compat"))
    npu_specs = idx["specs"][primary_npu_chip["id"]] if can_inherit and primary_npu_chip and not primary_npu_chip.get("inferred") else []
    mod_specs = idx["specs"][primary_npu_mod["id"]] if can_inherit and primary_npu_mod else []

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
            "badge": "同系归属" if primary_npu_chip.get("inferred") else f"{len(primary_npu_chip['docs'])} 来源 · {len(set(primary_npu_chip['facts']))} 依据",
        })
    if primary_npu_mod and subject_role != "module":
        mod_label = primary_npu_mod["name"] + (f" · {primary_npu_mod['vendor']}" if primary_npu_mod.get("vendor") else "")
        structure.append({
            "role": "中游加速模组（直接装入）" if not primary_npu_mod.get("compat") else "兼容加速模组",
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
        elif (r["outgoing"] and r["predicate"] in {"搭载芯片", "包含组件", "基于平台", "品牌归属"}) or (
            not r["outgoing"] and r["predicate"] in {"提供产品", "设计制造", "提供软件"}
        ):
            upstream_rels.append(item)
        else:
            downstream_rels.append(item)

    def _clean_node(node: dict | None):
        if not node:
            return None
        return {
            "id": node["id"], "name": node["name"], "kind": node["kind"],
            "vendor": node.get("vendor", ""),
            "specs": _spec_summary_pills(idx["specs"].get(node["id"], []), limit=2),
            "facts": list(dict.fromkeys(node.get("facts", []))),
            "sources": len(node.get("docs", set())),
            "interface": node.get("interface", ""),
            "quantity": node.get("quantity"),
            "compat": bool(node.get("compat")),
            "inferred": bool(node.get("inferred")),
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
            "edge_label": "兼容扩展" if (primary_npu_mod and primary_npu_mod.get("compat")) else ("模组装入" if primary_npu_mod else "芯片直载"),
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

    sw_versions = defaultdict(list)
    for f in facts:
        if f["predicate"] in station.VERSION_RELATIONS and f["subject"] in entities and f["object"] in entities:
            sw_id, ver_id = f["subject"], f["object"]
            if idx["sw_owner_of_version"].get(ver_id) == sw_id:
                sw_versions[sw_id].append({
                    "id": ver_id, "name": entities[ver_id]["name"], "predicate": f["predicate"],
                    "role": f["details"].get("role", ""), "fact_id": f["id"], "fact_count": len(idx["facts"][ver_id]),
                })

    software_items = []
    # 每个版本分别保留硬件支持证据，不能将其他版本的芯片与当前模型组合。
    sw_to_chips = defaultdict(lambda: defaultdict(set))

    def add_software_hardware(node_id, hardware_id, fact_id):
        if hardware_id in core["entity_to_chip_fam"]:
            keys = [core["entity_to_chip_fam"][hardware_id]]
        elif hardware_id in core["entity_to_mod_key"]:
            keys = core["modules_by_key"][core["entity_to_mod_key"][hardware_id]]["accel_chip_keys"]
        elif hardware_id in core["entity_to_dev_key"]:
            keys = core["devices_by_key"][core["entity_to_dev_key"][hardware_id]]["integrated_chip_keys"]
        else:
            return
        for key in keys:
            sw_to_chips[node_id][key].add(fact_id)

    for eid, e in entities.items():
        if e["kind"] != "软件":
            continue
        vendor_name, vendor_id = "", None
        for f in idx["by_obj"][eid]:
            if f["predicate"] == "提供软件" and f["subject"] in entities:
                vendor_id = f["subject"]
                vendor_name = _vendor_display(entities[vendor_id]["name"], vendor_alias_map, vendor_titles)
                break
        if not vendor_name and e["brand"]:
            vendor_name = _vendor_display(e["brand"], vendor_alias_map, vendor_titles)

        seen_v = {}
        for v in sw_versions.get(eid, []):
            seen_v.setdefault(v["id"], v)
        ver_list = sorted(seen_v.values(), key=lambda x: (-x["fact_count"], x["name"]))
        ver_ids = [v["id"] for v in ver_list]

        supp_hw, supp_models, dep_on, dep_by = {}, {}, {}, {}

        for node_id in [eid, *ver_ids]:
            for f in idx["by_subj"][node_id]:
                p, o = f["predicate"], f["object"]
                if o not in entities:
                    continue
                if p == "支持设备":
                    oe = entities[o]
                    supp_hw.setdefault(o, {"id": o, "name": oe["name"], "kind": oe["kind"], "facts": []})["facts"].append(f["id"])
                    add_software_hardware(node_id, o, f["id"])
                elif p == "支持模型":
                    me = entities[o]
                    mtask = classifications.get(o, ("", ""))[0]
                    supp_models.setdefault(o, {"id": o, "name": me["name"], "task": "" if mtask == "待分类" else mtask, "facts": []})["facts"].append(f["id"])
                elif p == "依赖软件":
                    target_sw = idx["sw_owner_of_version"].get(o, o) if entities[o]["kind"] == "软件版本" else o
                    if target_sw in entities and entities[target_sw]["kind"] == "软件" and target_sw != eid:
                        dep_on.setdefault(target_sw, {"id": target_sw, "name": entities[target_sw]["name"], "facts": []})["facts"].append(f["id"])
            for f in idx["by_obj"][node_id]:
                p, s = f["predicate"], f["subject"]
                if s not in entities:
                    continue
                if p == "依赖软件":
                    se = entities[s]
                    if se["kind"] in atlas.PRODUCTS | {"部署方案"}:
                        supp_hw.setdefault(s, {"id": s, "name": se["name"], "kind": se["kind"], "facts": []})["facts"].append(f["id"])
                        add_software_hardware(node_id, s, f["id"])
                    else:
                        src_sw = idx["sw_owner_of_version"].get(s, s) if se["kind"] == "软件版本" else s
                        if src_sw in entities and entities[src_sw]["kind"] == "软件" and src_sw != eid:
                            dep_by.setdefault(src_sw, {"id": src_sw, "name": entities[src_sw]["name"], "facts": []})["facts"].append(f["id"])

        eco = core["sw_ecosystems"].get(eid, "通用与第三方")
        cat = classifications.get(eid, ("待分类", ""))[0]

        if q_norm and not (
            q_norm in e["name"].lower() or q_norm in eco.lower() or q_norm in cat.lower()
            or any(q_norm in h["name"].lower() for h in supp_hw.values())
            or any(q_norm in m["name"].lower() for m in supp_models.values())
        ):
            continue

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
    chip_model_counts = defaultdict(set)

    for eid, e in entities.items():
        if e["kind"] != "模型":
            continue
        for f in idx["by_obj"][eid]:
            if f["predicate"] != "支持模型" or f["subject"] not in entities:
                continue
            s = f["subject"]
            se = entities[s]
            if s in core["entity_to_chip_fam"]:
                fk = core["entity_to_chip_fam"][s]
                cell = model_cells[eid][fk]
                cell["direct"] = True
                cell["facts"].append(f["id"])
                chip_model_counts[fk].add(eid)
            elif s in core["entity_to_mod_key"]:
                for fk in core["modules_by_key"][core["entity_to_mod_key"][s]]["accel_chip_keys"]:
                    cell = model_cells[eid][fk]
                    cell["via"].add(se["name"])
                    cell["facts"].append(f["id"])
                    chip_model_counts[fk].add(eid)
            elif s in core["entity_to_dev_key"]:
                dev = core["devices_by_key"][core["entity_to_dev_key"][s]]
                model_devices[eid].append({"id": dev["id"], "name": dev["name"], "facts": [f["id"]]})
                for fk in dev["integrated_chip_keys"]:
                    cell = model_cells[eid][fk]
                    cell["via"].add(dev["name"])
                    cell["facts"].append(f["id"])
                    chip_model_counts[fk].add(eid)
            elif se["kind"] in {"软件", "软件版本"}:
                sw_id = idx["sw_owner_of_version"].get(s)
                sw_name = se["name"]
                if sw_id and not sw_name.casefold().startswith(entities[sw_id]["name"].casefold()):
                    sw_name = f"{entities[sw_id]['name']} {sw_name}"
                for fk, hw_facts in sw_to_chips[s].items():
                    cell = model_cells[eid][fk]
                    cell["via"].add(sw_name)
                    cell["facts"].append(f["id"])
                    cell["facts"].extend(sorted(hw_facts))
                    chip_model_counts[fk].add(eid)

    chip_columns = [
        {"key": fk, "id": core["chip_families"][fk]["id"], "name": core["chip_families"][fk]["name"],
         "vendor": core["chip_families"][fk]["vendor"], "model_count": len(mids)}
        for fk, mids in sorted(chip_model_counts.items(), key=lambda kv: (-len(kv[1]), core["chip_families"][kv[0]]["name"]))
    ]

    model_rows = []
    for eid, e in entities.items():
        if e["kind"] != "模型":
            continue
        task_label = classifications.get(eid, ("待分类", ""))[0]
        support = {}
        for col in chip_columns:
            fk = col["key"]
            if fk in model_cells[eid]:
                c = model_cells[eid][fk]
                support[fk] = {"direct": c["direct"], "via": sorted(c["via"])[:3], "facts": list(dict.fromkeys(c["facts"]))}
        if q_norm and not (q_norm in e["name"].lower() or q_norm in task_label.lower() or any(q_norm in " ".join(v["via"]).lower() for v in support.values())):
            continue
        model_rows.append({
            "id": eid, "name": e["name"], "task": task_label, "support": support,
            "chip_count": len(support), "devices": model_devices[eid][:4],
            "fact_count": len(idx["facts"][eid]), "source_count": len(idx["docs"][eid]),
        })
    model_rows.sort(key=lambda x: (-x["chip_count"], -x["fact_count"], x["name"]))

    # Full Vendor Panorama
    vendor_groups = defaultdict(list)
    for eid, e in entities.items():
        if e["kind"] != "厂商":
            continue
        vendor_groups[_canon_vendor_key(e["normalized_name"], vendor_alias_map)].append(eid)

    v_chips, v_mods, v_devs, v_sw, v_cases = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for cf in core["chip_families"].values():
        if cf["vk"]:
            v_chips[cf["vk"]].append({"id": cf["id"], "name": cf["name"], "role_cls": cf["role_cls"], "fact_count": len(cf["fact_ids"])})
    for m in core["modules_by_key"].values():
        if m["vk"]:
            v_mods[m["vk"]].append({"id": m["id"], "name": m["name"], "kind": m["kind"]})
    for d in core["devices_by_key"].values():
        if d["vk"]:
            v_devs[d["vk"]].append({"id": d["id"], "name": d["name"], "kind": d["kind"]})
    for ud in core["unlinked_devices"]:
        if ud["vendor"]:
            v_devs[_canon_vendor_key(ud["vendor"], vendor_alias_map)].append({"id": ud["id"], "name": ud["name"], "kind": ud["kind"], "unlinked": True})
    for sw in software_items:
        if sw["vendor"]:
            v_sw[_canon_vendor_key(sw["vendor"], vendor_alias_map)].append({"id": sw["id"], "name": sw["name"], "category": sw["category"], "version_count": sw["version_count"]})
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

    # 同名线索只用于提示，不能把待复核的两家厂商合并统计。
    visible = {i: card for card in vendor_cards for i in card["ids"]}
    pending = defaultdict(list)
    for case in atlas_catalog.cases():
        if case["issue"] != atlas_catalog.VENDOR_REVIEW or case["decision"] != "open":
            continue
        owner, other = case["node"]["entity_id"], case["other"]["entity_id"]
        if owner in visible and other in visible:
            pending[owner].append(other)
    unmerged_vendor_dups = []
    for owner, others in pending.items():
        ids = [owner, *others]
        rows = [{"id": i, "name": entities[i]["name"], "facts": len(idx["facts"][i])} for i in ids]
        unmerged_vendor_dups.append({"entities": rows})
        for i in ids:
            visible[i]["review_candidates"] = [r for r in rows if r["id"] != i]

    active_version_count = sum(1 for e in entities.values() if e["kind"] == "软件版本")
    eco_counts, cat_counts = defaultdict(int), defaultdict(int)
    for sw in software_items:
        eco_counts[sw["ecosystem"]] += 1
        cat_counts[sw["category"]] += 1

    return {
        "kpis": {
            "software_count": len(software_items), "version_count": active_version_count,
            "model_count": len(model_rows), "vendor_count": len(vendor_cards),
            "raw_vendor_records": sum(len(v["ids"]) for v in vendor_cards),
            "unlinked_case_count": len(core["unlinked_cases"]),
            "unlinked_device_count": len(core["unlinked_devices"]),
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
            "unlinked_cases": core["unlinked_cases"],
            "unlinked_devices": core["unlinked_devices"],
            "unmerged_vendors": unmerged_vendor_dups,
            "evidence_stats": ev_stats,
        },
    }
