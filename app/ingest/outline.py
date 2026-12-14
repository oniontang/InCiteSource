"""PDF 书签读取、校验与成树，以及标题归一化工具。

本模块是 InCiteSource 自研实现，只做四件事：

1. ``read_pdf_outline``：用 pypdfium2 读出文档书签，统一成
   ``{title, level, page}``（页码 1-based）；
2. ``validate_outline``：丢掉越界与页码回退的条目，并按存活条目
   重新压平层级，避免删除后留下空档；
3. ``build_outline_tree``：把线性条目嵌套成章节树，补齐结束页、
   先序节点编号，并去掉空的子节点数组；
4. 标题归一化：``normalize_title`` / ``roman_to_int`` /
   ``title_similarity``，供目录比对与相似度判定使用。

设计约定：书签本身不带版面坐标，因此"某节到哪一页结束"只能由下一条
书签的起始页决定——边界页由两节共享，宁可多给一页也不截断。父节点的
结束页取子树最大值，和目录输出层的合并语义保持一致。
"""

from __future__ import annotations

import difflib
import re
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium

# 标题归一化用的罗马数字规则。注意 ``_ROMAN_EXCLUDED``：像 "di"、"li"
# 这类英文常用词虽然能匹配罗马数字模式，但不是编号，不能转成数字。
_ROMAN_RE = re.compile(r"m{0,3}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
_ROMAN_EXCLUDED = frozenset({"di", "div", "li", "liv", "mi", "mix", "xi"})

# 标题里的 LaTeX 片段（``$...$``）是公式残留，比对前先去掉。
_LATEX_SPAN = re.compile(r"\$.*?\$")
# "单词" 定义：字母或数字的连续段，下划线不算分隔符。
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def roman_to_int(token: str) -> str:
    """把罗马数字转成十进制字符串（小写输入）。

    标准减法规则：从右往左扫描，比右侧最大值小的位做减法。
    """
    total = 0
    previous = 0
    for char in reversed(token):
        value = _ROMAN_VALUES[char]
        if value < previous:
            total -= value
        else:
            total += value
            previous = value
    return str(total)


def is_roman(token: str) -> bool:
    """判断一个 token 是否应视为罗马数字编号。"""
    return bool(_ROMAN_RE.fullmatch(token)) and token not in _ROMAN_EXCLUDED


def normalize_title(title: str) -> str:
    """标题归一化：去公式、转小写、按词切分，罗马数字编号转阿拉伯数字。

    只用于比较，不回写显示标题。效果是 "II. General Assembly" 与
    "2. General Assembly" 得到同一个键。
    """
    text = _LATEX_SPAN.sub("", (title or "").lower())
    words = _WORD.findall(text)
    return "".join(roman_to_int(word) if is_roman(word) else word for word in words)


def title_similarity(left: str, right: str) -> float:
    """两个标题的相似度（0–1），调用方通常先做归一化。"""
    if not left or not right:
        return 0.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def read_pdf_outline(source) -> list[dict]:
    """读取 PDF 书签，返回 ``[{title, level, page}]``，页码 1-based。

    文档没有书签、句柄打不开、大纲无法解析时统一返回空列表，
    调用方一律按"不采用书签"处理。接受路径或 ``BytesIO``；后者读完
    会恢复原游标，方便同一份字节流被多次解析。
    """
    stream = source if isinstance(source, BytesIO) else None
    saved_pos = stream.tell() if stream is not None else None
    doc = None
    try:
        handle = str(source) if isinstance(source, Path) else source
        doc = pdfium.PdfDocument(handle)
        entries: list[dict] = []
        for item in doc.get_toc():
            # pypdfium2 新旧版本的书签对象字段不同，两种形态都要兼容。
            if hasattr(item, "get_dest"):
                dest = item.get_dest()
                page_index = dest.get_index() if dest else None
                title = item.get_title()
            else:
                page_index, title = item.page_index, item.title
            if page_index is None:
                continue
            title = (title or "").strip()
            if not title:
                continue
            entries.append(
                {"title": title, "level": item.level + 1, "page": page_index + 1}
            )
        return entries
    except (pdfium.PdfiumError, OSError, ValueError, TypeError):
        return []
    finally:
        if doc is not None:
            doc.close()
        if stream is not None and saved_pos is not None:
            stream.seek(saved_pos)


def validate_outline(entries: list[dict], page_count: int) -> list[dict]:
    """清洗书签条目并重新压平层级。

    两条淘汰规则：页码必须落在文档范围内；页码不得相对前一条回退
    （书签是顺序结构，回退说明文档或解析出了问题）。淘汰后可能出现
    层级跳空（父节点被删、子节点还在），因此层级按"存活祖先栈的深度"
    重新计算，而不是沿用原始 level。
    """
    kept: list[dict] = []
    last_page = 0
    for entry in entries:
        page = entry.get("page")
        if not isinstance(page, int) or not 1 <= page <= page_count:
            continue
        if page < last_page:
            continue
        kept.append({"title": entry["title"], "level": int(entry["level"]), "page": page})
        last_page = page

    result: list[dict] = []
    ancestors: list[int] = []
    for entry in kept:
        while ancestors and ancestors[-1] >= entry["level"]:
            ancestors.pop()
        ancestors.append(entry["level"])
        result.append(
            {"title": entry["title"], "level": len(ancestors), "page": entry["page"]}
        )
    return result


def _flatten(nodes: list[dict]) -> list[dict]:
    """先序展开整棵树，供结束页与编号按阅读顺序计算。"""
    flat: list[dict] = []
    stack = list(reversed(nodes))
    while stack:
        node = stack.pop()
        flat.append(node)
        children = node.get("nodes") or []
        stack.extend(reversed(children))
    return flat


def build_outline_tree(entries: list[dict], page_count: int) -> list[dict]:
    """把校验过的线性书签嵌套成章节树。

    输出节点字段：``title``、``node_id``、``start_index``、``end_index``、
    ``nodes``（子节点为空时该键会被删除）。页码保持 1-based，由调用方
    统一换算成 0-based。
    """
    roots: list[dict] = []
    stack: list[dict] = []
    for entry in entries:
        node = {
            "title": entry["title"],
            "node_id": "",
            "start_index": entry["page"],
            "end_index": entry["page"],
            "nodes": [],
        }
        # level 更深表示子节点；回到同级或更浅时先弹出到正确的父级。
        while len(stack) >= entry["level"]:
            stack.pop()
        if stack:
            stack[-1]["nodes"].append(node)
        else:
            roots.append(node)
        stack.append(node)

    flat = _flatten(roots)
    for index, node in enumerate(flat):
        # 结束页取下一节的起始页（共享边界页）；最后一节到文档末尾。
        boundary = flat[index + 1]["start_index"] if index + 1 < len(flat) else page_count
        node["end_index"] = max(node["start_index"], boundary)

    def promote_end(nodes: list[dict]) -> int:
        deepest_end = 0
        for node in nodes:
            children = node.get("nodes")
            if children:
                child_end = promote_end(children)
                node["end_index"] = max(node["end_index"], child_end)
            deepest_end = max(deepest_end, node["end_index"])
        return deepest_end

    promote_end(roots)

    for index, node in enumerate(flat):
        node["node_id"] = f"{index:04d}"
        if not node.get("nodes"):
            node.pop("nodes", None)
    return roots


__all__ = [
    "build_outline_tree",
    "is_roman",
    "normalize_title",
    "read_pdf_outline",
    "roman_to_int",
    "title_similarity",
    "validate_outline",
]
