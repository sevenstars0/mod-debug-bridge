# -*- coding: utf-8 -*-
"""预编译 ModSDK 索引文件。

读取 interface.json / events.json / Markdown 文档 / 枚举值，在构建时完成解析与格式化，
输出 api_index.json（按名查全量文本）和 api_listings.txt（grep 式搜索）。

数据来源（二选一）：
  - 默认：从 GitHub（MCNeteaseDevs/modsdk_mcp_server）下载 docs/ 下的 .json/.md 到临时目录，解析后删除
  - --source：指定本地 docs 父目录（兼容旧用法）

用法：
    python build_index.py [--source D:\\netease-modsdk-wiki] [--output ..\\data] [--no-proxy]
"""
import argparse
import json
import re
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
from itertools import takewhile
from pathlib import Path

from sync_mcguide import (github_session, get_tree, download_md_batches, print_dl_summary, save_text,
                          REPO_OWNER, BRANCH, BATCH_SIZE)

DEFAULT_OUTPUT = str(Path(__file__).resolve().parent.parent / "data")

# REPO_OWNER/BRANCH/BATCH_SIZE 与 sync_mcguide 共用；REPO_NAME/USER_AGENT 是本源独有
REPO_NAME = "modsdk_mcp_server"
USER_AGENT = "modsdk-index-build"

# md 描述中的 HTML 标签（<a href="...">文字</a> 等）
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_MD_LINK_RE = re.compile(r'<a href="([^"]+)">([^<]*)</a>')

# 段起始（parse_notes_and_example / 描述段提取 共用）
_SEC_MARK = r'(?:^- |^-\s*\n\s*)(?:描述|参数|返回值|备注|示例|成员变量|继承关系|状态)(?=\s|$)'


def _link_target(url):
    """<a> 的 href 转为相对 docs/ 的 md 路径：去掉 ../ 前缀、.html 换 .md，anchor 保留供 grep；外链原样。"""
    if not url.startswith(("http://", "https://")):
        url = re.sub(r"^(?:\.\./)+", "", url)
        url = re.sub(r"\.html(?=#|$)", ".md", url)
    return url.replace(" ", "%20")


def strip_html(text):
    """<a> 转 markdown 相对链接（[文字](mcguide/....md#anchor)），其余 HTML 标签剔除。"""
    text = _MD_LINK_RE.sub(lambda m: "[{}]({})".format(m.group(2), _link_target(m.group(1))), text)
    return _HTML_TAG_RE.sub("", text)


# ============================================================
# Markdown 章节解析
# ============================================================

class Section:
    def __init__(self, title, level):
        self.title = title
        self.level = level


def parse_sections(content):
    """解析 Markdown 章节（代码块围栏内不解析标题）。"""
    sections = []
    current_section = None
    current_content = []
    in_code_block = False

    for line in content.split("\n"):
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            current_content.append(line)
        elif not in_code_block and (m := re.match(r"^(#{1,6})\s+(.+)$", line)):
            if current_section:
                current_section.content = "\n".join(current_content).strip()
                sections.append(current_section)
            current_section = Section(m.group(2).strip(), len(m.group(1)))
            current_content = []
        else:
            current_content.append(line)

    if current_section:
        current_section.content = "\n".join(current_content).strip()
        sections.append(current_section)

    return sections


def load_markdown_docs(docs_path):
    """加载接口/事件目录下的所有 Markdown 文档，返回 [Section 列表, ...]。"""
    documents = []
    for subdir in ("接口", "事件"):
        for md_file in sorted((docs_path / subdir).rglob("*.md")):
            content = md_file.read_text(encoding="utf-8")
            # 去掉 YAML front matter
            if content.startswith("---"):
                end_idx = content.find("---", 3)
                if end_idx != -1:
                    content = content[end_idx + 3:].strip()
            documents.append(parse_sections(content))
    return documents


# ============================================================
# notes / example 提取
# ============================================================

def _sec_text(content, name):
    """取 content 中「- <name>」段起之后、下一段标记之前的文本，无该段返回空串。"""
    start = re.search(r'(?:- |^-\s*\n\s*){}'.format(name), content, re.MULTILINE)
    if not start:
        return ""
    rest = content[start.end():]
    next_sec = re.search(_SEC_MARK, rest, re.MULTILINE)
    return rest[:next_sec.start()] if next_sec else rest


