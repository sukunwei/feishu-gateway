"""飞书开放平台 API 客户端。

只封装本组件用到的能力：取租户令牌、发消息、回复消息、原地更新卡片、
上传图片、读机器人信息。其它飞书能力（卡片回调、消息撤回等）不在此列。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

FEISHU_BASE = "https://open.feishu.cn/open-apis"


class FeishuError(RuntimeError):
    """飞书接口返回了非 0 的错误码。"""


class FeishuClient:
    """飞书 API 客户端（同步；调用方自行放到线程里执行）。"""

    def __init__(self, app_id: str, app_secret: str) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    # ------------------------------------------------------------------ 令牌

    def tenant_access_token(self) -> str:
        """取 tenant_access_token 并缓存（飞书有效期 2 小时，提前 5 分钟刷新）。"""
        if self._token and time.time() < self._token_expires_at:
            return self._token
        resp = httpx.post(
            f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=10.0,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise FeishuError(f"获取 tenant_access_token 失败: {data.get('msg')}")
        self._token = data["tenant_access_token"]
        self._token_expires_at = time.time() + 6600
        return self._token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tenant_access_token()}"}

    # ------------------------------------------------------------------ 消息

    def reply(
        self,
        message_id: str,
        content: str,
        *,
        msg_type: str = "text",
    ) -> str | None:
        """回复某条消息，返回新消息的 message_id。"""
        resp = httpx.post(
            f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply",
            headers=self._headers(),
            json={"content": content, "msg_type": msg_type},
            timeout=15.0,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise FeishuError(f"回复飞书消息失败: {data.get('msg')}")
        return (data.get("data") or {}).get("message_id")

    def send_to_chat(
        self,
        chat_id: str,
        content: str,
        *,
        msg_type: str = "text",
    ) -> str | None:
        """向会话发一条新消息，返回 message_id。"""
        resp = httpx.post(
            f"{FEISHU_BASE}/im/v1/messages?receive_id_type=chat_id",
            headers=self._headers(),
            json={"receive_id": chat_id, "content": content, "msg_type": msg_type},
            timeout=15.0,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise FeishuError(f"发送飞书消息失败: {data.get('msg')}")
        return (data.get("data") or {}).get("message_id")

    def update_message(self, message_id: str, content: str) -> None:
        """原地更新已发出的消息（卡片内容）。"""
        resp = httpx.patch(
            f"{FEISHU_BASE}/im/v1/messages/{message_id}",
            headers=self._headers(),
            json={"content": content},
            timeout=15.0,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise FeishuError(f"更新卡片失败: {data.get('msg')}")

    def recall_message(self, message_id: str) -> None:
        """撤回消息。

        注意：撤回会在聊天里留下「XX 撤回了一条消息」的系统提示，且该提示
        无法关闭。所以本组件默认用「原地覆盖」代替撤回。
        """
        resp = httpx.delete(
            f"{FEISHU_BASE}/im/v1/messages/{message_id}",
            headers=self._headers(),
            timeout=15.0,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise FeishuError(f"撤回消息失败: {data.get('msg')}")

    # ------------------------------------------------------------------ 图片

    def upload_image(self, image_bytes: bytes, *, filename: str = "diagram.png") -> str | None:
        """上传图片，返回 image_key。"""
        resp = httpx.post(
            f"{FEISHU_BASE}/im/v1/images",
            headers=self._headers(),
            data={"image_type": "message"},
            files={"image": (filename, image_bytes, "image/png")},
            timeout=30.0,
        )
        data = resp.json()
        if data.get("code") != 0:
            logger.warning("飞书图片上传失败: %s", data.get("msg"))
            return None
        return (data.get("data") or {}).get("image_key")

    # ------------------------------------------------------------------ 机器人

    def bot_open_id(self) -> str | None:
        """取机器人自身的 open_id（用于识别群里是否 @ 了自己）。"""
        try:
            resp = httpx.get(
                f"{FEISHU_BASE}/bot/v3/info", headers=self._headers(), timeout=10.0
            )
            data = resp.json()
            if data.get("code") == 0:
                return (data.get("bot") or {}).get("open_id")
        except httpx.HTTPError as exc:
            logger.warning("获取机器人 open_id 失败: %s", exc)
        return None
