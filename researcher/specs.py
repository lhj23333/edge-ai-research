import json
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal
from functools import lru_cache

from pint import UnitRegistry

from . import atlas, continuity, station


@lru_cache(maxsize=1)
def units():
    return UnitRegistry(non_int_type=Decimal)


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).split())


def canonical(detail):
    field = atlas.metric(normalized(detail["field"]))
    value = normalized(detail["value"])
    extra = {}
    if field in {"内存", "板载内存"}:
        memory = re.fullmatch(r"(集成\s*)?(\d+(?:\.\d+)?)\s*(GB|GiB|MB|MiB)\s*((?:LP)?DDR\d+[xX]?)"
                              r"(?:\s*\((\d+)\s*MT/s\))?(?:,?\s*(integrated on-package))?", value)
        if memory:
            integrated, capacity, unit, kind, rate, package = memory.groups()
            if field == "板载内存":
                extra["安装位置"] = "板载"
            if rate:
                extra["内存速率"] = rate + " MT/s"
            if package or integrated:
                extra["内存集成方式"] = "封装内集成" if package else "集成"
            field, value = "内存", f"{capacity} {unit} {kind.replace('X','x')}"
    if field in {"闪存", "存储"}:
        flash = re.fullmatch(r"QSPI\s*(\d+)\s*(Gbit|Mbit|GB|MB)\s*NAND(?: Flash)?", value)
        if flash:
            field, value = "闪存", f"QSPI {flash[1]} {flash[2]} NAND"
    if field in {"主机接口", "接口"}:
        pcie = re.fullmatch(r"PCIe\s*Gen\.?\s*(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+)", value, re.I)
        if pcie:
            field, value = "主机接口", f"PCIe Gen{pcie[1]} ×{pcie[2]}"
    if field == "尺寸":
        value = re.sub(r"(?<=\d)\s*[xX×]\s*(?=\d)", " × ", value)
        value = re.sub(r"(?<=\d)\s*(mm|cm)\b", r" \1", value)
        dimensions = re.fullmatch(r"(\d+(?:\.\d+)? × \d+(?:\.\d+)?) × (\d+(?:\.\d+)?) (mm|cm)", value)
        if dimensions:
            value = f"{dimensions[1]} {dimensions[3]}"
            extra["第三维尺寸"] = f"{dimensions[2]} {dimensions[3]}"
    if field == "AI 算力":
        value = re.sub(r"(?<=\d)\s*TOPS\b", " TOPS", value, flags=re.I)
    measure = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(mW|W|kW|mV|V|mA|A|mm|cm|m|MHz|GHz)", value)
    if measure:
        unit = measure[2]
        target = {"mW":"W","kW":"W","mV":"V","mA":"A","cm":"mm","m":"mm","GHz":"MHz"}.get(unit, unit)
        magnitude = units().Quantity(Decimal(measure[1]), unit).to(target).magnitude
        value = f"{magnitude.normalize():f} {target}"
    qualifiers = {k: v for k, v in detail.items() if k not in {"field","value"} and v not in ("", {}, None)}
    if "conditions" in qualifiers:
        qualifiers["conditions"] = {normalized(k): normalized(v) for k,v in qualifiers["conditions"].items()}
    return dict(qualifiers, field=field, value=value), extra


def scope(item):
    identity = {k:v for k,v in item.items() if k!="value"}
    if item["field"]=="AI 算力":
        identity["precision"] = re.findall(r"(?:INT|FP|BF)\d+",item["value"].upper())
    if item["field"]=="功耗":
        identity["measurement"] = re.findall(r"typical|peak|maximum|典型|峰值|最大",item["value"].lower())
    return identity


def signatures(detail):
    item, extra = canonical(detail)
    return continuity.digest(scope(item)), item["value"], extra


def ensure_policy(c):
    # 规则变更后，已保存的原始事实也需重新分组。
    key = continuity.digest(["2",atlas.CATALOG["metrics"],atlas.CATALOG["multi_value"]])
    if not c.execute("SELECT 1 FROM runtime WHERE name='spec_policy' AND value=?",(key,)).fetchone():
        c.execute("INSERT OR IGNORE INTO spec_dirty SELECT DISTINCT subject FROM current_facts WHERE predicate='规格'")
        refresh(c)
        c.execute("INSERT OR REPLACE INTO runtime VALUES('spec_policy',?)",(key,))


def refresh(c):
    subjects = {s[0] for s in c.execute("""SELECT subject FROM spec_dirty UNION SELECT canonical_entity_id
        FROM entities WHERE id IN (SELECT subject FROM spec_dirty) AND canonical_entity_id IS NOT NULL""")}
    if not subjects:
        return
    ids = station.encode(sorted(subjects))
    c.execute("DELETE FROM spec_groups WHERE subject IN (SELECT value FROM json_each(?))", (ids,))
    grouped = defaultdict(list)
    values = defaultdict(set)
    additional = defaultdict(lambda: defaultdict(set))
    for row in c.execute("""SELECT id,subject,source_kind,details FROM current_facts WHERE predicate='规格'
            AND subject IN (SELECT value FROM json_each(?)) ORDER BY manual DESC,id""", (ids,)):
        item, extra = canonical(json.loads(row["details"]))
        if row["source_kind"]=="加速模组" and "第三维尺寸" in extra:
            extra["厚度"] = extra.pop("第三维尺寸")
        key = continuity.digest([row["subject"],item])
        context = continuity.digest([row["subject"],scope(item)])
        grouped[key].append((row["subject"],row["id"],item,context))
        values[context].add(item["value"])
        for field, value in extra.items():
            additional[key][field,value].add(row["id"])
    for key, members in grouped.items():
        subject, representative, details, context = members[0]
        if details["field"]=="尺寸" and len(additional[key])==1:
            (_,height), facts = next(iter(additional[key].items()))
            if len(facts)==len(members):
                details["value"] = details["value"].rsplit(" ",1)[0]+" × "+height
                additional[key].clear()
        if additional[key]:
            details["attributes"] = [{"field":field,"value":value,"facts":sorted(fids)}
                                     for (field,value),fids in additional[key].items()
                                     if value!="集成" or (field,"封装内集成") not in additional[key]]
        conflict = details["field"] in {"存储温度","工作温度","功耗","热设计功耗","内存","尺寸","闪存","输入电压",
                                         "AI 算力","主频","延迟","负载能效","吞吐量","NPU"} and len(values[context])>1
        conflict |= any(len({v for k,v in additional[key] if k==field})>1 for field in ("内存速率","安装位置","厚度","第三维尺寸"))
        c.execute("INSERT INTO spec_groups VALUES(?,?,?,?,?)",
                  (key,subject,representative,station.encode(details),conflict))
        c.executemany("INSERT INTO spec_group_members VALUES(?,?)", [(key,r[1]) for r in members])
    c.execute("DELETE FROM spec_dirty")
