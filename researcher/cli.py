import argparse
import fcntl
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import ExitStack, closing
from pathlib import Path

from . import db
from .config import (
    DATA,
    ROOT,
    CostSettings,
    Limits,
    Profile,
    ResearchSettings,
    config_lock,
    prepare_data,
    read_json,
    stored_routes,
    write_json,
)


def lock_file(name):
    prepare_data()
    handle = (DATA / name).open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise SystemExit(f"相关服务正在运行（{name}），请停止服务后重试") from None
    return handle


def serve(port):
    import uvicorn
    with lock_file("web.lock"):
        uvicorn.run("researcher.app:app", host="127.0.0.1", port=port, log_level="info", access_log=False)


def run(port):
    children = []

    def stop(_signum=None, _frame=None):
        for child in children:
            if child.poll() is None:
                child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for command in ([sys.executable, "-m", "researcher.cli", "worker"], [sys.executable, "-m", "researcher.cli", "serve", "--port", str(port)]):
            children.append(subprocess.Popen(command, cwd=ROOT))
        print(f"Researcher Web：http://127.0.0.1:{port}", flush=True)
        while all(child.poll() is None for child in children):
            time.sleep(0.5)
    finally:
        stop()
        for child in children:
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
    failures = [child.returncode for child in children if child.returncode not in (0, -15, 130)]
    if failures:
        raise SystemExit(1)


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup(destination, include_secrets=False):
    destination = Path(destination).resolve()
    if destination.exists():
        raise SystemExit("备份目标已存在，请选择新文件名")
    source = DATA / "researcher.sqlite3"
    if not source.is_file():
        raise SystemExit("数据目录没有可备份的数据库")
    with config_lock(), tempfile.TemporaryDirectory(prefix=".backup-", dir=DATA) as staging:
        snapshot_path = Path(staging) / "researcher.sqlite3"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as connection, closing(sqlite3.connect(snapshot_path)) as snapshot:
            connection.backup(snapshot)
            db.verify(snapshot, versions=db.SUPPORTED_VERSIONS)
        files = [snapshot_path]
        for name in (["config.json", "secrets.json"] if include_secrets else ["config.json"]):
            write_json(name, read_json(name, {}), directory=Path(staging))
            files.append(Path(staging) / name)
        manifest = {"version": 4, "created_at": db.now(), "includes_secrets": include_secrets,
                    "sha256": {path.name: file_digest(path) for path in files}}
        if sum(path.stat().st_size for path in files) + len(json.dumps(manifest)) > 8_000_000_000:
            raise SystemExit("备份超过 8 GB 的恢复限制")
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".backup-") as output:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                for path in files:
                    archive.write(path, path.name)
                archive.writestr("manifest.json", json.dumps(manifest))
            output.flush()
            os.fsync(output.fileno())
            os.link(output.name, destination)
    print(f"备份已保存：{destination}；{'包含密钥，请妥善保管' if include_secrets else '不包含 API 密钥'}")


