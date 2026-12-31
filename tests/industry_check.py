import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright

from researcher import atlas, atlas_jobs, db, station
from researcher.config import DATA, ROOT

URL = "http://127.0.0.1:18766"


def verify_specs():
    queue = db.query("""SELECT q.*,s.name FROM industry_queue q JOIN industry_sources s ON s.version_id=q.version_id
                        WHERE q.rules=? ORDER BY q.version_id""", (atlas_jobs.SPEC_RULES,))
    assert len(queue) >= 5, f"当前规则的规格任务不足 5 个，实际有 {len(queue)} 个"
    before = db.one("SELECT (SELECT count(*) FROM usage) calls,(SELECT count(*) FROM tasks) tasks")
    for q in queue:
        version = q["version_id"]
        assert q["status"] == "done", q
        assert atlas_jobs.enqueue(version=version, specs_only=True) == q["task_id"]
        chunks = db.query("SELECT * FROM document_chunks WHERE version_id=? ORDER BY position", (version,))
        assert q["next_position"] == chunks[-1]["position"] + 1
        products = atlas_jobs.products_for_version(version)
        for start in range(0, len(chunks), 2):
            payload, lines, known = atlas_jobs.specification_context(version, {}, chunks[start:start+2], products)
            assert known and lines
            if "ROCK 5B" in q["name"] and start == 2:
                assert any("Model | ROCK 5B | ROCK 5B+" in r["content"] for r in payload["context"])
        records = db.query("""SELECT f.id,f.status,f.subject,f.object,coalesce(e.canonical_entity_id,e.id) product,
            f.reason,ev.grade,ev.verdict,
            c.excerpt,ch.content FROM facts f JOIN fact_evidence ev ON ev.fact_id=f.id
            JOIN entities e ON e.id=f.subject
            JOIN claims c ON c.id=ev.claim_id JOIN document_chunks ch ON ev.chunk_id=ch.id
            WHERE f.predicate='规格' AND c.document_version_id=? AND ch.version_id=? AND ev.task_id=?""",
            (version, version, q["task_id"]))
        assert any(f["status"] == "published" for f in records), q["name"]
        for f in records:
            assert f["subject"] == f["object"] and f["product"] in products
            assert f["grade"] and f["reason"] and f["verdict"]
            assert station.normalized(f["excerpt"]) in station.normalized(atlas.visible_text(f["content"]))
            if f["status"] == "pending":
                assert not db.one("SELECT id FROM current_facts WHERE id=?", (f["id"],))
    assert before == db.one("SELECT (SELECT count(*) FROM usage) calls,(SELECT count(*) FROM tasks) tasks")
    assert not db.query("""SELECT subject,details FROM current_facts WHERE predicate='规格'
        GROUP BY subject,details HAVING count(*)>1""")
    assert not db.query("PRAGMA foreign_key_check")
    print("已核对规格归属、原文片段、版本、提取进度与重复提交")


