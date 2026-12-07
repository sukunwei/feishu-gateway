"""飞书卡片组装。

把「答案 + 引用证据 + mermaid 图片」渲染成飞书卡片 JSON。

飞书卡片 JSON 2.0 的几处实测约束（踩过的坑）：
- ``collapsible_panel`` 可用，但 ``border.is_outer_border`` 字段不被接受
- ``img`` 组件只接受 ``img_key`` / ``alt`` / ``title`` / ``preview``：
  带 ``size`` 报 ``img size is not allowed``，带 ``scale_type`` 报
  ``invalid scale_type``
- 卡片 ``content`` 硬上限 30KB，超限整条消息发送失败
"""
from __future__ import annotations

import copy
import json
import logging
import os
from typing import Any

from core.citation import CitationIndex, excerpt, source_heading
from core.mermaid import split_parts
from core.tables import split_text_and_tables

logger = logging.getLogger(__name__)

# 答案占位符的哨兵：先填进模板，再被渲染好的元素序列替换掉
_ANSWER_MARK = "\x00ANSWER\x00"

# 内置默认卡片模板。占位符语义：
#   {{content}}  —— 答案正文（归并编号后的）
#   {{question}} —— 提问
#
# 标题放在 body 里用 markdown 三级标题，而不是飞书 header：
# header 的 title 字号由客户端固定（偏大），无法调小；body 的 markdown
# 标题层级可控，视觉上更紧凑。header 仍保留蓝色标题栏（template=blue），
# 栏内写短标题，正文里的三级标题才是主标题。
#
# 需要自定义时，把自己的模板 JSON 放到工程里，用环境变量
# ``FEISHU_CARD_RAW_JSON_FILE`` 指向它即可覆盖本模板。
DEFAULT_TEMPLATE: dict[str, Any] = {
    "schema": "2.0",
    "config": {
        "update_multi": True,
        # text_size 控制正文默认字号；pc/mobile 必须是字符串（写成对象会被拒）
        "style": {
            "text_size": {
                "normal": {"default": "normal", "pc": "normal", "mobile": "heading"}
            }
        },
    },
    "header": {
        "title": {"tag": "plain_text", "content": "HR Desk"},
        "template": "blue",
        "padding": "10px 8px 10px 8px",
    },
    "body": {
        "direction": "vertical",
        "padding": "12px 12px 12px 12px",
        "elements": [
            {
                "tag": "markdown",
                "content": "### 📚 知識庫問答\n\n> {{question}}\n\n{{content}}",
                "text_align": "left",
                "text_size": "normal",
                "margin": "0px 0px 0px 0px",
            }
        ],
    },
}


def build_image_element(image_key: str, title: str = "流程图") -> dict[str, Any]:
    """飞书卡片的图片组件。"""
    return {
        "tag": "img",
        "img_key": image_key,
        "alt": {"tag": "plain_text", "content": title},
        "title": {"tag": "plain_text", "content": title},
        "preview": False,
    }


def build_table_component(table: Any, *, page_size: int = 10) -> dict[str, Any]:
    """把表格转成飞书卡片的原生 ``table`` 组件。

    飞书卡片的 markdown 组件**不解析 markdown 表格语法**，原样发会显示成一堆
    ``|`` 管道符；而 ``table`` 组件能真正渲染成表格。

    实测约束：``rows`` 里的每个 key 必须对应 ``columns[].name``；
    ``columns[].name`` 只能是英文标识符（中文表头放 ``display_name``）。
    """
    header = list(table.header or [])
    rows = list(table.rows or [])
    width = table.column_count or 1
    if width == 0:
        return {}

    columns = []
    for index in range(width):
        display = header[index] if index < len(header) else f"列{index + 1}"
        columns.append(
            {
                "name": f"col{index}",
                "display_name": display or f"列{index + 1}",
                "data_type": "text",
                "width": "auto",
            }
        )

    payload_rows = []
    for row in rows:
        item: dict[str, Any] = {}
        for index in range(width):
            cell = row[index] if index < len(row) else ""
            item[f"col{index}"] = str(cell)
        payload_rows.append(item)

    return {
        "tag": "table",
        "page_size": max(1, min(page_size, len(payload_rows) or 1)),
        "row_height": "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "text_color": "default",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": payload_rows,
    }


