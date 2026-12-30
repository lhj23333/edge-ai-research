from . import db, research, station
from .providers import Cancelled


def complete(connection, task_id, progress, *, result=None, body="", status="success", error=""):
    if status not in {"success", "partial", "failed"}:
        raise ValueError("无效的完成状态")
    updated = connection.execute(
        """
        UPDATE tasks SET status=?,result_json=?,result_text=?,progress=?,error=?,finished_at=?,heartbeat=?
        WHERE id=? AND cancel_requested=0 AND status='running'
    """,
        (status, station.encode(result or {}), body, progress, error, db.now(), db.now(), task_id),
    )
    if not updated.rowcount:
        raise Cancelled("任务已取消或已结束")


def stop_task(connection, task_id, status, message):
    progress = {"cancelled": "已取消", "interrupted": "已中断", "failed": "执行失败"}[status]
    timestamp = db.now()
    task = connection.execute(
        "UPDATE tasks SET status=?,error=?,progress=?,finished_at=? WHERE id=? AND status IN ('queued','running') "
        "RETURNING id,kind,session_id,job_json",
        (status, message, progress, timestamp, task_id),
    ).fetchone()
    if task is None:
        return
    connection.execute(
        "UPDATE feed_runs SET status=?,error=?,finished_at=? WHERE task_id=? AND status='running'",
        (status, message, timestamp, task_id),
    )
    if task["session_id"]:
        connection.execute(
            "UPDATE research_sessions SET status=?,updated_at=? WHERE id=?",
            (status, timestamp, task["session_id"]),
        )
        if task["kind"] == "followup" and status == "interrupted":
            research.reopen_interrupted_gap(task, connection)
        else:
            research.finish_gap(task, False, connection=connection)


def request_cancel(task_id):
    with db.transaction() as connection:
        return cancel(connection, task_id)


def cancel(connection, task_id):
    task = connection.execute(
        "UPDATE tasks SET cancel_requested=1 WHERE id=? AND status IN ('queued','running') RETURNING status",
        (task_id,),
    ).fetchone()
    if not task:
        return "任务已结束"
    if task["status"] == "queued":
        stop_task(connection, task_id, "cancelled", "任务已取消")
        return "任务已取消"
    return "已提交取消请求"


def interrupt(connection, task_id):
    task = connection.execute(
        "SELECT kind,status,cancel_requested FROM tasks WHERE id=? AND status IN ('queued','running')", (task_id,)
    ).fetchone()
    if not task:
        return
    resumable = task["kind"] in {"feed", "event_index", "local_search"}
    if task["cancel_requested"] and (task["status"] == "queued" or resumable):
        stop_task(connection, task_id, "cancelled", "任务已取消")
    elif resumable:
        connection.execute("UPDATE tasks SET status='queued',progress='等待后台继续处理' WHERE id=?", (task_id,))
    else:
        # 运行中的模型请求可能已经计费，后台停止时无法确认取消是否完成。
        stop_task(connection, task_id, "interrupted", "后台服务停止，任务没有自动重试")


def interrupt_requests(connection):
    connection.execute("UPDATE research_cache SET status='unknown' WHERE status='running'")
    connection.execute("UPDATE research_operations SET status='unknown' WHERE status='running'")
    connection.execute("UPDATE usage SET status='interrupted' WHERE status='reserved'")
    reason = "请求结果未知，请核对计费记录"
    connection.execute("""UPDATE item_evaluations AS e SET status='unknown',reason=?,updated_at=?
        WHERE status='pending' AND EXISTS (
            SELECT 1 FROM research_operations o WHERE o.task_id=e.task_id AND o.operation_key='feed:'||e.id
              AND o.status='unknown')""", (reason, db.now()))
    # 核验与提取请求按候选编号记录，不经过条目评分表。
    connection.execute("""UPDATE processing_runs AS r SET stage='计费待确认',detail=?,updated_at=?
        WHERE item_id IS NOT NULL AND stage NOT IN ('已确认重试','已发布','未通过','计费待确认')
          AND EXISTS (SELECT 1 FROM research_operations o WHERE o.task_id=r.task_id
            AND o.operation_key GLOB 'candidate:'||r.candidate_id||':*' AND o.status='unknown')""",
        (reason, db.now()))


def pause_imported_tasks(connection, reason):
    interrupt_requests(connection)
    timestamp = db.now()
    connection.execute("UPDATE tasks SET status='interrupted',progress='已中断',finished_at=?,error=? "
                       "WHERE status IN ('queued','running')", (timestamp, reason))
    connection.execute("UPDATE topics SET schedule='manual',next_run=NULL")
    connection.execute("UPDATE station_settings SET auto_enabled=0,next_run=NULL,last_status='never',last_error='' WHERE id=1")
    connection.execute("UPDATE research_sessions SET status='interrupted',updated_at=? WHERE status='running'", (timestamp,))
    connection.execute("UPDATE research_gaps SET status='deferred' WHERE status='running'")
    connection.execute("UPDATE feed_runs SET status='interrupted',error=?,finished_at=? WHERE status='running'", (reason, timestamp))
    connection.execute("UPDATE topic_research_schedules SET next_run=NULL")
    connection.execute("UPDATE topic_retry_quotas SET status='finished' WHERE status='active'")
    connection.execute("DELETE FROM runtime")


def recover():
    with db.transaction() as connection:
        interrupt_requests(connection)
        tasks = connection.execute(
            "SELECT id FROM tasks WHERE status='running' OR (status='queued' AND cancel_requested=1)"
        ).fetchall()
        for task in tasks:
            interrupt(connection, task["id"])
        connection.execute(
            "UPDATE topic_retry_quotas SET status='finished' WHERE status='active' AND task_id IN "
            "(SELECT id FROM tasks WHERE status NOT IN ('queued','running'))"
        )
