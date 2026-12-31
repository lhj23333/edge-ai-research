import datetime
import json
import re
from contextlib import nullcontext
from typing import Literal
from urllib.parse import urlsplit

from lxml import html
from markdown_it import MarkdownIt
from pydantic import BaseModel, ConfigDict, Field

from . import db, station
from .industry import INDUSTRY

CATALOG = json.loads((INDUSTRY / "taxonomy.json").read_text())
GROUPS = CATALOG["groups"]
KINDS = {kind for group in GROUPS.values() for kind in group}
Kind = Literal[tuple(sorted(KINDS))]
COMPONENTS = set(GROUPS["模组与板卡"]) | {"整机", "开发套件"}
PRODUCTS = COMPONENTS | {"芯片"}
COMPARABLE_KINDS = PRODUCTS | {"部署方案", "厂商", "软件"}


def metric_key(field):
    return "".join(station.entity_key(field).split())


METRICS = {metric_key(name): key for key, names in CATALOG["metrics"].items() for name in [key,*names]}


def metric(field):
    return METRICS.get(metric_key(field), field.strip())


def can_compare(kind, has_facts):
    return kind in COMPARABLE_KINDS and bool(has_facts)


# 只有能唯一确定主厂商的名称才参与身份匹配。查询与写入共用这份映射。
VENDOR_NAMES = """
    SELECT alias,min(canonical) canonical FROM (
        SELECT e.normalized_name alias,m.normalized_name canonical
        FROM entities e JOIN entities m ON m.id=e.canonical_entity_id
        WHERE e.kind='厂商'
        UNION ALL SELECT a.normalized_name,m.normalized_name FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
        JOIN entities m ON m.id=coalesce(e.canonical_entity_id,e.id) WHERE e.kind='厂商'
    ) GROUP BY alias HAVING count(DISTINCT canonical)=1"""
REVIEW_ENTITIES = f"""
    SELECT e.id,e.kind,e.name,e.normalized_name,e.brand,e.variant,e.state,e.updated_at,
        coalesce(v.canonical,e.brand) vendor
    FROM entities e LEFT JOIN ({VENDOR_NAMES}) v ON v.alias=e.brand
    WHERE e.state!='archived' AND e.canonical_entity_id IS NULL"""


def vendor_names(connection):
    return dict(connection.execute(VENDOR_NAMES))


def brand_conflict(first, second, connection):
    first, second = map(station.entity_key, (first, second))
    if not first or not second or first == second:
        return False
    with (db.open_database() if connection is None else nullcontext(connection)) as c:
        names = vendor_names(c)
    return names.get(first, first) != names.get(second, second)


def merge_entity(c, row, target):
    identifier = row["id"]
    stamp = db.now(timespec="microseconds")
    c.execute("UPDATE entities SET canonical_entity_id=?,state='archived',updated_at=? WHERE id=?",
              (target, stamp, identifier))
    c.execute("UPDATE entities SET followed=max(followed,?),updated_at=? WHERE id=?",
              (row["followed"], stamp, target))
    audit(c, "merge", entity=identifier)


def can_merge(c, identifier, target):
    return not c.execute("""
        SELECT 1 FROM entities WHERE canonical_entity_id=?
        UNION ALL SELECT 1 FROM facts f JOIN entities a ON a.id=f.subject JOIN entities b ON b.id=f.object
        WHERE coalesce(a.canonical_entity_id,a.id) IN (?,?) AND coalesce(b.canonical_entity_id,b.id) IN (?,?)
        AND a.id!=b.id AND f.status!='rejected' LIMIT 1
    """, (identifier, target, identifier, target, identifier)).fetchone()


