import datetime
import json
from typing import Literal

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
VENDORS = {
    station.entity_key(name): station.entity_key(vendor)
    for vendor, aliases in CATALOG.get("vendor_aliases", {}).items()
    for name in [vendor, *aliases]
}


def vendor_names(connection):
    # 人工合并的厂商和已登记的别名也适用于产品品牌。
    names = VENDORS.copy()
    aliases = {}
    for name, canonical in connection.execute("""
        SELECT e.normalized_name,m.normalized_name FROM entities e JOIN entities m ON m.id=e.canonical_entity_id
        WHERE e.kind='厂商'
        UNION SELECT a.normalized_name,m.normalized_name FROM entity_aliases a JOIN entities e ON e.id=a.entity_id
        JOIN entities m ON m.id=coalesce(e.canonical_entity_id,e.id) WHERE e.kind='厂商'
    """):
        aliases.setdefault(name, set()).add(VENDORS.get(canonical, canonical))
    for name, candidates in aliases.items():
        if name in names:
            candidates.add(names[name])
        if len(candidates) == 1:
            names[name] = next(iter(candidates))
        else:
            names.pop(name, None)
    return names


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


def reconcile_vendors(c):
    # 只合并已知厂商别名及其同类别、同型号、同版本产品。人工分离优先。
    names = vendor_names(c)
    groups = {}
    for row in c.execute("""
        SELECT * FROM entities WHERE state!='archived' AND canonical_entity_id IS NULL
        AND (kind='厂商' OR brand!='') AND id NOT IN
        (SELECT entity_id FROM fact_revisions WHERE action IN ('separate','distinct') AND entity_id IS NOT NULL)
        ORDER BY id
    """).fetchall():
        vendor = row["normalized_name"] if row["kind"] == "厂商" else row["brand"]
        key = (row["kind"], names.get(vendor, vendor), row["variant"],
               "" if row["kind"] == "厂商" else row["normalized_name"])
        target = groups.setdefault(key, row["id"])
        if row["id"] != target and can_merge(c, row["id"], target):
            merge_entity(c, row, target)


def initialize_catalog(connection):
    connection.executemany(
        "INSERT INTO taxonomy_terms(category,term) VALUES(?,?)",
        [(key, term) for key, terms in CATALOG["terms"].items() for term in terms],
    )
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
    rendered = MarkdownIt("commonmark", {"html": False}).renderInline(content)
    return html.fragment_fromstring(rendered, create_parent="div").text_content()


def validate(item, chunk, terms):
    a, b, verb, detail = item.source, item.target, item.predicate, item.details
    if not chunk or not any(
        station.normalized(item.quote) in station.normalized(value)
        for value in (chunk["content"], visible_text(chunk["content"]))
    ):
        raise ValueError("引文与原文片段不符")
    if a.kind not in KINDS or b.kind not in KINDS or verb not in CATALOG["relations"]:
        raise ValueError("对象或关系类别无效")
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
    if verb == "参与方" and not detail.role:
        raise ValueError("缺少项目角色")
    if verb == "商业进展" and b.name not in terms["商业阶段"]:
        raise ValueError("未知的商业阶段")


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


def identify(connection, node):
    branded = node.kind in PRODUCTS | {"软件", "产品系列", "软件版本", "部署方案", "采用案例"}
    return station.entity(
        node.kind,
        node.name,
        brand=node.brand if branded else "",
        variant=node.variant if branded else "",
        connection=connection,
    )


def audit(connection, action, *, fact=None, entity=None):
    row = connection.execute(
        "SELECT * FROM facts WHERE id=?" if fact else "SELECT * FROM entities WHERE id=?", (fact or entity,)
    ).fetchone()
    connection.execute(
        "INSERT INTO fact_revisions(fact_id,entity_id,action,snapshot,created_at) VALUES(?,?,?,?,?)",
        (fact, entity, action, station.encode(dict(row)), db.now()),
    )


def save(connection, item, *, task_id=None, grade="人工核对", supported=True, reason="人工核对", manual=False):
    chunk = connection.execute(
        """SELECT c.*,v.document_id,d.content_hash=v.content_hash AS current
        FROM document_chunks c JOIN document_versions v ON c.version_id=v.id
        JOIN documents d ON v.document_id=d.id WHERE c.id=?""",
        (item.chunk_id,),
    ).fetchone()
    terms = {
        "商业阶段": [r[0] for r in connection.execute("SELECT term FROM taxonomy_terms WHERE category='商业阶段'")]
    }
    validate(item, chunk, terms)
    if not manual and (issue := ambiguity(item)):
        supported, reason = False, issue
    if not chunk["current"]:
        raise ValueError("请使用最新版本原文")
    a, b = identify(connection, item.source), identify(connection, item.target)
    if a == b and item.predicate != "规格":
        raise ValueError("规范对象相同")
    detail = json.dumps(
        item.details.model_dump(mode="json", exclude_defaults=True), sort_keys=True, ensure_ascii=False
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
    verb = item.predicate
    conflict = False
    proposed = station.decode(detail)
    if verb in {"规格", "商业进展", "包含组件", "搭载芯片", "兼容设备"}:
        for row in connection.execute("SELECT * FROM current_facts WHERE subject=? AND predicate=?", (a, verb)):
            old = station.decode(row["details"])
            if row["object"] != b and verb != "商业进展":
                continue
            if (
                verb == "规格"
                and old.get("field") == proposed.get("field")
                and all(old.get(k) == proposed.get(k) for k in ("conditions", "date", "role"))
                and "".join(old["value"].split()) == "".join(proposed["value"].split())
            ):
                detail = row["details"]
                continue
            keys = ("field", "conditions", "date")
            if all(old.get(k) == proposed.get(k) for k in keys) and (
                detail != row["details"] or row["object"] != b
            ):
                conflict = True
    status = "published" if supported and (manual or not conflict) else "pending"
    if conflict and not manual:
        reason = "与已发布记录冲突，需核对条件和日期"
    fact = connection.execute(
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
        identifier = connection.execute(
            "SELECT id FROM facts WHERE subject=? AND predicate=? AND object=? AND details=?", (a, verb, b, detail)
        ).fetchone()[0]
    connection.execute(
        """INSERT INTO fact_evidence VALUES(?,?,?,?,?,?)
        ON CONFLICT DO UPDATE SET grade=excluded.grade,verdict=excluded.verdict,task_id=excluded.task_id
        WHERE fact_evidence.verdict!='支持' AND excluded.verdict='支持'""",
        (identifier, claim["id"], item.chunk_id, task_id, grade, "支持" if supported else "待核实"),
    )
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
