import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

from researcher import atlas, atlas_jobs, db, station
from researcher.config import DATA, ROOT

URL = "http://127.0.0.1:18766"


def verify_specs():
    queue = db.query("""SELECT q.*,s.name FROM industry_queue q JOIN industry_sources s ON s.version_id=q.version_id
                        WHERE q.rules=? ORDER BY q.version_id""", (atlas_jobs.SPEC_RULES,))
    assert len(queue) >= 5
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


def verify(page):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("response", lambda response: errors.append(response.url) if response.status >= 400 else None)
    page.set_default_timeout(10000)
    root = db.one("""SELECT subject,id FROM current_facts WHERE predicate='兼容设备'
        AND source='ROCK 5B' AND target IN ('DX-M1','DX-M1M')""")
    assert root, "请先运行 Radxa 兼容主板的资料核验"
    pending = db.one("""SELECT f.id FROM review_items f JOIN entities a ON f.subject=a.id
        JOIN entities b ON f.object=b.id WHERE a.name='ROCK 5B' AND f.predicate='兼容设备'
        AND b.name='DX-M1M' AND json_extract(f.details,'$.interface') LIKE '%B Key%'""")
    if pending:
        # 原文列出实测主板，未对每块主板分别确认两种接口。
        page.goto(URL + f"/map/fact/{pending['id']}")
        editor = page.locator("#add-fact")
        editor.locator("summary").click()
        editor.locator("[name=details]").fill('{"level":"厂商验证"}')
        editor.locator("[name=quote]").fill(
            "智核 DX-M1 / DX-M1M 产品目前实测可以搭配瑞莎多款单板计算机 (SBC) 使用。\n瑞莎兼容主板（实测）\n- ROCK 5A\n- ROCK 5B"
        )
        editor.locator("[name=reason]").fill("只确认主板兼容清单，去除未经证实的具体接口组合")
        editor.locator("button").click()
        expect(page.get_by_role("status").first).to_contain_text("已保存事实")
    links = page.request.get(URL + f"/api/industry/graph?center={root['subject']}").json()["edges"]
    assert {"RK3588", "DX-M1", "DX-M1M"} <= {f["target"] for f in links}
    modules = [f["object"] for f in links if f["predicate"] == "兼容设备"]
    module = next(f["object"] for f in links if f["target"] == "DX-M1M")
    other = next(f["object"] for f in links if f["target"] == "DX-M1")
    kit = db.one("SELECT subject FROM current_facts WHERE source='AIBOX QUA KIT' AND predicate='包含组件'")
    market = db.one("SELECT object FROM current_facts WHERE source='NVR-Pro TypeH' AND target='视频安防'")
    assert kit and market, "需要 Firefly 部署与 SystemK 采用资料"
    ready = page.locator('#network[aria-busy=false]')
    nodes = page.locator("#vertices .vertex")
    geometry = (ROOT / "tests" / "atlas_geometry.js").read_text()

    def check_layout():
        edges = page.locator("#connections .connection").count()
        assert page.locator("#connections .annotation").count() == edges
        assert page.locator("#minimap .dot").count() == nodes.count()
        assert page.locator("#atlas-panel").evaluate("n => n.scrollWidth <= n.clientWidth")
        issues = {key: value for key, value in page.evaluate(geometry).items() if value}
        assert not issues, issues

    def structure():
        return page.evaluate("""() => [
            [...document.querySelectorAll(".vertex")].map(n => [n.dataset.id,n.getAttribute("transform")]).sort(),
            [...document.querySelectorAll(".connection")].map(n => [n.dataset.fact,n.querySelector(".wire").getAttribute("d")]).sort()
        ]""")

    def vertex(identifier):
        return page.locator(f'.vertex[data-id="{identifier}"]')

    def open_map(query=""):
        page.goto(URL + "/map" + query)
        expect(ready).to_be_visible()
        expect(page.locator("#map-notice")).to_be_hidden()

    def update(target, **kwargs):
        target.click(**kwargs)
        expect(ready).to_be_visible()
        expect(page.locator("#map-notice")).to_be_hidden()

    query = "&".join(f"id={i}" for i in modules[:2])
    panel = page.locator("#panel-content")

    def tab(name):
        return panel.locator(".panel-tabs").get_by_text(name, exact=True)

    vendors = {"Radxa", "DeepX", "DFI", "AAEON", "株式会社システム・ケイ"}
    forbidden = {"产业角色", "终端类型", "计算架构", "AI任务", "商业阶段", "规格", "软件版本"}
    for width in (1440, 390):
        page.set_viewport_size({"width": width, "height": 900})
        for path in (
            "/map",
            "/map?view=deployment",
            "/map?view=vendor",
            "/map?view=market",
            "/map?view=review",
            "/map?view=sources",
            "/map?view=missing",
            "/map?view=compare&" + query,
            f"/map/entity/{root['subject']}",
            f"/map/fact/{root['id']}",
        ):
            assert page.goto(URL + path).status == 200
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), (width, path)
        for view in ("vendor", "deployment", "market", "overview"):
            open_map("?view="+view)
            assert not forbidden.intersection(nodes.evaluate_all("ns => ns.map(n => n.dataset.kind)"))
            check_layout()
        assert nodes.count() > 5
        assert page.locator("#connections .connection").count() > 0
        expect(page.locator("#atlas-panel")).to_be_hidden()
        check_layout()
        expect(vertex("kind-厂商")).to_contain_text("厂商 · 5")
        expect(page.locator('.industry-groups [data-layer="产业组织"] b')).to_have_text("5")
        page.get_by_role("button",name="厂商 提供产品 加速模组",exact=True).press("Enter")
        expect(page.locator("#atlas-panel h2")).to_have_text("关系清单")
        expect(panel.locator(".panel-row")).to_have_count(3)
        expect(panel).to_contain_text("DX-M1M")
        expect(panel).to_contain_text("DeepX")
        expect(panel.locator("blockquote")).to_have_count(0)
        update(page.locator("#atlas-back"))
        update(vertex("kind-厂商"))
        assert set(page.locator('.vertex[data-kind="厂商"] .name').all_text_contents()) == vendors
        check_layout()
        expanded = structure()
        update(page.locator("#zoom-in"))
        update(page.locator("#atlas-fit"))
        assert structure() == expanded
        nodes.filter(has_text="Radxa").click()
        expect(panel).to_contain_text("主板厂商")
        expect(page.locator(".connection.chosen")).to_have_count(2)
        tab("上下游").click()
        panel.get_by_text("在画布展开").click()
        expect(ready).to_be_visible()
        expect(nodes.filter(has_text="DX-M1M")).to_have_count(1)
        expect(nodes.filter(has_text="ROCK 5B")).to_have_count(2)
        update(page.locator("#atlas-back"))
        expect(panel).to_contain_text("供应产品 · 4")
        update(page.locator("#panel-close"))
        if page.locator("#directory").is_hidden():
            page.locator("#directory-toggle").click()
        update(page.locator("#category-list button").filter(has_text="收起厂商"))
        if width <= 1050 and page.locator("#directory").is_visible():
            page.locator("#directory-toggle").click()
        expect(page.locator('.vertex[data-kind="厂商"]')).to_have_count(1)
        update(vertex("kind-单板计算机"))
        rock = nodes.filter(has=page.get_by_text("ROCK 5B+", exact=True))
        expect(rock).to_have_count(2)
        assert len(set(rock.locator(".meta").all_text_contents())) == 2
        expect(rock.first).to_contain_text("待核对")
        check_layout()
        update(page.locator("#atlas-back"))
        for name, role in (("Radxa","主板厂商"),("Hailo","加速器厂商"),("瑞芯微","主控芯片厂商")):
            if page.locator("#directory").is_hidden():
                page.locator("#directory-toggle").click()
            update(page.locator(".vendor-list a").filter(has_text=name).first)
            expect(panel).to_contain_text(role)
            if name == "Radxa":
                expect(panel).to_contain_text("ROCK 5B")
                expect(panel).to_contain_text("瑞莎")
                panel.get_by_text("ROCK 5B",exact=True).click()
                tab("规格与适配").click()
                expect(panel).to_contain_text("LPDDR4X")
                expect(panel).to_contain_text("Micro HDMI")
                check_layout()
                update(page.locator("#panel-back"))
                expect(panel).to_contain_text("主板厂商")
            else:
                expect(nodes.filter(has_text=name)).to_have_count(0)
            update(page.locator("#atlas-reset"))
        open_map("?view=overview&facet=主板厂商")
        expect(page.locator('.industry-groups [data-layer="产业组织"] b')).to_have_text("1")
        expect(nodes.filter(has_text="Radxa")).to_have_count(1)
        expect(page.locator(".connection")).to_have_count(2)
        open_map("?view=overview")
        scale = page.locator("#atlas-scale").text_content()
        vertex("kind-加速模组").hover()
        expect(page.locator(".atlas-tip")).to_be_visible()
        expect(page.locator(".atlas-tip")).to_contain_text("加速模组")
        update(vertex("kind-加速模组"))
        expect(vertex(module)).to_have_count(1)
        check_layout()
        update(page.locator("#atlas-back"))
        expect(vertex("kind-加速模组")).to_be_visible()
        initial = structure()
        for level in ("产业分布", "产品关系", "详细信息"):
            update(page.locator("#zoom-in"))
            expect(page.locator("#atlas-trail")).to_contain_text(level)
            check_layout()
            assert structure() == initial
        expect(page.locator("#vertices")).not_to_contain_text("NPU算力")
        for level in ("产品关系", "产业分布", "全局总览"):
            update(page.locator("#zoom-out"))
            expect(page.locator("#atlas-trail")).to_contain_text(level)
            assert structure() == initial
            check_layout()
        update(page.locator("#atlas-fit"))
        assert structure() == initial
        expect(page.locator("#atlas-scale")).to_have_text(scale)
        update(page.locator("#atlas-reset"))
        page.locator("#atlas-query").fill("DX-M1M")
        update(page.locator("#atlas-results button").filter(has_text="加速模组").filter(has_text="DX-M1M").first)
        expect(vertex(module)).to_have_count(1)
        expect(vertex("branch-兼容平台")).to_contain_text("兼容平台 · 5")
        expect(vertex("branch-软件生态")).to_contain_text("软件生态 · 3")
        update(vertex("branch-兼容平台"))
        update(vertex("branch-软件生态"))
        expect(nodes).to_have_count(10)
        expect(page.locator("#connections .connection")).to_have_count(9)
        page.get_by_role("button",name="ROCK 5B 兼容设备 DX-M1M",exact=True).press("Enter")
        expect(panel).to_contain_text("厂商验证")
        expect(panel).to_contain_text("PCIe Gen 3.0")
        expect(panel.locator("blockquote")).to_have_count(0)
        panel.locator("summary").last.click()
        expect(panel.locator("blockquote").first).to_contain_text("ROCK 5B")
        update(page.locator("#atlas-back"))
        update(vertex(root["subject"]).locator(".toggle"))
        expect(page.locator("#vertices")).to_contain_text("RK3588")
        expect(vertex(module)).to_have_count(1)
        expect(page.locator('#vertices [data-kind="软件"]')).to_have_count(3)
        update(vertex(other).locator(".toggle"))
        expect(page.locator(".connection.support")).to_have_count(16)
        check_layout()
        update(page.locator("#atlas-actions button").filter(has_text="软件生态"))
        expect(page.locator('#vertices [data-kind="软件"]')).to_have_count(3)
        expect(page.locator(".connection.support")).to_have_count(13)
        update(vertex(other).locator(".toggle"))
        expect(vertex("branch-软件生态")).to_be_visible()
        update(vertex("branch-软件生态"))
        expect(page.locator('#vertices [data-kind="软件"]')).to_have_count(3)
        update(page.locator("#zoom-in"))
        before = page.locator("#world").get_attribute("transform")
        update(page.locator("#atlas-views [data-view=deployment]"))
        update(page.locator("#atlas-back"))
        expect(page.locator("#world")).to_have_attribute("transform",before)
        expect(page.locator("#vertices")).to_contain_text("RK3588")
        update(vertex(root["subject"]), modifiers=["Shift"])
        update(vertex(other), modifiers=["Shift"])
        update(page.locator("#atlas-actions button").filter(has_text="共同关系"))
        expect(page.locator("#panel-content")).to_contain_text("共同平台")
        page.get_by_label("关联类别").select_option("兼容平台")
        expect(ready).to_be_visible()
        expect(vertex("kind-单板计算机")).to_contain_text("单板计算机 · 5")
        update(vertex("kind-单板计算机"))
        expect(page.locator(".vertex.shared")).to_have_count(5)
        expect(page.locator(".connection.shared")).to_have_count(10)
        check_layout()
        expect(page.get_by_role("link",name="方案对比",exact=True)).to_be_visible()
        page.get_by_label("关联范围").select_option("独有")
        expect(page.locator(".vertex.shared")).to_have_count(0)

        open_map(f"?view=overview&center={kit['subject']}")
        for name in ("RK3588","CORE-3588L","RK1828","RM1828MC0","AIBOX QUA KIT"):
            expect(page.locator("#vertices")).to_contain_text(name)
        expect(page.locator("#connections")).not_to_contain_text("M.2")
        for text in ("CORE-3588L","RK3588","RK1828","RM1828MC0","数量 · 4","接口 · M.2","80 TOPS","86 TOPS"):
            expect(panel).to_contain_text(text)
        panel.get_by_role("button", name="RK3588 · 芯片").first.click()
        expect(panel).to_contain_text("计算架构")
        tab("规格与适配").click()
        expect(panel).to_contain_text("6TOPS")
        expect(panel).to_contain_text("Mali-G610")
        update(page.locator("#panel-back"))
        expect(page.locator("#atlas-panel h2")).to_have_text("AIBOX QUA KIT")
        expect(page.locator("#connections .connection")).to_have_count(4)
        check_layout()
        if width == 1440:
            fact = db.one("""SELECT id FROM current_facts WHERE source='AIBOX QUA KIT'
                AND predicate='包含组件' AND target='RM1828MC0'""")["id"]
            note = page.locator(f'#atlas-labels .annotation[data-fact="{fact}"]')
            note.hover()
            expect(page.locator(".atlas-tip")).to_contain_text("装入")
            expect(page.locator(".connection.near")).to_have_attribute("data-fact",str(fact))
            note.click()
            expect(panel).to_contain_text("M.2")
            expect(panel.get_by_text("4",exact=True)).to_be_visible()
            panel.locator("summary").first.click()
            expect(page.locator(f'#panel-content a[href="/map/fact/{fact}"]').first).to_be_visible()
            expect(page.locator("#panel-content blockquote").first).to_be_visible()
            update(page.locator("#atlas-back"))
            center = vertex(kit["subject"])
            center.hover()
            position = center.bounding_box()
            page.mouse.wheel(0, -260)
            expect(page.locator("#atlas-trail")).to_contain_text("产业分布")
            after = center.bounding_box()
            for axis, size in (("x","width"),("y","height")):
                assert abs(position[axis] + position[size]/2 - after[axis] - after[size]/2) < 2
            previous = page.locator("#world").get_attribute("transform")
            area = page.locator("#atlas-canvas").bounding_box()
            page.mouse.move(area["x"]+25, area["y"]+25)
            page.mouse.down()
            page.mouse.move(area["x"]+85, area["y"]+60,steps=4)
            page.mouse.up()
            expect(page.locator("#world")).not_to_have_attribute("transform",previous)
            update(page.locator("#atlas-back"))
            expect(page.locator("#world")).to_have_attribute("transform",previous)
            update(page.locator("#atlas-back"))
            expect(page.locator("#atlas-trail")).to_contain_text("全局总览")
        page.locator(".panel-tabs button").filter(has_text="规格与适配").click()
        expect(page.locator("#panel-content")).to_contain_text("80 TOPS")
        if width == 390:
            page.locator("#panel-expand").click()
            expect(page.locator("#panel-expand")).to_have_attribute("aria-expanded","true")
        for value in ("HDMI 2.1","USB 3.0","千兆","2.5G","Wi-Fi 6","12V~24V"):
            expect(panel).to_contain_text(value)
        expect(panel.locator("blockquote")).to_have_count(0)
        panel.locator("tr").filter(has_text="HDMI 2.1").first.locator("summary").click()
        expect(panel.locator("blockquote").first).to_contain_text("HDMI 2.1")
        check_layout()
        panel.get_by_text("CORE-3588L",exact=True).click()
        expect(page.locator("#atlas-panel h2")).to_have_text("CORE-3588L")
        update(page.locator("#panel-back"))
        expect(panel.locator("blockquote").first).to_contain_text("HDMI 2.1")
        page.keyboard.press("Escape")
        expect(page.locator("#atlas-panel")).to_be_hidden()
        page.locator("#filters summary").click()
        page.locator("#filters [name=predicate]").select_option("包含组件")
        update(page.locator("#filters .primary"))
        expect(page.locator(".connection")).to_have_count(2)
        update(page.locator("#atlas-back"))
        expect(page.locator(".connection")).to_have_count(4)
        page.locator("#vertices .vertex").filter(has_text="CORE-3588L").dblclick()
        expect(page.locator("#atlas-panel h2")).to_have_text("CORE-3588L")
        page.locator("#panel-content .panel-tabs button").filter(has_text="证据与动态").click()
        expect(page.locator("#panel-content")).to_contain_text("更新于")
        open_map(f"?view=market&center={market['object']}")
        for name in ("NVR-Pro TypeH","Hailo-8","SK VMS"):
            expect(page.locator("#vertices")).to_contain_text(name)
        nodes.filter(has_text="NVR-Pro TypeH").click()
        expect(panel).to_contain_text("正式销售")
        expect(panel).to_contain_text("2025-10-01")
        tab("规格与适配").click()
        expect(panel).to_contain_text("26TOPS")
        expect(panel).to_contain_text("8台")
        check_layout()
        page.get_by_role("button",name="Hailo-8 搭载于 NVR-Pro TypeH").press("Enter")
        expect(panel).to_contain_text("搭载芯片")
        panel.locator("summary").first.click()
        expect(page.locator("blockquote").first).to_be_visible()
        page.locator("a[href*='#chunk-']").first.click()
        expect(page.locator("section:target")).to_be_visible()
    assert not errors, errors
    print("已验证全景、连续展开、视角恢复、共同关系、部署组合、市场追溯、原文定位和两种页面宽度")


def main():
    if not DATA.resolve().is_relative_to(ROOT / ".work"):
        raise ValueError("仅在隔离目录验证")
    verify_specs()
    with tempfile.TemporaryDirectory(dir=ROOT / ".work") as directory:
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
                verify(browser.new_page())
                browser.close()
        finally:
            server.terminate()
            server.wait(timeout=15)


if __name__ == "__main__":
    main()
