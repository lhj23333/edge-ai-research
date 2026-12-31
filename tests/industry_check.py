import argparse
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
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

    verified = page.request.get(URL + "/api/industry/ecosystem?evidence=verified").json()
    categories = {c["name"] for c in verified["software"]["categories"]}
    removed = next((c["name"] for c in data["software"]["categories"] if c["name"] not in categories), None)
    category = page.get_by_label("软件类别", exact=True)
    if removed:
        category.select_option(removed)
    page.locator("#eco-evidence").select_option("verified")
    expect(ready).to_be_visible()
    if removed:
        expect(category).to_have_value(removed)
        expect(category.locator("option:checked")).to_have_text(f"{removed} (0)")
    page.locator('[data-mode="sankey"]').click()
    expect(ready).to_be_visible()
    expect(page.locator("#f-evidence")).to_have_value("verified")

    page.goto(URL + "/map?view=drilldown&include_pending=1")
    expect(ready).to_be_visible()
    page.locator("#m-col-1 .m-card").last.click()
    href = page.locator('#m-col-4-summary a[href^="/map/entity/"]').get_attribute("href")
    page.locator('[data-mode="topology"]').click()
    expect(ready).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["entity"] == [href.rsplit("/", 1)[-1]]
    expect(page.locator('#topo-inspector a.ins-btn[href^="/map/entity/"]')).to_have_attribute("href", href)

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
        count = module["device_variant_count"]
        expect(card.locator(".m-rollup")).to_have_text(f"→ 关联 {count} 个下游型号")
        summary = page.locator("#m-col-4-summary .kbox").filter(has_text="下游设备与方案")
        expect(summary.locator(".kbox-val")).to_have_text(f"{count} 个型号")
        expect(summary.locator(".kbox-sub")).to_have_text(f'{len(module["case_ids"])} 项案例')
        devices = page.locator("#m-col-3 .m-card")
        expect(devices).to_have_count(count)
        if not count:
            continue
        devices.first.click()
        device_id = int(detail.get_attribute("href").rsplit("/", 1)[-1])
        paths = [p for p in records if p["device_id"] == device_id and p["module_id"] == module["module_id"]]
        assert paths
        expect(cases).to_have_count(len({cid for p in paths for cid in p["case_ids"]}))
        cards.first.click()
        expect(cases).to_have_count(chip["case_count"])

    options = [i for group in data["filter_options"]["software_groups"] for i in group["items"]]
    if options:
        sid = str(options[0]["id"])
        page.locator("#f-software").select_option(sid)
        expect(ready).to_be_visible()
        assert parse_qs(urlsplit(page.url).query)["software_id"] == [sid]
        page.reload()
        expect(ready).to_be_visible()
        expect(page.locator("#f-software")).to_have_value(sid)


