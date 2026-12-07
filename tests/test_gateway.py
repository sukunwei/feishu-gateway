"""编排层测试（EKA 链路的接线行为）。

沿用仓库现有的「纯脚本」风格：``.venv/bin/python tests/test_gateway.py``。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import Gateway  # noqa: E402
from config import build_settings  # noqa: E402
from core.agent import AgentEvent, Citation  # noqa: E402
from core.session import IncomingMessage  # noqa: E402


class FakeClient:
    """假的飞书客户端（签名与 channels/feishu/client.FeishuClient 一致）。"""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.updates: list[str] = []

    def reply(self, message_id, content, *, msg_type="text"):
        self.replies.append(content)
        return "fake_msg"

    def update_message(self, message_id, content):
        self.updates.append(content)

    def upload_image(self, image_bytes, *, filename="diagram.png"):
        return "img_fake"


class FakeBackend:
    """假的后端：按顺序吐出预设事件，并记录每次收到的 conversation_id。"""

    name = "eka"

    def __init__(self, events_per_call: list[list[AgentEvent]]) -> None:
        self.events_per_call = events_per_call
        self.calls: list[str | None] = []

    async def stream(self, question, *, conversation_id=None):
        self.calls.append(conversation_id)
        index = min(len(self.calls) - 1, len(self.events_per_call) - 1)
        for event in self.events_per_call[index]:
            yield event

    async def close(self):
        return None


def _gateway(events_per_call, backend_name: str = "eka") -> tuple[Gateway, FakeClient, FakeBackend]:
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret"
    os.environ["GATEWAY_BACKEND"] = "eka"
    settings = build_settings(env_path="/nonexistent/.env")
    gateway = Gateway(settings)
    client = FakeClient()
    backend = FakeBackend(events_per_call)
    backend.name = backend_name
    gateway.client = client
    gateway.backend = backend
    return gateway, client, backend


def _item(text: str = "产假多少天") -> IncomingMessage:
    return IncomingMessage(
        message_id="om_1", chat_id="oc_1", chat_type="p2p", text=text
    )


def _last_card(client: FakeClient) -> dict:
    return json.loads(client.updates[-1]) if client.updates else {}


def _panel_titles(card: dict) -> list[str]:
    return [
        str((element.get("header") or {}).get("title", {}).get("content") or "")
        for element in (card.get("body") or {}).get("elements") or []
        if isinstance(element, dict) and element.get("tag") == "collapsible_panel"
    ]


def _card_text(card: dict) -> str:
    """卡片正文里的文字（只看 markdown 元素；JSON 里的换行是转义过的）。"""
    parts = [
        str(element.get("content") or "")
        for element in (card.get("body") or {}).get("elements") or []
        if isinstance(element, dict) and element.get("tag") == "markdown"
    ]
    return "\n".join(parts)


def test_thinking_panel_appears_on_final_card():
    gateway, client, _ = _gateway(
        [
            [
                AgentEvent(kind="reasoning", text="先找制度"),
                AgentEvent(kind="narration", text="结论[ID:1]"),
                AgentEvent(
                    kind="citation",
                    citations=[
                        Citation.from_dict(
                            {
                                "id": "1",
                                "doc_name": "a.pdf",
                                "content": "原文",
                                "page_no": 3,
                            }
                        )
                    ],
                ),
            ]
        ]
    )

    asyncio.run(gateway.answer(_item()))
    titles = _panel_titles(_last_card(client))
    assert "🤔 思考过程" in titles
    assert any("引用原文片段" in title for title in titles)


def test_error_overwrites_placeholder_card_without_extra_reply():
    gateway, client, _ = _gateway([[AgentEvent(kind="error", text="检索范围为空")]])

    asyncio.run(gateway.answer(_item()))

    # 只有占位卡片那一条消息，错误不再额外发第二条
    assert len(client.replies) == 1
    assert client.updates
    assert "检索范围为空" in client.updates[-1]


def test_conversation_id_is_remembered_and_replayed():
    gateway, client, backend = _gateway(
        [
            [
                AgentEvent(kind="meta", payload={"conversation_id": "c-1"}),
                AgentEvent(kind="narration", text="答案"),
            ]
        ]
    )

    asyncio.run(gateway.answer(_item()))
    asyncio.run(gateway.answer(_item("那陪产假呢")))

    assert backend.calls[0] is None
    assert backend.calls[1] == "c-1"


def test_missing_conversation_id_is_not_invented():
    """越界/闲聊路径没有 retrieval 事件 → 不得凭空造 conversation_id。"""
    gateway, client, backend = _gateway([[AgentEvent(kind="narration", text="拒答")]])

    asyncio.run(gateway.answer(_item()))
    asyncio.run(gateway.answer(_item()))

    assert backend.calls == [None, None]


def test_eka_answer_is_not_shortened_by_unanswered_policy():
    """EKA 的文案原样透传——不被网关的「未命中压平」改写。

    网关的 ``UnansweredPolicy`` 会把「≤60 字且含『未检索到』」的答案压成一句
    固定提示；EKA 后端下不这么做，否则用户看到的就不是 EKA 那一套口径。
    """
    refusal = "未检索到相关内容。"
    gateway, client, _ = _gateway([[AgentEvent(kind="narration", text=refusal)]])

    asyncio.run(gateway.answer(_item()))
    text = _card_text(_last_card(client))
    assert refusal in text
    assert "当前知识库未检索到相关内容。" not in text


def test_other_backends_still_normalize_unanswered():
    """nanzi 等后端仍走「未命中压平」——两条链路口径不同是刻意的。"""
    gateway, client, _ = _gateway(
        [[AgentEvent(kind="narration", text="未检索到相关内容。")]],
        backend_name="nanzi",
    )

    asyncio.run(gateway.answer(_item()))
    text = _card_text(_last_card(client))
    assert "当前知识库未检索到相关内容。" in text


def test_eka_long_refusal_is_passed_through():
    """EKA 真实的零命中文案（长、带建议）原样出现在卡片里。"""
    long_refusal = (
        "未在所选知识库中检索到与该问题相关的资料，因此无法给出有依据的回答。\n\n"
        "建议：\n- 换一种问法，或补充更具体的关键词；"
    )
    gateway, client, _ = _gateway([[AgentEvent(kind="narration", text=long_refusal)]])

    asyncio.run(gateway.answer(_item()))
    text = _card_text(_last_card(client))
    assert long_refusal in text


def _run_all() -> int:
    failures = []
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"  ✅ {name}")
            except AssertionError as exc:
                failures.append((name, exc))
                print(f"  ❌ {name}: {exc}")
    print()
    if failures:
        print(f"❌ {len(failures)} 个用例失败")
        return 1
    print("✅ 全部用例通过")
    return 0


if __name__ == "__main__":
    sys.exit(_run_all())