def verify_navigation(page, ready):
    data = page.request.get(URL + "/api/industry/ecosystem").json()
    software = next(item for item in data["software"]["items"] if item["versions"])
    for tab, entity, expected in (
        ("vendors", data["vendors"]["items"][-1]["id"], None),
        ("models", data["models"]["rows"][-1]["id"], None),
        ("software", software["versions"][0]["id"], software["id"]),
    ):
        page.goto(f"{URL}/map/entity/{entity}")
        page.locator(".back-link").first.click()
        expect(ready).to_be_visible()
        expect(page.locator(f'[data-eco-tab="{tab}"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#eco-inspector .ins-tag")).to_contain_text(f"#{expected or entity}")
        page.reload()
        expect(ready).to_be_visible()
        expect(page.locator("#eco-inspector .ins-tag")).to_contain_text(f"#{expected or entity}")

    page.goto(URL + "/map")
    expect(ready).to_be_visible()
    version = software["versions"][0]["id"]
    page.locator("#atlas-search").fill(f"#{version}")
    page.locator(".search-hit").filter(has_text=f"#{version} ·").click()
    expect(page.locator("#eco-inspector .ins-tag")).to_contain_text(f"#{software['id']}")

    page.locator("#eco-evidence").select_option("verified")
    expect(ready).to_be_visible()
    page.locator('[data-mode="sankey"]').click()
    expect(ready).to_be_visible()
    expect(page.locator("#f-evidence")).to_have_value("verified")

    page.goto(URL + "/map?view=drilldown&task=__missing_task__")
    expect(ready).to_be_visible()
    expect(page.locator("#m-cnt-1")).to_have_text("0")
    page.locator('[data-mode="sankey"]').click()
    expect(page.locator("#sankey-empty")).to_be_visible()
    expect(page.locator("#sankey-svg .sk-node")).to_have_count(0)


def verify_drilldown_paths(page, ready):
    data = page.request.get(URL + "/api/industry/atlas").json()
    chip = next(c for c in data["chips"] if c["device_count"])
    page.goto(URL + "/map?" + urlencode({"view": "drilldown", "chip": chip["key"]}))
    expect(ready).to_be_visible()
    cases = page.locator("#m-col-4-cases .case-title")
    expect(cases).to_have_count(chip["case_count"])
    records = [p for d in data["devices"] for p in d["paths"] if p["chip_key"] == chip["key"]]
    modules = {p["module_id"] or chip["id"]: p for m in data["modules"] for p in m["paths"]
               if p["chip_key"] == chip["key"]}
    cards = page.locator("#m-col-2 .m-card")
    expect(cards).to_have_count(len(modules) + 1)
    detail = page.locator('#m-col-4-summary a[href^="/map/entity/"]')
    for card in cards.all()[1:]:
        card.click()
        module = modules[int(detail.get_attribute("href").rsplit("/", 1)[-1])]
        expect(cases).to_have_count(len(module["case_ids"]))
        if not module["device_count"]:
            continue
        devices = page.locator("#m-col-3 .m-card")
        expect(devices).to_have_count(module["device_count"])
        devices.first.click()
        device_id = int(detail.get_attribute("href").rsplit("/", 1)[-1])
        paths = [p for p in records if p["device_id"] == device_id and p["module_id"] == module["module_id"]]
        assert paths
        expect(cases).to_have_count(len({cid for p in paths for cid in p["case_ids"]}))
        cards.first.click()
        expect(cases).to_have_count(chip["case_count"])
        break

    options = [i for group in data["filter_options"]["software_groups"] for i in group["items"]]
    if options:
        sid = str(options[0]["id"])
        page.locator("#f-software").select_option(sid)
        expect(ready).to_be_visible()
        assert parse_qs(urlsplit(page.url).query)["software_id"] == [sid]
        page.reload()
        expect(ready).to_be_visible()
        expect(page.locator("#f-software")).to_have_value(sid)


def verify_evidence_and_compare(page, ready):
    page.locator("#topo-inspector .kbox").last.click()
    expect(page.locator("#ev-body .ev-fact-card").first).to_be_visible()
    more = page.locator("#ev-body > button")
    if more.is_visible():
        expect(page.locator("#ev-body .ev-fact-card")).to_have_count(10)
        more.click()
        expect(page.locator("#ev-body .ev-fact-card").nth(10)).to_be_visible()
    page.locator("#ev-close").click()
    page.locator("#topo-inspector .ins-tab").nth(2).click()
    expect(page.locator("#topo-inspector .spec-table").first).to_be_visible()
    page.locator("#topo-inspector .spec-meta .link-btn").first.click()
    ref = page.locator("#ev-body .ev-ref").first
    expect(ref).to_be_visible()
    href = ref.locator("a").get_attribute("href")
    anchor = urlsplit(href).fragment
    assert anchor.startswith("chunk-")
    original = page.context.new_page()
    try:
        assert original.goto(URL + href).status == 200
        expect(original.locator("#" + anchor)).to_be_visible()
    finally:
        original.close()
    page.locator("#ev-close").click()
    compare = page.locator("#topo-inspector [data-basket-id]")
    compare.click()
    expect(compare).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#basket-label")).to_have_text("对比篮 1/3")
    page.locator("#basket-toggle").click()
    page.locator("#basket-popover .basket-rec-btn").first.click()
    expect(page.locator("#basket-label")).to_have_text("对比篮 2/3")
    link = page.locator("#basket-popover .basket-actions a")
    expect(link).to_be_visible()
    assert page.locator("#manage-compare").get_attribute("href") == link.get_attribute("href")
    names = page.locator("#basket-popover .basket-item span").all_text_contents()
    assert len(names) == 2
    assert page.locator("#basket-popover").evaluate("""e => {
        const box = e.getBoundingClientRect();
        return box.left >= 0 && box.right <= innerWidth;
    }""")
    link.click()
    expect(page.locator(".compare-table thead a")).to_have_count(2)
    page.go_back()
    expect(ready).to_be_visible()
    page.reload()
    expect(ready).to_be_visible()
    expect(compare).to_have_text("已加入对比")
    page.locator("#basket-toggle").click()
    expect(page.locator("#basket-popover .basket-item span")).to_have_text(names)
    page.locator("#basket-popover .basket-item button").first.click()
    expect(compare).to_have_text("加入对比")
    expect(compare).to_have_attribute("aria-pressed", "false")
    page.locator("#basket-popover .basket-actions button").click()
    expect(page.locator("#basket-label")).to_have_text("对比篮 0/3")
    expect(page.locator("#manage-compare")).to_have_attribute("href", "/map?view=compare")
    assert not page.evaluate("new URL(location.href).searchParams.has('id')")
    page.keyboard.press("Escape")


def verify_spec_attributes(page, ready):
    # 原文同时记录容量和速率等字段时，每个附加属性只能指向支持该属性的事实。
    rows = db.query("""SELECT subject,details FROM display_facts
        WHERE predicate='规格' AND json_array_length(details,'$.attributes')>0
        AND source_kind IN (SELECT value FROM json_each(?)) ORDER BY subject,id""",
        (station.encode(sorted(atlas.PRODUCTS | {"部署方案"})),))
    for entity in sorted({r["subject"] for r in rows}):
        page.goto(f"{URL}/map?view=topology&entity={entity}")
        expect(ready).to_be_visible()
        page.locator("#topo-inspector .ins-tab").nth(2).click()
        data = page.request.get(f"{URL}/api/industry/topology/{entity}").json()
        specs = [r for section in data["inspector"]["specifications"] for r in section["rows"] if "field" in r]
        for spec in specs:
            for key, value in spec.get("conditions", {}).items():
                expect(page.locator("#topo-inspector .spec-context").filter(has_text=f"{key} {value}").first).to_be_visible()
        attributes = [a for spec in specs for a in spec.get("attributes", [])]
        assert len(attributes) == sum(len(station.decode(r["details"])["attributes"]) for r in rows if r["subject"] == entity)
        lines = page.locator("#topo-inspector .spec-attribute")
        expect(lines).to_have_count(len(attributes))
        for index, attr in enumerate(attributes):
            line = lines.nth(index)
            expect(line).to_contain_text(f'{attr["field"]} · {attr["value"]}')
            line.locator("button").click()
            links = page.locator("#ev-body .ev-fact-head a")
            expect(links).to_have_count(min(len(attr["facts"]), 10))
            assert [a.get_attribute("href") for a in links.all()] == [f"/map/fact/{i}" for i in attr["facts"][:10]]
            page.locator("#ev-close").click()


def verify(page):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("response", lambda response: errors.append(response.url) if response.status >= 400 else None)
    page.set_default_timeout(10000)

    ready = page.locator("#atlas-app[aria-busy=false]")
    verify_drilldown_paths(page, ready)
    for width, height in ((1440, 900), (1024, 720), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        for path in ("/map", "/map?view=sankey", "/map?view=drilldown", "/map?view=topology", "/map?view=ecosystem",
                     "/map?view=review", "/map?view=sources", "/map?view=missing", "/map?view=compare"):
            assert page.goto(URL + path).status == 200, (width, path)
            if page.locator("#atlas-app").count():
                expect(ready).to_be_visible()
                assert ready.evaluate("e => e.scrollWidth <= e.clientWidth"), (width, path)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (width, path)

        verify_navigation(page, ready)
        verify_spec_attributes(page, ready)
        # 桑基图在窄屏上可滚动，不能被压缩到文字无法辨认。
        page.goto(URL + "/map?view=sankey")
        expect(ready).to_be_visible()
        assert page.locator("#sankey-kpis .sk-kpi").count() == 4
        assert page.locator("#sankey-svg .sk-node").count() >= 4
        assert page.locator("#sankey-svg .sk-ribbon").count() >= 1
        assert page.locator("#sankey-svg").evaluate("e => e.getScreenCTM().a >= 0.8")

        if width == 1440:
            page.locator("#sankey-svg [data-chip-key]").first.press("Enter")
        else:
            page.get_by_role("button", name="局部展开下游设备 ▾").click()
        expect(page.locator("#sankey-focus-bar")).to_be_visible()
        assert page.locator("#view-sankey").get_attribute("data-sankey-mode") == "focus"

        page.locator("#sankey-focus-bar .solid").click()
        expect(page.locator("#sankey-drawer")).to_be_visible()
        assert page.locator("#view-sankey").get_attribute("data-sankey-mode") == "drawer"
        assert page.locator("#sankey-drawer .dist-row").count() >= 1
        assert page.locator("#sankey-drawer .dr-list").evaluate("e => e.clientHeight >= 100")
        assert page.locator("#sankey-svg").evaluate("e => e.clientHeight <= innerHeight")

        page.locator('#mode-tabs [data-mode="drilldown"]').click()
        expect(page.locator("#view-drilldown")).to_be_visible()
        assert page.locator("#m-col-1 .m-card").count() >= 1
        assert page.locator("#m-col-4-summary .kbox").count() == 4

        page.locator('#mode-tabs [data-mode="topology"]').click()
        expect(ready).to_be_visible()
        expect(page.locator("#topo-inspector")).to_be_visible()
        assert page.locator("#topo-inspector .kbox").count() == 4
        page.locator("#topo-zoom-in").click()
        assert page.locator("#topo-svg").evaluate("""e => e.getScreenCTM().a > 1 &&
            e.parentElement.scrollWidth >= e.clientWidth && e.parentElement.scrollHeight >= e.clientHeight""")
        page.locator("#topo-zoom-out").click()
        verify_evidence_and_compare(page, ready)

        page.locator('#mode-tabs [data-mode="ecosystem"]').click()
        expect(ready).to_be_visible()
        expect(page.locator("#view-ecosystem")).to_be_visible()
        assert page.locator("#eco-kpis .sk-kpi").count() == 4
        page.locator('#eco-subtabs [data-eco-tab="models"]').click()
        expect(page.locator("#eco-main .matrix-table")).to_be_visible()
        assert page.locator("#eco-main .matrix-wrap").evaluate("e => e.clientHeight >= 180")
        page.locator('#eco-subtabs [data-eco-tab="vendors"]').click()
        expect(page.locator("#eco-main .eco-card").first).to_be_visible()

    assert not errors, errors
    print("已验证三种页面宽度下的四个地图视图、档案跳转、证据筛选、原文定位和方案对比")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages-only", action="store_true", help="只验证历史资料的页面交互，跳过规格任务检查")
    args = parser.parse_args()
    if not DATA.resolve().is_relative_to(ROOT / ".work"):
        raise ValueError("仅在隔离目录验证")
    if not (DATA / "researcher.sqlite3").is_file():
        raise ValueError("请将 RESEARCHER_DATA_DIR 指向已有产业资料的隔离数据库目录")
    if not args.pages_only:
        verify_specs()
    with tempfile.TemporaryDirectory(prefix="i-", dir=DATA.parent) as directory:
        os.environ["TMPDIR"] = str(Path(f"/proc/{os.getpid()}/cwd") / Path(directory).relative_to(Path.cwd()))
        server = subprocess.Popen([sys.executable, "-m", "researcher.cli", "serve", "--port", "18766"])
        try:
            with httpx.Client(trust_env=False) as client:
                for _ in range(80):
                    assert server.poll() is None
                    try:
                        client.get(URL + "/health").raise_for_status()
                    except httpx.ConnectError:
                        time.sleep(0.2)
                    else:
                        break
                else:
                    raise RuntimeError("验收服务启动超时")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=os.environ.get("RESEARCHER_CHROME", "/usr/bin/google-chrome")
                )
                context = browser.new_context()
                verify(context.new_page())
                context.close()
                browser.close()
        finally:
            server.terminate()
            server.wait(timeout=15)


if __name__ == "__main__":
    main()
