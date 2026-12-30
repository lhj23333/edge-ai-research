import pytest

from researcher import db, knowledge, specs
from researcher.industry import source_catalog
from researcher.ingest import collectors, discovery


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