def reconcile_vendors(c, *, vendor=None):
    # 只合并已知厂商别名及其同类别、同型号、同版本产品。人工分离优先。
    names = vendor_names(c)
    groups = {}
    for row in c.execute("""
        SELECT * FROM entities WHERE state!='archived' AND canonical_entity_id IS NULL
        AND ((? IS NULL AND kind='厂商') OR brand!='') AND id NOT IN
        (SELECT entity_id FROM fact_revisions WHERE action IN ('separate','distinct') AND entity_id IS NOT NULL)
        ORDER BY CASE WHEN brand=? THEN 0 ELSE 1 END,id
    """, (vendor, vendor)).fetchall():
        brand = row["normalized_name"] if row["kind"] == "厂商" else row["brand"]
        canonical = names.get(brand, brand)
        if vendor is not None and canonical != vendor:
            continue
        key = (row["kind"], canonical, row["variant"],
               "" if row["kind"] == "厂商" else row["normalized_name"])
        target = groups.setdefault(key, row["id"])
        if row["id"] != target and can_merge(c, row["id"], target):
            merge_entity(c, row, target)


def edit_vendor_alias(c, identifier, alias, *, stamp, remove=False):
    owner = c.execute("""SELECT * FROM entities WHERE id=? AND kind='厂商'
                         AND state='active' AND canonical_entity_id IS NULL""", (identifier,)).fetchone()
    if not owner:
        raise ValueError("只能为活跃主厂商登记别名")
    if stamp != owner["updated_at"]:
        raise ValueError("对象已更新，请重新读取")
    key = station.entity_key(alias)
    if not key or key == owner["normalized_name"]:
        raise ValueError("别名无效或与主名称相同")
    if remove:
        if not c.execute("""DELETE FROM entity_aliases WHERE normalized_name=? AND origin='' AND entity_id IN
                (SELECT id FROM entities WHERE coalesce(canonical_entity_id,id)=?)""", (key, identifier)).rowcount:
            raise ValueError("别名不存在或已移除")
    else:
        owners = {row[0] for row in c.execute("""
            SELECT coalesce(e.canonical_entity_id,e.id) FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
            WHERE e.kind='厂商' AND a.normalized_name=?""", (key,))}
        if owners - {identifier}:
            raise ValueError("别名已属于其他厂商")
        if owners:
            raise ValueError("别名已登记")
        source = c.execute("SELECT * FROM entities WHERE kind='厂商' AND normalized_name=?", (key,)).fetchone()
        if source:
            if source["canonical_entity_id"] == identifier:
                raise ValueError("该厂商已归入当前档案")
            if source["canonical_entity_id"] or source["state"] == "archived":
                raise ValueError("别名已属于其他厂商或已归档")
            if c.execute("""SELECT 1 FROM fact_revisions WHERE entity_id=?
                            AND action IN ('separate','distinct')""", (source["id"],)).fetchone():
                raise ValueError("该档案已人工分离或确认独立，请核对后使用档案合并功能")
            if not can_merge(c, source["id"], identifier):
                raise ValueError("请先分离已有别名并核对两个档案间的关系")
            # 源档案自身即为别名，另存同名记录会使分离后仍然指向主档案。
            merge_entity(c, source, identifier)
        else:
            c.execute("""INSERT INTO entity_aliases(normalized_name,name,entity_id,brand,origin)
                         VALUES(?,?,?,'','')""", (key, alias, identifier))
        reconcile_vendors(c, vendor=owner["normalized_name"])
    c.execute("UPDATE entities SET updated_at=? WHERE id=?", (db.now(timespec="microseconds"), identifier))
    audit(c, f"{'移除' if remove else '登记'}厂商别名 · {alias}", entity=identifier)


def ensure_catalog_terms(connection):
    # 词表随应用更新，已有数据库即使不需要结构迁移也可能缺少新分类。
    known = {tuple(row) for row in connection.execute("SELECT category,term FROM taxonomy_terms")}
    missing = [(key, term) for key, terms in CATALOG["terms"].items() for term in terms if (key, term) not in known]
    if missing:
        connection.executemany("INSERT OR IGNORE INTO taxonomy_terms(category,term) VALUES(?,?)", missing)


def initialize_catalog(connection):
    ensure_catalog_terms(connection)
    connection.executemany(
        "INSERT INTO industry_sources(name,url) VALUES(?,?)",
        json.loads((INDUSTRY / "references.json").read_text()).items(),
    )


