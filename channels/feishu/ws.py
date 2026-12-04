"""飞书长连接事件源。

用飞书开放平台的**长连接（WebSocket）**模式接收事件——SDK 主动连出去，
因此本机无需公网地址、无需内网穿透。

只做「事件 → 归一化的领域事件」的翻译，具体怎么处理由调用方决定。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from core.session import IncomingMessage

logger = logging.getLogger(__name__)


def extract_text(content: str) -> str:
    """飞书文本消息的 content 是 JSON 字符串，取其中的 text。"""
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return (content or "").strip()
    text = data.get("text") if isinstance(data, dict) else None
    return (text or "").strip()


class FeishuEventSource:
    """飞书长连接客户端。

    注意：SDK 的事件回调运行在**独立的 WebSocket 线程**里。回调若直接调用
    asyncio 的非线程安全 API（如 ``asyncio.Queue.put_nowait``），事件会进队列
    但事件循环收不到唤醒，表现为「发了消息没反应」。因此这里统一用
    ``loop.call_soon_threadsafe`` 把事件投递回事件循环线程。
    """

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        on_message: Callable[[IncomingMessage], None],
        on_card_action: Callable[[dict[str, Any]], None] | None = None,
        reply_only_when_mentioned: bool = True,
        loop: Any = None,
        log_level: str = "INFO",
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.on_message = on_message
        self.on_card_action = on_card_action
        self.reply_only_when_mentioned = reply_only_when_mentioned
        self.loop = loop
        self.log_level = log_level
        self.robot_open_id: str | None = None

    def _dispatch(self, item: IncomingMessage) -> None:
        """把事件安全地投递到事件循环线程。"""
        loop = self.loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self.on_message, item)
                return
            except RuntimeError:
                # 事件循环已关闭
                logger.exception("事件循环已关闭，消息投递失败")
                return
        self.on_message(item)

    # ---------------------------------------------------------------- 事件

    def _mentions_robot(self, event: P2ImMessageReceiveV1) -> bool:
        """群里是否 @ 了机器人。"""
        message = event.event.message
        mentions = message.mentions or []
        if not mentions:
            return False
        if self.robot_open_id:
            for mention in mentions:
                if mention.id and getattr(mention.id, "open_id", None) == self.robot_open_id:
                    return True
            return False
        # 拿不到 open_id 时，只要有人 @ 就当作在叫机器人
        return True

    def _handle_message(self, data: P2ImMessageReceiveV1) -> None:
        """消息事件。回调必须尽快返回（SDK 返回即 ACK）。"""
        try:
            message = data.event.message
            if message.message_type != "text":
                logger.info("忽略非文本消息: %s", message.message_type)
                return
            chat_type = message.chat_type
            text = extract_text(message.content)
            if not text:
                return
            if self.reply_only_when_mentioned and chat_type == "group":
                if not self._mentions_robot(data):
                    logger.info("群内消息未 @ 机器人，忽略")
                    return
            logger.info(
                "收到飞书消息: chat_type=%s chat_id=%s text=%s",
                chat_type,
                message.chat_id,
                text[:80],
            )
            self._dispatch(
                IncomingMessage(
                    message_id=message.message_id,
                    chat_id=message.chat_id,
                    chat_type=chat_type,
                    text=text,
                    mentioned=chat_type == "group",
                )
            )
        except Exception:  # noqa: BLE001 - 回调里绝不能抛，否则影响 ACK
            logger.exception("处理飞书事件时出错")

    def _handle_card_action(self, data: Any) -> Any:
        """卡片按钮回调（长连接模式下同样能收到，不需要公网回调地址）。"""
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            CallBackToast,
            P2CardActionTriggerResponse,
        )

        try:
            event = data.event
            action = getattr(event, "action", None)
            operator = getattr(event, "operator", None)
            context = getattr(event, "context", None)
            record = {
                "action_tag": getattr(action, "tag", None),
                "action_name": getattr(action, "name", None),
                "action_value": dict(getattr(action, "value", None) or {}),
                "operator_open_id": getattr(operator, "open_id", None),
                "message_id": getattr(context, "open_message_id", None),
                "chat_id": getattr(context, "open_chat_id", None),
            }
            logger.info("卡片按钮点击: %s", json.dumps(record, ensure_ascii=False))
            if self.on_card_action:
                self.on_card_action(record)
            return P2CardActionTriggerResponse(
                toast=CallBackToast(type="info", content="感謝您的回饋，已記錄 🙏")
            )
        except Exception:  # noqa: BLE001
            logger.exception("处理卡片回调时出错")
            from lark_oapi.event.callback.model.p2_card_action_trigger import (
                CallBackToast,
                P2CardActionTriggerResponse,
            )

            return P2CardActionTriggerResponse(
                toast=CallBackToast(type="error", content="回饋處理失敗")
            )

    def _ignore(self, data: Any) -> None:
        """「已读回执」等事件不关心，注册空处理器避免刷 processor not found。"""
        return None

    def handler(self) -> Any:
        return (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._handle_message)
            .register_p2_im_message_message_read_v1(self._ignore)
            .register_p2_card_action_trigger(self._handle_card_action)
            .build()
        )

    # ---------------------------------------------------------------- 运行

    def run(self) -> None:
        """建立长连接并阻塞（Ctrl+C 退出）。"""
        level = (
            lark.LogLevel.DEBUG
            if self.log_level.upper() == "DEBUG"
            else lark.LogLevel.INFO
        )
        ws_client = lark.ws.Client(
            self.app_id,
            self.app_secret,
            event_handler=self.handler(),
            log_level=level,
        )
        ws_client.start()
