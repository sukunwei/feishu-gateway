"""nanzi 平台后端适配器。

把平台的两条能力收敛成同一个 ``AgentBackend`` 实现：

- **流式**（``POST /api/v1/chat/completions``, SSE）—— 打字机效果用
- **MCP**（``POST /mcp/platform``）—— 一次性问答与纯检索用

平台特有之处都在这里收口：SSE 事件类型（``process_narration`` /
``process_narration_promote`` / ``citation`` …）与引用约定（``[ID:n]``）。
"""
from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator

import httpx

from core.agent import AgentEvent, Citation

logger = logging.getLogger(__name__)

DEFAULT_AGENT_ID = "sys-agent-kb"


class NanziBackend:
    """nanzi 平台适配器。"""

    name = "nanzi"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        agent_id: str = DEFAULT_AGENT_ID,
        knowledge_base_ids: list[str] | None = None,
        mcp_endpoint: str | None = None,
        mcp_token: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.agent_id = agent_id
        self.knowledge_base_ids = knowledge_base_ids or []
        self.mcp_endpoint = mcp_endpoint
        self.mcp_token = mcp_token
        self.timeout = timeout

    # ------------------------------------------------------------------ 流式

    def _chat_body(
        self, question: str, conversation_id: str | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "messages": [{"role": "user", "content": question}],
            "agent_id": self.agent_id,
            "stream": True,
        }
        if self.knowledge_base_ids:
            body["knowledge_dataset_ids"] = self.knowledge_base_ids
        if conversation_id:
            body["conversation_id"] = conversation_id
        return body

    async def stream(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """消费平台 SSE，翻译成通用事件流。"""
        headers = {"X-API-Key": self.api_key, "Content-Type": "application/json"}
        url = f"{self.base_url}/api/v1/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    "POST", url, headers=headers, json=self._chat_body(question, conversation_id)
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
                        for produced in self._translate(event):
                            yield produced
        except httpx.HTTPError as exc:
            raise RuntimeError(f"调用 nanzi chat 失败: {exc}") from exc

    @staticmethod
    def _translate(event: dict[str, Any]) -> list[AgentEvent]:
        """平台事件 → 通用事件。"""
        etype = event.get("type")

        if etype == "process_narration":
            text = event.get("content") or ""
            return [AgentEvent(kind="narration", text=text)] if text else []

        if etype == "process_narration_commit":
            text = event.get("content") or ""
            return [AgentEvent(kind="narration_commit", text=text)] if text else []

        if etype == "process_narration_promote":
            # 最终答案全文
            text = event.get("content") or ""
            return [AgentEvent(kind="answer", text=text, final=True)] if text else []

        if etype == "reasoning_content":
            text = event.get("content") or ""
            return [AgentEvent(kind="reasoning", text=text)] if text else []

        if etype == "citation":
            citations = [
                Citation.from_dict(item)
                for item in (event.get("data") or [])
                if isinstance(item, dict)
            ]
            return [AgentEvent(kind="citation", citations=citations)]

        if etype == "meta":
            return [AgentEvent(kind="meta", payload=event)]

        if etype == "run_status":
            status = event.get("status")
            if status and status != "success":
                return [AgentEvent(kind="error", text=f"运行状态: {status}")]
            return [AgentEvent(kind="status", payload=event)]

        if etype == "error":
            return [AgentEvent(kind="error", text=str(event.get("message") or event))]

        return []

    # ------------------------------------------------------------------- MCP

    async def _mcp_call(
        self, tool: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if not self.mcp_endpoint or not self.mcp_token:
            raise RuntimeError("未配置 MCP 端点或令牌，无法调用 MCP 工具")
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {self.mcp_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.mcp_endpoint, headers=headers, json=payload)
        body = resp.text.strip()
        if body.startswith("event:") or body.startswith("data:"):
            for line in body.splitlines():
                if line.startswith("data:"):
                    body = line[5:].strip()
                    break
        data = json.loads(body)
        if "error" in data:
            err = data["error"]
            raise RuntimeError(f"MCP 错误 {err.get('code')}: {err.get('message')}")
        result = data.get("result", {})
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and "text" in content[0]:
            try:
                return json.loads(content[0]["text"])
            except json.JSONDecodeError:
                return {"raw": content[0]["text"]}
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        return result

    async def ask_agent(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
        agent_id: str | None = None,
    ) -> str:
        """一次性问答（走 MCP ``agent_invoke``），返回答案正文。"""
        arguments: dict[str, Any] = {
            "agent_id": agent_id or self.agent_id,
            "message": question,
        }
        if conversation_id:
            arguments["conversation_id"] = conversation_id
        result = await self._mcp_call("agent_invoke", arguments)
        if result.get("status") not in (None, "completed"):
            raise RuntimeError(f"智能体执行未完成: {result.get('status')}")
        return (result.get("content") or "").strip()

    async def search_knowledge(
        self, question: str, *, top_k: int = 5
    ) -> list[Citation]:
        """纯检索（走 MCP ``knowledge_search``），返回引用切片。"""
        arguments: dict[str, Any] = {"query": question, "top_k": top_k}
        if self.knowledge_base_ids:
            arguments["knowledge_base_ids"] = self.knowledge_base_ids
        result = await self._mcp_call("knowledge_search", arguments)
        items = result.get("results") or []
        return [Citation.from_dict(item) for item in items if isinstance(item, dict)]

    async def close(self) -> None:
        """无长连接资源，无需清理。"""
        return None
