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

import json
import logging
from typing import Any, AsyncIterator

import httpx

from core.agent import AgentEvent, Citation

logger = logging.getLogger(__name__)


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


class EkaBackend:
    """EKA 后端适配器。"""

    name = "eka"

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 300.0,
        mode: str = "knowledge",
        knowledge_dataset_ids: list[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.mode = mode
        self.knowledge_dataset_ids = knowledge_dataset_ids or []
        # 测试用：注入 MockTransport 就不打真网络
        self.transport = transport

    def _timeout(self) -> httpx.Timeout:
        """分项超时。

        SSE 是长连接：生成一段答案可能跑几分钟，**不能**用统一的小超时，
        否则会在生成中途被切断。connect/write/pool 给固定的小值，read 取配置值。
        """
        return httpx.Timeout(
            connect=10.0, read=self.timeout, write=10.0, pool=10.0
        )

    def _body(self, question: str, conversation_id: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question, "mode": self.mode}
        if self.knowledge_dataset_ids:
            body["knowledge_dataset_ids"] = self.knowledge_dataset_ids
        if conversation_id:
            body["conversation_id"] = conversation_id
        return body

    async def stream(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """消费 EKA 的 SSE，翻译成通用事件流。"""
        url = f"{self.base_url}/api/chat/stream"
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout(), transport=self.transport
            ) as client:
                async with client.stream(
                    "POST",
                    url,
                    headers=headers,
                    json=self._body(question, conversation_id),
                ) as resp:
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                        raise RuntimeError(
                            f"EKA chat 返回 HTTP {resp.status_code}: {detail}"
                        )
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        for produced in translate_event(event):
                            yield produced
        except httpx.HTTPError as exc:
            # httpx 的超时异常 str() 只剩 "timed out" 这类尾巴，read 超时更是
            # 完全为空——带上异常类型名，用户才看得出是超时还是连不上
            raise RuntimeError(
                f"调用 EKA chat 失败（{type(exc).__name__}）：{exc}"
            ) from exc

    async def close(self) -> None:
        """无长连接资源，无需清理。"""
        return None
