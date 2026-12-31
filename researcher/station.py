import hashlib
import json
import re
import unicodedata
from contextlib import nullcontext
from urllib.parse import unquote, urlsplit

from . import db
from .industry import selection
from .providers import ResearchError, source_url

PURPOSES = {"行业竞争", "部署决策"}
LABELS = {"公开披露", "厂商宣称", "分析判断", "待核实"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def decode(value):
    return json.loads(value)


def normalized(value):
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def entity_key(value):
    text = normalized(unicodedata.normalize("NFKC", value or ""))
    text = re.sub(r"(?<=[\u3400-\u9fff])\s+|\s+(?=[\u3400-\u9fff])", "", text)
    return text


def status():
    return db.one("SELECT * FROM station_settings WHERE id=1")


def record_step(task_id, stage, status_value, inputs=None, outputs=None):
    timestamp = db.now()
    db.execute(
        "INSERT INTO task_steps(task_id,stage,status,inputs_json,outputs_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(task_id,stage) DO UPDATE SET status=excluded.status,inputs_json=excluded.inputs_json,outputs_json=excluded.outputs_json,updated_at=excluded.updated_at",
        (task_id, stage, status_value, encode(inputs or {}), encode(outputs or {}), timestamp, timestamp),
    )


def link_document(connection, document_id, task_id, version_id):
    connection.execute("INSERT INTO document_task_links(document_id,task_id,recorded_version_id) VALUES(?,?,?) "
                       "ON CONFLICT(document_id,task_id) DO UPDATE SET recorded_version_id=excluded.recorded_version_id",
                       (document_id, task_id, version_id))
    from .atlas_jobs import CURRENT, queue_version
    if connection.execute("""SELECT 1 FROM tasks WHERE id=? AND kind IN
            ('feed','interactive','event_research','onboard','question','followup','revise')""",(task_id,)).fetchone() and connection.execute(CURRENT,(version_id,)).fetchone():
        queue_version(connection,version_id)


def document_title(title, url, document_id, version_id):
    filename = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return ((title or "").strip() or filename.strip() or f"文档 #{document_id}（版本 #{version_id}）")[:300]


def repair_catalog(c):
    from .atlas import audit, refresh_conflicts
    from .document_text import blocked_body, html_content

    for row in c.execute("""SELECT d.id,d.url,v.id vid FROM documents d JOIN document_versions v
            ON v.document_id=d.id AND v.content_hash=d.content_hash WHERE trim(d.title)=''""").fetchall():
        snapshot = c.execute("""SELECT body FROM source_snapshots WHERE version_id=?
            AND content_type LIKE '%html%' AND length(body)>0 ORDER BY id DESC LIMIT 1""", (row["vid"],)).fetchone()
        metadata = html_content(snapshot[0])[1] if snapshot else ""
        title = document_title(metadata, row["url"], row["id"], row["vid"])
        c.execute("UPDATE documents SET title=? WHERE id=?", (title, row["id"]))
        c.execute("UPDATE document_chunks SET heading=? WHERE version_id=? AND trim(heading)=''", (title,row["vid"]))
    for row in c.execute("""SELECT v.id,v.content FROM document_versions v WHERE v.extent LIKE '%原文%'
                           AND length(v.content)<3000""").fetchall():
        if issue := blocked_body(row["content"]):
            c.execute("UPDATE document_versions SET extent='获取失败',verification=? WHERE id=?", (issue,row["id"]))
            c.execute("UPDATE documents SET extent='获取失败',verification=? WHERE (id,content_hash) IN "
                      "(SELECT document_id,content_hash FROM document_versions WHERE id=?)", (issue,row["id"]))
            c.execute("DELETE FROM industry_queue WHERE version_id=?", (row["id"],))
            c.execute("UPDATE industry_sources SET message=? WHERE version_id=?", (issue,row["id"]))
    for node in c.execute("SELECT * FROM entities WHERE kind='软件版本' AND canonical_entity_id IS NULL").fetchall():
        releases = c.execute("SELECT id,subject FROM current_facts WHERE object=? AND predicate='发布版本'", (node["id"],)).fetchall()
        owners = {r["subject"] for r in releases}
        if len(owners) == 1:
            c.execute("UPDATE OR IGNORE entities SET variant=? WHERE id=?", (software_scope(owners.pop()),node["id"]))
        elif owners:
            for r in releases:
                target = entity("软件版本",node["name"],brand=node["brand"],software_id=r["subject"],connection=c)
                c.execute("UPDATE facts SET object=?,revision=revision+1 WHERE id=?", (target,r["id"]))
                audit(c,"绑定所属软件",fact=r["id"])
            for r in c.execute("UPDATE facts SET status='pending',reason='所属软件待核对',revision=revision+1 "
                               "WHERE status='published' AND manual=0 AND (subject=? OR object=?) RETURNING id", (node["id"],node["id"])).fetchall():
                audit(c,"所属软件待核对",fact=r[0])

    for row in c.execute("SELECT id FROM facts WHERE status='pending'").fetchall():
        refresh_conflicts(c, row["id"])


_VERSION_TAG = re.compile(r"v?(?P<number>\d+(?:\.\d+)+)(?P<suffix>[-+]\S+)?")


def _release_identity(name, owner):
    key = entity_key(name)
    label = entity_key(owner)
    qualified = False
    if label and key.startswith(label) and key != label:
        suffix = key[len(label):].lstrip()
        # 中文旁的空白会被 entity_key 消除。紧邻的数字版本可由规范名称确认，
        # 分支等任意文本则需要原文中的分隔，避免把较长的软件名当成版本。
        qualified = (
            key.startswith(label + " ")
            or (_VERSION_TAG.fullmatch(suffix) is not None and entity_key(f"{label} {suffix}") == key)
            or any(entity_key(name[:gap.start()]) == label for gap in re.finditer(r"\s+", name))
        )
        if qualified:
            key = suffix
    tag = _VERSION_TAG.fullmatch(key)
    if tag and not tag["suffix"]:
        key = tag["number"]
    return key, qualified


def release_key(name, owner):
    """仅规范完整的数字版本，保留预发布标识及其他后缀。"""
    return _release_identity(name, owner)[0]


VERSION_RELATIONS = {"发布版本", "关联版本"}
VERSION_OWNERS = """SELECT subject software_id,object version_id,id fact_id
                    FROM current_facts WHERE predicate IN ('发布版本','关联版本')"""


def full_version_name(key):
    # 只检查首段数字版本前的软件名，版本后缀中的文字不作为软件名。
    number = re.search(r"\d+(?:\.\d+)+", key)
    return bool(number and any(c.isalpha() for c in key[:number.start()].removeprefix("v")))


def release_match(tx, name, brand, owner=None):
    from .atlas import brand_conflict

    key = entity_key(name)
    targets = set()
    for row in tx.execute(f"""WITH owners AS ({VERSION_OWNERS})
            SELECT e.id,e.name,coalesce(nullif(e.brand,''),o.brand) brand,o.name owner FROM owners s
            JOIN entities e ON e.id=s.version_id JOIN entities o ON o.id=s.software_id
            WHERE (? IS NULL OR s.software_id=?)
            AND e.id NOT IN (SELECT version_id FROM owners GROUP BY version_id
                             HAVING count(DISTINCT software_id)>1)""",
            (owner, owner)):
        requested, qualified = _release_identity(name, row["owner"])
        if not owner and not qualified and not (entity_key(row["name"]) == key and full_version_name(key)):
            continue
        if requested == release_key(row["name"], row["owner"]) and not brand_conflict(row["brand"], brand, tx):
            targets.add(row["id"])
    if len(targets) > 1:
        raise ValueError("同名版本存在多个档案，请核对所属软件和版本")
    return next(iter(targets), None)


def software_scope(identifier):
    return f"软件 #{identifier}"


def save_document(source, task_id, *, transaction=None, pages=(), chunks=()):
    from .continuity import canonical_url
    original_url = source_url(source.url)
    url = canonical_url(original_url)
    content_hash = hashlib.sha256(source.content.encode()).hexdigest()
    timestamp = db.now()
    with (nullcontext(transaction) if transaction is not None else db.transaction()) as connection:
        previous = connection.execute("SELECT d.* FROM source_aliases a JOIN documents d ON d.id=a.document_id WHERE a.url IN (?,?) LIMIT 1", (url, original_url)).fetchone()
        if not previous:
            previous = connection.execute("SELECT * FROM documents WHERE url=?", (url,)).fetchone()
        if previous:
            url = previous["url"]
        preserve = previous and "原文" in previous["extent"] and "原文" not in source.extent
        connection.execute(
            "INSERT INTO documents(url,title,published_at,first_seen_at,last_fetched_at,extent,content,content_hash) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(url) DO NOTHING",
            (url, (source.title or "")[:300], source.published_at, timestamp, timestamp, source.extent, source.content, content_hash),
        )
        document_id = connection.execute("SELECT id FROM documents WHERE url=?", (url,)).fetchone()[0]
        for alias in {original_url, canonical_url(original_url), url}:
            connection.execute("INSERT OR IGNORE INTO source_aliases(url,document_id) VALUES(?,?)", (alias, document_id))
        if previous and not preserve:
            changed = previous["content_hash"] != content_hash
            connection.execute("UPDATE documents SET title=?,published_at=coalesce(?,published_at),last_fetched_at=?,extent=?,content=?,content_hash=?,"
                               "verified_at=CASE WHEN ? THEN NULL ELSE verified_at END,verification=CASE WHEN ? THEN '未核验' ELSE verification END WHERE id=?",
                               ((source.title or "")[:300], source.published_at, timestamp, source.extent, source.content, content_hash, changed, changed, document_id))
        connection.execute(
            "INSERT INTO document_versions(document_id,content_hash,content,extent,fetched_at,verification) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(document_id,content_hash) DO UPDATE SET extent=excluded.extent,fetched_at=excluded.fetched_at,"
            "verification=CASE WHEN verified_at IS NULL THEN excluded.verification ELSE verification END "
            "WHERE instr(excluded.extent,'原文') AND NOT instr(document_versions.extent,'原文')",
            (document_id, content_hash, source.content, source.extent, timestamp, "已保存原文，未人工核验" if "原文" in source.extent else "未核对原网页"),
        )
        version_id = connection.execute("SELECT id FROM document_versions WHERE document_id=? AND content_hash=?", (document_id, content_hash)).fetchone()[0]
        title = document_title(source.title, url, document_id, version_id)
        if not preserve:
            connection.execute("UPDATE documents SET title=? WHERE id=?", (title,document_id))
        if task_id is not None:
            link_document(connection, document_id, task_id, version_id)
        connection.execute("INSERT OR IGNORE INTO ingestion_queue(version_id,task_id,updated_at) VALUES(?,?,?)", (version_id, task_id, timestamp))
        if previous and not preserve and previous["content_hash"] != content_hash:
            from .atlas import migrate_evidence
            from .ingest.discoveries import sync_manual_events
            from .knowledge import invalidate
            for row in chunks:
                save_document_chunk(connection,version_id,row["position"],row["start"],row["page"],title,row["content"])
            migrate_evidence(connection, previous, version_id, source.content, title, pages)
            invalidate(document_id, "同一来源的内容版本发生变化，需要重新检查相关知识", connection=connection)
            sync_manual_events(connection, document_id)
            connection.execute("UPDATE research_cache SET status='expired' WHERE kind='search_web' AND status='success' AND EXISTS (SELECT 1 FROM json_each(outputs_json,'$.sources') s JOIN source_aliases a ON a.url=json_extract(s.value,'$.url') WHERE a.document_id=?)", (document_id,))
    return document_id, version_id


def save_document_chunk(connection, version_id, position, start, page, heading, content):
    connection.execute(
        "INSERT OR IGNORE INTO document_chunks(version_id,position,start_offset,end_offset,page,heading,content,content_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (version_id, position, start, start + len(content), page, heading, content, hashlib.sha256(content.encode()).hexdigest(), db.now()),
    )


def save_claim(document_id, version_id, statement, excerpt, label, *, manual_excerpt=False):
    if label not in LABELS:
        raise ResearchError("证据类别无效")
    document = db.one("SELECT * FROM document_versions WHERE id=? AND document_id=?", (version_id, document_id))
    if not document:
        raise ResearchError("证据引用了不存在的资料版本")
    if not excerpt.strip() or normalized(excerpt) not in normalized(document["content"]):
        raise ResearchError("证据摘录与检索内容不吻合，已停止保存分析结果")
    if manual_excerpt and excerpt != document["content"]:
        raise ResearchError("人工录入的摘录必须与保存的资料版本一致")
    verification = "检索内容吻合，原网页未独立核验"
    if label == "分析判断":
        verification = "分析判断，须结合所引依据阅读"
    if manual_excerpt:
        verification = "用户提供摘录，原网页未独立核验"
    with db.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO claims(document_id,document_version_id,statement,excerpt,label,verification,created_at) VALUES(?,?,?,?,?,?,?)",
            (document_id, version_id, statement.strip(), excerpt.strip(), label, verification, db.now()),
        )
        claim_id = connection.execute("SELECT id FROM claims WHERE document_version_id=? AND statement=? AND label=?", (version_id, statement.strip(), label)).fetchone()[0]
        if manual_excerpt:
            if not connection.execute("SELECT 1 FROM document_chunks WHERE version_id=? LIMIT 1", (version_id,)).fetchone():
                title = connection.execute("SELECT title FROM documents WHERE id=?", (document_id,)).fetchone()[0]
                # 保留人工摘录的原文位置和内容。
                save_document_chunk(connection, version_id, 0, 0, None, title, excerpt)
                connection.execute("UPDATE ingestion_queue SET status='indexed',detail=?,updated_at=? WHERE version_id=?",
                                   ("已建立 1 个人工摘录片段", db.now(), version_id))
            connection.execute("INSERT OR IGNORE INTO claim_evidence(claim_id,chunk_id,verdict,reason,created_at) "
                               "SELECT ?,id,'insufficient',?,? FROM document_chunks WHERE version_id=?",
                               (claim_id, "已关联用户提供的摘录，尚待核验原网页与摘录对说法的支持程度", db.now(), version_id))
        return claim_id


