from datetime import datetime, timedelta, timezone

import pytest
from lxml import html

from researcher import db, station
from researcher.config import settings, write_json
from researcher.providers import ResearchError, Source
from researcher.research_engine import save_research_event
from researcher.research_models import Draft, ExtractEvent


def test_event_sources_aggregate_and_distinct_milestones(topic):
    release = Source(
        "Hailo 发布支持边缘生成式 AI 的 Hailo-10H 芯片",
        "https://ai.zhiding.cn/2025/0723/3169328.shtml",
        "人工智能芯片初创公司Hailo Technologies今日宣布推出第二代AI加速器Hailo-10H",
        "网页内容（服务商提取）",
    )
    commercial = Source(
        "Hailo 宣布全面推出 Hailo-10H 边缘人工智能加速器",
        "https://www.geekpark.net/news/351800",
        "Hailo-10H 现已正式投入商用。",
        "网页内容（服务商提取）",
    )
    document_a, version_a = station.save_document(release, None)
    document_b, version_b = station.save_document(commercial, None)
    claim_a = station.save_claim(document_a, version_a, "资料报道 Hailo 推出第二代加速器 Hailo-10H", "宣布推出第二代AI加速器Hailo-10H", "待核实")
    claim_b = station.save_claim(document_b, version_b, "资料报道 Hailo-10H 正式商用", "Hailo-10H 现已正式投入商用", "待核实")
    company_id = station.entity("厂商", "Hailo")
    product_id = station.entity("芯片", "Hailo-10H")
    release_event = {"identity_key": "Hailo|Hailo-10H|推出|2025", "event_type": "产品发布", "title": "Hailo-10H 发布", "what_happened": "资料报道 Hailo 推出 Hailo-10H", "why_important": "端侧生成式 AI 产品继续增加", "importance": 2, "occurred_at": "2025-07-23T00:00:00+00:00"}
    first, created = station.add_event(release_event, [claim_a], [company_id, product_id], [topic["id"]])
    assert created
    repeated, created = station.add_event(release_event, [claim_b], [company_id], [topic["id"]])
    assert repeated == first and not created
    assert db.one("SELECT count(*) AS n FROM event_claims WHERE event_id=?", (first,))["n"] == 2
    renamed = dict(release_event, identity_key="Hailo|Hailo-10H|产品上市|2025-07-23", title="Hailo-10H 产品上市")
    renamed_id, created = station.add_event(renamed, [claim_a], [company_id, product_id], [topic["id"]], existing_event_id=first)
    assert renamed_id == first and not created
    assert db.one("SELECT event_id FROM event_aliases WHERE identity_key=?", (station.normalized(renamed["identity_key"]),))["event_id"] == first
    commercial_event = dict(release_event, identity_key="Hailo|Hailo-10H|商用|2025", title="Hailo-10H 商用", event_type="商业进展")
    second, created = station.add_event(commercial_event, [claim_b], [company_id], [topic["id"]])
    assert created and second != first
    assert db.one("SELECT count(*) AS n FROM events")["n"] == 2


def test_claim_excerpt_and_judgment_history(client, csrf, topic):
    source = Source("Hailo 公司资料", "https://hailo.ai/files/hailo-company-brochure-zhs/", "超300个客户项目\n第二代批量生产", "网页内容（服务商提取）")
    document_id, version_id = station.save_document(source, None)
    with pytest.raises(ResearchError):
        station.save_claim(document_id, version_id, "无法核对的厂商数字", "不存在的原文摘录", "厂商宣称")
    first_claim = station.save_claim(document_id, version_id, "Hailo 公司资料宣称超 300 个客户项目", "超300个客户项目", "厂商宣称")
    second_claim = station.save_claim(document_id, version_id, "Hailo 公司资料提及第二代批量生产", "第二代批量生产", "厂商宣称")
    first, changed = station.revise(topic["id"], "行业竞争", "公司资料宣称客户项目数超过 300 个。", "待核实", "仅代表厂商自己的项目口径", "项目定义尚未核验", "首次记录厂商资料中的客户项目表述", None, [first_claim], [])
    assert changed
    second, changed = station.revise(topic["id"], "行业竞争", "公司资料同时提及第二代产品批量生产。", "需要修正", "厂商资料未提供独立审计", "具体出货时间尚未核验", "新增第二代批量生产的厂商表述", None, [second_claim], [first_claim])
    assert changed and second != first
    assert db.one("SELECT count(*) AS n FROM judgment_versions")["n"] == 2
    assert {item["stance"] for item in db.query("SELECT stance FROM judgment_evidence WHERE version_id=?", (second,))} == {"支持", "反对"}
    response = client.post(f"/claims/{second_claim}/verify", data={"csrf": csrf, "verification": "人工核对发现不符"})
    assert response.status_code == 200
    assert db.one("SELECT verification,verified_at FROM claims WHERE id=?", (second_claim,))["verified_at"]
    judgment = db.one("SELECT status,current_version_id FROM judgments WHERE topic_id=? AND purpose='行业竞争'", (topic["id"],))
    assert judgment["status"] == "需要修正"
    assert db.one("SELECT count(*) AS n FROM judgment_versions")["n"] == 3
    assert db.query("SELECT claim_id,stance FROM judgment_evidence WHERE version_id=?", (judgment["current_version_id"],)) == [
        {"claim_id": first_claim, "stance": "反对"}]


