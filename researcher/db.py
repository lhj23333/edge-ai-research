import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import DATA, config_lock, prepare_data

SCHEMA_VERSION = 18
SUPPORTED_VERSIONS = range(15, SCHEMA_VERSION + 1)
MIGRATIONS = Path(__file__).parent / "migrations"


def now(*, timespec="seconds"):
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def local_day(timestamp, zone):
    if timestamp is None:
        return None
    value = datetime.fromisoformat(timestamp)
    # 只提供了年月日的原文没有发布时间，按原日期筛选。
    if len(timestamp) == 10:
        return value.date().isoformat()
    return value.astimezone(ZoneInfo(zone)).date().isoformat()


def connect():
    prepare_data()
    connection = sqlite3.connect(DATA / "researcher.sqlite3", timeout=20)
    connection.row_factory = sqlite3.Row
    connection.create_function('local_day', 2, local_day, deterministic=True)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=20000")
    return connection


@contextmanager
def transaction():
    connection = connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        if connection.execute("SELECT 1 FROM spec_dirty LIMIT 1").fetchone():
            from .specs import refresh
            refresh(connection)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def verify(connection, *, versions=(SCHEMA_VERSION,)):
    if connection.execute("PRAGMA user_version").fetchone()[0] not in versions:
        raise ValueError("数据库版本不匹配")
    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("数据库完整性检查失败")
    if connection.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("数据库外键检查失败")
    connection.execute("SELECT * FROM current_facts LIMIT 0")


def migrate(connection):
    from .atlas import ensure_catalog_terms, initialize_catalog, reconcile_vendors
    from .specs import ensure_policy
    from .station import repair_catalog

    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        with connection:
            ensure_catalog_terms(connection)
            ensure_policy(connection)
        return
    if version and version not in SUPPORTED_VERSIONS:
        raise ValueError(f"不支持直接升级数据库版本 {version}，版本 14 请使用 import-v14 转换至独立目录")
    scripts = []
    for target in SUPPORTED_VERSIONS:
        if target <= version:
            continue
        paths = list(MIGRATIONS.glob(f"{target:03d}_*.sql"))
        if len(paths) != 1:
            raise ValueError(f"数据库迁移 {target:03d} 缺失或重复")
        scripts.append(paths[0].read_text(encoding="utf-8"))
    with connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + "\n".join(scripts))
        if not version:
            initialize_catalog(connection)
        else:
            ensure_catalog_terms(connection)
        if version == 15:
            repair_catalog(connection)
            reconcile_vendors(connection)
        if version in (15, 16):
            from .atlas_catalog import upgrade
            upgrade(connection)
        ensure_policy(connection)
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        verify(connection)


def initialize():
    with config_lock(), open_database() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        migrate(connection)
    os.chmod(DATA / "researcher.sqlite3", 0o600)


@contextmanager
def open_database():
    connection = connect()
    try:
        yield connection
    finally:
        connection.close()


def query(sql, parameters=()):
    connection = connect()
    try:
        return [dict(row) for row in connection.execute(sql, parameters).fetchall()]
    finally:
        connection.close()


def one(sql, parameters=()):
    rows = query(sql, parameters)
    return rows[0] if rows else None


def execute(sql, parameters=()):
    with transaction() as connection:
        cursor = connection.execute(sql, parameters)
        return cursor.lastrowid
