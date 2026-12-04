"""OpenAI 兼容协议后端适配器。

任何暴露 ``POST /v1/chat/completions``（支持 ``stream=true``）的服务都能
接入：vLLM / Ollama / 各家 agent 框架自带的 OpenAI 兼容端点、聚合网关等。

协议差异与 nanzi 的对照：

============  ==========================  ==========================
事件          nanzi                       OpenAI 兼容
============  ==========================  ==========================
过程增量      ``process_narration``       ``choices[0].delta.content``
最终答案      ``process_narration_promote``  流结束时累积全部 delta
引用证据      ``citation`` 事件            协议无此概念 → 不产出
============  ==========================  ==========================

本适配器把 delta 当作「过程增量」抛出（复用同一套打字机渲染），
流结束时再产出一个完整答案事件。
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from core.agent import AgentEvent


class OpenAICompatBackend:
    """OpenAI Chat Completions 兼容后端。"""

    name = "openai_compat"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        model: str,
        system_prompt: str | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        self.extra_headers = extra_headers or {}
        self.timeout = timeout

    def _endpoint(self) -> str:
        base = self.base_url
        if base.endswith("/v1"):
            return f"{base}/chat/completions"
        if base.endswith("/v1/chat/completions"):
            return base
        return f"{base}/v1/chat/completions"

    def _body(self, question: str) -> dict[str, Any]:
        messages: list[dict[str, str]] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": question})
        return {
            "model": self.model,
            "messages": messages,
            "stream": True,
        }

    async def stream(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **self.extra_headers,
        }
        chunks: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    "POST",
                    self._endpoint(),
                    headers=headers,
                    json=self._body(question),
                ) as resp:
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                        raise RuntimeError(
                            f"OpenAI 兼容端点返回 HTTP {resp.status_code}: {detail}"
                        )
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        if raw == "[DONE]":
                            break
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        delta = self._delta_text(event)
                        if not delta:
                            continue
                        chunks.append(delta)
                        yield AgentEvent(kind="narration", text=delta)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"调用 OpenAI 兼容端点失败: {exc}") from exc

        answer = "".join(chunks).strip()
        if answer:
            yield AgentEvent(kind="answer", text=answer, final=True)

    @staticmethod
    def _delta_text(event: dict[str, Any]) -> str:
        choices = event.get("choices") or []
        if not choices:
            return ""
        delta = choices[0].get("delta") or {}
        content = delta.get("content")
        return content if isinstance(content, str) else ""

    async def close(self) -> None:
        """无长连接资源，无需清理。"""
        return None