def prepare_restore(source, staging):
    from .task_state import pause_imported_tasks

    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        if len(set(names)) != len(names) or not {"researcher.sqlite3", "config.json", "manifest.json"} <= set(names):
            raise ValueError("备份条目缺失或重复")
        if sum(info.file_size for info in archive.infolist()) > 8_000_000_000:
            raise ValueError("备份超过 8 GB 的恢复限制")
        if any(info.file_size > 16_000_000 for info in archive.infolist() if info.filename != "researcher.sqlite3"):
            raise ValueError("备份配置超过大小限制")
        manifest = json.loads(archive.read("manifest.json"))
        if not isinstance(manifest, dict) or manifest.get("version") not in (3, 4):
            raise ValueError("备份版本不受支持")
        legacy = manifest["version"] == 3
        if legacy and set(manifest) != {"version", "created_at", "includes_secrets"}:
            raise ValueError("旧版备份清单格式错误")
        secrets = manifest.get("includes_secrets", False)
        if not isinstance(secrets, bool) or secrets != ("secrets.json" in names):
            raise ValueError("密钥文件与备份清单不一致")
        files = {"researcher.sqlite3", "config.json"}
        if secrets:
            files.add("secrets.json")
        if set(names) != files | {"manifest.json"} or (not legacy and set(manifest["sha256"]) != files):
            raise ValueError("备份文件与摘要清单不匹配")
        for name in sorted(files):
            path = staging / name
            with archive.open(name) as stream, path.open("xb") as output:
                shutil.copyfileobj(stream, output)
            if not legacy and manifest["sha256"][name] != file_digest(path):
                raise ValueError(f"备份文件校验失败（{name}）")
    config = json.loads((staging / "config.json").read_bytes())
    CostSettings.model_validate(config)
    Limits(**config.get("limits", {}))
    ResearchSettings(**config.get("research", {}))
    routes = config["model_routes"] = stored_routes(config.get("model_routes"))
    profiles = {}
    for item in config.get("profiles", []):
        profile = Profile(**item)
        if profile.id in profiles:
            raise ValueError("模型配置编号重复")
        profiles[profile.id] = profile
        item.update(chat_verified=None, search_verified=None, tools_verified=None)
    references = [config.get("active_profile")] + [route.get("profile_id") for route in routes.values()]
    if any(identifier and identifier not in profiles for identifier in references):
        raise ValueError("备份引用了不存在的模型配置")
    keys = json.loads((staging / "secrets.json").read_bytes()) if secrets else {}
    if not isinstance(keys, dict) or any(
        key not in profiles or profiles[key].transport != "api" or not isinstance(value, str)
        or not value.strip() or len(value) > 2000 or "\n" in value or "\r" in value for key, value in keys.items()
    ):
        raise ValueError("备份中的密钥配置无效")
    write_json("config.json", config, directory=staging)
    write_json("secrets.json", keys, directory=staging)
    with closing(sqlite3.connect(staging / "researcher.sqlite3")) as snapshot:
        snapshot.row_factory = sqlite3.Row
        snapshot.execute("PRAGMA foreign_keys=ON")
        db.verify(snapshot, versions=(15,) if legacy else db.SUPPORTED_VERSIONS)
        if legacy:
            print("旧版备份没有 SHA-256 清单，已核对 ZIP 完整性、配置和数据库。", file=sys.stderr)
        db.migrate(snapshot)
        pause_imported_tasks(snapshot, "从备份恢复，任务没有自动重试")
        snapshot.commit()
        db.verify(snapshot)
        snapshot.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    (staging / "researcher.sqlite3").chmod(0o600)


def replace_data(staging):
    previous = staging / "previous"
    previous.mkdir(mode=0o700)
    files = ("researcher.sqlite3", "config.json", "secrets.json")
    sidecars = ("researcher.sqlite3-wal", "researcher.sqlite3-shm", "researcher.sqlite3-journal",
                "search.sqlite3", "search.sqlite3-wal", "search.sqlite3-shm", "search.sqlite3-journal")
    with ExitStack() as rollback:
        for name in files + sidecars:
            current = DATA / name
            if current.exists():
                if not current.is_file():
                    raise ValueError(f"数据文件路径异常（{name}）")
                current.replace(previous / name)
                rollback.callback((previous / name).replace, current)
        for name in files:
            (staging / name).replace(DATA / name)
            rollback.callback((DATA / name).replace, staging / name)
        rollback.pop_all()


def restore(source, replace=False):
    prepare_data()
    with ExitStack() as stack:
        stack.enter_context(lock_file("web.lock"))
        stack.enter_context(lock_file("worker.lock"))
        stack.enter_context(lock_file("index.lock"))
        stack.enter_context(config_lock())
        staging = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".restore-", dir=DATA)))
        destination = DATA / "researcher.sqlite3"
        if not replace and any(path.exists() for path in (destination, DATA / "config.json", DATA / "secrets.json")):
            raise SystemExit("数据目录已有数据库或配置，请先备份并使用 --replace 确认替换")
        try:
            prepare_restore(source, staging)
        except (ValueError, TypeError, KeyError, AttributeError, zipfile.BadZipFile, sqlite3.Error) as error:
            raise SystemExit(f"备份校验失败（{type(error).__name__}），原有数据未更改") from error
        replace_data(staging)
    print("数据已恢复。自动研究已暂停，请检查模型密钥、重新测试连接并确认调度。")