def catalog():
    terms = {key: [] for key in CATALOG["terms"]}
    for row in db.query("SELECT category,term FROM taxonomy_terms ORDER BY category,term"):
        terms[row["category"]].append(row["term"])
    return {**CATALOG, "terms": terms}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Node(Strict):
    kind: str
    name: str = Field(min_length=1, max_length=180)
    brand: str = Field(default="", max_length=120)
    variant: str = Field(default="", max_length=100)
    category: str = Field(default="", max_length=80)


class Details(Strict):
    role: str = Field(default="", max_length=80)
    quantity: int | None = Field(default=None, ge=1)
    interface: str = Field(default="", max_length=120)
    date: datetime.date | None = None
    level: str = ""
    field: str = Field(default="", max_length=80)
    value: str = Field(default="", max_length=600)
    conditions: dict[str, str] = Field(default_factory=dict, max_length=20)


class Assertion(Strict):
    source: Node
    predicate: str
    target: Node
    details: Details = Field(default_factory=Details)
    chunk_id: int = Field(gt=0)
    quote: str = Field(min_length=4, max_length=1800)


def allowed(options, kind):
    return any(
        kind == token or token == "器件" and kind in PRODUCTS or token == "组件" and kind in COMPONENTS
        for token in options.split()
    )


def visible_text(content):
    rendered = MarkdownIt("commonmark", {"html": False}).disable("emphasis").renderInline(content)
    return html.fragment_fromstring(rendered, create_parent="div").text_content()


CATEGORIES = {"软件": "软件类别", "模型": "AI任务", "采用案例": "案例类别", "芯片": "芯片定位", "产品系列": "系列类别"}


def validate(item, chunk, terms, *, connection=None):
    a, b, verb, detail = item.source, item.target, item.predicate, item.details
    if not chunk or not any(
        station.normalized(item.quote) in station.normalized(value)
        for value in (chunk["content"], visible_text(chunk["content"]))
    ):
        raise ValueError("引文与原文片段不符")
    if a.kind not in KINDS or b.kind not in KINDS or verb not in CATALOG["relations"]:
        raise ValueError("对象或关系类别无效")
    for node in (a, b):
        if node.category and node.category not in terms.get(CATEGORIES.get(node.kind), []):
            raise ValueError("对象的分类无效")
    if verb in {"具有变体", "对应料号"} and (
        (a.kind != "产品型号" and a.kind != b.kind) or
        brand_conflict(a.brand, b.brand, connection)
    ):
        raise ValueError("变体与料号需要同一产品形态及品牌")
    left, right = CATALOG["relations"][verb]
    if not allowed(left, a.kind) or (right != "自身" and not allowed(right, b.kind)):
        raise ValueError("关系方向或对象类别不匹配")
    if verb == "规格":
        if a != b or not detail.field or not detail.value:
            raise ValueError("规格必须指向自身并提供字段和值")
    elif a == b:
        raise ValueError("不能关联自身")
    if verb == "兼容设备" and detail.level not in {"厂商声明", "厂商验证", "第三方实测", "商业集成"}:
        raise ValueError("缺少明确兼容依据")
    if verb == "关联版本" and not detail.role.strip():
        raise ValueError("请说明版本用途，例如最低版本、开发分支或测试版本")
    if verb == "参与方" and not detail.role:
        raise ValueError("缺少项目角色")
    if verb == "商业进展" and b.name not in terms["商业阶段"]:
        raise ValueError("未知的商业阶段")


def panel_conflict(item, content):
    """只核对引文所属选项卡，不使用其他表格的标题。"""
    if item.predicate != "规格" or "选项卡 · " not in content:
        return False
    for block in content.split("选项卡 · ")[1:]:
        lines = block.splitlines()
        if len(lines) < 2 or station.normalized(item.quote) not in station.normalized(block):
            continue
        panel = lines[0].strip()
        if not re.search(r"\d", panel) or not re.match(r"^(产品|型号|product|model)\s*\|", lines[1], re.I):
            continue
        if not re.search(r"(?<![a-z0-9])"+re.escape(panel)+r"(?![a-z0-9])", lines[1], re.I):
            return True
    return False


