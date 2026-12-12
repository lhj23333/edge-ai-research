from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db, research
from .config import COST_PROFILES, Limits, settings
from .providers import cost_windows, topic_calls, usage_counts, usage_day_bounds


def next_run(clock, zone, after=None):
    return next_topic_run("daily", clock, 0, zone, after)


def next_topic_run(frequency, clock, weekday, zone, after=None):
    local = (after or datetime.now(timezone.utc)).astimezone(ZoneInfo(zone))
    hour, minute = (int(item) for item in clock.split(":"))
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if frequency == "weekly":
        candidate += timedelta(days=(weekday - candidate.weekday()) % 7)
    if candidate <= local:
        candidate += timedelta(days=7 if frequency == "weekly" else 1)
    return candidate.astimezone(timezone.utc).isoformat(timespec="seconds")


def pause_topic_schedule(connection, topic_id):
    connection.execute("UPDATE topic_research_schedules SET next_run=NULL WHERE topic_id=?", (topic_id,))
    queued = connection.execute("SELECT id,session_id FROM tasks WHERE topic_id=? AND schedule_key LIKE 'topic-revision:%' AND status='queued'", (topic_id,)).fetchall()
    timestamp = db.now()
    for task in queued:
        connection.execute("UPDATE tasks SET status='cancelled',finished_at=?,progress='计划已停用' WHERE id=?", (timestamp, task["id"]))
        connection.execute("UPDATE research_sessions SET status='cancelled',updated_at=? WHERE id=?", (timestamp, task["session_id"]))
        connection.execute("UPDATE topic_retry_quotas SET status='finished' WHERE task_id=? AND status='active'", (task["id"],))


def release_expired(checked):
    if not db.one("SELECT task_id FROM topic_retry_quotas WHERE status='active' AND auto_released_at<=? "
                  "UNION ALL SELECT id FROM usage WHERE status='reserved' AND auto_released_at<=? LIMIT 1", (checked, checked)):
        return
    with db.transaction() as connection:
        connection.execute("UPDATE research_operations SET status='unknown',updated_at=? WHERE status='running' AND EXISTS "
                           "(SELECT 1 FROM usage u WHERE u.task_id=research_operations.task_id AND u.request_key=research_operations.operation_key "
                           "AND u.status='reserved' AND u.auto_released_at<=?)", (checked, checked))
        connection.execute("UPDATE usage SET status='unknown' WHERE status='reserved' AND auto_released_at<=?", (checked,))
        expired = connection.execute("UPDATE topic_retry_quotas SET status='expired' WHERE status='active' AND auto_released_at<=? "
                                     "RETURNING task_id", (checked,)).fetchall()
        for row in expired:
            task = connection.execute("UPDATE tasks SET status='interrupted',finished_at=?,progress='定时研究等待超时' "
                                      "WHERE id=? AND status='queued' RETURNING session_id", (checked, row["task_id"])).fetchone()
            if task:
                connection.execute("UPDATE research_sessions SET status='interrupted',updated_at=? WHERE id=?",
                                   (checked, task["session_id"]))


def tick():
    from .ingest import briefing, health, jobs
    checked = db.now()
    release_expired(checked)
    station = db.one("SELECT * FROM station_settings WHERE id=1")
    if not station["auto_enabled"]:
        return
    if not db.one("SELECT id FROM tasks WHERE kind='feed' AND status IN ('queued','running') LIMIT 1") and jobs.has_work(checked):
        jobs.enqueue(automatic=True)
    if station["next_run"] and station["next_run"] <= checked:
        health.refresh()
        briefing.enqueue_polish(briefing.compose())
        following = next_run(station["schedule_time"], settings()["limits"]["timezone"])
        db.execute("UPDATE station_settings SET next_run=? WHERE id=1", (following,))
    try:
        schedule_directed_research()
    except ValueError as error:
        record_error(error)
    schedule_event_research()
    from .atlas_jobs import schedule
    try:
        schedule(station["auto_enabled"])
    except ValueError as error:
        record_error(error)


def record_error(error):
    db.execute("INSERT INTO runtime(name,value) VALUES('scheduler_error',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value WHERE runtime.value!=excluded.value", (str(error),))