def build_evidence_panel(
    index: CitationIndex,
    answer_text: str,
    *,
    sanitize: Any,
    max_chars_per_chunk: int = 400,
    title_template: str = "📄 查看引用原文片段 (共{n}处)",
    fallback_title: str = "📄 本次检索命中的片段 (共{n}条)",
) -> dict[str, Any] | None:
    """构造折叠面板；无可展示证据时返回 None。

    面板条目格式：``- **ID:1** - 《文档名》第24页`` + 原文引用块，与正文里的
    ``(ID:1)`` 一一对应。

    **兜底**：当答案里的角标一个都对不上索引时（模型产生了幻觉角标——平台侧
    只在知识库意图路径上过滤无效角标，助手路径不滤），退而展示本次检索真实
    命中的片段，标题也相应改成「本次检索命中的片段」。宁可给一份不精确但
    真实的证据，也不要让整个面板消失。
    """
    citations = index.referenced_citations(answer_text)
    fallback = False
    if not citations and len(index):
        citations = list(index.all())[:5]
        fallback = True
    if not citations:
        return None

    elements: list[dict[str, Any]] = []
    for citation in citations:
        if not citation.content.strip():
            continue
        quote = excerpt(citation, sanitize=sanitize, max_chars=max_chars_per_chunk)
        if not quote:
            continue
        elements.append(
            {
                "tag": "markdown",
                "content": f"{source_heading(citation)}\n{quote}",
            }
        )
    if not elements:
        return None

    template = fallback_title if fallback else title_template
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        # 注意：飞书不接受 border.is_outer_border 字段，带上会报 200621，
        # 这里刻意不下发。
        "header": {
            "title": {"tag": "plain_text", "content": template.format(n=len(elements))},
            "background_color": "grey",
            "padding": "8px 8px 8px 8px",
            "position": "top",
        },
        "elements": elements,
    }


#: 思考过程文本的截断上限（卡片 30KB 硬上限，超了要降级）
THINKING_MAX_CHARS = 2000


def build_thinking_panel(
    text: str,
    *,
    max_chars: int = THINKING_MAX_CHARS,
    title: str = "🤔 思考过程",
) -> dict[str, Any] | None:
    """构造「思考过程」折叠面板；无内容时返回 None。

    思考文本可能很长（模型的推理过程），而卡片有 30KB 硬上限——超了会
    让整条消息发不出去，所以这里先截断。
    """
    body = (text or "").strip()
    if not body:
        return None
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n…（已截断）"
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "background_color": "grey",
            "padding": "8px 8px 8px 8px",
            "position": "top",
        },
        "elements": [{"tag": "markdown", "content": body}],
    }


def strip_panels(card: dict[str, Any], *panels: dict[str, Any] | None) -> None:
    """按对象身份精确摘除指定的面板（不影响其它折叠面板）。

    卡片里可能有多个折叠面板（引用证据、思考过程）。按 ``tag`` 摘会把
    思考面板一起摘掉，所以这里按**对象身份**摘——只有传进来的那个被移除。
    """
    body = card.get("body")
    if not isinstance(body, dict):
        return
    elements = body.get("elements")
    if not isinstance(elements, list):
        return
    targets = {id(panel) for panel in panels if panel is not None}
    if not targets:
        return
    body["elements"] = [element for element in elements if id(element) not in targets]


