"""引用元数据采集与引用证据渲染。

数据来源：nanzi v1 chat 的 SSE ``citation`` 事件。载荷形如::

    {"type": "citation", "tool_call_id": "...", "data": [
        {"id": "11", "doc_name": "jd-policy.pdf", "content": "5. 婚假\\n5.1 ...",
         "page_no": 24, "positions": [[25, 63, 494, 258, 262], ...],
         "chunk_id": "1e67a64f50ce8ef2", "doc_id": "a16f6b1b...", "similarity": 0.47}
    ]}

映射规则（实测确认）：``data[]`` 元素的 ``id`` 字段与答案正文里的 ``[ID:N]``
**精确对应**，且**不是数组下标**——检索条数会随轮次变化，下标不可靠。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# 答案正文里的引用角标
ID_PATTERN = re.compile(r"\[ID:(\d+)\]")

# 连续的角标组（如 [ID:1][ID:2]），归并为 (ID:1, ID:2)
_MARKER_GROUP_RE = re.compile(r"(?:\[ID:\d+\])+")

# 省略标记（截断原文时追加）
ELLIPSIS = "…（原文已省略）"


class CitationIndex:
    """``id → 切片`` 的索引，负责角标到来源的映射。"""

    def __init__(self, chunks: Iterable[dict[str, Any]] | None = None) -> None:
        self._by_id: dict[str, dict[str, Any]] = {}
        for chunk in chunks or []:
            if not isinstance(chunk, dict):
                continue
            chunk_id = str(chunk.get("id", "")).strip()
            if chunk_id:
                self._by_id[chunk_id] = chunk

    def __len__(self) -> int:
        return len(self._by_id)

    def __bool__(self) -> bool:
        return bool(self._by_id)

    def get(self, chunk_id: str) -> dict[str, Any] | None:
        return self._by_id.get(str(chunk_id).strip())

    def referenced_ids(self, text: str) -> list[str]:
        """按出现顺序返回答案正文里引用到的 id（去重）。"""
        seen: list[str] = []
        for match in ID_PATTERN.finditer(text or ""):
            chunk_id = match.group(1)
            if chunk_id not in seen:
                seen.append(chunk_id)
        return seen

    def source_label(self, chunk_id: str) -> str:
        """人类可读的来源标注；切片不存在时返回空串。"""
        chunk = self.get(chunk_id)
        if not chunk:
            return ""
        doc_name = str(chunk.get("doc_name") or "").strip()
        page = chunk.get("page_no")
        has_page = isinstance(page, int) and not isinstance(page, bool)
        if doc_name and has_page:
            return f"《{doc_name}》第{page}页"
        if doc_name:
            return f"《{doc_name}》"
        if has_page:
            return f"第{page}页"
        return ""

    def annotate(self, text: str) -> str:
        """把 ``[ID:N]`` 归并为编号引用形式 ``(ID:N, ID:M)``。

        正文只保留编号（紧凑、可追溯），编号到「文档名 + 页码」的映射放在
        引用证据区里展开，避免正文被文件名撑长。
        """

        def _replace(match: re.Match) -> str:
            ids = ID_PATTERN.findall(match.group(0))
            seen: list[str] = []
            for chunk_id in ids:
                if chunk_id not in seen:
                    seen.append(chunk_id)
            return "(" + ", ".join(f"ID:{chunk_id}" for chunk_id in seen) + ")"

        return _MARKER_GROUP_RE.sub(_replace, text or "")

    def referenced_chunks(self, text: str) -> list[dict[str, Any]]:
        """答案正文引用到、且索引中确实存在的切片（按引用出现顺序）。"""
        chunks = []
        for chunk_id in self.referenced_ids(text):
            chunk = self.get(chunk_id)
            if chunk:
                chunks.append(chunk)
        return chunks


# markdown 链接：[文字](url)。切片原文来自用户上传文档，属不可信输入，
# 直接渲染会变成可点击的外部跳转，因此只保留链接文字、丢弃跳转目标。
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")


def neutralize_links(text: str) -> str:
    """去掉 markdown 链接的跳转目标，只保留文字。"""
    return _MD_LINK_RE.sub(lambda match: match.group(1) or match.group(2), text)


def _truncate(text: str, limit: int) -> str:
    """按字符上限截断，并显式标注省略。"""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n" + ELLIPSIS


def _to_quote_block(text: str) -> str:
    """转成飞书 markdown 的引用块（每行加 ``>`` 前缀）。"""
    lines = [line for line in (text or "").splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    return "\n".join(("> " + line).rstrip() for line in lines)


def build_evidence_panel(
    index: CitationIndex,
    answer_text: str,
    *,
    sanitize: Any,
    max_chars_per_chunk: int = 400,
    title_template: str = "📄 查看引用原文片段 (共{n}处)",
) -> dict[str, Any] | None:
    """构造飞书卡片的折叠面板元素；无可展示证据时返回 None。

    ``sanitize`` 是把切片原文转成飞书可渲染纯文本的函数（复用中转服务既有的
    HTML 清洗逻辑），确保原文中的标签与链接不会变成可点击的外部跳转。
    """
    chunks = index.referenced_chunks(answer_text)
    if not chunks:
        return None

    elements: list[dict[str, Any]] = []
    for chunk in chunks:
        raw = str(chunk.get("content") or "").strip()
        if not raw:
            continue
        cleaned = sanitize(raw)
        cleaned = neutralize_links(cleaned)
        cleaned = _truncate(cleaned, max_chars_per_chunk)
        quote = _to_quote_block(cleaned)
        if not quote:
            continue
        doc_name = str(chunk.get("doc_name") or "未知文档").strip()
        page = chunk.get("page_no")
        chunk_id = str(chunk.get("id", "")).strip()
        if isinstance(page, int) and not isinstance(page, bool):
            source = f"《{doc_name}》第{page}页"
        else:
            source = f"《{doc_name}》"
        # 与正文里的 (ID:N) 对应：编号 - 来源 - 原文
        elements.append(
            {
                "tag": "markdown",
                "content": f"- **ID:{chunk_id}** - {source}\n{quote}",
            }
        )

    if not elements:
        return None

    return {
        "tag": "collapsible_panel",
        "expanded": False,
        # 注意：飞书不接受 border.is_outer_border 字段，带上会报
        # 200621 parse card json err，这里刻意不下发。
        "header": {
            "title": {"tag": "plain_text", "content": title_template.format(n=len(elements))},
            "background_color": "grey",
            "padding": "8px 8px 8px 8px",
            "position": "top",
        },
        "elements": elements,
    }


def strip_evidence_panel(card: dict[str, Any]) -> None:
    """从已渲染的卡片里移除折叠面板（体积超限时降级用）。"""
    body = card.get("body")
    if not isinstance(body, dict):
        return
    elements = body.get("elements")
    if not isinstance(elements, list):
        return
    body["elements"] = [
        element
        for element in elements
        if not (isinstance(element, dict) and element.get("tag") == "collapsible_panel")
    ]