def schedule_directed_research():
    config = settings()
    limits = Limits(**config["limits"])
    policy = config["research"]
    cost = COST_PROFILES[config["cost_profile"]]
    current = datetime.now(timezone.utc)
    checked = current.isoformat(timespec="seconds")
    zone = ZoneInfo(limits.timezone)
    local = current.astimezone(zone)
    day = local.date().isoformat()
    bounds = usage_day_bounds(local.date(), zone)
    midnight = bounds[0]
    with db.transaction() as connection:
        if not connection.execute("SELECT id FROM station_settings WHERE id=1 AND auto_enabled=1 AND watchlist_confirmed=1 AND sources_confirmed=1").fetchone():
            return
        if connection.execute("SELECT id FROM tasks WHERE automatic=1 AND session_id IS NOT NULL AND status IN ('queued','running') LIMIT 1").fetchone():
            return

        gap = connection.execute(f"""
            SELECT g.* FROM research_gaps g
            WHERE g.status IN ('open','deferred') AND g.automatic_allowed=1
              AND NOT {research.GAP_CONTINUATION_REQUIRED}
              AND (g.target_kind='domain' OR (g.target_kind='topic'
                   AND EXISTS (SELECT 1 FROM topics WHERE id=g.target_id AND research_state='active')
                   AND NOT EXISTS (SELECT 1 FROM tasks WHERE topic_id=g.target_id AND status IN ('queued','running')))
                   OR (g.target_kind='entity'
                   AND EXISTS (SELECT 1 FROM entities WHERE id=g.target_id AND followed=1 AND state='active')))
              AND (g.next_check_at<=:checked
                OR (g.target_kind IN ('topic','entity') AND g.target_id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM events e
                    WHERE e.state='active' AND e.id IN (
                        SELECT event_id FROM event_topics WHERE g.target_kind='topic' AND topic_id=g.target_id
                        UNION ALL
                        SELECT event_id FROM event_entities WHERE g.target_kind='entity' AND entity_id=g.target_id
                    ) AND (julianday(e.updated_at)>julianday(g.updated_at) OR EXISTS (
                        SELECT 1 FROM feed_items i WHERE i.event_id=e.id AND i.state='clustered'
                          AND julianday(i.event_visible_at)>julianday(g.updated_at)
                    ))
                ))
                OR (g.target_kind='topic' AND g.target_id IS NOT NULL AND EXISTS (
                    WITH topic_events AS (
                        SELECT e.id,e.representative_document_id FROM event_topics et JOIN events e ON e.id=et.event_id
                        WHERE et.topic_id=g.target_id AND e.state='active'
                    )
                    SELECT 1 FROM document_versions v WHERE julianday(v.fetched_at)>julianday(g.updated_at) AND v.document_id IN (
                        SELECT l.document_id FROM document_task_links l JOIN tasks t ON t.id=l.task_id
                        WHERE t.topic_id=g.target_id AND coalesce(json_array_length(t.job_json,'$.selected_note_ids'),0)=0
                        UNION ALL SELECT representative_document_id FROM topic_events
                        UNION ALL SELECT i.document_id FROM feed_items i JOIN topic_events e ON e.id=i.event_id WHERE i.state='clustered'
                        UNION ALL SELECT c.document_id FROM claims c JOIN event_claims ec ON ec.claim_id=c.id JOIN topic_events e ON e.id=ec.event_id
                        UNION ALL SELECT c.document_id FROM claims c JOIN judgment_evidence je ON je.claim_id=c.id
                                  JOIN judgments j ON j.current_version_id=je.version_id WHERE j.topic_id=g.target_id
                        UNION ALL SELECT c.document_id FROM claims c JOIN knowledge_evidence ke ON ke.claim_id=c.id
                                  JOIN knowledge_facets kf ON kf.item_id=ke.item_id WHERE kf.topic_id=g.target_id
                    )
                )))
            ORDER BY g.priority DESC,g.attempts,g.id LIMIT 1
        """, {"checked": checked}).fetchone()
        followups = connection.execute("SELECT count(*) FROM tasks WHERE kind='followup' AND automatic=1 AND julianday(created_at)>=julianday(?)", (midnight,)).fetchone()[0] if gap else 0
        plan = connection.execute("""
            SELECT t.id,t.title,t.question,s.frequency,s.schedule_time,s.weekday,s.next_run
            FROM topic_research_schedules s JOIN topics t ON s.topic_id=t.id
            WHERE s.next_run<=? AND t.research_state!='archived'
              AND NOT EXISTS (SELECT 1 FROM tasks WHERE topic_id=t.id AND status IN ('queued','running'))
            ORDER BY s.next_run,t.id LIMIT 1
        """, (checked,)).fetchone()
        if not gap and not plan:
            return

        used, automatic = usage_counts(connection, bounds)
        remaining = min(limits.daily_requests - used, policy["automatic_daily_requests"] - automatic)
        redline = any(spent >= limit for _, limit, spent in cost_windows(connection, limits, day))
        if gap and not redline and followups < policy["followups_per_day"] and remaining >= policy["followup_requests"]:
            research.enqueue_gap(gap, connection, automatic=True)
        elif plan and not redline and remaining > 0 and topic_calls(connection, bounds) < cost.daily_topic_calls:
            job = research.topic_job(plan)
            task_id = research.enqueue("revise", job, schedule_key=f"topic-revision:{plan['id']}:{plan['next_run']}",
                                       automatic=True, connection=connection)
            expires = (current + timedelta(minutes=policy["timeout_minutes"])).isoformat(timespec="seconds")
            connection.execute("INSERT OR IGNORE INTO topic_retry_quotas(task_id,topic_id,auto_released_at) VALUES(?,?,?)",
                               (task_id, plan["id"], expires))
            following = next_topic_run(plan["frequency"], plan["schedule_time"], plan["weekday"], limits.timezone, current)
            connection.execute("UPDATE topic_research_schedules SET next_run=? WHERE topic_id=?", (following, plan["id"]))
        else:
            return
        connection.execute("DELETE FROM runtime WHERE name='scheduler_error'")