@pytest.mark.parametrize("other_label", ["公开披露", None, "分析判断", "待核实"])
def test_mismatched_excerpt_revises_only_with_other_factual_evidence(client, csrf, topic, other_label):
    source = Source("Hailo 公司资料", "https://hailo.ai/files/hailo-company-brochure-zhs/", "超300个客户项目\n第二代批量生产", "网页内容（服务商提取）")
    document_id, version_id = station.save_document(source, None)
    bad_claim = station.save_claim(document_id, version_id, "Hailo 公司资料提及第二代批量生产", "第二代批量生产", "厂商宣称")
    support = [bad_claim]
    if other_label:
        other_claim = station.save_claim(document_id, version_id, "Hailo 公司资料记录超过 300 个客户项目", "超300个客户项目", other_label)
        support.append(other_claim)
    previous, _ = station.revise(topic["id"], "行业竞争", "已有资料记录 Hailo 的客户项目和批量生产进展。",
                                 "初步判断", "限于公司资料", "实际出货时间待核实", "记录公司资料涉及的商业进展", None, support, [])
    response = client.post(f"/claims/{bad_claim}/verify", data={"csrf": csrf, "verification": "人工核对发现不符"}, follow_redirects=False)
    assert response.status_code == 303
    assert db.one("SELECT verification FROM claims WHERE id=?", (bad_claim,))["verification"] == "人工核对发现不符"
    judgment = db.one("SELECT status,current_version_id FROM judgments WHERE topic_id=?", (topic["id"],))
    if other_label == "公开披露":
        assert judgment["status"] == "需要修正" and judgment["current_version_id"] != previous
        version_id = judgment["current_version_id"]
        assert db.one("SELECT status,unresolved,reason FROM judgment_versions WHERE id=?", (version_id,)) == {
            "status": "需要修正", "unresolved": "实际出货时间待核实；原支持依据经人工核验与原网页不符，已剔除",
            "reason": "人工核验发现原有支持证据与原网页不符，已剔除失真引文"}
        assert db.query("SELECT claim_id,stance FROM judgment_evidence WHERE version_id=?", (version_id,)) == [{"claim_id": other_claim, "stance": "支持"}]
    else:
        assert judgment == {"status": "待核实", "current_version_id": previous}
        assert "核验状态已更新；受影响的专题判断缺少其他有效事实依据，已标记为待核实" in client.get(response.headers["location"]).text