def ambiguity(item):
    if (
        item.predicate == "搭载芯片"
        and item.source.kind in {"加速模组", "加速卡"}
        and item.details.role in {"主控", "独立计算"}
    ):
        return "加速器的计算职责需单独核对"
    if item.source.kind == "芯片" and "单卡" in item.details.field:
        return "单卡参数不能直接归给芯片"
    if (
        item.predicate == "商业进展"
        and item.target.name in {"批量量产", "规模部署", "正式销售"}
        and not item.details.date
    ):
        return "需要核对商业进展的生效日期"
    return ""


def identify(connection, node, origin="", software_id=None):
    branded = node.kind in PRODUCTS | {"软件", "产品系列", "产品型号", "软件版本", "部署方案", "采用案例", "模型"}
    return station.entity(
        node.kind,
        node.name,
        brand=node.brand if branded else "",
        variant=node.variant if branded else "",
        connection=connection, origin=origin, software_id=software_id,
    )


def audit(connection, action, *, fact=None, entity=None):
    row = connection.execute(
        "SELECT * FROM facts WHERE id=?" if fact else "SELECT * FROM entities WHERE id=?", (fact or entity,)
    ).fetchone()
    connection.execute(
        "INSERT INTO fact_revisions(fact_id,entity_id,action,snapshot,created_at) VALUES(?,?,?,?,?)",
        (fact, entity, action, station.encode(dict(row)), db.now()),
    )


def match_facts(connection, a, verb, b, proposed, exclude=0):
    existing = None
    conflicts = set()
    if verb in {"提供产品","提供软件"}:
        conflicts.update(row[0] for row in connection.execute(
            "SELECT id FROM current_facts WHERE object=? AND predicate=? AND subject!=? AND id!=?", (b,verb,a,exclude)))

    if verb == "包含组件":
        component = connection.execute("SELECT kind,brand FROM entities WHERE id=?", (b,)).fetchone()
        if component["kind"] in {"扩展板", "加速卡", "加速模组", "芯片"} and component["brand"]:
            names = vendor_names(connection)
            brand = names.get(component["brand"], component["brand"])
            for row in connection.execute("""SELECT f.id,e.brand,f.details FROM current_facts f
                    JOIN entities e ON f.object=e.id WHERE f.subject=? AND f.predicate='包含组件'
                    AND e.kind=? AND f.object!=? AND e.brand!=''""", (a,component["kind"],b)):
                if names.get(row["brand"],row["brand"]) != brand and station.decode(row["details"]).get("role") == proposed.get("role"):
                    conflicts.add(row["id"])
    if verb in {"规格", "商业进展", "包含组件", "搭载芯片"}:
        for row in connection.execute("SELECT * FROM current_facts WHERE subject=? AND predicate=? AND id!=?", (a, verb, exclude)):
            old = station.decode(row["details"])
            if row["object"] != b and verb != "商业进展":
                if verb == "搭载芯片" and (not old.get("role") or not proposed.get("role") or old["role"]==proposed["role"]):
                    conflicts.add(row["id"])
                continue
            if verb == "规格":
                from .specs import signatures
                before, after = signatures(old), signatures(proposed)
                if before[0] != after[0]:
                    continue
                if before[1] == after[1]:
                    if before[2] == after[2]:
                        existing = row["id"]
                        proposed = old
                    elif any(before[2][field]!=after[2][field] for field in before[2].keys() & after[2].keys()
                             if field!="内存集成方式"):
                        conflicts.add(row["id"])
                    continue
                if metric(old["field"]) not in CATALOG["multi_value"]:
                    conflicts.add(row["id"])
            elif all(old.get(k) == proposed.get(k) for k in ("field", "conditions", "date")) and (
                proposed != old or row["object"] != b
            ):
                conflicts.add(row["id"])
    return existing, proposed, conflicts


def refresh_conflicts(c, identifier):
    c.execute("DELETE FROM fact_conflicts WHERE earlier=? OR later=?", (identifier, identifier))
    row = c.execute("SELECT * FROM facts WHERE id=?", (identifier,)).fetchone()
    _, _, conflicts = match_facts(c, row["subject"], row["predicate"], row["object"],
                                  station.decode(row["details"]), identifier)
    c.executemany("INSERT OR IGNORE INTO fact_conflicts VALUES(?,?)", [(i, identifier) for i in conflicts])


