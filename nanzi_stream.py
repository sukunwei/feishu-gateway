"""nanzi v1 chat 的 SSE 客户端。

用于打字机效果：把 Agent 的过程叙述与最终答案按增量流式吐出来。

事件类型（实测自 /api/v1/chat/completions, stream=true）：
- ``process_narration``  → 逐字增量（打字机的燃料，含思考叙述与答案正文）
- ``process_narration_commit`` → 过程叙述定稿
- ``process_narration_promote`` → **最终答案全文**
- ``reasoning_content``  → 模型内部思考（英文），默认不外露
- ``citation``           → 检索命中的文档片段
- ``agent_reply``        → phase=start / phase=end，仅作状态标记（不带内容）
- ``meta`` / ``run_status`` / ``keepalive`` → 用量、状态、心跳
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

import httpx

logger = logging.getLogger(__name__)


@dataclass
class StreamEvent:
    """一次流式产出。"""

    kind: str                      # narration | answer | citation | status | error
    text: str = ""
    payload: Any = None
    final: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


class NanziStreamClient:
    """按 SSE 读取 nanzi 的流式对话。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        agent_id: str = "sys-agent-kb",
        knowledge_dataset_ids: list[str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.agent_id = agent_id
        self.knowledge_dataset_ids = knowledge_dataset_ids or []
        self.timeout = timeout

    def _endpoint(self) -> str:
        # base_url 形如 http://localhost:8001
        return f"{self.base_url}/api/v1/chat/completions"

    def _body(
        self, question: str, conversation_id: str | None, agent_id: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "messages": [{"role": "user", "content": question}],
            "agent_id": agent_id or self.agent_id,
            "stream": True,
        }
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
        include_reasoning: bool = False,
        agent_id: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """逐段产出流式事件。"""
        headers = {"X-API-Key": self.api_key, "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    "POST",
                    self._endpoint(),
                    headers=headers,
                    json=self._body(question, conversation_id, agent_id),
                ) as resp:
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                        raise RuntimeError(f"nanzi chat 返回 HTTP {resp.status_code}: {detail}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        if raw == "[DONE]":
                            return
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        for produced in self._translate(event, include_reasoning):
                            yield produced
        except httpx.HTTPError as exc:
            raise RuntimeError(f"调用 nanzi chat 失败: {exc}") from exc

    def _translate(
        self, event: dict[str, Any], include_reasoning: bool
    ) -> list[StreamEvent]:
        """把原始 SSE 事件翻译成 StreamEvent。"""
        etype = event.get("type")

        if etype == "process_narration":
            text = event.get("content") or ""
            return [StreamEvent(kind="narration", text=text)] if text else []

        if etype == "process_narration_commit":
            # 过程叙述的定稿（与 narration 同源，但一次性给出完整版）
            text = event.get("content") or ""
            return [StreamEvent(kind="narration_commit", text=text)] if text else []

        if etype == "process_narration_promote":
            # **最终答案全文**：平台把过程叙述「提升」为正式回答的那一步
            text = event.get("content") or ""
            if not text:
                return []
            return [StreamEvent(kind="answer", text=text, final=True)]

        if etype == "reasoning_content":
            text = event.get("content") or ""
            if not text or not include_reasoning:
                return []
            return [StreamEvent(kind="reasoning", text=text)]

        if etype == "citation":
            return [StreamEvent(kind="citation", payload=event.get("data"))]

        if etype == "agent_reply" and event.get("phase") == "end":
            # 实测 agent_reply(end) 不带内容，答案走 process_narration_promote
            return [StreamEvent(kind="status", payload=event)]

        if etype == "meta":
            return [StreamEvent(kind="meta", payload=event)]

        if etype == "run_status":
            status = event.get("status")
            if status and status != "success":
                return [StreamEvent(kind="error", text=f"运行状态: {status}")]
            return [StreamEvent(kind="status", payload=event)]

        if etype == "error":
            return [StreamEvent(kind="error", text=str(event.get("message") or event))]

        return []
