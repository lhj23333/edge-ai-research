import asyncio
import hashlib
import json
import secrets
import zipfile
from urllib.parse import urlsplit

import pytest
from lxml import html

from researcher import cli, config, db, knowledge, runtime, task_state, worker
from researcher.ingest import benchmark


def add_excerpt(client, csrf, sample, content):
    response = client.post(
        "/evidence/source",
        data={
            "csrf": csrf,
            "mode": "excerpt",
            "url": sample["url"],
            "title": sample["title"],
            "content": content,
            "published_at": sample["published_at"] or "",
        },
    )
    assert response.status_code == 200 and response.template.name == "document.html"
    return response.context["selected_version"]


def test_archive_version_selection_and_pagination(client, csrf):
    samples = benchmark.samples()
    sample = samples[0]
    first = add_excerpt(client, csrf, sample, sample["summary"])
    assert first == add_excerpt(client, csrf, sample, sample["summary"])
    latest = add_excerpt(client, csrf, sample, sample["title"])
    assert first != latest
    assert (
        client.get("/evidence", params={"view": "documents", "q": sample["summary"]}).context["pager"].total == 0
    )
    with_history = client.get("/evidence", params={"view": "documents", "q": sample["summary"], "history": "true"})
    assert [row["version_id"] for row in with_history.context["documents"]] == [first]
    for sample in samples[1:]:
        add_excerpt(client, csrf, sample, sample["summary"] or sample["title"])
    first_page = client.get("/evidence?view=documents")
    assert first_page.context["pager"].total == len(samples)
    (next_link,) = html.fromstring(first_page.content).xpath("//a[@rel='next']/@href")
    last_page = client.get(next_link)
    versions = [
        item["version_id"] for response in (first_page, last_page) for item in response.context["documents"]
    ]
    assert len(set(versions)) == len(samples) and latest in versions and first not in versions
    assert client.get("/evidence", params={"view": "documents", "q": "%"}).context["pager"].total == 0
    assert client.get("/evidence?view=documents&p=0").status_code == 422


def test_local_search_to_artifact(client, csrf, topic):
    samples = [row for row in benchmark.samples() if row["split"] == "development" and row["summary"]]
    for sample in samples:
        add_excerpt(client, csrf, sample, sample["summary"])
    target = next(row for row in samples if row["group"] == "hailo-10h" and row["published_at"])
    payload = {"csrf": csrf, "q": target["summary"]}
    submitted = client.post("/evidence/search", data=payload)
    assert client.post("/evidence/search", data=payload).url == submitted.url
    task = worker.claim_task(True)
    path = f"/tasks/{task['id']}"
    assert submitted.url.path == path and client.get(path + "/export").status_code == 409
    asyncio.run(worker.run_task(task))
    detail = client.get(path)
    assert detail.context["task"]["status"] == "success", detail.context["task"]["error"]
    hit = detail.context["hits"][0]
    assert hit["url"] == target["url"]
    assert knowledge.ensure_index()["new_chunks"] == 0
    assert db.query("SELECT * FROM usage") == []
    reference = f"/documents/{hit['document_id']}?version={hit['version_id']}#chunk-{hit['id']}"
    assert reference in detail.text
    download = client.get(path + "/export")
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    assert reference in download.text and target["summary"] in download.text
    save = {"csrf": csrf, "topic_id": topic["id"], "title": target["title"]}
    saved = client.post(path + "/save", data=save)
    assert reference in saved.text and saved.template.name == "artifact.html"
    assert saved.url == client.post(path + "/save", data=save).url
    assert client.get("/library", params={"q": topic["title"]}).context["pager"].total == 1
    new_version = add_excerpt(client, csrf, target, target["title"])
    current = knowledge.search(target["summary"])
    assert all(row["version_id"] != hit["version_id"] for row in current)
    assert any(row["version_id"] == new_version for row in current)
    assert knowledge.search(target["summary"], include_history=True)[0]["version_id"] == hit["version_id"]
    assert reference in client.get(path + "/export").text
    assert client.post(path + "/save", data={}).status_code == 403
    invalid = client.post(f"/evidence/{task['id']}/research", data={"csrf": csrf, "message": target["title"]})
    assert "选择原文片段" in invalid.context["error"]
    assert not db.query("SELECT * FROM research_sessions")


def test_task_history_and_recovery(client, csrf):
    samples = benchmark.samples()
    for item in samples:
        client.post("/evidence/search", data={"csrf": csrf, "q": item["title"]}, follow_redirects=False)
        client.post(
            "/evidence/source", data={"csrf": csrf, "mode": "fetch", "url": item["url"]}, follow_redirects=False
        )
    result = client.get("/tasks?status=active")
    assert result.context["pager"].total == len(samples) * 2
    (next_link,) = html.fromstring(result.content).xpath("//a[@rel='next']/@href")
    assert "status=active" in urlsplit(next_link).query
    oldest = client.get(next_link).context["tasks"][-1]
    assert oldest["kind"] == "local_search"
    assert worker.claim_task(True)["id"] == oldest["id"]
    task_state.recover()
    assert worker.claim_task(True)["id"] == oldest["id"]
    path = f"/tasks/{oldest['id']}"
    client.post(path + "/cancel", data={"csrf": csrf})
    task_state.recover()
    filtered = client.get(
        "/tasks", params={"kind": "local_search", "q": samples[0]["title"], "status": "cancelled"}
    )
    assert [task["id"] for task in filtered.context["tasks"]] == [oldest["id"]]
    assert client.get("/tasks?status=invalid").status_code == 422


