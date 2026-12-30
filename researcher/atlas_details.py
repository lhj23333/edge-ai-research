from collections import defaultdict

from . import atlas, atlas_catalog, db, station

SECTIONS = {
    "测试条件": ("测试", "批量", "batch", "benchmark", "测试环境"),
    "兼容与部署": ("主板要求", "接口要求", "兼容", "适配", "部署", "插槽要求"),
    "电气与物理参数": ("功耗", "供电", "电源", "电压", "电流", "尺寸", "封装", "温度", "外形", "重量", "形态", "poe",
                    "power", "size", "form factor"),
    "软件支持": ("操作系统", "驱动", "软件", "运行时", "框架", "sdk", "模型", "固件", "linux", "システム"),
    "存储配置": ("内存", "存储", "闪存", "容量", "ram", "ddr", "emmc", "ssd", "raid", "盘位", "ベイ"),
    "接口与扩展": ("接口", "扩展", "插槽", "网络", "以太网", "网口", "无线", "蓝牙", "显示", "视频输出",
                "音频", "风扇", "按键", "连接", "卡槽", "串口", "hdmi", "usb", "m.2", "pcie",
                "wi-fi", "wifi", "bluetooth", "gpio", "ethernet", "rj45", "rtc", "i/o", "mipi"),
    "计算性能": ("处理", "計算", "性能", "算力", "架构", "内核", "核心", "精度", "频率", "芯片",
               "cpu", "gpu", "npu", "tops", "soc", "编解码", "编码", "解码", "视频", "检测", "カメラ",
               "加速器", "プロセッサ", "物体検出"),
}
ORDER = ("计算性能", "存储配置", "接口与扩展", "电气与物理参数", "软件支持", "兼容与部署", "测试条件", "其他参数")
LABELS = {
    "属于型号": ("所属型号", "产品形态"), "具有变体": ("产品变体", "所属产品"),
    "对应料号": ("订购料号", "对应产品"), "品牌归属": ("所属品牌", "品牌产品"),
    "设计制造": ("设计制造", "制造商"), "案例设备": ("案例设备", "采用案例"),
    "套件组件": ("套件组件", "所属套件"),
    "承担角色": ("产业角色", "相关厂商"), "采用架构": ("计算架构", "相关产品"),
    "提供产品": ("相关产品", "供应厂商"), "提供软件": ("软件产品", "供应厂商"),
    "属于系列": ("所属系列", "系列产品"), "搭载芯片": ("核心芯片", "搭载产品"),
    "基于平台": ("基础平台", "集成设备"), "兼容设备": ("兼容组件", "兼容平台"),
    "采用产品": ("采用产品", "采用案例"), "采用方案": ("部署方案", "采用方"),
    "参与方": ("参与厂商", "参与项目"), "设备类型": ("终端类型", "相关产品"),
    "执行任务": ("AI 任务", "相关对象"), "商业进展": ("商业阶段", "相关对象"),
    "发布版本": ("发布版本", "所属软件"), "关联版本": ("关联版本", "所属软件"), "依赖软件": ("依赖软件", "依赖方"),
    "支持设备": ("支持设备", "支持软件"), "支持模型": ("支持模型", "支持平台"),
    "应用于": ("应用方向", "相关产品"), "所属行业": ("所属行业", "相关场景"),
    "联合开发": ("联合开发", "联合开发"), "分销代理": ("分销对象", "分销商"),
}
COMPONENTS = {"搭载芯片", "包含组件", "基于平台"}
SOFTWARE = {"支持设备", "支持模型", "依赖软件", "发布版本", "关联版本"}


def section(field):
    if field.casefold() == "os":
        return "软件支持"
    return next((name for name, words in SECTIONS.items() if any(w in field.casefold() for w in words)), "其他参数")


def key_specs(kind, specs):
    # 概览优先覆盖该形态的主要参数，完整数值与条件保留在规格表。
    priority = ["算力", "性能", "CPU", "GPU", "内存", "存储", "接口", "功耗", "尺寸"]
    if kind in atlas.COMPONENTS:
        priority = ["整机", "算力", "性能", "接口要求", "内存", "M.2", "USB", "HDMI", "以太网", "功耗", "输入电压", "尺寸"]
    elif kind in {"软件", "软件版本", "模型"}:
        priority = ["类型", "类别", "版本", "操作系统", "支持", "依赖"]
    rows = [r for name in ORDER for r in specs[name] if "field" in r]
    chosen = {}
    for word in priority:
        match = next((r for r in rows if word in r["field"] and r["field"] not in chosen), None)
        if match:
            chosen[match["field"]] = match
    for row in rows:
        chosen.setdefault(row["field"], row)
    return list(chosen.values())[:7]


def aliases(item):
    names = [a["name"] for a in item["aliases"]]
    names.extend(r["name"] for r in db.query("""SELECT a.name FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
        WHERE coalesce(e.canonical_entity_id,e.id)=?""", (item["id"],)))
    if item["kind"] == "厂商":
        for brand, others in atlas.CATALOG.get("vendor_aliases", {}).items():
            if item["normalized_name"] in {station.entity_key(n) for n in [brand, *others]}:
                names.extend([brand, *others])
    return list(dict.fromkeys(n for n in names if n != item["name"]))


