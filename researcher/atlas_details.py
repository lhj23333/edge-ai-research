from collections import defaultdict

from . import atlas_catalog, db, station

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


def organize(item):
    identifier = item["id"]
    relations = []
    specs = defaultdict(list)
    peer_ids = {i for f in item["facts"] for i in (f["subject"], f["object"])}
    peers = {r["id"]: r for r in db.query("""SELECT id,name,kind,brand,variant FROM entities
        WHERE id IN (SELECT value FROM json_each(?))""", (station.encode(sorted(peer_ids)),))}
    atlas_catalog.label_versions(peers.values())
    aggregated = {}
    documents = defaultdict(set)
    for row in db.query("""SELECT fact_id,document_id FROM live_evidence
            WHERE fact_id IN (SELECT value FROM json_each(?))""", (station.encode([f["id"] for f in item["facts"]]),)):
        documents[row["fact_id"]].add(row["document_id"])
    for f in item["facts"]:
        if f.get("shown_with"):
            continue
        outgoing = f["subject"] == identifier
        other = peers[f["object"] if outgoing else f["subject"]]
        verb, detail = f["predicate"], f["details"]
        if verb == "规格":
            specs[section(detail["field"])].append(dict(facts=f["facts"], sources=f["sources"],
                                                        conflict=f["conflict"], **detail))
            continue
        if verb == "包含组件":
            label = "集成设备"
            if outgoing:
                label = "加速组件" if other["kind"] in {"加速卡", "加速模组"} else other["kind"]
        else:
            label = LABELS[verb][0 if outgoing else 1]
        entry = {"label": label, "peer": other, "predicate": verb, "details": detail, "outgoing": outgoing}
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
        if verb not in {"承担角色", "采用架构", "设备类型", "执行任务", "商业进展"}:
            relations.append(entry)
        if verb in SOFTWARE:
            specs["软件支持"].append(entry)
        elif verb == "兼容设备" or verb in COMPONENTS or verb == "采用方案" or detail.get("interface"):
            specs["兼容与部署"].append(entry)
        elif verb == "采用架构":
            specs["计算性能"].append(entry)
    return {
        "relations": relations,
        "specifications": [{"name": name, "rows": specs[name]} for name in ORDER if specs[name]],
    }