def verify_claim(connection, claim, choice):
    from .ingest.discoveries import sync_manual_events
    from .knowledge import invalidate

    verified_at = None if choice == "待核实" else db.now()
    connection.execute("UPDATE claims SET verification=?,verified_at=? WHERE id=?", (choice, verified_at, claim["id"]))
    sync_manual_events(connection, claim["document_id"])
    if choice == "人工核对发现不符":
        invalidate(claim["document_id"], "人工核对发现原文与既有说法不符", connection=connection)

    version = claim["document_version_id"]
    latest = connection.execute("""SELECT max(verified_at) FROM claims
        WHERE document_version_id=? AND verification='人工核对原网页摘录'""", (version,)).fetchone()[0]
    connection.execute("""UPDATE document_versions SET verified_at=?, verification=CASE
        WHEN ? IS NOT NULL THEN '至少一条摘录已人工核对'
        WHEN instr(extent,'原文') THEN '已保存原文，未人工核验' ELSE '未核对原网页' END
        WHERE id=? AND (? IS NOT NULL OR verification='至少一条摘录已人工核对')""",
        (latest, latest, version, latest))
    connection.execute("""UPDATE documents SET verified_at=?,verification=?
        WHERE id=? AND content_hash=(SELECT content_hash FROM document_versions WHERE id=?)
        AND (? IS NOT NULL OR verification='至少一条摘录已人工核对')""",
        (latest, "至少一条摘录已人工核对" if latest else "未核验", claim["document_id"], version, latest))