def save(connection, item, *, task_id=None, grade="人工核对", supported=True, reason="人工核对", manual=False):
    chunk = connection.execute(
        """SELECT c.*,v.document_id,d.url,d.title,substr(v.content,1,600) cover,d.content_hash=v.content_hash AS current
        FROM document_chunks c JOIN document_versions v ON c.version_id=v.id
        JOIN documents d ON v.document_id=d.id WHERE c.id=?""",
        (item.chunk_id,),
    ).fetchone()
    terms = {}
    for category, term in connection.execute("SELECT category,term FROM taxonomy_terms"):
        terms.setdefault(category, []).append(term)
    validate(item, chunk, terms, connection=connection)
    if not manual and (issue := ambiguity(item)):
        supported, reason = False, issue
    if not manual and panel_conflict(item, chunk["content"]):
        supported, reason = False, "选项卡型号与表头不一致，请核对原文"
    if not chunk["current"]:
        raise ValueError("请使用最新版本原文")
    origin = urlsplit(chunk["url"]).hostname or ""
    a = identify(connection, item.source, origin)
    b = a if item.source == item.target else identify(connection, item.target, origin, a if item.predicate in station.VERSION_RELATIONS else None)
    if not manual:
        for node, identifier in ((item.source,a),(item.target,b)):
            if node.kind not in PRODUCTS | {"部署方案","软件","产品系列","产品型号","模型"}:
                continue
            master = connection.execute("SELECT * FROM entities WHERE id=?",(identifier,)).fetchone()
            if (not node.brand and master["brand"]) or (not node.variant and master["variant"]):
                supported, reason = False, "别名缺少主档品牌或变体，需要核对身份"
            if station.entity_key(node.name) != master["normalized_name"] and not connection.execute(
                "SELECT 1 FROM entity_aliases WHERE entity_id=? AND normalized_name=? AND origin=? AND brand=?",
                (identifier,station.entity_key(node.name),origin,station.entity_key(node.brand))).fetchone():
                supported, reason = False, "别名超出来源范围，需要核对身份"
            if (not node.brand and node.kind in PRODUCTS and connection.execute("""
                    SELECT 1 FROM entities WHERE normalized_name=? AND kind=? AND brand!='' AND state='active'""",
                    (master["normalized_name"], node.kind)).fetchone()):
                supported, reason = False, "同名产品存在明确品牌，当前品牌待核对"
            if node.kind == "产品系列" and not re.search(r"系列|series|family|lineup", item.quote, re.I):
                supported, reason = False, "未见系列依据，请核对产品型号与具体形态"
            sizes = set(re.findall(r"(?<!\d)22(?:30|42|60|80|110)(?!\d)",chunk["title"]+" "+chunk["cover"]))
            if len(sizes)==1 and node.kind in COMPONENTS and item.predicate=="规格" and not sizes.intersection(
                    re.findall(r"22\d+",node.variant+" "+node.name)):
                supported, reason = False, "封面板长与型号不明确，需要核对变体"

    if item.predicate in {"具有变体", "对应料号"} and connection.execute("""
        WITH RECURSIVE children(id) AS (SELECT ? UNION SELECT child_id FROM product_variants
        JOIN children ON parent_id=children.id) SELECT 1 FROM children WHERE id=?""", (b, a)).fetchone():
        raise ValueError("型号、变体和料号之间不能循环引用")
    if not manual and item.predicate == "规格" and item.details.field in {"主题", "界面颜色", "窗口布局"}:
        supported, reason = False, "界面设置与产业关系无直接联系"
    if a == b and item.predicate != "规格":
        raise ValueError("规范对象相同")
    verb = item.predicate
    proposed = item.details.model_dump(mode="json", exclude_defaults=True)
    existing, proposed, conflicts = match_facts(connection, a, verb, b, proposed)
    if not manual and verb in {"提供产品", "提供软件"}:
        brand = connection.execute("SELECT brand FROM entities WHERE id=?",(b,)).fetchone()[0]
        if brand_conflict(brand, item.source.name, connection):
            supported, reason = False,"厂商与产品品牌冲突，需要复核"
    detail = json.dumps(
        proposed, sort_keys=True, ensure_ascii=False
    )
    statement = f"{item.source.name}（{item.source.kind} #{a}）{item.predicate} {item.target.name}（{item.target.kind} #{b}）{detail} · 片段 {item.chunk_id}"
    now = db.now()
    claim = connection.execute(
        """INSERT INTO claims(document_id,document_version_id,statement,excerpt,label,verification,created_at)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(document_version_id,statement,label) DO UPDATE SET statement=excluded.statement
        RETURNING id,verification""",
        (
            chunk["document_id"],
            chunk["version_id"],
            statement,
            item.quote,
            "厂商宣称" if grade == "厂商宣称" else "公开披露",
            "人工核对原网页摘录" if manual else "机器核验" if supported else "待核实",
            now,
        ),
    ).fetchone()
    if claim["verification"] == "人工核对发现不符":
        raise ValueError("证据已被人工驳回")
    connection.execute(
        """INSERT INTO claim_evidence(claim_id,chunk_id,task_id,verdict,reason,created_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(claim_id,chunk_id) DO NOTHING""",
        (claim["id"], item.chunk_id, task_id, "supported" if supported else "insufficient", reason, now),
    )
    status = "published" if supported and (manual or not conflicts) else "pending"
    if conflicts and not manual:
        reason = "与已发布记录冲突，需核对条件和日期"
    fact = None if existing and not manual else connection.execute(
        """INSERT INTO facts(subject,predicate,object,details,status,manual,reason,updated_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(subject,predicate,object,details) DO UPDATE SET
        status=excluded.status,reason=excluded.reason,updated_at=excluded.updated_at,
        manual=excluded.manual,revision=facts.revision+1
        WHERE excluded.manual OR (NOT facts.manual AND facts.status='pending' AND excluded.status='published')
        RETURNING id""",
        (a, verb, b, detail, status, int(manual), reason, now),
    ).fetchone()
    if fact:
        identifier = fact[0]
        audit(connection, reason, fact=identifier)
    else:
        identifier = existing or connection.execute(
            "SELECT id FROM facts WHERE subject=? AND predicate=? AND object=? AND details=?", (a, verb, b, detail)
        ).fetchone()[0]
    connection.execute(
        """INSERT INTO fact_evidence VALUES(?,?,?,?,?,?)
        ON CONFLICT DO UPDATE SET grade=excluded.grade,verdict=excluded.verdict,task_id=excluded.task_id
        WHERE fact_evidence.verdict!='支持' AND excluded.verdict='支持'""",
        (identifier, claim["id"], item.chunk_id, task_id, grade, "支持" if supported else "待核实"),
    )
    connection.executemany("""INSERT OR IGNORE INTO entity_mentions
        (fact_id,claim_id,chunk_id,side,name,kind,brand,variant,category) VALUES(?,?,?,?,?,?,?,?,?)""",
        [(identifier, claim["id"], item.chunk_id, side, n.name, n.kind, n.brand, n.variant, n.category)
         for side, n in (("subject", item.source), ("object", item.target))])
    connection.executemany("INSERT OR IGNORE INTO fact_conflicts VALUES(?,?)",
                           [(prior,identifier) for prior in conflicts if prior != identifier])
    if manual:
        confirm_claims(connection, identifier, reason, item.chunk_id)
    return identifier