def test_archive_access_limits(client, csrf):
    assert client.post("/evidence/search", data={"q": "Hailo"}).status_code == 403
    assert (
        client.post(
            "/evidence/search",
            content=iter([b"q=" + b"1" * 150000, b"2" * 150000]),
            headers={"content-type": "application/x-www-form-urlencoded"},
        ).status_code
        == 413
    )
    response = client.post("/evidence/source", data={"csrf": csrf, "mode": "fetch", "url": "http://127.0.0.1/"})
    task = worker.claim_task(True)
    asyncio.run(worker.run_task(task))
    detail = client.get(response.url)
    assert detail.context["task"]["status"] == "failed" and "公开互联网" in detail.context["task"]["error"]
    assert not db.query("SELECT id FROM documents")


def test_briefing_history_and_readiness(client, csrf):
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 503
    runtime.pulse()
    ready = client.get("/ready")
    assert ready.status_code == 200 and ready.json()["worker_build"] == runtime.BUILD_ID
    assert client.post("/briefings", data={}).status_code == 403
    for _ in range(2):
        saved = client.post("/briefings", data={"csrf": csrf})
        assert saved.context["pager"].total == 1
    (issue,) = saved.context["issues"]
    assert client.get("/briefings", params={"q": issue["day"]}).context["issues"] == [issue]
    exported = client.get(f"/briefings/{issue['day']}/export")
    assert issue["day"] in exported.text and issue["body"] in exported.text
    assert "attachment" in exported.headers["content-disposition"]
    assert not db.query("SELECT id FROM usage")


def test_backup_integrity_and_credentials(tmp_path):
    profile = config.Profile(id="qwen", provider="qwen", **config.API_PRESETS["qwen"])
    token = secrets.token_urlsafe()
    config.save_profile(profile, token)
    public = tmp_path / "public.zip"
    private = tmp_path / "private.zip"
    cli.backup(public)
    cli.backup(private, include_secrets=True)
    for path in (public, private):
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["version"] == 4
            assert ("secrets.json" in archive.namelist()) == (path == private)
            assert manifest["sha256"] == {
                name: hashlib.sha256(archive.read(name)).hexdigest()
                for name in archive.namelist()
                if name != "manifest.json"
            }
    damaged = tmp_path / "damaged.zip"
    with zipfile.ZipFile(public) as original, zipfile.ZipFile(damaged, "w") as archive:
        for name in original.namelist():
            archive.writestr(name, original.read(name) + (b" " if name == "config.json" else b""))
    with pytest.raises(SystemExit, match="校验失败"):
        cli.restore(damaged, replace=True)
    assert config.secret(profile.id) == token
    cli.restore(public, replace=True)
    assert not config.secret(profile.id, required=False)
    cli.restore(private, replace=True)
    assert config.secret(profile.id) == token


def test_archive_rollback_and_racing_cancel(client, csrf):
    from researcher import station
    from researcher.providers import Cancelled, Source

    item = benchmark.samples()[0]
    with pytest.raises(ValueError, match="软件版本"), db.transaction() as c:
        station.save_document(Source("", item["url"], item["summary"], "公开摘录"), None, transaction=c)
        station.entity("软件版本", "v2.5.0", connection=c)
    for table in ("documents", "source_aliases", "document_versions", "ingestion_queue"):
        assert not db.query(f"SELECT * FROM {table}")
    doc, version = station.save_document(Source("", item["url"], item["summary"], "公开摘录"), None)
    assert db.one("SELECT title FROM documents WHERE id=?", (doc,))["title"]
    assert station.document_title("", "https://hailo.ai/", doc, version) == f"文档 #{doc}（版本 #{version}）"
    client.post("/evidence/search", data={"csrf": csrf, "q": item["title"]})
    task = worker.claim_task(True)
    assert task_state.request_cancel(task["id"]) == "已提交取消请求"
    with db.transaction() as c, pytest.raises(Cancelled):
        task_state.complete(c, task["id"], "完成")
    task_state.recover()
    assert db.one("SELECT status FROM tasks")["status"] == "cancelled"


def test_cli_directory_outside_workspace():
    from researcher.cli_providers import cli_directory

    path = cli_directory()
    assert not any(path.is_relative_to(root.resolve()) for root in (config.ROOT, config.DATA))
    assert not path.stat().st_mode & 0o077
