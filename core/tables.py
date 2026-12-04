"""表格解析（渠道无关）。

答案里的表格有两种来源：

- **markdown 表格**——模型自己写的 ``| 列 | 列 |`` + ``| --- | --- |`` 分隔行
- **HTML ``<table>``**——RAGFlow 切片原文里带的（清洗 HTML 时会被拍平成文本）

两者统一解析成 :class:`Table`，由渠道渲染成各自的表格组件
（飞书卡片用 ``table`` 组件，浏览器用 markdown-it 原生表格）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal

# markdown 表格：连续以 | 开头的行
_MD_TABLE_RE = re.compile(r"(?:^[ \t]*\|[^\n]*\|[ \t]*\n?)+", re.M)
# markdown 分隔行：| --- | :--- | --- |
_MD_SEPARATOR_RE = re.compile(r"^[ \t]*\|[\s:|-]+\|[ \t]*$")
# HTML 表格
_HTML_TABLE_RE = re.compile(r"<table\b.*?</table>", re.S | re.I)


@dataclass
class Table:
    """一张表：表头 + 数据行。"""

    header: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)

    @property
    def column_count(self) -> int:
        return len(self.header) if self.header else max(
            (len(row) for row in self.rows), default=0
        )


def _split_md_row(line: str) -> list[str]:
    """把 ``| a | b |`` 拆成 ``["a", "b"]``。"""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _parse_md_table(block: str) -> Table | None:
    lines = [line.strip() for line in block.strip().splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    if not _MD_SEPARATOR_RE.match(lines[1]):
        return None
    header = _split_md_row(lines[0])
    rows = [_split_md_row(line) for line in lines[2:]]
    width = len(header)
    rows = [(row + [""] * width)[:width] for row in rows]
    return Table(header=header, rows=rows)


class _TableHtmlParser(HTMLParser):
    """把 ``<table>`` 抽成行列。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.header: list[str] = []
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._in_head = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []
            if tag == "th":
                self._in_head = True
        elif tag == "thead":
            self._in_head = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                if self._in_head and not self.header:
                    self.header = self._row
                else:
                    self.rows.append(self._row)
            self._row = None
        elif tag == "thead":
            self._in_head = False

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _parse_html_table(block: str) -> Table | None:
    parser = _TableHtmlParser()
    try:
        parser.feed(block)
        parser.close()
    except Exception:  # noqa: BLE001 - 解析失败就当没有表格
        return None
    if not parser.header and not parser.rows:
        return None
    width = len(parser.header) or max((len(row) for row in parser.rows), default=0)
    if width == 0:
        return None
    header = (parser.header + [""] * width)[:width]
    rows = [(row + [""] * width)[:width] for row in parser.rows]
    return Table(header=header, rows=rows)


def split_text_and_tables(
    text: str,
) -> list[tuple[Literal["text", "table"], Any]]:
    """把文本拆成「文本段 / 表格」序列，保持原顺序。

    >>> split_text_and_tables("前\\n\\n| a | b |\\n| --- | --- |\\n| 1 | 2 |\\n后")
    [('text', '前'), ('table', Table(header=['a','b'], rows=[['1','2']])), ('text', '后')]
    """
    if not text:
        return []

    spans: list[tuple[int, int, Table]] = []

    for match in _HTML_TABLE_RE.finditer(text):
        table = _parse_html_table(match.group(0))
        if table:
            spans.append((match.start(), match.end(), table))

    for match in _MD_TABLE_RE.finditer(text):
        if any(
            match.start() >= start and match.end() <= end for start, end, _ in spans
        ):
            continue
        table = _parse_md_table(match.group(0))
        if table:
            spans.append((match.start(), match.end(), table))

    if not spans:
        return [("text", text.strip())] if text.strip() else []

    spans.sort(key=lambda item: item[0])
    parts: list[tuple[Literal["text", "table"], Any]] = []
    cursor = 0
    for start, end, table in spans:
        if start > cursor:
            chunk = text[cursor:start].strip()
            if chunk:
                parts.append(("text", chunk))
        parts.append(("table", table))
        cursor = end
    tail = text[cursor:].strip()
    if tail:
        parts.append(("text", tail))
    return parts


def table_to_text(table: Table) -> str:
    """把表格拍平成「单元格 ｜ 单元格」文本（飞书之外的渠道兜底用）。"""
    if not table.header and not table.rows:
        return ""
    width = table.column_count
    lines = []
    for index, row in enumerate([table.header, *table.rows] if table.header else table.rows):
        cells = (list(row) + [""] * width)[:width]
        lines.append(" ｜ ".join(cells))
        if index == 0 and table.header:
            lines.append("―" * (width * 4))
    return "\n".join(lines)