def confirm_claims(connection, identifier, reason, chunk=None):
    rows = connection.execute(
        """SELECT ev.claim_id,ev.chunk_id FROM fact_evidence ev
        JOIN claims c ON c.id=ev.claim_id JOIN documents d ON d.id=c.document_id
        JOIN document_versions v ON v.id=c.document_version_id WHERE ev.fact_id=?
        AND c.verification!='人工核对发现不符' AND v.content_hash=d.content_hash
        AND (? IS NULL OR ev.chunk_id=?)""",
        (identifier, chunk, chunk),
    ).fetchall()
    if not rows:
        raise ValueError("没有有效的当前原文依据")
    for claim, chunk_id in rows:
        connection.execute(
            "UPDATE claims SET verification='人工核对原网页摘录',verified_at=? WHERE id=?", (db.now(), claim)
        )
        connection.execute(
            "UPDATE claim_evidence SET verdict='supported',reason=? WHERE claim_id=? AND chunk_id=?",
            (reason, claim, chunk_id),
        )
        connection.execute(
            "UPDATE fact_evidence SET verdict='支持',grade='人工核对' WHERE fact_id=? AND claim_id=? AND chunk_id=?",
            (identifier, claim, chunk_id),
        )


def revise(connection, identifier, revision, action, reason, chunk=None):
    row = connection.execute("SELECT * FROM facts WHERE id=? AND revision=?", (identifier, revision)).fetchone()
    if not row or action not in {"published", "rejected", "pending"} or not reason.strip():
        raise ValueError("版本已变化或修订信息不完整")
    if action == "published":
        if not chunk:
            raise ValueError("请选择核对过的原文片段")
        confirm_claims(connection, identifier, reason, chunk)
    connection.execute(
        "UPDATE facts SET status=?,manual=1,revision=revision+1,reason=?,updated_at=? WHERE id=?",
        (action, reason, db.now(), identifier),
    )
    audit(connection, reason, fact=identifier)