def verify_filter_requests(page, ready):
    error = page.locator("#atlas-load-error")
    page.route("**/api/industry/atlas?*", lambda route: route.abort(), times=1)
    page.goto(URL + "/map?view=drilldown&task=__missing_task__")
    expect(error).to_be_visible()
    expect(page.locator("#f-task")).to_have_value("__missing_task__")
    page.locator("#f-clear").click()
    expect(ready).to_be_visible()
    expect(error).to_be_hidden()
    expect(page.locator("#f-task")).to_have_value("")

    for mode, control, choice, results in (
        ("ecosystem", "#eco-evidence", "verified", "#eco-workspace"),
        ("drilldown", "#f-chip-role", "host", "#view-drilldown"),
    ):
        page.goto(f"{URL}/map?view={mode}")
        expect(ready).to_be_visible()
        expect(page.locator(results)).to_be_visible()
        page.context.set_offline(True)
        try:
            page.locator(control).select_option(choice)
            expect(error).to_be_visible()
            expect(page.locator(results)).to_be_hidden()
            expect(page.locator(control)).to_be_visible()
        finally:
            page.context.set_offline(False)
        error.locator("button").click()
        expect(ready).to_be_visible()
        expect(error).to_be_hidden()
        expect(page.locator(results)).to_be_visible()
        expect(page.locator(control)).to_have_value(choice)

    chips = page.request.get(URL + "/api/industry/atlas?chip_role=host").json()["chips"]
    assert parse_qs(urlsplit(page.url).query).get("chip", []) == [c["key"] for c in chips[:1]]

    # 暂缓前一个请求，让两个真实响应按相反顺序返回。
    delayed = []
    page.route("**/api/industry/atlas?*", lambda route: delayed.append(route), times=1)
    role = page.locator("#f-chip-role")
    role.select_option("all")
    expect(page.locator("#atlas-app")).to_have_attribute("aria-busy", "true")
    with page.expect_response("**/api/industry/atlas?*") as current:
        role.select_option("discrete")
    expect(ready).to_be_visible()
    with page.expect_response(delayed[0].request.url):
        delayed[0].continue_()
    page.wait_for_load_state("networkidle")
    expect(role).to_have_value("discrete")
    selected = current.value.json()["chips"]
    expect(page.locator("#m-col-1 .m-card-name")).to_have_text([c["name"] for c in selected])
    expect(error).to_be_hidden()

    # 新筛选请求失败后，搜索仍应打开指定档案，不能沿用之前的地图索引。
    target = selected[0]["id"]
    page.route("**/api/industry/atlas?*", lambda route: route.abort(), times=1)
    role.select_option("host")
    expect(error).to_be_visible()
    page.locator("#atlas-search").fill(f"#{target}")
    page.locator(".search-hit").filter(has_text=f"#{target} ·").click()
    expect(ready).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["entity"] == [str(target)]


def verify_chip_search(page, ready):
    data = page.request.get(URL + "/api/industry/atlas").json()
    chips = [c for c in data["chips"] if c["device_count"]]
    if len(chips) < 2:
        return
    first, other = chips[:2]
    page.goto(URL + "/map?" + urlencode({"view": "sankey", "chip": first["key"]}))
    expect(ready).to_be_visible()
    modules = [m for m in data["modules"] if first["key"] in m["chip_keys"]]
    bucket = next((m["bucket_id"] for m in modules
                   if not any(p["device_variant_count"] for p in m["paths"] if p["chip_key"] == first["key"])),
                  modules[-1]["bucket_id"])
    name = next(b["name"] for b in data["buckets"]["modules"] if b["id"] == bucket)
    page.locator("#sankey-svg .sk-node[role=button]").filter(has=page.get_by_text(name, exact=True)).click()
    active_filter = page.locator("#sankey-focus-bar .fs-left button")
    expect(active_filter).to_be_visible()
    targets = {p["module_id"] or m["id"] for m in modules if m["bucket_id"] == bucket
               for p in m["paths"] if p["chip_key"] == first["key"]}
    devices = {p["device_id"] for d in data["devices"] for p in d["paths"]
               if p["chip_key"] == first["key"] and (p["module_id"] or first["id"]) in targets}
    targets = devices or targets
    page.locator('[data-mode="topology"]').click()
    expect(ready).to_be_visible()
    assert int(parse_qs(urlsplit(page.url).query)["entity"][0]) in targets
    page.locator('[data-mode="sankey"]').click()
    expect(active_filter).to_be_visible()
    page.locator("#atlas-search").fill(f"#{other['id']}")
    page.locator(".search-hit").filter(has_text=f"#{other['id']} ·").click()
    expect(ready).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["chip"] == [other["key"]]
    expect(active_filter).to_be_hidden()
    expect(page.locator("#sankey-svg [data-device-id]").first).to_be_visible()


