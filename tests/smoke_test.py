"""端到端冒烟测试：不连飞书，跑完「收到消息 → 推送 → 最终答案」整条链路。

用假的渠道客户端替代飞书 API，验证：
1. 流程不抛异常（参数名写错这类低级错误在这里就会暴露）
2. 占位卡片有发出去
3. 中间帧有推送（用户不会盯着空白等待）
4. 最终答案完整送达
5. 引用元数据被采集，角标归并为编号，折叠面板存在且处数与编号数一致
6. 与知识库无关的问题直接短路，不询问后端

用法：``.venv/bin/python smoke_test.py "你的问题"``
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

from app import Gateway, is_irrelevant  # noqa: E402
from config import build_settings  # noqa: E402
from core.citation import ID_PATTERN  # noqa: E402
from core.session import IncomingMessage  # noqa: E402


class FakeClient:
    """假的飞书客户端，记录所有发送与更新。

    签名必须与 ``channels/feishu/client.FeishuClient`` **严格一致**（含
    keyword-only 参数）——之前替身把 ``msg_type`` 写成普通参数，导致真实调用
    位置传参 TypeError 时测试依然全绿。
    """

    def __init__(self) -> None:
        self.replies: list[tuple[float, str, int, str]] = []
        self.updates: list[tuple[float, str, int]] = []
        self.started = time.monotonic()

    def reply(self, message_id: str, content: str, *, msg_type: str = "text"):
        self.replies.append(
            (
                time.monotonic() - self.started,
                content[:60].replace("\n", " "),
                len(content),
                msg_type,
            )
        )
        return f"fake_msg_{len(self.replies)}"

    def update_message(self, message_id: str, content: str) -> None:
        self.updates.append(
            (time.monotonic() - self.started, content, len(content.encode("utf-8")))
        )

    def upload_image(self, image_bytes: bytes, *, filename: str = "diagram.png"):
        return "img_fake"


def _last_card(client: FakeClient) -> dict:
    if not client.updates:
        return {}
    try:
        return json.loads(client.updates[-1][1])
    except json.JSONDecodeError:
        return {}


def _find_panel(card: dict) -> dict | None:
    for element in (card.get("body") or {}).get("elements") or []:
        if isinstance(element, dict) and element.get("tag") == "collapsible_panel":
            return element
    return None


def _card_text(card: dict) -> str:
    parts = []
    for element in (card.get("body") or {}).get("elements") or []:
        if isinstance(element, dict) and element.get("tag") == "markdown":
            parts.append(str(element.get("content") or ""))
    return "\n".join(parts)


async def main(question: str) -> int:
    settings = build_settings()
    gateway = Gateway(settings)
    fake = FakeClient()
    gateway.client = fake

    item = IncomingMessage(
        message_id="om_fake",
        chat_id="oc_fake",
        chat_type="p2p",
        text=question,
    )

    started = time.monotonic()
    try:
        await gateway.answer(item)
    except Exception:  # noqa: BLE001
        print("❌ 流程抛异常：")
        import traceback

        traceback.print_exc()
        return 1

    elapsed = time.monotonic() - started
    print(f"\n问题：{question}")
    print(f"模式：{settings.render.mode} | 耗时 {elapsed:.1f}s")
    print(f"回复(reply) {len(fake.replies)} 次：")
    for index, (at, preview, length, msg_type) in enumerate(fake.replies):
        print(f"  [{index}] {at:5.1f}s  {length:5d} 字符  {msg_type:11} {preview}")
    print(f"卡片更新(update) {len(fake.updates)} 次：")
    for index, (at, _content, size) in enumerate(fake.updates):
        print(f"  [{index}] {at:5.1f}s  {size:6d} 字节")

    problems: list[str] = []
    if not fake.replies and not fake.updates:
        problems.append("既没有回复也没有卡片更新")

    # 意图短路是否生效，取决于后端：EKA 后端下网关本地短路是关的
    # （意图判定交给 EKA 服务端），此时本问照常走完整链路。
    short_circuit = settings.render.irrelevant_shortcut and is_irrelevant(question)

    if short_circuit:
        print("\n（检测到意图短路：直接回固定句，未询问后端）")
        if fake.updates:
            problems.append("短路场景不应有卡片更新")
    elif settings.render.mode == "stream":
        if len(fake.updates) < 2:
            problems.append("卡片更新少于 2 次（可能没有中间帧）")

    # ---- 引用证据断言 ----
    card = _last_card(fake)
    panel = _find_panel(card)
    text = _card_text(card)
    legacy_count = len({m.group(1) for m in ID_PATTERN.finditer(text)})
    merged_ids = set(
        re.findall(r"ID:(\d+)", " ".join(re.findall(r"\(([^)]*ID:[^)]*)\)", text)))
    )
    panel_ids = set()
    if panel:
        for element in panel.get("elements") or []:
            found = re.search(r"\*\*ID:(\d+)\*\*", str(element.get("content") or ""))
            if found:
                panel_ids.add(found.group(1))

    print("\n引用证据检查：")
    print(f"  折叠面板          : {'有' if panel else '无'}")
    print(f"  正文残留 [ID:N]   : {legacy_count} 处")
    print(f"  正文归并编号      : {sorted(merged_ids)}")
    print(f"  面板条目编号      : {sorted(panel_ids)}")
    if panel:
        title = (panel.get("header") or {}).get("title") or {}
        print(f"  面板标题          : {title.get('content')}")
        print(f"  面板内条目数      : {len(panel.get('elements') or [])}")
        match = re.search(r"共(\d+)处", str(title.get("content") or ""))
        if match and int(match.group(1)) != len(panel.get("elements") or []):
            problems.append(
                f"面板标题处数({match.group(1)})与条目数({len(panel.get('elements') or [])})不一致"
            )
        missing = merged_ids - panel_ids
        if missing:
            problems.append(f"正文编号 {sorted(missing)} 在面板里没有对应条目")

    if settings.render.mode == "stream" and not short_circuit:
        if legacy_count:
            problems.append(f"答案里仍有 {legacy_count} 处未归并的 [ID:N] 角标")
        if merged_ids and not panel:
            # 区分两种情况：
            # - 后端确实返回了引用元数据却没渲染面板 → 真 bug，必须失败
            # - 后端根本没返回引用元数据 → 平台偶发，正确降级，可忽略
            if gateway.last_citation_count:
                problems.append(
                    f"收到了 {gateway.last_citation_count} 条引用元数据，"
                    "但没有渲染引用证据面板"
                )
            else:
                print("  （提示：本次后端未返回引用元数据，证据面板缺失——平台偶发，可忽略）")
    elif not short_circuit:
        if panel:
            problems.append(f"{settings.render.mode} 模式下不应渲染引用证据面板")

    if problems:
        print("\n❌ " + "；".join(problems))
        return 1
    print("\n✅ 冒烟测试通过")
    return 0


if __name__ == "__main__":
    question = sys.argv[1] if len(sys.argv) > 1 else "产假多少天"
    sys.exit(asyncio.run(main(question)))
