"""Markdown 标题抽取与成树。

把一份 Markdown 文本还原成章节树，用于无书签、无印刷目录页的文档：
ATX 标题（``#`` 到 ``######``）按层级建树，独立成行的加粗文本按一级标题
处理，代码块内部的行不参与识别。每个节点保留行号与自身段落文本，行号
再换算成页码由调用方完成。
"""

from __future__ import annotations

import re

_ATX_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_BOLD_LINE = re.compile(r"^\*\*(.+?)\*\*\s*$")
_CODE_FENCE = re.compile(r"^```")


def scan_headings(markdown: str) -> tuple[list[dict], list[str]]:
    """扫描标题行，返回 ``(标题列表, 原始行列表)``。

    标题项字段：``title``、``line_num``（1-based）、``level``。
    行列表原样返回，供下一步截取每个标题到下一个标题之间的正文。
    """
    lines = (markdown or "").split("\n")
    headings: list[dict] = []
    in_code = False

    for line_num, raw_line in enumerate(lines, 1):
        line = raw_line.strip()

        # 代码围栏成对出现；围栏内的 # 与 ** 都只是代码。
        if _CODE_FENCE.match(line):
            in_code = not in_code
            continue
        if not line or in_code:
            continue

        matched = _ATX_HEADING.match(line)
        if matched:
            headings.append(
                {
                    "title": matched.group(2).strip(),
                    "line_num": line_num,
                    "level": len(matched.group(1)),
                }
            )
            continue

        bold = _BOLD_LINE.match(line)
        if bold:
            title = bold.group(1).strip()
            if title:
                headings.append({"title": title, "line_num": line_num, "level": 1})

    return headings, lines


def attach_text(headings: list[dict], lines: list[str]) -> list[dict]:
    """为每个标题截取正文：从标题行到下一条标题的前一行。

    末条标题一直取到文档结尾。文本首尾空白会被去掉。
    """
    nodes = [
        {
            "title": item["title"],
            "line_num": item["line_num"],
            "level": item["level"],
        }
        for item in headings
    ]
    total = len(lines)
    for index, node in enumerate(nodes):
        start = max(0, node["line_num"] - 1)
        if index + 1 < len(nodes):
            end = max(start, nodes[index + 1]["line_num"] - 1)
        else:
            end = total
        node["text"] = "\n".join(lines[start:end]).strip()
    return nodes


def nest_headings(nodes: list[dict]) -> list[dict]:
    """按层级把线性标题嵌套成树。

    输出节点字段：``title``、``node_id``（4 位先序编号）、``text``、
    ``line_num``、``nodes``。
    """
    roots: list[dict] = []
    stack: list[tuple[dict, int]] = []

    for order, node in enumerate(nodes, 1):
        tree_node = {
            "title": node["title"],
            "node_id": f"{order:04d}",
            "text": node.get("text", ""),
            "line_num": node["line_num"],
            "nodes": [],
        }
        level = node["level"]
        while stack and stack[-1][1] >= level:
            stack.pop()
        if stack:
            stack[-1][0]["nodes"].append(tree_node)
        else:
            roots.append(tree_node)
        stack.append((tree_node, level))

    return roots


__all__ = ["attach_text", "nest_headings", "scan_headings"]