def transfer(c, fid, source, target, version, reason):
    fact = c.execute("SELECT * FROM facts WHERE id=? AND subject=? AND status!='rejected'",(fid,source)).fetchone()
    if not fact or not c.execute("""SELECT 1 FROM fact_evidence e JOIN document_chunks ch ON ch.id=e.chunk_id
        JOIN document_versions v ON v.id=ch.version_id JOIN documents d ON d.id=v.document_id
        WHERE e.fact_id=? AND ch.version_id=? AND d.content_hash=v.content_hash""",(fid,version)).fetchone():
        raise ValueError("提交的事实与原文版本或主体不符")
    if c.execute("""SELECT 1 FROM fact_evidence e JOIN document_chunks ch ON ch.id=e.chunk_id
        JOIN document_versions v ON v.id=ch.version_id JOIN documents d ON d.id=v.document_id
        WHERE e.fact_id=? AND ch.version_id!=? AND d.content_hash=v.content_hash""",(fid,version)).fetchone():
        raise ValueError("事实还有其他当前版本的依据，请逐项核对")
    if fact["object"]==target or fact["predicate"] in station.VERSION_RELATIONS:
        raise ValueError("请在事实页更正该关系的两个对象")
    audit(c,"迁移前",fact=fid)
    c.execute("""UPDATE facts SET subject=?,object=CASE WHEN predicate='规格' THEN ? ELSE object END,
        manual=1,revision=revision+1,updated_at=?,reason=? WHERE id=?""",(target,target,db.now(),reason,fid))
    refresh_conflicts(c, fid)
    audit(c,f"V{version} 主体 #{source} → #{target} · {reason}",fact=fid)


