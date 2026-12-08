# -*- coding: utf-8 -*-
"""自动从 Minecraft Wiki 更新方块/物品/实体/状态效果/附魔的 ID 映射。

数据源：https://zh.minecraft.wiki 的 MediaWiki API（api.php?action=parse）
  - 方块：子页面「基岩版数据值/方块ID」
  - 物品：子页面「基岩版数据值/物品ID/1.16.100后」
  - 实体：子页面「基岩版数据值/实体ID」
  - 状态效果 + 附魔：主页面「基岩版数据值」内嵌（无需懒加载）

输出 data/mc_ids.txt，每行：ID<TAB>类型<TAB>中文名（附魔行末尾多一列数字ID）
顺序：方块 → 物品 → 实体 → 状态效果 → 附魔

运行：python build_mc_ids.py
"""
import json
import re
import time
import urllib.parse
import urllib.request
from collections import Counter
from html import unescape
from pathlib import Path

API_URL = "https://zh.minecraft.wiki/api.php"
USER_AGENT = "mod-debug-bridge/1.0 (contact@example.com)"
OUTPUT = Path(__file__).resolve().parent.parent / "data" / "mc_ids.txt"

# 子页面：API 直接返回完整 HTML 表格
SUBPAGES = [
    ("方块", "基岩版数据值/方块ID"),
    ("物品", "基岩版数据值/物品ID/1.16.100后"),
    ("实体", "基岩版数据值/实体ID"),
]
# 主页面 section：状态效果/附魔内嵌在主页，按 h3 id 切片
MAIN_PAGE = "基岩版数据值"


def fetch_page_html(page_title):
    """通过 api.php?action=parse 获取页面解析后的 HTML。网络不稳时自动重试。"""
    url = API_URL + "?" + urllib.parse.urlencode({
        "action": "parse",
        "page": page_title,
        "format": "json",
        "prop": "text",
        "disablelimitreport": 1,
    })
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            if "error" in result:
                raise RuntimeError("API 错误（{}）：{}".format(
                    page_title, result["error"].get("info", result["error"])))
            return result["parse"]["text"]["*"]
        except Exception as e:
            last_err = e
            print("  [retry {}/3] {}".format(attempt + 1, e))
            time.sleep(2)
    raise last_err


def strip_tags(html):
    return unescape(re.sub(r"<[^>]+>", "", html)).strip()


def extract_name(cell_html):
    """从表格单元格提取中文名：优先 sprite-text > <a> > 纯文本。"""
    m = (re.search(r'<span class="sprite-text">(.*?)</span>', cell_html, re.S)
         or re.search(r"<a\b[^>]*>(.*?)</a>", cell_html, re.S))
    return strip_tags(m.group(1) if m else cell_html)


def _rows(html, min_cells):
    for tr in re.finditer(r"<tr>(.*?)</tr>", html, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr.group(1), re.S)
        if len(cells) >= min_cells:
            yield cells


def _pairs(html, min_cells, id_col, name_col):
    """从表格提取 (命名空间ID, 中文名) 行。空值行跳过（含 colspan 占位行）。"""
    return [(ns_id, name) for c in _rows(html, min_cells)
            if (ns_id := strip_tags(c[id_col])) and (name := extract_name(c[name_col]))]


def parse_enchant(html):
    """魔咒：中文名|名称(code)|数字ID。"""
    return [(ns_id, name, num_id) for c in _rows(html, 3)
            if (ns_id := strip_tags(c[1])) and (name := extract_name(c[0]))
            and (num_id := strip_tags(c[2]))]


def slice_section(html, start_id, end_id):
    return html[html.find('id="{}"'.format(start_id)):html.find('id="{}"'.format(end_id))]


def main():
    lines = []

    # 方块/物品/实体：独立子页面，五列表（图标|Dec|Hex|命名空间ID|名称）
    for type_name, page_title in SUBPAGES:
        print("获取 {} ...".format(page_title))
        lines.extend("{}\t{}\t{}".format(ns_id, type_name, name)
                     for ns_id, name in _pairs(fetch_page_html(page_title), 5, 3, 4))

    # 状态效果/附魔：主页面内嵌 section
    print("获取 {} ...".format(MAIN_PAGE))
    main_html = fetch_page_html(MAIN_PAGE)

    # 状态效果：效果名|ID|命名空间ID|粒子 三列表
    lines.extend("{}\t状态效果\t{}".format(ns_id, name)
                 for ns_id, name in _pairs(
                     slice_section(main_html, "状态效果ID", "魔咒ID"), 3, 2, 0))

    lines.extend("{}\t附魔\t{}\t{}".format(ns_id, name, num_id)
                 for ns_id, name, num_id in parse_enchant(
                     slice_section(main_html, "魔咒ID", "方块状态")))

    OUTPUT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    counts = Counter(line.split("\t")[1] for line in lines)
    print("\n写入 {}（共 {} 行）".format(OUTPUT, len(lines)))
    for t in ("方块", "物品", "实体", "状态效果", "附魔"):
        print("  {}: {}".format(t, counts[t]))


if __name__ == "__main__":
    main()