def canonical_entity_id(connection, identifier):
    row = connection.execute("SELECT coalesce(canonical_entity_id,id) FROM entities WHERE id=?", (identifier,)).fetchone()
    return row[0] if row else None


def entity(kind, name, state="active", summary="", *, brand="", variant="", connection=None, origin="", software_id=None):
    from .atlas import KINDS, vendor_names
    if kind not in KINDS or not name.strip():
        raise ValueError("研究对象类别或名称无效")
    key, brand, variant = map(entity_key, (name, brand, variant))
    timestamp = db.now()
    with (db.transaction() if connection is None else nullcontext(connection)) as tx:
        if kind == "软件版本":
            owner = None
            if software_id or re.fullmatch(r"软件\s*#\d+", variant):
                owner = canonical_entity_id(tx, software_id or int(variant.split("#")[1]))
                if not tx.execute("SELECT 1 FROM entities WHERE id=? AND kind='软件' AND state='active'", (owner,)).fetchone():
                    raise ValueError("所属软件不存在")
                variant = software_scope(owner)
            if match := release_match(tx, name, brand, owner):
                return match
            if not owner and not full_version_name(key):
                raise ValueError("软件版本需要所属软件或软件全名与完整版本号")
        names = vendor_names(tx)
        def equivalents(value):
            canonical = names.get(value, value)
            return encode(sorted({canonical, value} | {k for k, v in names.items() if v == canonical}))

        matches = tx.execute("""
            SELECT DISTINCT coalesce(e.canonical_entity_id,e.id) FROM entities e
            LEFT JOIN entity_aliases a ON e.id=a.entity_id AND a.brand=e.brand AND (a.origin=:origin OR (a.origin=\'\' AND e.kind=\'厂商\'))
            WHERE e.kind=:kind AND (e.normalized_name IN (SELECT value FROM json_each(:keys))
                OR a.normalized_name IN (SELECT value FROM json_each(:keys)))
                AND e.brand IN (SELECT value FROM json_each(:brands)) AND e.variant=:variant
        """, {"kind": kind, "keys": equivalents(key) if kind == "厂商" else encode([key]),
              "origin": origin, "brands": equivalents(brand), "variant": variant}).fetchall()
        if len(matches) > 1:
            exact = tx.execute("""SELECT coalesce(canonical_entity_id,id) FROM entities
                WHERE kind=? AND normalized_name=? AND brand=? AND variant=?""", (kind,key,brand,variant)).fetchone()
            if exact:
                return exact[0]
            raise ValueError("存在多个同名对象，需要核对身份")
        if matches:
            return matches[0][0]
        return tx.execute("""
            INSERT INTO entities(kind,name,normalized_name,state,summary,brand,variant,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
        """, (kind,name.strip(),key,state,summary,brand,variant,timestamp,timestamp)).lastrowid