def organize(item):
    identifier = item["id"]
    groups = defaultdict(dict)
    attributes, components, overview = [], [], []
    specs = defaultdict(list)
    peers = {r["id"]: r for r in db.query("""SELECT id,name,kind,brand,variant,
        count(*) OVER (PARTITION BY kind,normalized_name)>1 distinguish FROM entities
        WHERE id IN (SELECT value FROM json_each(?))""",
        (station.encode(sorted({i for f in item["facts"] for i in (f["subject"], f["object"])})),))}
    atlas_catalog.label_versions([item, *(p for p in peers.values() if p["id"] != identifier)])
    aggregated = {}
    documents = defaultdict(set)
    for row in db.query("""SELECT ev.fact_id,v.document_id FROM fact_evidence ev JOIN claims c ON ev.claim_id=c.id
            JOIN document_versions v ON v.id=c.document_version_id JOIN documents d ON d.id=v.document_id
            WHERE ev.verdict='支持' AND v.content_hash=d.content_hash AND c.verification!='人工核对发现不符'
            AND ev.fact_id IN (SELECT value FROM json_each(?))""",(station.encode([f["id"] for f in item["facts"]]),)):
        documents[row["fact_id"]].add(row["document_id"])
    for f in item["facts"]:
        if f.get("shown_with"):
            continue
        outgoing = f["subject"] == identifier
        other = peers[f["object"] if outgoing else f["subject"]]
        verb, detail = f["predicate"], f["details"]
        if verb == "规格":
            specs[section(detail["field"])].append(dict(fact=f["id"], facts=f["facts"], sources=f["sources"],
                                                        conflict=f["conflict"], **detail))
            continue
        if verb == "包含组件":
            label = "集成设备"
            if outgoing:
                label = "加速组件" if other["kind"] in {"加速卡", "加速模组"} else other["kind"]
        else:
            label = LABELS[verb][0 if outgoing else 1]
        if other["kind"] == "采用案例" and f.get("case_category"):
            label = f["case_category"]
        entry = {"fact": f["id"], "label": label, "peer": other, "predicate": verb, "details": detail, "outgoing": outgoing}
        key = verb, other["id"], outgoing, station.encode(detail), f.get("related_fact")
        if key in aggregated:
            prior = aggregated[key]
            prior["facts"].append(f["id"])
            prior["sources"] = len(set().union(*(documents[fid] for fid in prior["facts"])))
            prior["conflict"] |= f["conflict"]
            continue
        entry.update(facts=[f["id"]],sources=len(documents[f["id"]]),conflict=f["conflict"])
        if related := f.get("related_fact"):
            entry["facts"].append(related)
            entry["sources"] = len(documents[f["id"]] | documents[related])
            entry["review"] = ("已确认同一组件，合并显示两条依据" if f.get("variant_confirmed")
                               else "同一片段也引用通用型号，变体待核对")
        aggregated[key] = entry
        overview.append(entry)
        if atlas.on_canvas(f) or "软件版本" in (f["source_kind"], f["target_kind"]):
            member = groups[f["branch"]].setdefault(other["id"], dict(**other, relations=[]))
            member["relations"].append(entry)
        else:
            attributes.append(entry)
        if outgoing and verb in COMPONENTS:
            components.append(entry)
        if verb in SOFTWARE:
            specs["软件支持"].append(entry)
        elif verb == "兼容设备" or verb in COMPONENTS or verb == "采用方案" or detail.get("interface"):
            specs["兼容与部署"].append(entry)
        elif verb == "采用架构":
            specs["计算性能"].append(entry)
    if components:
        # 仅沿已经确认的组件关系展示其芯片，保留中间组件的名称。
        parts = {c["peer"]["id"]: c for c in components if c["predicate"] == "包含组件"}
        for chip in db.query("""SELECT subject,id AS fact,object AS id,target AS name,target_kind AS kind
                FROM current_facts WHERE predicate='搭载芯片' AND subject IN (SELECT value FROM json_each(?))""",
                (station.encode(list(parts)),)):
            parts[chip["subject"]].setdefault("chips", []).append(chip)
    # 同一字段在不同条件下分别列出，始终保留可核对的事实编号。
    priority = ["产业角色", "所属系列", "计算架构", "核心板", "核心芯片", "加速组件", "参与厂商",
                "采用产品", "软件版本", "相关产品", "软件产品", "商业阶段", "应用方向", "兼容平台", "兼容组件"]
    overview.sort(key=lambda e: priority.index(e["label"]) if e["label"] in priority else len(priority))
    return dict(item, alias_names=aliases(item), attributes=attributes, components=components, overview=overview,
                key_specs=key_specs(item["kind"], specs),
                specifications=[{"name": name, "rows": specs[name]} for name in ORDER if specs[name]],
                groups=[{"name": k, "count": len(v), "members": list(v.values())} for k, v in groups.items()])