def parse_notes_and_example(content):
    """从文档 section 内容中提取备注和示例。

    文档有两种段标记格式：
      A) "- 备注" / "- 示例"（连写，备注条目缩进4空格 "    - "）
      B) "-" 单行 + 空行 + "备注"（分隔，备注条目顶格 "- "）
    """
    notes = []
    for line in _sec_text(content, "备注").split('\n'):
        if not line.strip():
            continue
        if (s := line.lstrip()).startswith('- '):
            notes.append(s[2:])
        elif notes:
            notes[-1] += '\n' + line

    code_match = re.search(r'```(?:python)?\n(.*?)(?:```|$)', _sec_text(content, "示例"), re.DOTALL)
    return notes, code_match.group(1).strip() if code_match else ""


# ============================================================
# 枚举值加载 + 内联展开
# ============================================================

def load_enum_data(docs_path):
    """扫描 枚举值/*.md，返回 (enum_data, enum_descs)。
    enum_data: {name: [(name, value, comment), ...]}
    enum_descs: {name: 描述文字}
    """
    enum_data = {}
    enum_descs = {}
    for md_file in (docs_path / "枚举值").glob("*.md"):
        if md_file.name == "索引.md":
            continue
        enum_name = md_file.stem
        content = md_file.read_text(encoding="utf-8")

        # 提取描述段首个非空行（兼容两种格式：A: "- 描述"，B: "-\n\n描述"）
        if desc := strip_html(next(
                (s for s in map(str.strip, _sec_text(content, "描述").splitlines()) if s), "")):
            enum_descs[enum_name] = desc

        entries = []
        block = re.search(r"```python[ \t]*\n(.*?)(?:```|\Z)", content, re.S)
        if block:
            for stripped in map(str.strip, block.group(1).splitlines()):
                if not stripped or stripped.startswith("class "):
                    continue
                match = re.match(
                    r'([A-Za-z_]\w*)\s*=\s*([^#]+?)(?:\s*#\s*(.*))?$', stripped)
                if match:
                    entries.append((match.group(1), match.group(2).strip('"\''),
                                    (match.group(3) or "").strip()))

        if entries:
            enum_data[enum_name] = entries
    return enum_data, enum_descs


def get_enum_inline(enum_data, enum_name):
    """紧凑内联字符串：≤20 全列，>20 摘要提示（用 get_api_detail 查）。"""
    entries = enum_data.get(enum_name)
    if not entries:
        return None
    pairs = ["{}={}".format(name, value) for name, value, _ in entries]
    if len(pairs) <= 20:
        return ", ".join(pairs)
    return "{}, ... (共{}个，用 get_api_detail '{}' 查看完整列表)".format(
        ", ".join(pairs[:10]), len(pairs), enum_name)


def try_inline_enum(enum_data, text):
    """检测文本中的枚举引用，返回内联字符串。"""
    patterns = [
        r'\[([A-Za-z]\w+?)枚举\]',
        r'枚举值文档的\[([A-Za-z]\w+?)\]',
        r'\[([A-Za-z]\w+?)\]\([^)]*枚举值',
    ]
    for pattern in patterns:
        if (match := re.search(pattern, text)):
            enum_name = match.group(1)
            inline = get_enum_inline(enum_data, enum_name)
            if inline:
                return "  - {}: {}".format(enum_name, inline)
    return None


# ============================================================
# 加载结构化 API/事件数据 + notes/example 回填
# ============================================================