def sync_event_tags(connection, event_id, event_type, extra_tags=()):
    allowed = set(selection().event_types)
    tags = {event_type} | {tag for tag in (extra_tags or ()) if tag in allowed}
    for tag in tags:
        connection.execute("INSERT OR IGNORE INTO event_tags(event_id,tag) VALUES(?,?)", (event_id, tag))


def add_event(item, claim_ids, entity_ids, topic_ids, existing_event_id=None):
    if item["event_type"] not in selection().event_types or not claim_ids:
        raise ResearchError("行业事件缺少有效类型或依据")
    for claim_id in claim_ids:
        if not db.one("SELECT id FROM claims WHERE id=?", (claim_id,)):
            raise ResearchError("行业事件引用了不存在的证据")
    key = normalized(item["identity_key"])
    if len(key) < 8:
        raise ResearchError("行业事件缺少可识别的厂商、进展或版本")
    evidence_dates = db.query(
        "SELECT d.published_at FROM claims c JOIN documents d ON d.id=c.document_id WHERE c.id IN (" + ",".join("?" for _ in claim_ids) + ") AND d.published_at IS NOT NULL",
        tuple(claim_ids),
    )
    publication = min((row["published_at"] for row in evidence_dates), default=None)
    with db.transaction() as connection:
        previous = connection.execute("SELECT e.id FROM event_aliases a JOIN events e ON e.id=a.event_id WHERE a.identity_key=?", (key,)).fetchone()
        if existing_event_id:
            target = connection.execute("SELECT id FROM events WHERE id=? AND state='active' AND canonical_event_id IS NULL", (existing_event_id,)).fetchone()
            if not target or previous and previous["id"] != target["id"]:
                raise ResearchError("事件编号和已有身份记录不一致")
            previous = target
        if previous:
            event_id = previous["id"]
            connection.execute("UPDATE events SET occurred_at=coalesce(occurred_at,?),"
                               "competitive_impact=CASE WHEN competitive_impact='' THEN ? ELSE competitive_impact END,updated_at=? WHERE id=?",
                               (item.get("occurred_at"), item.get("competitive_impact", ""), db.now(), event_id))
        else:
            cursor = connection.execute(
                "INSERT INTO events(identity_key,event_type,title,what_happened,why_important,competitive_impact,occurred_at,published_at,importance,background,created_at,updated_at,product_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, item["event_type"], item["title"], item["what_happened"], item["why_important"], item.get("competitive_impact", ""), item.get("occurred_at"), publication, item.get("importance", 1), int(item.get("background", False)), db.now(), db.now(), item.get("version", "")),
            )
            event_id = cursor.lastrowid
            if item.get("pending_verification"):
                connection.execute("UPDATE events SET state='pending' WHERE id=?",(event_id,))
        connection.execute("INSERT OR IGNORE INTO event_aliases(identity_key,event_id) VALUES(?,?)", (key, event_id))
        sync_event_tags(connection, event_id, item["event_type"], item.get("tags"))
        for claim_id in claim_ids:
            connection.execute("INSERT OR IGNORE INTO event_claims(event_id,claim_id) VALUES(?,?)", (event_id, claim_id))
        for entity_id in entity_ids:
            entity_id = canonical_entity_id(connection, entity_id) or entity_id
            connection.execute("INSERT INTO event_entities(event_id,entity_id) VALUES(?,?) "
                               "ON CONFLICT(event_id,entity_id) DO UPDATE SET feed_only=0 WHERE event_entities.feed_only=1", (event_id, entity_id))
        for topic_id in topic_ids:
            connection.execute("INSERT INTO event_topics(event_id,topic_id,impact) VALUES(?,?,?) "
                               "ON CONFLICT(event_id,topic_id) DO UPDATE SET feed_only=0,impact=excluded.impact WHERE event_topics.feed_only=1",
                               (event_id, topic_id, item.get("why_important", "")))
    return event_id, previous is None


