import asyncio
import sys

from researcher import db, worker
from researcher.atlas_jobs import RULES, SPEC_RULES, enqueue
from researcher.config import DATA, ROOT, resolve_route


async def verify_reuse(version):
    before = db.one("SELECT count(*) n FROM facts")
    identifier = enqueue(version=version)
    assert enqueue(version=version) == identifier
    task = worker.claim_task(True)
    assert task and task["id"] == identifier
    await worker.run_task(task)
    assert db.one("SELECT status FROM tasks WHERE id=?", (identifier,))["status"] == "success"
    assert db.one("SELECT count(*) n FROM facts") == before
    assert not db.query("SELECT id FROM usage WHERE task_id=?", (identifier,))


async def run():
    if not DATA.is_relative_to(ROOT / ".work") or resolve_route("deep_write").profile.provider != "cli_codebuddy":
        raise RuntimeError("仅在隔离目录使用 CodeBuddy CLI 验证")
    db.initialize()
    failures = []
    for name in sys.argv[1:]:
        row = db.one("SELECT id,url FROM industry_sources WHERE name LIKE ?", ("%" + name + "%",))
        task_id = enqueue(source=row["id"])
        assert enqueue(source=row["id"]) == task_id
        task = worker.claim_task(True)
        assert task and task["id"] == task_id
        print(row["url"], task_id, flush=True)
        await worker.run_task(task)
        state = db.one("SELECT status,error,result_text FROM tasks WHERE id=?", (task_id,))
        print(state, flush=True)
        if state["status"] != "success":
            failures.append(name)
        else:
            version = db.one("SELECT version_id FROM industry_sources WHERE id=?", (row["id"],))["version_id"]
            assert db.one("SELECT id FROM source_snapshots WHERE version_id=?", (version,))
            for rules in (RULES, SPEC_RULES):
                queue = db.one("SELECT status,task_id FROM industry_queue WHERE version_id=? AND rules=?",
                               (version, rules))
                assert queue["status"] == "done"
                if rules == SPEC_RULES:
                    assert enqueue(version=version, specs_only=True) == queue["task_id"]
            assert db.one(
                """SELECT f.id FROM current_facts f JOIN fact_evidence e ON f.id=e.fact_id
                JOIN document_chunks c ON c.id=e.chunk_id WHERE c.version_id=?""",
                (version,),
            ), name
            await verify_reuse(version)
    assert not db.query("PRAGMA foreign_key_check")
    assert not failures, failures


if __name__ == "__main__":
    asyncio.run(run())