def test_manual_update_binds_claim_to_saved_excerpt_and_preserves_legacy_claim(client, csrf):
    url = "https://www.raspberrypi.com/news/citizen-science-with-raspberry-pi/"
    title = "Citizen science with Raspberry Pi"
    excerpt = "This Maker Monday, we look at ways environmentalists are using Raspberry Pi to understand the world around them."
    document, old_version = station.save_document(Source(title, url, excerpt, "用户提供摘录"), None)
    legacy = station.save_claim(document, old_version, "Raspberry Pi 展示环境监测项目。", excerpt, "待核实")
    form = {"csrf": csrf, "title": title, "what_happened": "Raspberry Pi 介绍环境监测中的应用。", "why_important": "记录公开的边缘设备应用。",
            "company": "Raspberry Pi", "event_type": "其他", "url": url, "excerpt": excerpt}
    response = client.post("/updates/manual", data=form, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/events/")
    claim = db.one("SELECT id,document_version_id,label FROM claims WHERE statement=?", (form["what_happened"],))
    assert claim["document_version_id"] == old_version and claim["label"] == "待核实"
    evidence, = db.query("SELECT ch.id,ch.version_id,ch.content,ch.start_offset,ch.end_offset,ce.verdict FROM claim_evidence ce "
                         "JOIN document_chunks ch ON ch.id=ce.chunk_id JOIN document_versions v ON v.id=ch.version_id "
                         "WHERE ce.claim_id=? AND v.document_id=?", (claim["id"], document))
    assert evidence == {"id": evidence["id"], "version_id": old_version, "content": excerpt,
                        "start_offset": 0, "end_offset": len(excerpt), "verdict": "insufficient"}
    assert not db.query("SELECT chunk_id FROM claim_evidence WHERE claim_id=?", (legacy,))
    assert db.one("SELECT document_version_id FROM claims WHERE id=?", (legacy,))["document_version_id"] == old_version
    event = client.get(response.headers["location"])
    path = f"/documents/{document}?version={old_version}"
    link = f"{path}#chunk-{evidence['id']}"
    assert link in html.fromstring(event.content).xpath("//a/@href")
    source = client.get(path)
    assert source.status_code == 200 and "仅记录资料版本，暂无原文片段关联" in source.text
    assert html.fromstring(source.content).xpath(f"//*[@id='chunk-{evidence['id']}']")
    response = client.post("/updates/manual", data=form, follow_redirects=False)
    assert response.status_code == 303
    assert db.query("SELECT chunk_id FROM claim_evidence WHERE claim_id=?", (claim["id"],)) == [{"chunk_id": evidence["id"]}]


def test_manual_event_visibility_follows_verification_and_version(client, csrf):
    config = settings()
    config["limits"]["timezone"] = "America/Los_Angeles"
    write_json("config.json", config)
    form = dict(csrf=csrf, company="测试厂商", title="测试设备正式发布", event_type="产品发布",
                what_happened="设备已发布", why_important="记录发布时间", url="https://example.org/device",
                excerpt="厂商公布设备规格。", occurred_at="2020-01-01", published_at="2020-01-03")
    page = client.post("/updates/manual", data=form)
    path = page.url.path
    denied = client.post(path + "/research", data={"csrf": csrf})
    assert "待核实" in denied.context["error"] and not db.query("SELECT id FROM tasks")
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    db.execute("UPDATE events SET created_at=?", (yesterday,))
    claim = db.one("SELECT id,document_version_id FROM claims")

    def verify(choice):
        return client.post(f"/claims/{claim['id']}/verify", data={"csrf": csrf, "verification": choice})

    verify("人工核对原网页摘录")
    discovery = db.one("SELECT available_at FROM discoveries")
    today = db.local_day(discovery["available_at"], config["limits"]["timezone"])
    event, = client.get("/updates", params={"after": today}).context["events"]
    assert event["first_visible"] == discovery["available_at"]
    assert not client.get("/updates?view=published&before=2020-01-02").context["events"]
    assert client.get("/updates?view=published&after=2020-01-03").context["events"]
    for choice in ("待核实", "人工核对发现不符"):
        verify(choice)
        assert not client.get("/").context["events"] and not client.get("/updates").context["events"]
        assert not db.one("SELECT verified_at FROM documents")["verified_at"]
        verify("人工核对原网页摘录")
        assert db.query("SELECT available_at FROM discoveries") == [discovery]
    station.save_document(Source(form["title"], form["url"], "更新后的设备规格", "网页原文"), None)
    verify("人工核对原网页摘录")
    assert db.one("SELECT verified_at FROM document_versions WHERE id=?", (claim["document_version_id"],))["verified_at"]
    assert not db.one("SELECT verified_at FROM documents")["verified_at"]
    assert not client.get("/updates").context["events"]
    url = "https://example.org/new"
    station.save_document(Source(form["title"], url, "新版公告。" + form["excerpt"], "网页原文"), None)
    other = client.post("/updates/manual", data=dict(form, url=url))
    second = other.context["claims"][-1]["id"]
    client.post(f"/claims/{second}/verify", data={"csrf": csrf, "verification": "人工核对原网页摘录"})
    verify("人工核对发现不符")
    assert client.get("/updates").context["events"][0]["id"] == event["id"]
    assert client.get("/").context["events"][0]["id"] == event["id"]
    assert db.query("SELECT available_at FROM discoveries") == [discovery]


def test_personal_annotation_is_separate(client, csrf, topic):
    body = "希望核查软件迁移如何影响产品竞争力。"
    client.post("/annotations", data={"csrf": csrf, "target_kind": "topic", "target_id": topic["id"], "body": body})
    assert not db.query("SELECT id FROM claims WHERE statement=?", (body,))
    assert db.one("SELECT body FROM annotations WHERE target_kind='topic' AND target_id=?", (topic["id"],))["body"] == body


def test_deployment_question_waits_for_scenario_and_note_has_versions(client, csrf, topic):
    body = "希望核查软件迁移如何影响产品竞争力。"
    client.post("/annotations", data={"csrf": csrf, "target_kind": "topic", "target_id": topic["id"], "body": body})
    note = db.one("SELECT * FROM annotations ORDER BY id DESC LIMIT 1")
    response = client.post("/questions", data={
        "csrf": csrf, "target_kind": "topic", "target_id": topic["id"],
        "purpose": "部署决策", "main_question": "软件迁移如何影响端侧推理加速器的部署？",
        "completion": "列出有依据的软件迁移约束和缺失的测试条件。", "note_id": str(note["id"]),
    })
    assert response.status_code == 200
    question = db.one("SELECT * FROM research_questions ORDER BY id DESC LIMIT 1")
    assert question["status"] == "needs_input" and question["task_id"] is None
    assert station.decode(question["selected_note_ids_json"]) == [note["id"]]
    assert "需要补充应用场景" in response.text
    edited = body + "关注功耗条件。"
    client.post(f"/annotations/{note['id']}", data={"csrf": csrf, "body": edited})
    assert db.one("SELECT count(*) AS n FROM annotation_versions WHERE annotation_id=?", (note["id"],))["n"] == 2
    assert not db.query("SELECT id FROM claims WHERE statement=?", (body,))


def test_topic_update_dedups_one_judgment_per_purpose():
    revision = {"topic_id": 2, "purpose": "行业竞争", "conclusion": "Hailo 的软件套件提供模型编译和运行时等组件。", "status": "得到加强", "reason": "本次补充软件工具链相关的公开资料。", "supporting_refs": ["f1"]}
    draft = Draft.model_validate({"judgments": [revision, revision], "completion_notes": "已检查软件条件和适用范围。", "complete": True})
    assert len(draft.judgments) == 1


def test_event_date_saves_valid_iso_date(topic):
    text = "时间：2026-10-29 13:16\n贸泽电子即日起开售NXP Semiconductors的全新Ara240独立神经处理单元。"
    source = Source("贸泽开售 NXP Ara240", "https://www.eepw.com.cn/article/202610/484309.htm", text, "网页内容（服务商提取）", "2026-10-28T16:00:00+00:00")
    document_id, version_id = station.save_document(source, None)
    claim_id = station.save_claim(document_id, version_id, "贸泽电子开售 NXP Ara240 独立神经处理单元。", text, "厂商宣称")
    scope = {"entities": [], "topics": [topic]}
    value = {"identity_key": "nxp|ara240|产品发布|2026-10-29", "event_type": "产品发布", "title": "NXP Ara240 独立神经处理单元上市", "what_happened": "贸泽电子宣布开售 Ara240 独立神经处理单元。", "why_important": "公开销售渠道为边缘推理部署提供了新的候选产品。", "occurred_at": "2026-10-29", "claim_refs": [1], "entities": [{"kind": "芯片", "name": "Ara240"}], "topic_ids": [topic["id"]]}
    event_id, created = save_research_event(ExtractEvent.model_validate(value), [{"content": text}], [claim_id], scope)
    assert created
    assert db.one("SELECT occurred_at FROM events WHERE id=?", (event_id,))["occurred_at"] == "2026-10-29"
