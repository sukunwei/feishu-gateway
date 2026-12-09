"""编排层测试（EKA 链路的接线行为）。

沿用仓库现有的「纯脚本」风格：``.venv/bin/python tests/test_gateway.py``。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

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
            # 让出控制权，给后台推帧任务机会先跑一步（否则事件会挤在一帧里）
            await asyncio.sleep(0.01)
            yield event

    async def close(self):
        return None


def _gateway(
    events_per_call,
    backend_name: str = "eka",
    env: dict | None = None,
) -> tuple[Gateway, FakeClient, FakeBackend]:
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret"
    os.environ["GATEWAY_BACKEND"] = "eka"
    for key, value in (env or {}).items():
        os.environ[key] = value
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


class SlowFrameClient(FakeClient):
    """模拟「在途的 PATCH 还没落地」：正文帧慢，错误帧快。

    飞书 PATCH 是异步落地的——错误卡片写进去的同时，可能还有一帧正文在路上。
    """

    def update_message(self, message_id, content):
        if "❌" in content:
            self.updates.append(content)  # 错误帧立刻落地
            return
        time.sleep(0.5)  # 正文帧慢
        self.updates.append(content)


class StagedBackend:
    """按脚本逐个吐事件，中间可以插延时。"""

    name = "eka"

    def __init__(self, script: list[tuple[float, AgentEvent]]) -> None:
        self.script = script
        self.calls: list[str | None] = []

    async def stream(self, question, *, conversation_id=None):
        self.calls.append(conversation_id)
        for delay, event in self.script:
            await asyncio.sleep(delay)
            yield event

    async def close(self):
        return None


def test_error_card_is_not_overwritten_by_a_stale_frame():
    """错误卡片必须是最后落地的那一帧。

    错误分支里如果先 await 错误卡片、再取消推帧任务，在途的正文帧 PATCH
    （``asyncio.to_thread`` 不可取消）会在错误卡片之后落地，把错误文案
    盖成半截答案 + 光标——用户看不到任何错误提示。
    """
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret"
    os.environ["GATEWAY_BACKEND"] = "eka"
    settings = build_settings(env_path="/nonexistent/.env")
    gateway = Gateway(settings)
    client = SlowFrameClient()
    gateway.client = client
    gateway.backend = StagedBackend(
        [
            (0.0, AgentEvent(kind="narration", text="片段1")),
            # 等推帧任务把这一帧发出去（PATCH 还在路上），再报错
            (0.1, AgentEvent(kind="error", text="RAGFlow 失联")),
        ]
    )

    asyncio.run(gateway.answer(_item()))

    assert client.updates, "没有任何卡片更新"
    assert "RAGFlow 失联" in client.updates[-1], (
        f"错误卡片被过期帧盖掉了，最后一帧是：{client.updates[-1][:80]}"
    )


def test_mermaid_followup_card_keeps_thinking_panel():
    """mermaid 补发的卡片会盖掉最终帧——思考过程面板不能丢。"""

    class FakeMermaid:
        async def render(self, code: str) -> bytes:
            return b"PNG"

    answer = "结论[ID:1]\n\n```mermaid\ngraph TD;\nA-->B;\n```"
    gateway, client, _ = _gateway(
        [
            [
                AgentEvent(kind="reasoning", text="先看流程"),
                AgentEvent(kind="narration", text=answer),
                AgentEvent(
                    kind="citation",
                    citations=[
                        Citation.from_dict(
                            {"id": "1", "doc_name": "a.pdf", "content": "原文"}
                        )
                    ],
                ),
            ]
        ]
    )
    gateway.mermaid = FakeMermaid()

    asyncio.run(gateway.answer(_item()))

    assert "🤔 思考过程" in _panel_titles(_last_card(client)), (
        "mermaid 补发的卡片把思考过程面板丢了"
    )


def test_first_text_frame_is_pushed_right_after_thinking_hint():
    """提示帧之后的第一段正文要立刻推出去。

    提示文案「🤔 正在思考…」不能算进打字机的增量阈值——否则开头要攒够
    一整段才推第一帧，打字机效果在开头被吃掉。

    帧间隔设为 0 是为了让推帧任务不被 0.25s 的节流拖住（否则事件会在
    一帧里挤完，测不出阈值逻辑）。
    """
    events = [AgentEvent(kind="reasoning", text="想一下")]
    events += [AgentEvent(kind="narration", text=f"第{index}段") for index in range(3)]
    gateway, client, _ = _gateway(
        [events], env={"MIN_FRAME_INTERVAL": "0", "STREAM_MIN_CHARS": "80"}
    )

    asyncio.run(gateway.answer(_item()))

    # 首段正文必须出现在最终帧之前（而不是攒够一整段才一起推）
    assert any("第0段" in update for update in client.updates[:-1]), (
        f"正文首帧被增量阈值吞掉了，共 {len(client.updates)} 帧"
    )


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