def install_services(port):
    from .cli_providers import candidate_bin_dirs
    from .industry import INDUSTRY
    from .knowledge import MODELS
    directory = Path.home() / ".config/systemd/user"
    directory.mkdir(parents=True, exist_ok=True)
    service_path = os.pathsep.join(str(path) for path in candidate_bin_dirs())
    for name, command, description in (
        ("researcher-web", f"serve --port {port}", "Researcher Web 本机网站"),
        ("researcher-worker", "worker", "Researcher Web 后台研究服务"),
    ):
        unit = f"""[Unit]
Description={description}
After=network-online.target

[Service]
Type=simple
WorkingDirectory={ROOT}
ExecStart="{sys.executable}" -m researcher.cli {command}
Environment="PYTHONPATH={ROOT}"
Environment="RESEARCHER_DATA_DIR={DATA}"
Environment="RESEARCHER_MODELS_DIR={MODELS}"
Environment="RESEARCHER_INDUSTRY_DIR={INDUSTRY}"
Environment="PATH={service_path}"
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
UMask=0077
Restart=on-failure
RestartSec=5
TimeoutStopSec=20

[Install]
WantedBy=default.target
"""
        (directory / f"{name}.service").write_text(unit)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    print("服务配置已安装。启用：systemctl --user enable --now researcher-web researcher-worker")


def check(json_output):
    from .config import MODEL_STEPS, settings
    from .industry import prompt, selection, source_catalog
    from .ingest.benchmark import samples
    from .ingest.collectors import FeedConfig
    from .runtime import readiness

    db.initialize()
    with db.open_database() as connection:
        db.verify(connection)
    config = settings()
    selection()
    sources = [FeedConfig.model_validate(item) for item in source_catalog()]
    if len({source.key for source in sources}) != len(sources):
        raise ValueError("内置信源存在重复标识")
    for name in (*MODEL_STEPS, "write", "deep_rules", "industry_extract", "industry_verify", "industry_specs"):
        if not prompt(name).strip():
            raise ValueError(f"提示词文件为空（{name}）")
    state = readiness()
    result = {"integrity": "ok", "schema_version": state["schema_version"], "sources": len(sources),
              "samples": len(samples()), "profiles": len(config["profiles"]), "runtime": state}
    if json_output:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"数据库完整性与关联检查通过，版本 {state['schema_version']}，数据目录 {DATA}")
        print(f"已校验 {len(sources)} 个信源、{result['samples']} 条评测记录和 {result['profiles']} 份模型配置")
        print(f"后台状态 {state['worker']}，等待 {state['queued']} 个任务，正在执行 {state['running']} 个任务")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Researcher Web 本机研究工作台")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "serve", "install-services"):
        sub = commands.add_parser(command)
        sub.add_argument("--port", type=int, default=8765)
    commands.add_parser("worker")
    commands.add_parser("check").add_argument("--json", action="store_true")
    commands.add_parser("import-v14").add_argument("source", type=Path)
    commands.add_parser("prepare-models")
    commands.add_parser("consolidate-history")
    sub = commands.add_parser("index")
    sub.add_argument("--rebuild", action="store_true")
    sub = commands.add_parser("backup")
    sub.add_argument("destination")
    sub.add_argument("--include-secrets", action="store_true")
    sub = commands.add_parser("restore")
    sub.add_argument("source")
    sub.add_argument("--replace", action="store_true")
    arguments = parser.parse_args()
    if arguments.command == "run":
        run(arguments.port)
    elif arguments.command == "serve":
        serve(arguments.port)
    elif arguments.command == "worker":
        from .worker import main as worker
        worker()
    elif arguments.command == "install-services":
        install_services(arguments.port)
    elif arguments.command == "backup":
        backup(arguments.destination, arguments.include_secrets)
    elif arguments.command == "restore":
        restore(arguments.source, arguments.replace)
    elif arguments.command == "import-v14":
        from .import_v14 import convert
        convert(arguments.source)
    elif arguments.command == "check":
        check(arguments.json)
    elif arguments.command == "prepare-models":
        from .knowledge import prepare_models
        print(prepare_models())
    elif arguments.command == "consolidate-history":
        from .continuity import consolidate_history
        with lock_file("worker.lock"), lock_file("web.lock"):
            db.initialize()
            print(consolidate_history())
    elif arguments.command == "index":
        from .knowledge import ensure_index
        db.initialize()
        print(ensure_index(rebuild=arguments.rebuild))


if __name__ == "__main__":
    main()
