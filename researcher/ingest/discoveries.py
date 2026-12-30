from .. import continuity, db, station

CATEGORIES = {
    "产品发布":"新厂商与新产品", "提供产品":"新厂商与新产品", "品牌归属":"新厂商与新产品",
    "软件更新":"软件与模型进展", "发布版本":"软件与模型进展", "支持模型":"软件与模型进展",
    "提供软件":"软件与模型进展", "依赖软件":"软件与模型进展",
    "商业进展":"客户采用与商业进展", "合作伙伴":"客户采用与商业进展",
    "采用产品":"客户采用与商业进展", "采用方案":"客户采用与商业进展", "案例设备":"客户采用与商业进展",
    "研究":"研究认知更新"
}


def record(c, identity, category, title, summary, score, *, event=None, fact=None, version=None,
           task=None, discovered=None, published=None, available=None):
    now = available or db.now(timespec="microseconds")
    section = CATEGORIES.get(category, "今日重要发现" if event else "技术与规格更新")
    c.execute("""INSERT OR IGNORE INTO discoveries(identity,category,title,summary,score,event_id,fact_id,
        version_id,task_id,discovered_at,published_at,available_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (continuity.digest(identity),section,title,summary,score,event,fact,version,task,discovered or now,published,now))


SUPPORTED_CLAIM = """(x.verification='人工核对原网页摘录' OR (x.verification!='人工核对发现不符'
    AND EXISTS(SELECT 1 FROM claim_evidence ce WHERE ce.claim_id=x.id AND ce.verdict='supported')))"""
# 已有完整原文时，手工摘录另存为一个版本，须能在当前原文中逐字找到。
CURRENT_EXCERPT = """(v.content_hash=doc.content_hash OR (v.extent='用户提供摘录'
    AND instr(doc.extent,'原文') AND instr(doc.content,v.content)>0))"""


def sync_manual_events(c, document_id):
    events = c.execute("""SELECT e.* FROM events e WHERE e.id IN (
        SELECT ec.event_id FROM event_claims ec JOIN claims x ON ec.claim_id=x.id WHERE x.document_id=?)
        AND e.state IN ('pending','active') AND e.canonical_event_id IS NULL
        AND e.identity_key NOT LIKE 'feed:%'""", (document_id,)).fetchall()
    for event in events:
        event_id = event["id"]
        identity = continuity.digest(["event", event_id])
        saved = c.execute("SELECT version_id FROM discoveries WHERE identity=? AND task_id IS NULL", (identity,)).fetchone()
        if not saved and event["state"] != "pending":
            continue
        evidence = c.execute(f"""SELECT x.document_version_id FROM event_claims ec JOIN claims x ON x.id=ec.claim_id
            JOIN document_versions v ON x.document_version_id=v.id JOIN documents doc ON v.document_id=doc.id
            WHERE ec.event_id=? AND {CURRENT_EXCERPT} AND {SUPPORTED_CLAIM}
            ORDER BY x.document_version_id=? DESC,x.id LIMIT 1""", (event_id, saved[0] if saved else None)).fetchone()
        if evidence:
            if not saved:
                record(c, ["event", event_id], event["event_type"], event["title"], event["what_happened"], 0,
                       event=event_id, version=evidence[0], published=event["published_at"], discovered=event["created_at"])
            elif saved[0] != evidence[0]:
                c.execute("UPDATE discoveries SET version_id=? WHERE identity=?", (evidence[0], identity))
            c.execute("UPDATE events SET state='active',updated_at=? WHERE id=? AND state='pending'", (db.now(), event_id))
        elif saved:
            c.execute("""UPDATE events SET state='pending',updated_at=? WHERE id=? AND state='active'
                AND NOT EXISTS(SELECT 1 FROM feed_items WHERE event_id=? AND state='clustered')""",
                (db.now(), event_id, event_id))


def day_rows(start, end):
    rows = db.query(f"""SELECT d.*,v.document_id,e.identity_key LIKE 'feed:%' AS feed,
        ((d.version_id IS NULL OR doc.content_hash=v.content_hash) AND
         (d.event_id IS NULL OR EXISTS(SELECT 1 FROM feed_items i
            WHERE i.event_id=e.id AND i.state='clustered' AND i.version_id=d.version_id)))
          OR (e.identity_key NOT LIKE 'feed:%' AND {CURRENT_EXCERPT} AND EXISTS(
            SELECT 1 FROM event_claims ec JOIN claims x ON x.id=ec.claim_id
            WHERE ec.event_id=e.id AND x.document_version_id=d.version_id AND {SUPPORTED_CLAIM})) AS usable
        FROM discoveries d LEFT JOIN document_versions v ON d.version_id=v.id
        LEFT JOIN documents doc ON doc.id=v.document_id LEFT JOIN events e ON e.id=d.event_id
        WHERE d.available_at>=? AND d.available_at<?
        AND (d.fact_id IS NULL OR EXISTS (SELECT 1 FROM current_facts f WHERE f.id=d.fact_id))
        AND (d.event_id IS NULL OR (e.state='active' AND e.canonical_event_id IS NULL))""", (start, end))
    visible = []
    for row in rows:
        feed = row.pop("feed")
        if not row.pop("usable"):
            # 首篇报道被移除后，仍可引用同一事件的其他报道。后续进展有独立的可用时间。
            if not feed or row["identity"] != continuity.digest(["event", row["event_id"]]):
                continue
            replacement = db.one("""SELECT i.version_id,i.document_id,i.published_at,
                coalesce(i.manual_score,i.score) AS score,json_extract(i.output_json,'$.title') AS title,
                json_extract(i.output_json,'$.summary') AS summary FROM feed_items i
                JOIN document_versions v ON i.version_id=v.id JOIN documents doc ON doc.id=v.document_id
                WHERE i.event_id=? AND i.state='clustered' AND v.content_hash=doc.content_hash
                AND (SELECT relation FROM event_cluster_decisions WHERE item_id=i.id ORDER BY id DESC LIMIT 1)='same_event'
                ORDER BY score DESC,i.id LIMIT 1""", (row["event_id"],))
            if not replacement:
                continue
            row.update(replacement)
        visible.append(row)
    return sorted(visible, key=lambda row: (row["score"], row["available_at"], row["id"]), reverse=True)


def group_rows(rows):
    grouped = {}
    for row in rows:
        key = row["category"], row["title"], row["version_id"],row["task_id"]
        group = grouped.setdefault(key,dict(row, entries=[]))
        group["entries"].append(row)
    return list(grouped.values())


def research(c, task_id, ids, events):
    for event in set(events):
        row = c.execute("""SELECT e.*,x.document_version_id vid FROM events e JOIN event_claims ec ON e.id=ec.event_id
            JOIN claims x ON x.id=ec.claim_id JOIN claim_evidence ce ON x.id=ce.claim_id
            JOIN tasks t ON t.id=ce.task_id WHERE t.id=? AND e.id=? AND e.created_at>=t.started_at
            AND ce.verdict='supported' AND x.verification!='人工核对发现不符' ORDER BY x.id LIMIT 1""",
            (task_id,event)).fetchone()
        if row:
            record(c,["event",event],row["event_type"],row["title"],row["what_happened"],0,
                   event=event,version=row["vid"],task=task_id,discovered=row["created_at"],published=row["published_at"])
    for i in set(ids):
        row = c.execute("""SELECT k.id,k.body,v.created_at FROM knowledge_items k JOIN knowledge_versions v
            ON v.item_id=k.id AND v.version=k.revision WHERE k.id=? AND k.status='supported' AND v.task_id=?""",
            (i,task_id)).fetchone()
        if row:
            record(c,["knowledge",i,station.normalized(row["body"])],"研究","研究任务 #"+str(task_id),
                   row["body"],0,task=task_id,discovered=row["created_at"])