def revise(topic_id, purpose, conclusion, revision_status, boundaries, unresolved, reason, event_id, support_ids, oppose_ids):
    if purpose not in PURPOSES or revision_status not in {"初步判断", "得到加强", "需要修正", "存在争议", "待核实"}:
        raise ResearchError("专题判断类别无效")
    if not support_ids and not oppose_ids:
        raise ResearchError("专题判断没有引用证据")
    if not db.one("SELECT id FROM topics WHERE id=?", (topic_id,)):
        raise ResearchError("专题判断引用了不存在的专题")
    if event_id and not db.one("SELECT id FROM events WHERE id=?", (event_id,)):
        raise ResearchError("专题判断引用了不存在的事件")
    valid = db.query("SELECT id,label,verification FROM claims WHERE id IN (" + ",".join("?" for _ in support_ids + oppose_ids) + ")", tuple(support_ids + oppose_ids))
    if len(valid) != len(set(support_ids + oppose_ids)):
        raise ResearchError("专题判断引用了不存在的证据")
    if all(item["label"] in {"分析判断", "待核实"} for item in valid):
        raise ResearchError("专题判断缺少公开资料或厂商陈述作为依据")
    if any(item["id"] in support_ids and item["verification"] == "人工核对发现不符" for item in valid):
        raise ResearchError("已发现与原网页不符的说法不能支持当前判断")
    with db.transaction() as connection:
        connection.execute("INSERT OR IGNORE INTO judgments(topic_id,purpose) VALUES(?,?)", (topic_id, purpose))
        judgment = connection.execute("SELECT * FROM judgments WHERE topic_id=? AND purpose=?", (topic_id, purpose)).fetchone()
        previous = connection.execute("SELECT * FROM judgment_versions WHERE id=?", (judgment["current_version_id"],)).fetchone() if judgment["current_version_id"] else None
        if not previous and revision_status in {"得到加强", "需要修正"}:
            revision_status = "初步判断"
        if previous and normalized(previous["conclusion"]) == normalized(conclusion) and normalized(previous["boundaries"]) == normalized(boundaries) and normalized(previous["unresolved"]) == normalized(unresolved) and previous["status"] == revision_status and previous["event_id"] == event_id:
            old_support = {row[0] for row in connection.execute("SELECT claim_id FROM judgment_evidence WHERE version_id=? AND stance='支持'", (previous["id"],))}
            old_oppose = {row[0] for row in connection.execute("SELECT claim_id FROM judgment_evidence WHERE version_id=? AND stance='反对'", (previous["id"],))}
            if old_support == set(support_ids) and old_oppose == set(oppose_ids):
                return previous["id"], False
        cursor = connection.execute(
            "INSERT INTO judgment_versions(judgment_id,version,conclusion,status,boundaries,unresolved,reason,event_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (judgment["id"], previous["version"] + 1 if previous else 1, conclusion, revision_status, boundaries, unresolved, reason, event_id, db.now(timespec="microseconds")),
        )
        version_id = cursor.lastrowid
        for claim_id in support_ids:
            connection.execute("INSERT INTO judgment_evidence(version_id,claim_id,stance) VALUES(?,?,'支持')", (version_id, claim_id))
        for claim_id in oppose_ids:
            connection.execute("INSERT INTO judgment_evidence(version_id,claim_id,stance) VALUES(?,?,'反对')", (version_id, claim_id))
        connection.execute("UPDATE judgments SET current_version_id=?,status=? WHERE id=?", (version_id, revision_status, judgment["id"]))
    return version_id, True


def station_scope():
    companies = db.query("SELECT id,name,kind FROM entities WHERE followed=1 AND state='active' ORDER BY kind,name")
    topics = db.query("SELECT id,title,question FROM topics WHERE research_state='active' ORDER BY id")
    return {"entities": companies, "topics": topics}
