"""EKA（Enterprise-Knowledge-Agent）后端适配器。

EKA 是一条独立的企业知识问答服务，问知识链路走 ``POST /api/chat/stream``
（SSE）。本模块把它的 SSE 事件翻译成网关通用的 ``AgentEvent``。

**关键约定**：EKA 的 ``delta`` 事件**就是答案正文**（不像 nanzi 把「过程叙述」
与「最终答案」分成两种事件），因此这里**不产出** ``kind="answer"`` 事件——
网关的编排层会用累积的 ``narration`` 作为最终答案。产出 ``answer`` 事件反而会
覆盖掉已累积的正文。

EKA 的引用角标约定是 ``[ID:n]``，与网关 ``core/citation.py`` 的归并规则一致，
引用证据面板可以直接复用。
"""
from __future__ import annotations

from typing import Any

from core.agent import AgentEvent, Citation


def translate_event(event: dict[str, Any]) -> list[AgentEvent]:
    """EKA 的 SSE 事件 → 网关通用事件。"""
    etype = event.get("type")

    if etype == "delta":
        # 答案正文增量
        text = event.get("content") or ""
        return [AgentEvent(kind="narration", text=text)] if text else []

    if etype == "citations":
        return [
            AgentEvent(
                kind="citation",
                citations=[
                    Citation.from_dict(item)
                    for item in (event.get("citations") or [])
                    if isinstance(item, dict)
                ],
            )
        ]

    if etype == "reasoning_content":
        # 模型的思考文本增量——不进入答案正文
        text = event.get("content") or ""
        return [AgentEvent(kind="reasoning", text=text)] if text else []

    if etype in ("thinking", "done"):
        # 状态帧：thinking 是「模型仍在思考」，done 带 turn_id（轮次标识）
        return [AgentEvent(kind="status", payload=event)]

    if etype in ("retrieval", "intent"):
        # retrieval 里带 conversation_id（多轮上下文靠它），intent 是意图分流结果
        return [AgentEvent(kind="meta", payload=event)]

    if etype == "error":
        return [
            AgentEvent(
                kind="error",
                text=str(event.get("message") or ""),
                payload={"stage": event.get("stage")},
            )
        ]

    # keepalive 与未知事件一律忽略
    return []
