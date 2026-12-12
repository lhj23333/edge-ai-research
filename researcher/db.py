import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import DATA, config_lock, prepare_data

SCHEMA_VERSION = 15


def now(*, timespec="seconds"):
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def connect():
    prepare_data()
    connection = sqlite3.connect(DATA / "researcher.sqlite3", timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=20000")
    return connection


@contextmanager
def transaction():
    connection = connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize():
    with config_lock(), open_database() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            raise RuntimeError("数据库版本不匹配，请使用 import-v14 转换至独立目录")
        if not version:
            from .atlas import initialize_catalog

            script = Path(__file__).parent / "migrations/015_industry.sql"
            connection.executescript("BEGIN IMMEDIATE;\n" + script.read_text())
            initialize_catalog(connection)
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            connection.commit()
        else:
            from .atlas import reconcile_vendors

            connection.execute("BEGIN IMMEDIATE")
            reconcile_vendors(connection)
            connection.commit()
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