def migrate_evidence(c, previous, version, content, title, pages):
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    evidence = c.execute("""SELECT e.*,cl.statement,cl.excerpt,cl.verification,cl.verified_at,cl.label,
        cl.document_version_id vid FROM fact_evidence e JOIN facts f ON f.id=e.fact_id
        JOIN claims cl ON cl.id=e.claim_id JOIN document_versions v ON v.id=cl.document_version_id
        WHERE v.document_id=? AND v.content_hash=? AND f.status='published' AND e.verdict='支持'
        AND cl.verification!='人工核对发现不符'""",(previous["id"],previous["content_hash"])).fetchall()
    if not evidence:
        return
    chunks = c.execute("SELECT id,content FROM document_chunks WHERE version_id=?", (version,)).fetchall()
    if not chunks:
        splitter = RecursiveCharacterTextSplitter(chunk_size=900,chunk_overlap=128,add_start_index=True)
        for i, doc in enumerate(splitter.create_documents([content])):
            start = doc.metadata["start_index"]
            page = next((p["page"] for p in pages if p["start"]<=start<p["end"]),None)
            station.save_document_chunk(c, version,i,start,page,title,doc.page_content)
        chunks = c.execute("SELECT id,content FROM document_chunks WHERE version_id=?", (version,)).fetchall()
        c.execute("UPDATE ingestion_queue SET status='indexed',detail=? WHERE version_id=?", (f"已建立 {len(chunks)} 个片段",version))
    def context(body):
        body = re.sub(r"(?i)(views?|浏览量|阅读量|조회수)\s*[:：]?\s*[\d,]+", "",body)
        return " ".join(visible_text(body).split())
    before, after = context(previous["content"]), context(content)
    if context(previous["title"]) != context(title):
        return
    candidates = [(i,context(text)) for i,text in chunks]
    for ev in evidence:
        quote = " ".join(visible_text(ev["excerpt"]).split())
        if not quote or before.count(quote)!=1 or after.count(quote)!=1:
            continue
        prefix, _, suffix = before.partition(quote)
        if (prefix[-96:] + quote + suffix[:96]) not in after:
            continue
        chunk = next((i for i,text in candidates if quote in text),None)
        if chunk is None:
            # 引文可能跨越新分片边界。只保存实际匹配到的原文，保留新版换行与空格。
            pattern = r"\s+".join(re.escape(word) for word in ev["excerpt"].split())
            match = re.search(pattern, content)
            if not match:
                old = c.execute("SELECT content FROM document_chunks WHERE id=?", (ev["chunk_id"],)).fetchone()[0]
                start = content.find(old)
                if start < 0 or quote not in context(old):
                    continue
                passage = old
            else:
                start, passage = match.start(), match.group()
            page = next((p["page"] for p in pages if p["start"] <= start < p["end"]), None)
            position = c.execute("SELECT coalesce(max(position),-1)+1 FROM document_chunks WHERE version_id=?", (version,)).fetchone()[0]
            station.save_document_chunk(c, version, position, start, page, title, passage)
            chunk = c.execute("SELECT id FROM document_chunks WHERE version_id=? AND position=?", (version,position)).fetchone()[0]
            candidates.append((chunk, context(passage)))
        statement = re.sub(r" · 片段 \d+$", f" · 片段 {chunk}", ev["statement"])
        claim = c.execute("""INSERT INTO claims(document_id,document_version_id,statement,excerpt,label,verification,verified_at,created_at)
             VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(document_version_id,statement,label) DO UPDATE SET statement=excluded.statement
             WHERE claims.verification!='人工核对发现不符' RETURNING id""",
             (previous["id"],version,statement,ev["excerpt"],ev["label"],ev["verification"],ev["verified_at"],db.now())).fetchone()
        if not claim:
            continue
        message = f"引文及上下文未变，版本 #{ev['vid']} 片段 #{ev['chunk_id']} → 版本 #{version} 片段 #{chunk}"
        c.execute("INSERT OR IGNORE INTO claim_evidence VALUES(?,?,?,'supported',?,?)",(claim[0],chunk,ev["task_id"],message,db.now()))
        c.execute("INSERT OR IGNORE INTO fact_evidence VALUES(?,?,?,?,?,'支持')",
                  (ev["fact_id"],claim[0],chunk,ev["task_id"],ev["grade"]))
        c.execute("""INSERT OR IGNORE INTO entity_mentions
                  SELECT fact_id,?,?,side,name,kind,brand,variant,category,historical FROM entity_mentions
                  WHERE fact_id=? AND claim_id=? AND chunk_id=?""",
                  (claim[0], chunk, ev["fact_id"], ev["claim_id"], ev["chunk_id"]))
        c.execute("UPDATE facts SET revision=revision+1,updated_at=? WHERE id=?", (db.now(),ev["fact_id"]))
        audit(c,message,fact=ev["fact_id"])


def invalidate(connection, document_id, reason):
    for row in connection.execute(
        """SELECT DISTINCT f.id FROM facts f JOIN fact_evidence e ON f.id=e.fact_id
        JOIN claims c ON e.claim_id=c.id WHERE c.document_id=? AND f.status='published'
        AND NOT EXISTS(SELECT 1 FROM current_facts WHERE id=f.id)""",
        (document_id,),
    ).fetchall():
        connection.execute(
            "UPDATE facts SET status='pending',revision=revision+1,reason=?,updated_at=? WHERE id=?",
            (reason, db.now(), row[0]),
        )
        audit(connection, reason, fact=row[0])