def schedule_event_research():
    from . import station
    from .industry import selection
    config = settings()
    research_policy = config["research"]
    if not research_policy["automatic_event_research"]:
        return
    limits = Limits(**config["limits"])
    current = datetime.now(timezone.utc)
    zone = ZoneInfo(limits.timezone)
    local = current.astimezone(zone)
    day = local.date().isoformat()
    bounds = usage_day_bounds(local.date(), zone)
    midnight = bounds[0]
    try:
        with db.transaction() as connection:
            if not connection.execute("SELECT id FROM station_settings WHERE id=1 AND auto_enabled=1 AND watchlist_confirmed=1 AND sources_confirmed=1").fetchone():
                return
            if connection.execute("SELECT id FROM tasks WHERE status IN ('queued','running') LIMIT 1").fetchone():
                return
            if any(spent >= limit for _, limit, spent in cost_windows(connection, limits, day)):
                return
            allowance = research_policy["followup_requests"]
            used, automatic = usage_counts(connection, bounds)
            if used + allowance > limits.daily_requests or automatic + allowance > research_policy["automatic_daily_requests"]:
                return
            count = connection.execute("SELECT count(*) FROM tasks WHERE kind='event_research' AND automatic=1 AND created_at>=?", (midnight,)).fetchone()[0]
            if count >= research_policy["followups_per_day"]:
                return
            policy = selection()
            since = (current - timedelta(hours=policy.freshness_hours)).isoformat(timespec="seconds")
            candidates = connection.execute("SELECT e.id FROM events e JOIN feed_items i ON i.event_id=e.id WHERE i.state='clustered' AND i.tier='T1' "
                                            "AND i.published_at>=? AND coalesce(i.manual_score,i.score)>=? AND e.state='active' AND e.canonical_event_id IS NULL "
                                            "AND e.event_type IN (SELECT value FROM json_each(?)) "
                                            "GROUP BY e.id ORDER BY max(coalesce(i.manual_score,i.score)) DESC,e.heat_score DESC,e.id DESC",
                                            (since, policy.auto_research_score, station.encode(policy.auto_research_types))).fetchall()
            for candidate in candidates:
                key = research.event_schedule_key(connection, candidate["id"])
                if connection.execute("SELECT id FROM tasks WHERE schedule_key=?", (key,)).fetchone():
                    continue
                research.enqueue_event(candidate["id"], automatic=True, schedule_key=key, connection=connection)
                connection.execute("DELETE FROM runtime WHERE name='scheduler_error'")
                return
    except ValueError as error:
        record_error(error)
