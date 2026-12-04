"""引用证据的格式化规则（渠道无关）。

只做「数据 → 可展示文本」的转换，不关心最终渲染成什么：
- 把答案里的 ``[ID:1][ID:2]`` 归并为 ``(ID:1, ID:2)``
- 把编号映射成「《文档名》第X页」这样的来源标注
- 原文净化（去 HTML 标签、去链接目标）与截断

渲染层（卡片、弹层、网页…）由各渠道自己实现。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

from core.agent import Citation

# 答案正文里的引用角标
ID_PATTERN = re.compile(r"\[ID:(\d+)\]")

# 连续的角标组（如 [ID:1][ID:2]），归并为 (ID:1, ID:2)
_MARKER_GROUP_RE = re.compile(r"(?:\[ID:\d+\])+")

# markdown 链接：[文字](url)。切片原文来自用户上传文档，属不可信输入，
# 直接渲染会变成可点击的外部跳转，因此只保留链接文字、丢弃跳转目标。
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")

# 省略标记（截断原文时追加）
ELLIPSIS = "…（原文已省略）"


def neutralize_links(text: str) -> str:
    """去掉 markdown 链接的跳转目标，只保留文字。"""
    return _MD_LINK_RE.sub(lambda match: match.group(1) or match.group(2), text)


def truncate(text: str, limit: int) -> str:
    """按字符上限截断，并显式标注省略。"""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n" + ELLIPSIS


def to_quote_block(text: str) -> str:
    """转成 markdown 引用块（每行加 ``>`` 前缀）。"""
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    return "\n".join(("> " + line).rstrip() for line in lines)


class CitationIndex:
    """``id → 切片`` 的索引，负责角标到来源的映射。"""

    def __init__(self, citations: Iterable[Citation] | None = None) -> None:
        self._by_id: dict[str, Citation] = {}
        for citation in citations or []:
            if citation.id:
                self._by_id[citation.id] = citation

    def __len__(self) -> int:
        return len(self._by_id)

    def __bool__(self) -> bool:
        return bool(self._by_id)

    @classmethod
    def from_dicts(cls, items: Iterable[dict[str, Any]] | None) -> "CitationIndex":
        return cls(Citation.from_dict(item) for item in items or [])

    def get(self, citation_id: str) -> Citation | None:
        return self._by_id.get(str(citation_id).strip())

    def referenced_ids(self, text: str) -> list[str]:
        """按出现顺序返回答案正文里引用到的 id（去重）。"""
        seen: list[str] = []
        for match in ID_PATTERN.finditer(text or ""):
            citation_id = match.group(1)
            if citation_id not in seen:
                seen.append(citation_id)
        return seen

    def source_label(self, citation_id: str) -> str:
        """人类可读的来源标注；切片不存在时返回空串。"""
        citation = self.get(citation_id)
        return citation.source_label if citation else ""

    def annotate(self, text: str) -> str:
        """把 ``[ID:N]`` 归并为编号引用形式 ``(ID:N, ID:M)``。

        正文只保留编号（紧凑、可追溯），编号到「文档名 + 页码」的映射放在
        引用证据区里展开，避免正文被文件名撑长。

        **索引非空时，匹配不到切片的角标会被移除**——那是指向不存在证据的
        幻觉角标，留着会让读者点不开、也会让证据区对不上。平台侧
        ``filter_invalid_citation_markers`` 做的是同一件事。
        索引为空（后端本次没返回引用元数据）时不做校验，只做归并。
        """
        strict = bool(self._by_id)

        def _replace(match: re.Match) -> str:
            ids: list[str] = []
            for citation_id in ID_PATTERN.findall(match.group(0)):
                if strict and citation_id not in self._by_id:
                    continue
                if citation_id not in ids:
                    ids.append(citation_id)
            if not ids:
                return ""
            return "(" + ", ".join(f"ID:{citation_id}" for citation_id in ids) + ")"

        return _MARKER_GROUP_RE.sub(_replace, text or "")

    def referenced_citations(self, text: str) -> list[Citation]:
        """答案正文引用到、且索引中确实存在的切片（按引用出现顺序）。"""
        citations = []
        for citation_id in self.referenced_ids(text):
            citation = self.get(citation_id)
            if citation:
                citations.append(citation)
        return citations

    def to_source_map(self) -> dict[str, str]:
        """编号 → 来源标注，供需要自行渲染的渠道使用。"""
        return {citation_id: self.source_label(citation_id) for citation_id in self._by_id}

    def all(self) -> list[Citation]:
        """索引里的全部切片（按编号序），供兜底展示使用。"""
        return [self._by_id[key] for key in sorted(self._by_id, key=lambda k: int(k) if k.isdigit() else 0)]


def excerpt(
    citation: Citation,
    *,
    sanitize: Any,
    max_chars: int = 400,
) -> str:
    """切片的展示用原文：净化 → 去链接 → 截断 → 引用块。"""
    cleaned = sanitize(citation.content or "")
    cleaned = neutralize_links(cleaned)
    cleaned = truncate(cleaned, max_chars)
    return to_quote_block(cleaned)


def source_heading(citation: Citation) -> str:
    """「- **ID:1** - 《jd-policy.pdf》第24页」形式的条目标题。"""
    label = citation.source_label or "来源未知"
    return f"- **ID:{citation.id}** - {label}"


def count_references(text: str) -> int:
    """答案正文里引用到的不同编号数量（用于面板标题的「共N处」）。"""
    return len({match.group(1) for match in ID_PATTERN.finditer(text or "")})


def sanitize_html_text(text: str) -> str:
    """把 HTML 片段拍平成纯文本（通用实现，渠道可覆盖）。

    飞书卡片不解析 HTML、也不支持 markdown 表格语法，因此表格会被转成
    「单元格 ｜ 单元格」的分隔行。浏览器端有 DOMPurify，一般不走这里。
    """
    from html.parser import HTMLParser

    class _Flattener(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.chunks: list[str] = []
            self.tables: dict[int, list[list[str]]] = {}
            self._table_index = -1
            self._table: list[list[str]] | None = None
            self._row: list[str] | None = None
            self._cell: list[str] | None = None
            self._skip = 0

        def handle_starttag(self, tag: str, attrs: Any) -> None:
            if tag in ("script", "style"):
                self._skip += 1
                return
            if self._skip:
                return
            if tag == "table":
                self._table_index += 1
                self._table = []
                self.tables[self._table_index] = self._table
                self.chunks.append(f"\n__TABLE_{self._table_index}__\n")
            elif tag == "tr" and self._table is not None:
                self._row = []
            elif tag in ("td", "th") and self._row is not None:
                self._cell = []
            elif tag == "br":
                self.chunks.append("\n")
            elif tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "caption"):
                self.chunks.append("\n")

        def handle_endtag(self, tag: str) -> None:
            if tag in ("script", "style"):
                self._skip = max(0, self._skip - 1)
                return
            if self._skip:
                return
            if tag == "table":
                self._table = None
            elif tag == "tr" and self._row is not None and self._table is not None:
                self._table.append(self._row)
                self._row = None
            elif tag in ("td", "th") and self._cell is not None and self._row is not None:
                self._row.append(" ".join("".join(self._cell).split()))
                self._cell = None

        def handle_data(self, data: str) -> None:
            if self._skip:
                return
            if self._cell is not None:
                self._cell.append(data)
            else:
                self.chunks.append(data)

        def result(self) -> str:
            text = "".join(self.chunks)
            for index, rows in self.tables.items():
                placeholder = f"__TABLE_{index}__"
                if placeholder in text:
                    text = text.replace(placeholder, _table_to_text(rows))
            return text

    def _table_to_text(rows: list[list[str]]) -> str:
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        lines = []
        for index, row in enumerate(rows):
            cells = list(row) + [""] * (width - len(row))
            lines.append(" ｜ ".join(cells))
            if index == 0:
                lines.append("―" * (width * 4))
        return "\n".join(lines)

    cleaned = (text or "").replace("&nbsp;", " ")
    if "<" in cleaned and ">" in cleaned:
        parser = _Flattener()
        try:
            parser.feed(cleaned)
            parser.close()
            cleaned = parser.result()
        except Exception:  # noqa: BLE001 - 解析失败就原样返回
            pass
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()
