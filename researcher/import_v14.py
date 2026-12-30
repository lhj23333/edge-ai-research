import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import db
from .config import DATA, stored_routes, write_json


def convert(source: Path):
    source = source.resolve(strict=True)
    if DATA.exists() and any(DATA.iterdir()):
        raise ValueError("目标数据目录必须为空")
    config = json.loads((source / "config.json").read_text()) if (source / "config.json").exists() else {}
    config["model_routes"] = stored_routes(config.get("model_routes"))
    for profile in config.get("profiles", []):
        profile.update(chat_verified=None, search_verified=None, tools_verified=None)
    with closing(sqlite3.connect((source / "researcher.sqlite3").as_uri() + "?mode=ro", uri=True)) as old:
        if old.execute("PRAGMA user_version").fetchone()[0] != 14:
            raise ValueError("需要版本 14 的数据库")
        DATA.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 在同一文件系统中完成转换，失败时目标仍为空，允许直接重试。
        with tempfile.TemporaryDirectory(dir=DATA.parent, prefix=".import-v14-") as directory:
            staging = Path(directory)
            snapshot = staging / "snapshot.sqlite3"
            with closing(sqlite3.connect(snapshot)) as target:
                old.backup(target)
            database = staging / "researcher.sqlite3"
            with closing(sqlite3.connect(database)) as c:
                c.row_factory = sqlite3.Row
                db.migrate(c)
                c.execute("PRAGMA foreign_keys=OFF")
                c.execute("ATTACH DATABASE ? AS original", (str(snapshot),))
                with c:
                    c.execute("BEGIN IMMEDIATE")
                    import_rows(c)
                    db.verify(c)
            snapshot.unlink()
            database.chmod(0o600)
            write_json("config.json", config, directory=staging)
            staging.replace(DATA)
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
    from .task_state import pause_imported_tasks

    c.execute("DELETE FROM station_settings")
    tables = c.execute("""SELECT m.name FROM main.sqlite_master m JOIN original.sqlite_master o USING(name)
        WHERE m.type='table' AND o.type='table' AND m.name NOT IN
        ('entities','runtime','content_cache','research_cache','research_evidence_versions','evidence_processing')""")
    for (table,) in tables.fetchall():
        # 两端使用相同的列名。新列采用目标表默认值，旧列消失时要求显式转换。
        old = {r[1] for r in c.execute(f'PRAGMA original.table_info("{table}")')}
        names = [r[1] for r in c.execute(f'PRAGMA main.table_info("{table}")') if r[1] in old]
        if set(names) != old:
            raise ValueError(f"{table} 含有未映射的旧列")
        columns = ",".join(f'"{name}"' for name in names)
        c.execute(f'INSERT INTO main."{table}" ({columns}) SELECT {columns} FROM original."{table}"')
        if (
            c.execute(f'SELECT count(*) FROM main."{table}"').fetchone()[0]
            != c.execute(f'SELECT count(*) FROM original."{table}"').fetchone()[0]
        ):
            raise ValueError(f"{table} 转换数量不一致")
    c.execute("""INSERT INTO entities(id,kind,name,normalized_name,summary,state,followed,created_at,updated_at,canonical_entity_id)
        SELECT id,CASE kind WHEN '产品' THEN '产品系列' WHEN '应用场景' THEN '业务场景'
        WHEN '技术路线' THEN '计算架构' WHEN '软件生态' THEN '软件' ELSE kind END,
        name,normalized_name,summary,state,followed,created_at,updated_at,canonical_entity_id FROM original.entities""")
    pause_imported_tasks(c, "从版本 14 导入，任务没有自动重试")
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
    from .station import repair_catalog
    repair_catalog(c)
