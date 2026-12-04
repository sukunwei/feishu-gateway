"""会话上下文管理（渠道无关）。"""
from __future__ import annotations

import time
from typing import Any


class ConversationStore:
    """按会话键记住后端的 conversation_id，实现多轮追问。

    后端无关：只存字符串 id，nanzi 用 ``mcp_xxx``、OpenAI 兼容后端可能
    根本不用这个字段（传了也会被忽略）。
    """

    def __init__(self, ttl_seconds: int = 3600) -> None:
        self._data: dict[str, tuple[float, str]] = {}
        self._ttl = ttl_seconds

    def get(self, key: str) -> str | None:
        item = self._data.get(key)
        if not item:
            return None
        timestamp, conversation_id = item
        if time.time() - timestamp > self._ttl:
            self._data.pop(key, None)
            return None
        return conversation_id

    def set(self, key: str, conversation_id: str) -> None:
        self._data[key] = (time.time(), conversation_id)


class IncomingMessage:
    """渠道收到的一条用户消息（已归一化为文本）。"""

    __slots__ = ("message_id", "chat_id", "chat_type", "text", "mentioned")

    def __init__(
        self,
        *,
        message_id: str,
        chat_id: str,
        chat_type: str,
        text: str,
        mentioned: bool = False,
    ) -> None:
        self.message_id = message_id
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.text = text
        self.mentioned = mentioned

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"IncomingMessage(chat_type={self.chat_type!r}, "
            f"text={self.text[:40]!r})"
        )


class UnansweredPolicy:
    """「未命中 / 无关问题」的统一回答策略。

    两道防线：
    1. 意图短路——与知识库完全无关的问题不询问后端，直接给固定句
    2. 归一化——后端给出的长篇「未检索到」解释压成同一句
    """

    def __init__(self, text: str) -> None:
        self.text = text

    def normalize(self, answer: str) -> str:
        stripped = (answer or "").strip()
        if not stripped:
            return self.text
        # 门槛 60 字：正常回答都带引用编号与要点，长度远超该门槛
        if len(stripped) <= 60 and (
            "未检索到" in stripped or "没有检索到" in stripped
        ):
            return self.text
        return stripped