class FeishuCardRenderer:
    """把答案渲染成飞书卡片 JSON。"""

    def __init__(
        self,
        template_path: str = "",
        *,
        card_var_answer: str = "content",
        card_var_question: str = "question",
        evidence_enabled: bool = True,
        max_chars_per_chunk: int = 400,
        max_bytes: int = 30 * 1024,
        sanitize: Any = None,
    ) -> None:
        self.template_path = template_path
        self.card_var_answer = card_var_answer
        self.card_var_question = card_var_question
        self.evidence_enabled = evidence_enabled
        self.max_chars_per_chunk = max_chars_per_chunk
        self.max_bytes = max_bytes
        self.sanitize = sanitize or (lambda text: text)
        self._template: dict[str, Any] | None = None

    # ---------------------------------------------------------------- 模板

    def template(self) -> dict[str, Any]:
        """取卡片模板；未指定外部模板时用内置默认模板。"""
        if self._template is None:
            if not self.template_path:
                self._template = copy.deepcopy(DEFAULT_TEMPLATE)
            else:
                path = self.template_path
                if not os.path.isabs(path):
                    path = os.path.join(
                        os.path.dirname(
                            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                        ),
                        path,
                    )
                with open(path, "r", encoding="utf-8") as fh:
                    self._template = json.load(fh)
        return self._template

    # ---------------------------------------------------------------- 渲染

    def render(
        self,
        *,
        answer: str,
        question: str,
        citations: CitationIndex | None = None,
        mermaid_images: list[str] | None = None,
        thinking_text: str | None = None,
    ) -> str:
        """渲染卡片 content JSON。

        答案会被拆成「文本段 / 表格 / mermaid 图」序列，分别渲染成
        markdown、``table``、``img`` 元素——飞书卡片的 markdown 组件不解析
        markdown 表格语法，原样发会显示成一堆 ``|``。

        面板顺序：答案正文 → 引用证据 → 思考过程。
        """
        card = copy.deepcopy(self.template())

        # 角标归并不依赖索引内容：即使 citation 事件缺失（平台偶发），
        # 正文里的 [ID:n] 也应统一成 (ID:n)，只是没有对应的证据条目。
        # 注意：**证据面板必须用归并前的原文定位切片**——归并后是 (ID:n)，
        # 再也匹配不到 [ID:n]，面板会整个消失。
        original_answer = answer
        answer_text = answer
        if self.evidence_enabled:
            answer_text = (citations or CitationIndex()).annotate(answer_text)

        segments = self._split_answer(answer_text)
        elements = self._build_elements(segments, mermaid_images or [])

        self._fill(card, {self.card_var_question: question, self.card_var_answer: _ANSWER_MARK})
        self._replace_answer_element(card, elements)

        evidence_panel = None
        if citations and self.evidence_enabled:
            evidence_panel = build_evidence_panel(
                citations,
                original_answer,
                sanitize=self.sanitize,
                max_chars_per_chunk=self.max_chars_per_chunk,
            )
            if evidence_panel is not None:
                self._append_element(card, evidence_panel)

        thinking_panel = None
        if thinking_text:
            thinking_panel = build_thinking_panel(thinking_text)
            if thinking_panel is not None:
                self._append_element(card, thinking_panel)

        rendered = json.dumps(card, ensure_ascii=False)
        if len(rendered.encode("utf-8")) > self.max_bytes and thinking_panel is not None:
            # 先摘「思考过程」——它是最不重要的可选项
            strip_panels(card, thinking_panel)
            rendered = json.dumps(card, ensure_ascii=False)
        if len(rendered.encode("utf-8")) > self.max_bytes and evidence_panel is not None:
            # 还超：再摘引用证据区（答案与编号引用必须保留）
            strip_panels(card, evidence_panel)
            rendered = json.dumps(card, ensure_ascii=False)
            logger.warning("卡片超过 %d 字节，引用证据区已降级移除", self.max_bytes)
        return rendered

    @staticmethod
    def _append_element(card: dict[str, Any], element: dict[str, Any]) -> None:
        """往卡片正文末尾追加一个元素。"""
        body = card.get("body")
        if not isinstance(body, dict):
            return
        elements = body.get("elements")
        if not isinstance(elements, list):
            elements = body["elements"] = []
        elements.append(element)

    # ---------------------------------------------------------------- 分段

    def _split_answer(self, text: str) -> list[tuple[str, Any]]:
        """把答案拆成 text / table / mermaid 段。

        顺序：先按 mermaid 代码块切，再在文本段里抽表格——表格必须**先于**
        HTML 清洗被提取，否则 ``<table>`` 会被拍平成文本行。
        """
        segments: list[tuple[str, Any]] = []
        for kind, payload in split_parts(text):
            if kind == "mermaid":
                segments.append(("mermaid", payload))
                continue
            for part_kind, part in split_text_and_tables(payload):
                if part_kind == "table":
                    segments.append(("table", part))
                elif part.strip():
                    segments.append(("text", self.sanitize(part)))
        return segments

    def _build_elements(
        self, segments: list[tuple[str, Any]], mermaid_images: list[str]
    ) -> list[dict[str, Any]]:
        """把分段渲染成飞书卡片元素序列。"""
        elements: list[dict[str, Any]] = []
        image_index = 0
        for kind, payload in segments:
            if kind == "text":
                elements.append(
                    {
                        "tag": "markdown",
                        "content": payload,
                        "text_align": "left",
                        "text_size": "normal",
                        "margin": "0px 0px 0px 0px",
                    }
                )
            elif kind == "table":
                component = build_table_component(payload)
                if component:
                    elements.append(component)
            elif kind == "mermaid":
                image_key = ""
                if image_index < len(mermaid_images):
                    image_key = mermaid_images[image_index]
                image_index += 1
                if image_key:
                    elements.append(build_image_element(image_key))
                else:
                    # 渲染失败：降级展示代码块，保留内容
                    elements.append(
                        {"tag": "markdown", "content": f"```mermaid\n{payload}\n```"}
                    )
        return elements

    def _replace_answer_element(
        self, card: dict[str, Any], elements: list[dict[str, Any]]
    ) -> None:
        """把承载答案的那个元素替换成渲染好的元素序列。"""
        body = card.get("body")
        if not isinstance(body, dict):
            return
        body_elements = body.get("elements")
        if not isinstance(body_elements, list):
            body_elements = body["elements"] = []
        for index, element in enumerate(body_elements):
            if isinstance(element, dict) and _ANSWER_MARK in str(
                element.get("content") or ""
            ):
                body_elements[index : index + 1] = elements
                return
        # 模板里没有答案占位符 → 追加到正文末尾
        body_elements.extend(elements)

    # ---------------------------------------------------------------- 内部

    def _fill(self, card: dict[str, Any], variables: dict[str, str]) -> None:
        """把变量填进模板：有占位符就精确替换，否则按语义智能插入。"""
        if self._contains(card, self.card_var_answer) or self._contains(
            card, self.card_var_question
        ):
            self._replace(card, variables)
        else:
            self._smart_insert(card, variables)

    @staticmethod
    def _iter_strings(node: Any):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for value in node.values():
                yield from FeishuCardRenderer._iter_strings(value)
        elif isinstance(node, list):
            for item in node:
                yield from FeishuCardRenderer._iter_strings(item)

    @staticmethod
    def _contains(card: dict[str, Any], name: str) -> bool:
        import re

        pattern = re.compile(
            r"\{\{\s*" + re.escape(name) + r"\s*\}\}|\$\{\s*" + re.escape(name) + r"\s*\}"
        )
        return any(pattern.search(text) for text in FeishuCardRenderer._iter_strings(card))

    @staticmethod
    def _replace(card: dict[str, Any], variables: dict[str, str]) -> None:
        import re

        pattern = re.compile(
            r"\{\{\s*([A-Za-z_][\w]*)\s*\}\}|\$\{\s*([A-Za-z_][\w]*)\s*\}"
        )

        def _sub(match: re.Match) -> str:
            key = match.group(1) or match.group(2)
            return str(variables.get(key, match.group(0)))

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "content" and isinstance(value, str):
                        node[key] = pattern.sub(_sub, value)
                    else:
                        _walk(value)
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    if isinstance(item, str):
                        node[index] = pattern.sub(_sub, item)
                    else:
                        _walk(item)

        _walk(card)

    def _smart_insert(self, card: dict[str, Any], variables: dict[str, str]) -> None:
        """模板里没有占位符时：问题填 header.subtitle，答案插到免责/引用提示块之前。"""
        import re

        anchor = re.compile(
            r"AI\s*生成|僅供參考|仅供参考|以上內容由|以上内容由|本文由|本內容由|内容由\s*AI"
        )
        question = variables.get(self.card_var_question, "")
        answer = variables.get(self.card_var_answer, "")

        header = card.setdefault("header", {})
        subtitle = header.get("subtitle")
        if isinstance(subtitle, dict) and not (subtitle.get("content") or "").strip():
            subtitle["content"] = question
        elif not isinstance(subtitle, dict):
            header["subtitle"] = {"tag": "plain_text", "content": question}

        body = card.get("body")
        if not isinstance(body, dict):
            body = card["body"] = {}
        elements = body.get("elements")
        if not isinstance(elements, list):
            elements = body["elements"] = []

        answer_element = {
            "tag": "markdown",
            "content": f"**問：** {question}\n\n{answer}",
            "text_align": "left",
            "text_size": "normal",
            "margin": "8px 0px 0px 0px",
        }
        insert_at = None
        for index, element in enumerate(elements):
            text = " ".join(self._iter_strings(element))
            if anchor.search(text):
                insert_at = index
                break
        if insert_at is None:
            elements.append(answer_element)
        else:
            elements.insert(insert_at, answer_element)
        body["elements"] = elements

    def _inject_images(
        self,
        card: dict[str, Any],
        answer_text: str,
        mermaid_images: list[str],
    ) -> None:
        """把答案里的 mermaid 代码块换成图片组件。"""
        body = card.get("body")
        if not isinstance(body, dict):
            return
        elements = body.get("elements")
        if not isinstance(elements, list) or not answer_text:
            return

        parts = split_parts(answer_text)
        if not any(kind == "mermaid" for kind, _ in parts):
            return

        target = None
        for element in elements:
            if isinstance(element, dict) and element.get("tag") == "markdown":
                content = str(element.get("content") or "")
                if content and (content in answer_text or answer_text in content):
                    target = element
                    break
        if target is None:
            return

        new_elements: list[Any] = []
        image_index = 0
        for kind, payload in parts:
            if kind == "text":
                new_elements.append({"tag": "markdown", "content": payload})
                continue
            image_key = ""
            if image_index < len(mermaid_images):
                image_key = mermaid_images[image_index]
            image_index += 1
            if image_key:
                new_elements.append(build_image_element(image_key))
            else:
                # 渲染失败：降级展示代码块，保留内容
                new_elements.append(
                    {"tag": "markdown", "content": f"```mermaid\n{payload}\n```"}
                )

        position = elements.index(target)
        body["elements"] = elements[:position] + new_elements + elements[position + 1 :]
