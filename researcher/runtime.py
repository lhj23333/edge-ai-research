import hashlib
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .industry import INDUSTRY


def build_id():
    digest = hashlib.sha256()
    for root, patterns in (
        (Path(__file__).parent, ("*.py", "*.html", "*.sql", "static/**/*")),
        (INDUSTRY, ("*.json", "*.jsonl", "*.md")),
    ):
        for pattern in patterns:
            for path in sorted(root.rglob(pattern)):
                if path.is_file():
                    digest.update(path.relative_to(root).as_posix().encode())
                    digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


BUILD_ID = build_id()


def pulse():
    with db.transaction() as connection:
        connection.executemany(
            "INSERT INTO runtime(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value "
            "WHERE runtime.value!=excluded.value",
            (("worker_build", BUILD_ID), ("worker_heartbeat", db.now())),
        )


def readiness():
    row = db.one("""
        SELECT (SELECT value FROM runtime WHERE name='worker_build') AS worker_build,
               (SELECT value FROM runtime WHERE name='worker_heartbeat') AS heartbeat,
               (SELECT count(*) FROM tasks WHERE status='queued') AS queued,
               (SELECT count(*) FROM tasks WHERE status='running') AS running,
               (SELECT user_version FROM pragma_user_version) AS schema_version
    """)
    live = False
    if row["heartbeat"]:
        delta = datetime.now(timezone.utc) - datetime.fromisoformat(row["heartbeat"])
        live = 0 <= delta.total_seconds() < 20
    ready = live and row["worker_build"] == BUILD_ID and row["schema_version"] == db.SCHEMA_VERSION
    return {
        **row,
        "build_id": BUILD_ID,
        "worker": "running" if live else "stopped",
        "status": "ready" if ready else "unavailable",
    }