def verify_sankey_paths(page, ready):
    data = page.request.get(URL + "/api/industry/atlas").json()
    industries = {b["id"]: b["name"] for b in data["buckets"]["industries"]}
    devices = {v["id"]: v for d in data["devices"] for v in d["variants"]}
    for chip in data["chips"]:
        page.goto(URL + "/map?" + urlencode({"view": "sankey", "chip": chip["key"], "stage_view": "macro"}))
        expect(ready).to_be_visible()
        svg = page.locator("#sankey-svg")
        records = defaultdict(list)
        for device in data["devices"]:
            for path in device["paths"]:
                if path["chip_key"] == chip["key"]:
                    records[path["device_id"]].append(path)
        active = svg.locator("[data-dev-bucket]:not(.is-dim)").all()
        assert {n.get_attribute("data-dev-bucket") for n in active} == {
            p["bucket_id"] for paths in records.values() for p in paths
        }
        page.get_by_role("button", name="局部展开下游设备 ▾").click()
        modules = {}
        by_bucket = defaultdict(list)
        for m in data["modules"]:
            names = {v["id"]: v["name"] for v in m["variants"]}
            for path in m["paths"]:
                if path["chip_key"] == chip["key"]:
                    mid = path["module_id"]
                    modules[mid] = names[mid] if mid else m["name"]
                    by_bucket[m["bucket_name"]].append(path)

        for name, paths in by_bucket.items():
            node = svg.locator(".sk-node[role=button]").filter(has=page.get_by_text(name, exact=True))
            expect(node).to_have_count(1)
            labels = node.locator("text").all_text_contents()
            if len(labels) > 2:
                examples = " · ".join(modules[p["module_id"]] for p in paths[:2])
                assert examples.startswith(labels[2].removesuffix("…")), (examples, labels)
            case_ids = {i for p in paths for i in p["case_ids"]}
            if case_ids:
                node.click()
                counts = Counter(i for c in data["cases"] if c["id"] in case_ids for i in c["industry_ids"])
                for industry, count in counts.items():
                    expect(svg.get_by_role("button", name=industries[industry])).to_contain_text(f"{count} 案例")
                node.click()

        if not records:
            continue
        page.locator("#sankey-focus-bar .solid").click()
        cards = page.locator("#sankey-drawer .dr-card")
        expect(cards).to_have_count(len(records))
        installed = {i for i, paths in records.items()
                     if devices[i]["kind"] == "整机" and any(not p["compatible"] for p in paths)}
        assert {int(c.get_attribute("data-device-id")) for c in cards.all()[:len(installed)]} == installed
        for entity, paths in records.items():
            card = page.locator(f'#sankey-drawer [data-device-id="{entity}"]')
            expect(card.locator(".dr-name")).to_have_text(devices[entity]["name"])
            for path in paths:
                tag = card.locator(".a-badge").filter(has_text=path["integration_type"] + " · ")
                expect(tag).to_contain_text(modules[path["module_id"]])
                if path["stage"]:
                    expect(card.locator(".dr-tags")).to_contain_text(path["stage"])
        for row in page.locator("#sankey-drawer .dist-row").all():
            label = row.locator(".dist-lbl").text_content()
            members = {entity for entity, paths in records.items() if any(p["bucket_name"] == label for p in paths)}
            expect(row.locator("strong")).to_have_text(f"{len(members)} 项")
            row.click()
            assert {int(card.get_attribute("data-device-id")) for card in cards.all()} == members
            row.click()