def load_api_entries(docs_path, documents):
    """加载 interface.json / events.json，回填 notes/example。

    返回 {name: [entry_dict, ...]}，entry_dict 含格式化所需的全部字段。
    """
    entries_by_name = {}
    name_lower_map = {}

    def fill_notes(entry, content):
        notes, example = parse_notes_and_example(content)
        entry["notes"] = [strip_html(n) for n in notes]
        entry["example"] = strip_html(example)

    for filename, entry_type in (("interface.json", "api"), ("events.json", "event")):
        path = docs_path / filename
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        for class_path, methods in data.items():
            for method in methods:
                name = method["name"]
                entry = {
                    "name": name,
                    "type": entry_type,
                    "side": method.get("side", ""),
                    "category": "/".join(method.get("doc_class_path", [])),
                    "desc": strip_html(method.get("desc", "")),
                    "params": [{k: strip_html(v) if isinstance(v, str) else v for k, v in p.items()}
                               for p in method.get("param", [])],
                    "return": {k: strip_html(v) if isinstance(v, str) else v
                               for k, v in method.get("return", {}).items()},
                    "class_path": class_path,
                    "notes": None,   # 待回填
                    "example": "",   # 待回填
                }
                entries_by_name.setdefault(name, []).append(entry)
                name_lower_map.setdefault(name.lower(), []).append(entry)

    # 从文档 sections 回填 notes/example
    for sections in documents:
        for i, sec in enumerate(sections):
            keys = name_lower_map.get(sec.title.lower())
            if not keys:
                continue
            sub_blocks = [(s.title, s.content)
                          for s in takewhile(lambda s: s.level > sec.level, sections[i + 1:])]
            for entry in keys:
                if entry["notes"] is not None:
                    continue
                if entry["type"] == "event":
                    side_key = entry["side"][:2]
                    target = next((block for title, block in sub_blocks
                                   if side_key and side_key in title), sec.content)
                    fill_notes(entry, target)
                    continue
                if entry["class_path"]:
                    blocks = sub_blocks or [("", sec.content)]
                    for _, block in blocks:
                        if entry["class_path"] in block:
                            fill_notes(entry, block)
                            break

    return entries_by_name


# ============================================================
# 格式化
# ============================================================

def format_api_entry(entry, enum_data):
    """格式化单条 API/事件。"""
    output = "### {} ({})\n".format(entry["name"], entry["side"])
    output += "- 类型: {} | 分类: {}\n".format(entry["type"], entry["category"] or "无")
    output += "- 描述: {}\n".format(entry["desc"])

    if entry["params"]:
        param_strs = []
        enum_notes = []
        for p in entry["params"]:
            pcomment = p.get("param_comment", "")
            param_strs.append("  - `{}`({}){}".format(
                p.get("param_name", ""), p.get("param_type", ""), " — " + pcomment if pcomment else ""))
            inline = try_inline_enum(enum_data, pcomment)
            if inline:
                enum_notes.append(inline)
        output += "- 参数:\n" + "\n".join(param_strs) + "\n"
        if enum_notes:
            output += "- 枚举值:\n" + "\n".join(enum_notes) + "\n"

    ret = entry["return"]
    rtype = ret.get("return_type", "")
    rcomment = ret.get("return_comment", "")
    if rtype:
        output += "- 返回: `{}`{}\n".format(rtype, " — " + rcomment if rcomment else "")

    if entry["notes"]:
        output += "- 备注:\n"
        for note in entry["notes"]:
            output += "  - {}\n".format(note)

    example = entry["example"]
    if example:
        output += "- 示例:\n```python\n{}\n```\n".format(example)

    output += "\n"
    return output


def format_enum_entry(enum_name, entries):
    """格式化枚举值完整列表（全量，无压缩）。"""
    lines = ["{}（枚举值，共{}个）".format(enum_name, len(entries))]
    for name, value, comment in entries:
        lines.append("    {} = {}".format(name, value) + ("    # " + comment if comment else ""))
    return "\n".join(lines) + "\n"


# ============================================================
# GitHub 下载层（公共函数来自 sync_mcguide，REPO 为 modsdk_mcp_server）
# ============================================================

