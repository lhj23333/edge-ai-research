import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from .. import atlas, continuity, db, knowledge, station
from ..config import COST_PROFILES, DATA, settings
from ..industry import selection
from ..providers import yield_to_manual
from .collectors import parse_date, stamp
from .gate import processing_source


class Decision(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reason: str = Field(default="聚簇判定完成", max_length=500)
    relation: Literal["same_event", "follow_up", "new_event"] = "new_event"
    confidence: Literal["high", "uncertain"] = "high"
    event_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def relation_target(self, info: ValidationInfo):
        if self.relation == "new_event":
            self.event_id = None
            return self
        allowed_ids = {item["id"] for item in info.context["candidates"]} if info.context else None
        if self.event_id is None or (allowed_ids is not None and self.event_id not in allowed_ids):
            self.relation = "new_event"
            self.event_id = None
        return self


def candidates_for(summary, now, policy):
    top = min(policy.cluster_top, COST_PROFILES[settings()["cost_profile"]].event_candidates)
    return knowledge.event_candidates(summary.title + "\n" + summary.summary, now - timedelta(days=policy.cluster_days), top)


def shortlist(candidates, policy):
    return [candidate for candidate in candidates if candidate["similarity"] >= policy.cluster_similarity]


def confirmed(decision):
    if decision.confidence == "uncertain":
        return Decision(relation="new_event", confidence="high", event_id=None, reason="复核后仍缺少可确认的同一事件依据。" + decision.reason[:420])
    return decision


def metrics_for(rows, now, policy):
    cutoff = now - timedelta(hours=policy.freshness_hours)
    latest = {}
    for row in rows:
        if "gate_reason" in row.keys() and row["gate_reason"]=="inferred_date":
            continue
        published = parse_date(row["published_at"])
        if published and cutoff <= published <= now:
            key = row["publisher_key"]
            latest[key] = max(latest.get(key, cutoff), published)
    heat = sum(2 ** (-(now - published).total_seconds() / (policy.heat_half_life_hours * 3600)) for published in latest.values())
    return len(latest), heat


def refresh_heat(now, policy):
    cutoff = stamp(now - timedelta(hours=policy.freshness_hours))
    groups = {}
    for row in db.query("SELECT i.event_id,i.publisher_key,i.published_at,i.gate_reason FROM feed_items i WHERE i.state='clustered' AND i.published_at>=?", (cutoff,)):
        groups.setdefault(row["event_id"], []).append(row)
    expired = db.query("SELECT id FROM events WHERE heat_score>0 AND NOT EXISTS (SELECT 1 FROM feed_items WHERE state='clustered' AND event_id=events.id AND published_at>=?)", (cutoff,))
    updates = [(*metrics_for(rows, now, policy), identifier) for identifier, rows in groups.items()] + [(0, 0, row["id"]) for row in expired]
    if updates:
        with db.transaction() as connection:
            connection.executemany("UPDATE events SET independent_source_count=?,heat_score=? WHERE id=?", updates)


def show_heat(events, now, policy):
    if not events:
        return
    event_ids = {event["id"] for event in events}
    groups = {identifier: [] for identifier in event_ids}
    cutoff = stamp(now - timedelta(hours=policy.freshness_hours))
    for row in db.query("SELECT event_id,publisher_key,published_at,gate_reason FROM feed_items WHERE state='clustered' "
                        "AND (published_at>=? OR gate_reason='inferred_date') AND event_id IN ("
                        + ",".join("?" for _ in event_ids) + ")", (cutoff, *event_ids)):
        groups[row["event_id"]].append(row)
    for event in events:
        rows = groups[event["id"]]
        event["freshness_hours"] = policy.freshness_hours
        event["inferred_date"] = any(row["gate_reason"] == "inferred_date" and row["published_at"] == event.get("published_at") for row in rows)
        event["independent_source_count"], event["heat_score"] = metrics_for(rows, now, policy)


def effective_score(item):
    return item["manual_score"] if item["manual_score"] is not None else item["score"]


def update_event(connection, event_id, now, policy, *, manual_assignment=False):
    event = connection.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    items = connection.execute("SELECT * FROM feed_items WHERE event_id=? AND state='clustered' ORDER BY published_at,id", (event_id,)).fetchall()
    sync_event_links(connection, event_id, items, stamp(now))
    count, heat = metrics_for(items, now, policy)
    first_party = int(any(item["tier"] == "T1" for item in items))
    connection.execute("UPDATE events SET independent_source_count=?,heat_score=?,first_party_confirmed=?,updated_at=? WHERE id=?", (count, heat, first_party, stamp(now), event_id))
    if not items:
        connection.execute("UPDATE events SET representative_document_id=NULL,state=CASE "
                           "WHEN identity_key LIKE 'feed:%' AND canonical_event_id IS NULL "
                           "AND NOT EXISTS(SELECT 1 FROM event_claims ec JOIN claims c ON ec.claim_id=c.id "
                           "WHERE ec.event_id=? AND c.verification!='机器核验') THEN 'archived' ELSE state END WHERE id=?",
                           (event_id, event_id))
        return
    reactivated = event["state"] == "archived" and event["canonical_event_id"] is None
    has_briefing_item = any((row["track_mode"] or "briefing") == "briefing" for row in items)
    if reactivated or (event["background"] and has_briefing_item):
        connection.execute("UPDATE events SET background=?,state=? WHERE id=?",
                           (0 if has_briefing_item else event["background"], "active" if reactivated else event["state"], event_id))
    locked = event["cluster_locked"] and not manual_assignment
    if locked and any(row["document_id"] == event["representative_document_id"] for row in items):
        return
    owners = {row[0] for row in connection.execute("SELECT entity_id FROM event_entities WHERE event_id=?", (event_id,))}

    def preference(item):
        rank = 2 if item["tier"] == "T1" else 1 if item["tier"] == "T1.5" and item["owner_entity_id"] in owners else 0
        return rank, effective_score(item) or 0

    top = max(items, key=preference)
    if locked:
        connection.execute("UPDATE events SET representative_document_id=? WHERE id=?", (top["document_id"], event_id))
        return
    summary = station.decode(top["output_json"])
    first = min((row["published_at"] for row in items if row["published_at"]), default=None)
    if event["published_at"]:
        first = min(first or event["published_at"], event["published_at"])
    connection.execute("UPDATE events SET representative_document_id=?,title=?,what_happened=?,why_important=?,event_type=?,product_version=?,published_at=? WHERE id=?",
                       (top["document_id"], summary["title"], summary["summary"], summary["importance_reason"], summary["event_type"], summary["version"], first, event_id))
    station.sync_event_tags(connection, event_id, summary["event_type"], summary.get("tags"))


def sync_event_links(connection, event_id, items, now):
    entity_ids = set()
    names = {}
    topics = {}
    for item in items:
        data = station.decode(item["output_json"])
        for entity in data["entities"]:
            if entity["kind"] not in atlas.KINDS:
                continue
            key = (entity["kind"], station.entity_key(entity["name"]), entity.get("brand", ""), entity.get("variant", ""))
            names.setdefault(key, entity["name"])
        if item["tier"] == "T1" and item["owner_entity_id"]:
            entity_ids.add(item["owner_entity_id"])
        for topic_id in data["topic_ids"]:
            topics.setdefault(topic_id, data["importance_reason"])
    for (kind, _, brand, variant), name in names.items():
        entity_ids.add(station.entity(kind, name, brand=brand, variant=variant, connection=connection))
    entity_links = {row[0]: row[1] for row in connection.execute("SELECT entity_id,feed_only FROM event_entities WHERE event_id=?", (event_id,))}
    connection.executemany("DELETE FROM event_entities WHERE event_id=? AND entity_id=?",
                           ((event_id, identifier) for identifier, feed_only in entity_links.items() if feed_only and identifier not in entity_ids))
    connection.executemany("INSERT INTO event_entities(event_id,entity_id,feed_only) VALUES(?,?,1)",
                           ((event_id, identifier) for identifier in entity_ids - entity_links.keys()))
    topic_links = connection.execute("SELECT topic_id,impact FROM event_topics WHERE event_id=? AND feed_only=1", (event_id,)).fetchall()
    connection.executemany("DELETE FROM event_topics WHERE event_id=? AND topic_id=?",
                           ((event_id, row["topic_id"]) for row in topic_links if row["topic_id"] not in topics))
    connection.executemany("INSERT INTO event_topics(event_id,topic_id,impact,feed_only) "
                           "SELECT ?,id,?,1 FROM topics WHERE id=? AND research_state='active' "
                           "ON CONFLICT(event_id,topic_id) DO UPDATE SET impact=excluded.impact WHERE event_topics.feed_only=1 AND event_topics.impact!=excluded.impact",
                           ((event_id, impact, identifier) for identifier, impact in topics.items()))


def crosses_versions(version, *target_versions):
    version = station.normalized(version)
    known_versions = {station.normalized(value) for value in target_versions} - {""}
    return bool(version and known_versions - {version})


def assignment_reason(connection, item_id):
    row = connection.execute("SELECT reason FROM feed_manual_reviews WHERE item_id=? AND action='assignment' ORDER BY id DESC LIMIT 1",
                             (item_id,)).fetchone()
    return row[0] if row else "使用人工指定的事件归属"


def commit(item, summary, decision, candidates, reviewed, now, policy, *, transaction=None):
    timestamp = stamp(now)
    with (nullcontext(transaction) if transaction is not None else db.transaction()) as connection:
        current = connection.execute("SELECT * FROM feed_items WHERE id=?", (item["id"],)).fetchone()
        if current["state"] != "selected" or current["event_id"] is not None:
            return current["event_id"]
        if not processing_source(connection, item["id"]):
            return None
        if effective_score(current) < policy.threshold(current["tier"], current["category"]):
            connection.execute("UPDATE feed_items SET state='scored_out',updated_at=? WHERE id=?", (timestamp, item["id"]))
            return None
        manual = current["manual_target_event_id"] is not None
        if manual:
            decision = Decision(relation="same_event", confidence="high", event_id=current["manual_target_event_id"],
                                reason=assignment_reason(connection, current["id"]))
        event_id = decision.event_id
        target = connection.execute("SELECT product_version FROM events WHERE id=? AND state='active' AND canonical_event_id IS NULL", (event_id,)).fetchone() if event_id else None
        if manual and not target:
            raise ValueError("人工指定的目标事件已失效，请重新指定归属")
        if event_id and not target:
            event_id = None
            decision = Decision(relation="new_event", confidence="high", event_id=None, reason="原候选事件已经失效，已单独保留资料")
        if target and decision.relation == "same_event":
            candidate = next((row for row in candidates if row["id"] == event_id), {})
            if crosses_versions(summary.version, target["product_version"], candidate.get("product_version")):
                reason = "明确版本不同，按后续进展记录。" + decision.reason
                decision = decision.model_copy(update={"relation": "follow_up", "reason": reason[:500]})
        if not event_id:
            key = "feed:" + continuity.digest(current["canonical_url"])
            background = 1 if current["track_mode"] == "history" else 0
            event_id = connection.execute(
                "INSERT INTO events(identity_key,event_type,title,what_happened,why_important,published_at,importance,background,created_at,updated_at,product_version) VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
                (key, summary.event_type, summary.title, summary.summary, summary.importance_reason, current["published_at"],
                 max(1, min(5, int(effective_score(current) / 20))), background, timestamp, timestamp, summary.version),
            ).fetchone()[0]
            connection.execute("INSERT INTO event_aliases(identity_key,event_id) VALUES(?,?)", (key, event_id))
            station.sync_event_tags(connection, event_id, summary.event_type, summary.tags)
        data = summary.model_dump()
        visible_at = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
        connection.execute("UPDATE feed_items SET event_id=?,state='clustered',output_json=?,error='',next_attempt_at=NULL,updated_at=?,event_visible_at=? WHERE id=?",
                           (event_id, station.encode(data), timestamp, visible_at, item["id"]))
        connection.execute("INSERT INTO event_cluster_decisions(item_id,candidates_json,similarity,relation,reviewed,reason,final_event_id,created_at,manual) VALUES(?,?,?,?,?,?,?,?,?)",
                           (item["id"], station.encode(candidates), candidates[0]["similarity"] if candidates else None, decision.relation, int(reviewed), decision.reason, event_id, visible_at, int(manual)))
        if manual:
            connection.execute("UPDATE events SET cluster_locked=1 WHERE id=?", (event_id,))
        update_event(connection, event_id, now, policy, manual_assignment=manual and decision.relation == "same_event")
        if decision.relation != "same_event":
            from .discoveries import record
            record(connection, ["event",event_id,summary.version,summary.summary] if decision.relation=="follow_up" else ["event",event_id],
                   summary.event_type, summary.title, summary.summary, effective_score(current),
                   event=event_id, version=current["version_id"], published=current["published_at"],
                   discovered=current["discovered_at"], available=visible_at)
        return event_id


async def decide(item, summary, call, policy):
    now = datetime.now(timezone.utc)
    if item["manual_target_event_id"]:
        decision = Decision(relation="same_event", confidence="high", event_id=item["manual_target_event_id"], reason="使用人工指定的事件归属")
        return decision, [], False
    if item["cluster_candidates_json"] is None:
        candidates = await asyncio.to_thread(candidates_for, summary, now, policy)
        db.execute("UPDATE feed_items SET cluster_candidates_json=? WHERE id=?", (station.encode(candidates), item["id"]))
    else:
        top = min(policy.cluster_top, COST_PROFILES[settings()["cost_profile"]].event_candidates)
        candidates = station.decode(item["cluster_candidates_json"])[:top]
    similar = shortlist(candidates, policy)
    reviewed = False
    if similar:
        payload = {"item": summary.model_dump(), "published_at": item["published_at"], "candidates": similar}
        decision = confirmed(await call("cluster", payload, Decision))
    else:
        decision = Decision(relation="new_event", confidence="high", event_id=None, reason="近期没有达到相似度阈值的事件")
    yield_to_manual()
    return decision, candidates, reviewed


async def assign(item, summary, call, policy):
    decision, candidates, reviewed = await decide(item, summary, call, policy)
    now = datetime.now(timezone.utc)
    event_id = commit(item, summary, decision, candidates, reviewed, now, policy)
    if event_id:
        await asyncio.to_thread(knowledge.sync_event_vectors, now - timedelta(days=policy.cluster_days))
    return event_id


def queue_event_index(connection):
    if (DATA / "search.sqlite3").is_file():
        connection.execute("INSERT INTO tasks(kind,prompt,profile_id,profile_fingerprint,provider,model,created_at,priority) "
                           "SELECT 'event_index','更新事件向量索引','','','','',?,-6 WHERE NOT EXISTS "
                           "(SELECT 1 FROM tasks WHERE kind='event_index' AND status='queued' AND cancel_requested=0)", (db.now(),))


def refresh_event_index():
    return knowledge.sync_event_vectors(datetime.now(timezone.utc) - timedelta(days=selection().cluster_days))


def correct_assignment(item_id, target_id, reason):
    from .jobs import record_review
    now = datetime.now(timezone.utc)
    policy = selection()
    # 人工归属与 cluster_locked 在同一事务中写入。
    with db.transaction() as connection:
        item = connection.execute("SELECT * FROM feed_items WHERE id=? AND state!='duplicate'", (item_id,)).fetchone()
        target = connection.execute("SELECT * FROM events WHERE id=? AND state='active' AND canonical_event_id IS NULL", (target_id,)).fetchone()
        if not item or not target:
            raise ValueError("条目不存在或重复，目标必须是有效事件")
        record_review(connection, item_id, "assignment", reason, event_id=target_id)
        if item["state"] != "clustered":
            connection.execute("UPDATE feed_items SET manual_target_event_id=?,updated_at=? WHERE id=?", (target_id, stamp(now), item_id))
            return
        move_assignment(connection, item, target, reason, now, policy)
        queue_event_index(connection)


def move_assignment(connection, item, target, reason, now, policy):
    item_id, old_id, target_id = item["id"], item["event_id"], target["id"]
    version = station.decode(item["output_json"]).get("version")
    relation = "follow_up" if crosses_versions(version, target["product_version"]) else "same_event"
    visible_at = db.now(timespec="microseconds")
    connection.execute("UPDATE feed_items SET event_id=?,manual_target_event_id=?,updated_at=?,event_visible_at=? WHERE id=?",
                       (target_id, target_id, stamp(now), visible_at if target_id != old_id else item["event_visible_at"], item_id))
    connection.execute("INSERT INTO event_cluster_decisions(item_id,relation,manual,reason,final_event_id,created_at) VALUES(?,?,1,?,?,?)", (item_id, relation, reason, target_id, visible_at))
    if relation == "follow_up":
        connection.execute("UPDATE events SET cluster_locked=1 WHERE id=?", (target_id,))
    for event_id in {old_id, target_id}:
        update_event(connection, event_id, now, policy, manual_assignment=event_id != target_id or relation == "same_event")
        connection.execute("UPDATE events SET cluster_locked=1 WHERE id=?", (event_id,))
    if old_id != target_id:
        merged = connection.execute("UPDATE events SET canonical_event_id=?,state='merged' WHERE id=? AND identity_key LIKE 'feed:%' AND NOT EXISTS(SELECT 1 FROM feed_items WHERE event_id=?) AND NOT EXISTS(SELECT 1 FROM event_claims WHERE event_id=?)", (target_id, old_id, old_id, old_id))
        if merged.rowcount:
            connection.execute("UPDATE event_aliases SET event_id=? WHERE event_id=?", (target_id, old_id))