def verify_ecosystem_search(page, ready):
    endpoint = URL + "/api/industry/ecosystem"
    data = page.request.get(endpoint).json()
    software, version = max(
        ((s, v) for s in data["software"]["items"] for v in s["versions"]),
        key=lambda pair: len(pair[1]["relations"]),
    )
    page.goto(URL + "/map?view=ecosystem")
    expect(ready).to_be_visible()
    search = page.locator("#eco-filter-q")

    def query(value):
        with page.expect_response(endpoint + "?*") as response:
            search.fill(value)
        expect(ready).to_be_visible()
        assert parse_qs(urlsplit(response.value.url).query)["q"] == [value.strip()]
        return response.value.json()

    items = query(version["name"])["software"]["items"]
    expect(page.locator("#eco-main .eco-card-title")).to_have_text([s["name"] for s in items])
    page.locator("#eco-main .eco-card").filter(has=page.get_by_text(f"#{software['id']}", exact=True)).click()
    link = page.locator(f'a.ver-chip[href="/map/entity/{version["id"]}"]')
    buttons = page.locator("#eco-inspector .ver-chip-list").filter(has=link).locator("button")
    expect(buttons).to_have_count(len(version["relations"]))
    for button, relation in zip(buttons.all(), version["relations"]):
        expect(button).to_contain_text(relation["predicate"])
        if relation["role"]:
            expect(button).to_contain_text(relation["role"])
        button.click()
        expect(page.locator("#ev-body .ev-fact-head a")).to_have_attribute("href", f"/map/fact/{relation['fact_id']}")
        page.locator("#ev-close").click()

    page.locator('[data-eco-tab="models"]').click()
    expect(ready).to_be_visible()
    expect(search).to_have_value("")
    rows = data["models"]["rows"]
    expect(page.locator("#eco-cnt-md")).to_have_text(str(len(rows)))
    via = next((name for r in rows for c in r["support"].values() for name in c["via"]), None)
    if via:
        models = query(via)["models"]
        assert models["rows"]
        expect(page.locator("#eco-main .matrix-model-name")).to_have_text([r["name"] for r in models["rows"]])
        expect(page.locator("#eco-main thead .num-col small")).to_have_text(
            [f"{column['model_count']} 模型" for column in models["chip_columns"]])


def verify_evidence_and_compare(page, ready):
    entity = parse_qs(urlsplit(page.url).query)["entity"][0]
    data = page.request.get(f"{URL}/api/industry/topology/{entity}").json()
    facts = list(dict.fromkeys(data["inspector"]["kpi_cards"][-1]["facts"]))
    box = page.locator("#topo-inspector .kbox").last
    if len(facts) > 1:
        delayed = []
        page.route(f"**/api/industry/facts/{facts[0]}", lambda route: delayed.append(route), times=1)
        with page.expect_response(f"**/api/industry/facts/{facts[1]}"):
            box.click()
        delayed[0].continue_()
    else:
        box.click()
    links = page.locator("#ev-body .ev-fact-head a")
    expect(links).to_have_count(min(len(facts), 10))
    if len(facts) > 10:
        page.locator("#ev-body > button").click()
        expect(links).to_have_count(min(len(facts), 20))
    assert [a.get_attribute("href") for a in links.all()] == [f"/map/fact/{i}" for i in facts[:20]]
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
    verify_filter_requests(page, ready)
    verify_drilldown_paths(page, ready)
    verify_chip_search(page, ready)
    verify_sankey_paths(page, ready)
    verify_ecosystem_search(page, ready)
    for width, height in ((1440, 900), (1024, 720), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        for path in ("/map", "/map?view=sankey", "/map?view=drilldown", "/map?view=topology", "/map?view=ecosystem",
                     "/map?view=review", "/map?view=sources", "/map?view=missing", "/map?view=compare"):
            assert page.goto(URL + path).status == 200, (width, path)
            if page.locator("#atlas-app").count():
                expect(ready).to_be_visible()
                expect(page.locator("#atlas-load-error")).to_be_hidden()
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
        assert page.locator("#sankey-drawer .dr-list").evaluate("e => e.scrollWidth <= e.clientWidth")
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
        page.get_by_role("button", name="数据缺口与待合并").click()
        gaps = page.locator("#eco-main .gap-row")
        count = gaps.count()
        page.locator("#eco-filter-q").fill("__missing_gap__")
        expect(ready).to_be_visible()
        expect(gaps).to_have_count(0)
        page.locator("#eco-filter-q").fill("")
        expect(ready).to_be_visible()
        expect(gaps).to_have_count(count)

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
