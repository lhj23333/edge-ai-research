import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

from researcher import db
from researcher.config import DATA, ROOT

URL = "http://127.0.0.1:18766"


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
        issues = {key: value for key, value in page.evaluate(geometry).items() if value}
        assert not issues, issues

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
        open_map()
        assert nodes.count() > 5
        assert page.locator("#connections .connection").count() > 0
        expect(page.locator("#atlas-panel")).to_be_hidden()
        check_layout()
        scale = page.locator("#atlas-scale").text_content()
        vertex("kind-加速模组").hover()
        expect(page.locator(".atlas-tip")).to_be_visible()
        expect(page.locator(".atlas-tip")).to_contain_text("加速模组")
        update(vertex("kind-加速模组"))
        expect(vertex(module)).to_have_count(1)
        check_layout()
        update(page.locator("#atlas-back"))
        expect(vertex("kind-加速模组")).to_be_visible()
        for level in ("产业分布", "产品关系", "详细信息"):
            update(page.locator("#zoom-in"))
            expect(page.locator("#atlas-trail")).to_contain_text(level)
            check_layout()
        expect(page.locator("#vertices")).to_contain_text("NPU算力")
        update(page.locator("#atlas-fit"))
        check_layout()
        for level in ("产品关系", "产业分布", "全局总览"):
            update(page.locator("#zoom-out"))
            expect(page.locator("#atlas-trail")).to_contain_text(level)
            check_layout()
        expect(page.locator("#atlas-scale")).to_have_text(scale)
        update(page.locator("#atlas-reset"))
        page.locator("#atlas-query").fill("DX-M1M")
        update(page.locator("#atlas-results button").filter(has_text="加速模组").filter(has_text="DX-M1M").first)
        expect(vertex(module)).to_have_count(1)
        expect(vertex("branch-兼容平台")).to_contain_text("兼容平台 · 5")
        expect(vertex("branch-软件关联")).to_contain_text("软件关联 · 3")
        update(vertex("branch-兼容平台"))
        update(vertex("branch-软件关联"))
        expect(nodes).to_have_count(10)
        expect(page.locator("#connections .connection")).to_have_count(9)
        update(vertex(root["subject"]).locator(".toggle"))
        expect(page.locator("#vertices")).to_contain_text("RK3588")
        expect(vertex(module)).to_have_count(1)
        expect(page.locator('#vertices [data-kind="软件"]')).to_have_count(3)
        update(vertex(other).locator(".toggle"))
        expect(page.locator(".connection.support")).to_have_count(16)
        check_layout()
        update(page.locator("#atlas-actions button").filter(has_text="软件关联"))
        expect(page.locator('#vertices [data-kind="软件"]')).to_have_count(3)
        expect(page.locator(".connection.support")).to_have_count(13)
        update(vertex(other).locator(".toggle"))
        expect(vertex("branch-软件关联")).to_be_visible()
        update(vertex("branch-软件关联"))
        expect(page.locator('#vertices [data-kind="软件"]')).to_have_count(3)
        update(page.locator("#zoom-in"))
        before = page.locator("#world").get_attribute("transform")
        update(page.locator("#atlas-views [data-view=deployment]"))
        update(page.locator("#atlas-back"))
        expect(page.locator("#world")).to_have_attribute("transform",before)
        expect(page.locator("#vertices")).to_contain_text("RK3588")
        update(vertex(other), modifiers=["Shift"])
        expect(page.locator("#panel-content")).to_contain_text("共同平台")
        page.get_by_label("关联类别").select_option("兼容平台")
        expect(page.locator(".vertex.shared")).to_have_count(5)
        expect(page.locator(".connection.shared")).to_have_count(10)
        check_layout()
        expect(page.get_by_role("link",name="方案对比",exact=True)).to_be_visible()
        page.get_by_label("关联范围").select_option("独有")
        expect(page.locator(".vertex.shared")).to_have_count(0)

        open_map(f"?center={kit['subject']}")
        for name in ("RK3588","CORE-3588L","RK1828","RM1828MC0","AIBOX QUA KIT"):
            expect(page.locator("#vertices")).to_contain_text(name)
        expect(page.locator("#connections")).to_contain_text("M.2 · × 4")
        expect(page.locator("#connections .connection")).to_have_count(4)
        check_layout()
        if width == 1440:
            note = page.locator("#atlas-labels .annotation").filter(has_text="M.2 · × 4")
            fact = note.get_attribute("data-fact")
            note.hover()
            expect(page.locator(".atlas-tip")).to_contain_text("M.2 · × 4")
            expect(page.locator(".connection.near")).to_have_attribute("data-fact",fact)
            note.click()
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
        check_layout()
        page.get_by_role("button",name="Hailo-8 搭载于 NVR-Pro TypeH").press("Enter")
        expect(page.locator("blockquote").first).to_be_visible()
        page.locator("a[href*='#chunk-']").first.click()
        expect(page.locator("section:target")).to_be_visible()
    assert not errors, errors
    print("已验证全景、连续展开、视角恢复、共同关系、部署组合、市场追溯、原文定位和两种页面宽度")


def main():
    if not DATA.resolve().is_relative_to(ROOT / ".work"):
        raise ValueError("仅在隔离目录验证")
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
