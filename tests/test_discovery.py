import secrets

import pytest

from researcher import db, knowledge, specs, station
from researcher.config import Profile, save_profile, settings, write_json
from researcher.industry import source_catalog
from researcher.ingest import collectors, discovery
from researcher.scheduler import tick


@pytest.mark.parametrize("automatic", [False, True])
def test_discovery_waits_for_a_usable_planner_without_blocking_feed_tasks(topic, automatic):
    ark = Profile(id="ark", name="火山方舟", provider="volcengine", model="doubao-seed-2-0-pro",
                  base_url="https://ark.cn-beijing.volces.com/api/v3", chat_verified=db.now(), search_verified=db.now())
    save_profile(ark, secrets.token_urlsafe())
    pending = db.now() if automatic else ""
    if automatic:
        db.execute("UPDATE discovery_schedule SET next_check=? WHERE target_kind='topic' AND target_id=?",
                   (pending, topic["id"]))
        db.execute("UPDATE station_settings SET auto_enabled=1,watchlist_confirmed=1,sources_confirmed=1 WHERE id=1")
        collectors.save_source(collectors.FeedConfig(
            key="news", name="新闻", kind="rss", tier="T1", url="https://example.org/feed", publisher="example", enabled=True,
        ))

    def assert_still_pending():
        tick()
        assert not db.one("SELECT id FROM tasks WHERE kind='source_discovery'")
        assert db.one("SELECT next_check FROM discovery_schedule WHERE target_kind='topic' AND target_id=?",
                      (topic["id"],)) == {"next_check": pending}

    assert_still_pending()
    if automatic:
        assert db.one("SELECT status FROM tasks WHERE kind='feed' AND automatic=1") == {"status": "queued"}

    planner = Profile(id="glm", name="智谱", provider="zhipu", model="glm-5.2",
                      base_url="https://open.bigmodel.cn/api/paas/v4", chat_verified=db.now(), search_verified=db.now())
    # 配置保留了验证记录，但本机还没有对应的 API 密钥。
    config = settings()
    config["profiles"].append(planner.model_dump(mode="json"))
    write_json("config.json", config)
    assert_still_pending()

    save_profile(planner, secrets.token_urlsafe())
    tick()
    tick()
    task, = db.query("SELECT profile_id,automatic,job_json FROM tasks WHERE kind='source_discovery'")
    assert task["profile_id"] == planner.id and task["automatic"] == automatic
    assert station.decode(task["job_json"]) == {"kind": "topic", "id": topic["id"]}


def test_follow_and_source_coverage_without_automatic_polling(client, csrf):
    hailo = next(item for item in source_catalog() if item["key"]=="hailo-blog")
    feed = collectors.FeedConfig.model_validate(dict(hailo,enabled=True))
    identifier = collectors.save_source(feed)
    client.post("/watchlist/add",data={"csrf":csrf,"kind":"厂商","name":hailo["owner"]}).raise_for_status()
    watched = next(t for t in discovery.targets() if t["title"]==hailo["owner"])
    assert watched["coverage"]==1 and watched["next_check"]==""
    assert not db.one("SELECT auto_enabled FROM station_settings")["auto_enabled"]
    assert discovery.trusted_sites()[discovery.site(feed.url)][0]==feed.publisher
    collectors.save_source(feed.model_copy(update={"enabled":False}),identifier)
    assert discovery.site(feed.url) not in discovery.trusted_sites()
    assert next(t for t in discovery.targets() if t["id"]==watched["id"])["coverage"]==0


@pytest.mark.parametrize(("action", "tier"), [("approve", "T2"), ("official", "T1"), ("automatic", "T1")])
def test_source_approval_respects_choice_and_rejection(client, csrf, action, tier):
    collectors.save_source(collectors.FeedConfig(key="trusted", name="测试来源", kind="rss", tier="T1",
                           url="https://example.org/feed", publisher="example", enabled=True))
    resource = knowledge.Resource("https://example.org/list", 200, {"content-type": "application/json"},
                                  b'[{"url":"https://example.org/post","title":"NPU release notes"}]')
    page = discovery.parse(resource)
    identifier, automatic = discovery.store(page, manual=action != "automatic")
    path = f"/admin/candidates/{identifier}"
    assert automatic == (action == "automatic")
    if automatic:
        discovery.activate(identifier, automatic=True)
    else:
        assert not client.post(f"{path}/{action}", data={"csrf": csrf}).context["error"]
    feed = db.one("SELECT tier,enabled FROM feed_sources WHERE url=?", (resource.url,))
    assert feed == {"tier": tier, "enabled": 1}
    assert db.one("SELECT status FROM tasks")["status"] == "queued"
    assert not client.post(f"{path}/reject", data={"csrf": csrf}).context["error"]
    assert db.one("SELECT status FROM tasks")["status"] == "cancelled"
    assert discovery.store(page) == (identifier, False)
    assert not db.one("SELECT enabled FROM feed_sources WHERE url=?", (resource.url,))["enabled"]


def test_repository_trust_is_scoped_to_known_project():
    known = {item["key"]:item["url"] for item in source_catalog() if item["kind"]!="external"}
    assert discovery.site(known["deepx-all-suite"])!=discovery.site(known["deepx-runtime"])
    assert discovery.site(known["deepx-runtime"])!=discovery.site(known["hailo-releases"])


def test_dx_m1m_preserves_specific_attributes():
    values = ["2GB LPDDR4x","集成 2 GB LPDDR4x","2 GB LPDDR4x (4266 MT/s), integrated on-package"]
    rows = [specs.signatures(dict(field="内存",value=value)) for value in values]
    assert len({row[:2] for row in rows})==1
    assert rows[-1][2]=={"内存速率":"4266 MT/s","内存集成方式":"封装内集成"}
    assert specs.signatures(dict(field="板载内存",value="2 GB LPDDR4x"))[:2]==rows[0][:2]
    assert specs.signatures(dict(field="闪存",value="QSPI 1Gbit NAND Flash"))==specs.signatures(
        dict(field="存储",value="QSPI 1Gbit NAND"))
    assert specs.signatures(dict(field="接口",value="PCIe Gen3 ×2"))==specs.signatures(
        dict(field="接口",value="PCIe Gen3 x2"))
    length_width = specs.signatures(dict(field="尺寸",value="22 × 42 mm"))
    dimensions = specs.signatures(dict(field="尺寸",value="22 x 42 x 4.9 mm"))
    assert dimensions[:2]==length_width[:2] and dimensions[2]=={"第三维尺寸":"4.9 mm"}
