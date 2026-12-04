"""nanzi 平台 MCP 客户端封装。

只依赖 httpx，直接走 Streamable HTTP 的 JSON-RPC ``tools/call``。
平台端点为 ``stateless_http=True``，无需 initialize / session 握手，单次 POST 即可。
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# 平台返回的 chunk / 答案体被塞在 content[0].text 里，且是 JSON 字符串
_JSONRPC_ERROR = -32603


class NanziMcpError(RuntimeError):
    """MCP 调用失败（网络、鉴权或业务错误）。"""


class NanziClient:
    """对 nanzi 平台 MCP 端点的最小客户端。"""

    def __init__(
        self,
        endpoint: str,
        token: str,
        *,
        agent_id: str = "sys-agent-kb",
        knowledge_base_ids: list[str] | None = None,
        timeout: float = 180.0,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.agent_id = agent_id
        self.knowledge_base_ids = knowledge_base_ids or []
        self.timeout = timeout

    async def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        }
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(self.endpoint, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise NanziMcpError(f"调用 nanzi MCP 失败: {exc}") from exc

        if resp.status_code == 401:
            raise NanziMcpError("nanzi MCP 鉴权失败（token 过期或无效）")
        if resp.status_code >= 400:
            raise NanziMcpError(f"nanzi MCP 返回 HTTP {resp.status_code}: {resp.text[:300]}")

        body = resp.text.strip()
        # Streamable HTTP 可能回 SSE 分帧，取第一段 data:
        if body.startswith("event:") or body.startswith("data:"):
            for line in body.splitlines():
                if line.startswith("data:"):
                    body = line[5:].strip()
                    break
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NanziMcpError(f"nanzi MCP 返回非 JSON: {body[:300]}") from exc

        if "error" in data:
            err = data["error"]
            raise NanziMcpError(f"nanzi MCP 错误 {err.get('code')}: {err.get('message')}")

        result = data.get("result", {})
        # tool 结果是 content[0].text 里的 JSON 字符串
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and "text" in content[0]:
            try:
                return json.loads(content[0]["text"])
            except json.JSONDecodeError:
                return {"raw": content[0]["text"]}
        return result

    async def ask_agent(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """调 ``agent_invoke``，以 nanzi 知识库助手身份回答，返回自然语言答案。"""
        arguments: dict[str, Any] = {
            "agent_id": agent_id or self.agent_id,
            "message": question,
        }
        if conversation_id:
            arguments["conversation_id"] = conversation_id
        result = await self._rpc(
            "tools/call",
            {"name": "agent_invoke", "arguments": arguments},
        )
        if result.get("status") != "completed":
            raise NanziMcpError(f"智能体执行未完成: {result.get('status')}")
        return result

    async def search_knowledge(self, question: str, *, top_k: int = 5) -> dict[str, Any]:
        """调 ``knowledge_search``，只做检索，返回原始片段（降级用）。"""
        arguments: dict[str, Any] = {"query": question, "top_k": top_k}
        if self.knowledge_base_ids:
            arguments["knowledge_base_ids"] = self.knowledge_base_ids
        return await self._rpc(
            "tools/call",
            {"name": "knowledge_search", "arguments": arguments},
        )

    async def list_tools(self) -> Any:
        """列出当前 token 可见的工具，用于排障。"""
        return await self._rpc("tools/list", {})