def download_docs_from_github(dest_root, use_proxy):
    """从 GitHub 下载 docs/ 下的 .json/.md 到 dest_root（保留 docs/ 层级）。

    .json 用 jsdelivr CDN 下载（GraphQL 对大文件有截断）；
    .md 用 GraphQL API 批量下载（小文件，效率高）。

    返回 dest_root / "docs" 的 Path。
    """
    opener, token = github_session(use_proxy)

    print("\n=== 获取文件树 ===")
    tree = get_tree(opener, token, REPO_OWNER, REPO_NAME, BRANCH, USER_AGENT)
    doc_paths = [i["path"] for i in tree
                 if i["type"] == "blob" and i["path"].startswith("docs/")]
    json_paths = [p for p in doc_paths if p.endswith(".json")]
    md_paths = [p for p in doc_paths if p.endswith(".md")]
    print("docs/ 下共 {} 个 .json + {} 个 .md".format(len(json_paths), len(md_paths)))

    docs_dir = Path(dest_root) / "docs"

    def save_file(path, text):
        save_text(docs_dir, path[len("docs/"):], text)

    failed = []

    # JSON 文件走 jsdelivr CDN（GraphQL 对大文件有截断）
    print("\n=== 下载 JSON（jsdelivr CDN）===")
    for path in json_paths:
        try:
            encoded = urllib.parse.quote(path, safe="/@")
            req = urllib.request.Request(
                "https://cdn.jsdelivr.net/gh/{}/{}@{}/{}".format(REPO_OWNER, REPO_NAME, BRANCH, encoded),
                headers={"User-Agent": USER_AGENT})
            text = opener.open(req, timeout=60).read().decode("utf-8")
            save_file(path, text)
            print("  {} ({} KB)".format(path, len(text.encode("utf-8")) // 1024))
        except Exception as e:
            failed.append(path)
            print("  {} 失败: {}".format(path, e))

    # MD 文件：GraphQL 批量
    print("\n=== 下载 MD（GraphQL，每批 {}） ===".format(BATCH_SIZE))
    failed += download_md_batches(opener, token, md_paths, save_file,
                                  (REPO_OWNER, REPO_NAME, BRANCH, USER_AGENT))

    print_dl_summary(len(json_paths) + len(md_paths), failed, 10)
    return docs_dir


# ============================================================
# 主流程
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="预编译 ModSDK 索引")
    parser.add_argument("--source",
                        help="本地 docs 父目录（如 D:\\netease-modsdk-wiki）；不传则从 GitHub 下载")
    parser.add_argument("--output", default=DEFAULT_OUTPUT,
                        help="输出目录（默认 {}）".format(DEFAULT_OUTPUT))
    parser.add_argument("--no-proxy", action="store_true", help="从 GitHub 下载时不走代理")
    args = parser.parse_args()

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    # 数据源：--source 走本地，否则从 GitHub 下载到临时目录
    temp_root = None
    try:
        if args.source:
            docs_path = Path(args.source) / "docs"
            if not docs_path.exists():
                print("错误：docs 目录不存在：{}".format(docs_path))
                sys.exit(1)
            print("数据源（本地）：{}".format(docs_path))
        else:
            temp_root = tempfile.mkdtemp(prefix="modsdk_docs_")
            print("数据源（GitHub {}）：临时目录 {}".format(REPO_NAME, temp_root))
            try:
                docs_path = download_docs_from_github(temp_root, not args.no_proxy)
            except Exception as e:
                print("GitHub 下载失败：{}".format(e))
                sys.exit(1)

        print("\n加载 Markdown 文档 ...")
        documents = load_markdown_docs(docs_path)
        print("  {} 个文档".format(len(documents)))

        print("加载枚举值 ...")
        enum_data, enum_descs = load_enum_data(docs_path)
        print("  {} 个枚举".format(len(enum_data)))

        print("加载 API/事件数据并回填 notes/example ...")
        entries_by_name = load_api_entries(docs_path, documents)
        total_entries = sum(len(v) for v in entries_by_name.values())
        print("  {} 个名称，{} 条记录".format(len(entries_by_name), total_entries))

        # 构建 api_index.json（值=格式化文本；同名多条时带详情 header）
        print("格式化索引 ...")
        index = {}
        for name, entries in entries_by_name.items():
            header = "## `{}` 详情\n\n".format(name) if len(entries) > 1 else ""
            index[name] = header + "".join(format_api_entry(e, enum_data) for e in entries)

        # 枚举值也加入索引（key=枚举名，value=完整列表文本）
        for enum_name, entries in enum_data.items():
            index[enum_name] = format_enum_entry(enum_name, entries)

        # 构建 api_listings.txt：名称<TAB>类型<TAB>端侧<TAB>描述
        listings = ["{}\t{}\t{}\t{}".format(
            name, "接口" if entry["type"] == "api" else "事件", entry["side"], entry["desc"])
            for name, entries in entries_by_name.items() for entry in entries]
        listings += ["{}\t枚举\t\t{}".format(enum_name, enum_descs.get(enum_name, "枚举值定义"))
                     for enum_name in enum_data]

        # 写出
        index_path = output_dir / "api_index.json"
        index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        print("写出 {} ({} KB)".format(index_path, index_path.stat().st_size // 1024))

        listings_path = output_dir / "api_listings.txt"
        listings_path.write_text("\n".join(listings), encoding="utf-8", newline="\n")
        print("写出 {} ({} KB, {} 行)".format(
            listings_path, listings_path.stat().st_size // 1024, len(listings)))

        print("完成。")
    finally:
        if temp_root:
            shutil.rmtree(temp_root, ignore_errors=True)
            print("已清理临时目录")


if __name__ == "__main__":
    main()
