import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import db
from .config import DATA, write_json


def convert(source: Path):
    source = source.resolve(strict=True)
    if DATA.exists() and any(DATA.iterdir()):
        raise ValueError("目标数据目录必须为空")
    config = json.loads((source / "config.json").read_text()) if (source / "config.json").exists() else {}
    with closing(sqlite3.connect((source / "researcher.sqlite3").as_uri() + "?mode=ro", uri=True)) as old:
        if old.execute("PRAGMA user_version").fetchone()[0] != 14:
            raise ValueError("需要版本 14 的数据库")
        db.initialize()
        with tempfile.TemporaryDirectory(dir=DATA) as directory:
            snapshot = Path(directory) / "snapshot.sqlite3"
            with closing(sqlite3.connect(snapshot)) as target:
                old.backup(target)
            with db.open_database() as c, c:
                c.execute("PRAGMA foreign_keys=OFF")
                c.execute("BEGIN IMMEDIATE")
                c.execute("ATTACH DATABASE ? AS original", (str(snapshot),))
                import_rows(c)
    write_json("config.json", config)
    for table in (
        "documents",
        "document_versions",
        "research_sessions",
        "annotations",
        "entities",
        "industry_queue",
    ):
        print(table, db.one(f"SELECT count(*) n FROM {table}")["n"])


def import_rows(c):
    c.execute("DELETE FROM station_settings")
    tables = c.execute("""SELECT m.name FROM main.sqlite_master m JOIN original.sqlite_master o USING(name)
        WHERE m.type='table' AND o.type='table' AND m.name NOT IN
        ('entities','runtime','content_cache','research_cache','research_evidence_versions','evidence_processing')""")
    for (table,) in tables.fetchall():
        c.execute(f'INSERT INTO main."{table}" SELECT * FROM original."{table}"')
        if (
            c.execute(f'SELECT count(*) FROM main."{table}"').fetchone()[0]
            != c.execute(f'SELECT count(*) FROM original."{table}"').fetchone()[0]
        ):
            raise ValueError(f"{table} 转换数量不一致")
    c.execute("""INSERT INTO entities(id,kind,name,normalized_name,summary,state,followed,created_at,updated_at,canonical_entity_id)
        SELECT id,CASE kind WHEN '产品' THEN '产品系列' WHEN '应用场景' THEN '业务场景'
        WHEN '技术路线' THEN '计算架构' WHEN '软件生态' THEN '软件' ELSE kind END,
        name,normalized_name,summary,state,followed,created_at,updated_at,canonical_entity_id FROM original.entities""")
    c.execute("UPDATE tasks SET status='interrupted' WHERE status IN ('running','queued')")
    c.execute("UPDATE research_sessions SET status='interrupted' WHERE status='running'")
    c.execute("UPDATE usage SET status='interrupted' WHERE status='reserved'")
    c.execute("UPDATE feed_runs SET status='interrupted' WHERE status='running'")
    c.execute("UPDATE topic_retry_quotas SET status='finished' WHERE status='active'")
    c.execute("UPDATE research_gaps SET status='deferred' WHERE status='running'")
    c.execute("UPDATE station_settings SET auto_enabled=0,next_run=NULL")
    c.execute("UPDATE topic_research_schedules SET next_run=NULL")
    c.execute("UPDATE knowledge_items SET status='needs_review' WHERE status='supported'")
    c.execute("UPDATE judgments SET status='待核实'")
    for table in ("relations", "entity_fields", "sdk_releases", "adoption_cases", "entity_claims"):
        for row in c.execute(f"SELECT * FROM original.{table}"):
            c.execute(
                "INSERT INTO fact_revisions(action,snapshot,created_at) VALUES(?,?,?)",
                ("历史候选 " + table, json.dumps(dict(row), ensure_ascii=False), db.now()),
            )
    c.execute("""INSERT INTO industry_queue(version_id,rules,status)
       SELECT v.id,'initial','history' FROM document_versions v JOIN documents d ON d.id=v.document_id
       WHERE v.content_hash=d.content_hash AND v.content!='' AND v.extent NOT LIKE '%摘要%'
       AND v.extent NOT LIKE '%摘录%' AND NOT EXISTS (
         SELECT 1 FROM document_task_links l JOIN tasks t ON t.id=l.task_id WHERE l.document_id=d.id
         AND json_array_length(t.job_json,'$.selected_note_ids')>0)""")
    if (
        c.execute("PRAGMA main.foreign_key_check").fetchone()
        or c.execute("PRAGMA main.integrity_check").fetchone()[0] != "ok"
    ):
        raise ValueError("转换后数据库完整性检查失败")
