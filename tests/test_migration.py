import json
import sqlite3
import zipfile
from contextlib import closing

import pytest

from researcher import cli, config, db, import_v14


def test_v14_import_preserves_briefings_and_can_retry(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    monkeypatch.setattr(import_v14, "DATA", target)
    monkeypatch.setattr(db, "DATA", target)
    # 仅构造转换依赖的旧表，保留旧版的九列简报和三列别名。
    with closing(sqlite3.connect(source / "researcher.sqlite3")) as old:
        old.executescript("""
            PRAGMA user_version=14;
            CREATE TABLE daily_briefings(day,created_at,event_ids_json,background_ids_json,revision_ids_json,
                                         body,polished,evidence_hash,polish_attempted);
            INSERT INTO daily_briefings VALUES('2026-01-02','2026-01-02','[]','[]','[]','今日记录','','',NULL);
            CREATE TABLE entities(id,kind,name,normalized_name,summary,state,followed,created_at,updated_at,canonical_entity_id);
            INSERT INTO entities VALUES(1,'产品','系列 A','a','','active',1,'2026-01-01','2026-01-01',NULL);
            CREATE TABLE entity_aliases(normalized_name,name,entity_id);
            INSERT INTO entity_aliases VALUES('alias','别名',2);
            CREATE TABLE station_settings(id,auto_enabled);
            INSERT INTO station_settings VALUES(1,1);
        """)
        for name in ("relations", "entity_fields", "sdk_releases", "adoption_cases", "entity_claims"):
            old.execute(f"CREATE TABLE {name}(id)")
        with pytest.raises(ValueError, match="外键"):
            import_v14.convert(source)
        assert not list(target.iterdir())
        with old:
            old.execute("UPDATE entity_aliases SET entity_id=1")
        import_v14.convert(source)
        assert old.execute("PRAGMA user_version").fetchone()[0] == 14
    assert db.one("SELECT body,discovery_ids_json FROM daily_briefings") == {"body": "今日记录", "discovery_ids_json": "[]"}
    alias = db.one("SELECT kind,a.brand,origin FROM entities e JOIN entity_aliases a ON a.entity_id=e.id")
    assert alias == {"kind": "产品系列", "brand": "", "origin": ""}
    assert not db.one("SELECT auto_enabled FROM station_settings")["auto_enabled"]


@pytest.mark.parametrize(("version", "legacy"), [(15, True), (15, False), (16, False), (17, False)])
def test_backup_before_upgrade_and_restore(tmp_path, monkeypatch, version, legacy):
    monkeypatch.setattr(cli, "DATA", tmp_path)
    monkeypatch.setattr(config, "DATA", tmp_path)
    path = tmp_path / "researcher.sqlite3"
    with closing(sqlite3.connect(path)) as original:
        for step in range(15, version + 1):
            script, = db.MIGRATIONS.glob(f"{step:03d}_*.sql")
            original.executescript(script.read_text())
        with original:
            original.execute(f"PRAGMA user_version={version}")
            original.execute("INSERT INTO daily_briefings VALUES('2026-01-02','2026-01-02','[]','[]','[]','保留','','',NULL)")
        config.write_json("config.json", {"model_routes": {"deep_review": {}, "write": {"output_tokens": 512}}}, directory=tmp_path)
    backup = tmp_path / "before.zip"
    if legacy:
        with zipfile.ZipFile(backup, "w") as archive:
            archive.write(path, path.name)
            archive.write(tmp_path / "config.json", "config.json")
            archive.writestr("manifest.json", json.dumps({"version": 3, "created_at": db.now(), "includes_secrets": False}))
    else:
        cli.backup(backup)
        with closing(sqlite3.connect(path)) as original:
            assert original.execute("PRAGMA user_version").fetchone()[0] == version
    cli.restore(backup, replace=True)
    assert config.settings()["model_routes"]["cluster"]["output_tokens"] == 512
    with closing(sqlite3.connect(path)) as restored:
        restored.row_factory = sqlite3.Row
        db.verify(restored)
        db.migrate(restored)
        db.verify(restored)
        assert tuple(restored.execute("SELECT body,discovery_ids_json FROM daily_briefings").fetchone()) == ("保留", "[]")


def test_incomplete_migration_cannot_advance_schema(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "MIGRATIONS", tmp_path)
    with closing(sqlite3.connect(":memory:")) as c:
        c.execute("PRAGMA user_version=16")
        with pytest.raises(ValueError, match="017"):
            db.migrate(c)
        assert c.execute("PRAGMA user_version").fetchone()[0] == 16
