import re
from io import BytesIO

import pdfplumber
from lxml import html
from trafilatura.utils import decode_file


def blocked_body(text):
    summary = " ".join(text.split()).casefold()
    if not summary:
        return "未取得正文"
    if re.search(
        r"your request is being verified|verify (?:that )?you are (?:a )?human|checking your browser|"
        r"enable javascript and cookies to continue|captcha verification|安全验证|访问验证|人机验证|"
        r"sign in to continue|log in to (?:continue|view)|请先登录|登录后(?:查看|阅读)|^access denied\b|"
        r"^just a moment\W",
        summary[:500],
    ):
        return "来源要求访问验证或登录，未取得公开正文"
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if (
        len(lines) >= 8
        and sum("](" in s for s in lines) >= len(lines) * 0.75
        and not re.search(r"[。！？]|[.!?]\s+[A-Z]", text)
    ):
        return "页面只有导航链接"
    if summary.count("](") >= 5 and len(re.sub(r"\[.*?\]\(.*?\)|\W", "", summary)) < 65:
        return "页面只有导航链接"
    return ""


def table_lines(grid):
    if not grid:
        return ""
    headers = grid[0]
    lines = [" | ".join(headers)]
    for row in grid[1:]:
        lines.append(
            " | ".join(
                f"{headers[i]}: {value}" if i and i < len(headers) and headers[i] else value
                for i, value in enumerate(row)
            )
        )
    return "\n".join(lines)


def html_table(table):
    rows = table.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr")
    occupied = {}
    result = []
    for i, row in enumerate(rows):
        col = 0
        for cell in row.xpath("./th|./td"):
            while (i, col) in occupied:
                col += 1
            value = " ".join(cell.text_content().split())
            height, width = (cell.get(attr, "1") for attr in ("rowspan", "colspan"))
            height = min(256, int(height) or len(rows)) if height.isdecimal() and len(height) < 5 else 1
            width = min(128, max(1, int(width))) if width.isdecimal() and len(width) < 5 else 1
            if height * width + len(occupied) > 100000:
                raise ValueError("表格超出可处理的单元格数量")
            for y in range(i, min(len(rows), i + height)):
                for x in range(col, col + width):
                    occupied[y, x] = value
            col += width
        while (i, col) in occupied:
            col += 1
        result.append([occupied.get((i, j), "") for j in range(col)])
    return table_lines(result)


def panel_heading(element):
    panels = element.xpath("ancestor::*[@role='tabpanel'][1]")
    if not panels:
        return ""
    panel = panels[0]
    for identifier in panel.get("aria-labelledby", "").split():
        label = panel.xpath("//*[@id=$identifier]", identifier=identifier)
        if label:
            return " ".join(label[0].text_content().split())
    siblings = panel.xpath("../*[@role='tabpanel']")
    tabs = panel.xpath("../preceding-sibling::*[1][@role='tablist']//*[@role='tab']")
    if not tabs:
        tabs = panel.xpath("preceding-sibling::*[@role='tablist'][1]//*[@role='tab']")
    if len(tabs) == len(siblings):
        return " ".join(tabs[siblings.index(panel)].text_content().split())
    return ""


def html_content(body):
    root = html.fromstring(decode_file(body))
    title = (
        root.xpath("string(//meta[@property='og:title']/@content)")
        or root.xpath("string(//title)")
        or root.xpath("string(//h1)")
    )
    for node in root.xpath("//nav|//script|//style|//footer|//aside|//*[@role='navigation']"):
        node.drop_tree()
    main = root.xpath("//main") or root.xpath("//article") or [root]
    blocks = []
    for section in main:
        for element in section.xpath(".//table[not(ancestor::table)]|.//pre"):
            heading = element.xpath("preceding::*[self::h1 or self::h2 or self::h3 or self::h4][1]")
            content = html_table(element) if element.tag == "table" else element.text_content()
            panel = panel_heading(element)
            context = [heading[0].text_content()] if heading else []
            if panel:
                context.append("选项卡 · " + panel)
            blocks.append("\n".join([*context, content]))
            element.drop_tree()
    prose = " ".join(root.text_content().split())
    return root, title.strip(), "\n\n".join(dict.fromkeys(blocks)), prose


def pdf_tables(body):
    with pdfplumber.open(BytesIO(body)) as pdf:
        for page in pdf.pages:
            blocks = []
            for table in page.find_tables():
                values = table.extract()
                # 只扩展由同一矩形覆盖的单元格，保留真正的空格。
                cells = {
                    box: (value or "").replace("\n", " ")
                    for row, data in zip(table.rows, values, strict=True)
                    for box, value in zip(row.cells, data, strict=True)
                    if box
                }
                columns = sorted({box[0] for box in cells})
                grid = []
                for row in table.rows:
                    y = row.bbox[1]
                    grid.append(
                        [
                            next((v for (x0, y0, x1, y1), v in cells.items() if x0 <= x < x1 and y0 <= y < y1), "")
                            for x in columns
                        ]
                    )
                blocks.append(table_lines(grid))
            yield "\n\n".join(blocks)
            page.close()
