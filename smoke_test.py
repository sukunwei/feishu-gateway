"""端到端冒烟测试：不连飞书，跑完「收到消息 → 推送 → 最终答案」整条链路。

用假的 reply 回调与假的卡片更新替代飞书 API，验证：
1. 流程不抛异常（参数名写错这类低级错误在这里就会暴露）
2. 占位卡片有发出去
3. 中间帧有推送（用户不会盯着空白等待）
4. 最终答案完整送达
5. 引用元数据被采集，角标改写为来源标注，折叠面板存在且处数与角标数一致
6. 无引用元数据时不渲染折叠面板

用法：``.venv/bin/python smoke_test.py "你的问题"``
"""
import asyncio
import json
import logging
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

import bot  # noqa: E402
from citation_evidence import ID_PATTERN  # noqa: E402


class FakeReply:
    """记录所有回复调用，替代飞书 API。"""

    def __init__(self) -> None:
        self.calls: list[tuple[float, str, int]] = []
        self.started = time.monotonic()

    async def __call__(self, message_id: str, text: str, variables=None) -> str | None:
        length = len(text)
        self.calls.append((time.monotonic() - self.started, text[:60].replace("\n", " "), length))
        return f"fake_msg_{len(self.calls)}"


def fake_patch(settings, message_id: str, content: str) -> None:
    """假的卡片更新实现：记录内容，不真连飞书。"""
    fake_patch.calls.append((time.monotonic() - fake_patch.started, content))
    time.sleep(0.02)  # 模拟网络往返


fake_patch.calls = []
fake_patch.started = 0.0


def _last_card() -> dict:
    """最后一张推送出去的卡片（解析失败返回空 dict）。"""
    if not fake_patch.calls:
        return {}
    try:
        return json.loads(fake_patch.calls[-1][1])
    except json.JSONDecodeError:
        return {}


def _find_panel(card: dict) -> dict | None:
    body = card.get("body") if isinstance(card, dict) else None
    for element in (body or {}).get("elements") or []:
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
    settings = bot.build_settings()
    bot.LOOP = asyncio.get_running_loop()

    nanzi = bot.NanziClient(
        settings.nanzi_endpoint,
        settings.nanzi_token,
        agent_id=settings.agent_id,
        knowledge_base_ids=settings.knowledge_base_ids,
    )
    store = bot.ConversationStore()
    fake = FakeReply()
    fake_patch.started = time.monotonic()
    fake_patch.calls = []
    bot.PATCH_IMPL = fake_patch

    item = bot.IncomingMessage(
        message_id="om_fake",
        chat_id="oc_fake",
        chat_type="p2p",
        text=question,
        mentioned=False,
    )

    started = time.monotonic()
    try:
        await bot.answer(settings, nanzi, store, item, fake)
    except Exception:  # noqa: BLE001
        print("❌ 流程抛异常：")
        import traceback

        traceback.print_exc()
        return 1

    elapsed = time.monotonic() - started
    print(f"\n问题：{question}")
    print(f"模式：{settings.mode} | 耗时 {elapsed:.1f}s")
    print(f"回复(reply) {len(fake.calls)} 次：")
    for index, (at, preview, length) in enumerate(fake.calls):
        print(f"  [{index}] {at:5.1f}s  {length:5d} 字符  {preview}")
    print(f"卡片更新(PATCH) {len(fake_patch.calls)} 次：")
    for index, (at, content) in enumerate(fake_patch.calls):
        print(f"  [{index}] {at:5.1f}s  {len(content.encode('utf-8')):6d} 字节")

    problems: list[str] = []
    if not fake.calls:
        problems.append("没有任何回复")

    # 短路场景：与知识库无关的问题直接回固定句，不询问 nanzi、不推卡片
    short_circuit = any(text == settings.unanswered_text for _, text, _ in fake.calls)

    if short_circuit:
        print("\n（检测到意图短路：直接回固定句，未询问 nanzi）")
        if fake_patch.calls:
            problems.append("短路场景不应有卡片更新")
    elif settings.mode == "stream":
        # 流式模式：占位卡片 + 中间帧 + 最终答案，应有多次卡片更新
        if not fake_patch.calls:
            problems.append("没有卡片更新（用户会只看到占位卡片）")
        elif len(fake_patch.calls) < 2:
            problems.append("卡片更新少于 2 次（可能没有中间帧）")
    elif settings.mode == "agent" and not fake_patch.calls:
        # agent 模式：占位卡片后原地替换最终答案，应有一次卡片更新
        problems.append("占位卡片没有被最终答案替换")

    # ---- 引用证据断言 ----
    card = _last_card()
    panel = _find_panel(card)
    text = _card_text(card)
    legacy_count = len({m.group(1) for m in ID_PATTERN.finditer(text)})
    merged_ids = set(re.findall(r"ID:(\d+)", " ".join(re.findall(r"\(([^)]*ID:[^)]*)\)", text))))
    panel_ids = set()
    panel_sources = 0
    if panel:
        for element in panel.get("elements") or []:
            content = str(element.get("content") or "")
            found = re.search(r"\*\*ID:(\d+)\*\*", content)
            if found:
                panel_ids.add(found.group(1))
            panel_sources += len(re.findall(r"《[^》]+》", content))

    print("\n引用证据检查：")
    print(f"  折叠面板          : {'有' if panel else '无'}")
    print(f"  正文残留 [ID:N]   : {legacy_count} 处")
    print(f"  正文归并编号      : {sorted(merged_ids)}")
    print(f"  面板条目编号      : {sorted(panel_ids)}")
    print(f"  面板内来源标注    : {panel_sources} 处")
    if panel:
        title = (panel.get("header") or {}).get("title") or {}
        print(f"  面板标题          : {title.get('content')}")
        print(f"  面板内条目数      : {len(panel.get('elements') or [])}")
        match = re.search(r"共(\d+)处", str(title.get("content") or ""))
        if match and int(match.group(1)) != len(panel.get("elements") or []):
            problems.append(
                f"面板标题处数({match.group(1)})与条目数({len(panel.get('elements') or [])})不一致"
            )
        # 正文里的编号必须都能在面板里找到对应条目
        missing = merged_ids - panel_ids
        if missing:
            problems.append(f"正文编号 {sorted(missing)} 在面板里没有对应条目")

    if settings.mode == "stream" and not short_circuit:
        # 流式模式：角标必须被归并；答案里若引用了切片，则必须有证据面板
        if legacy_count:
            problems.append(f"答案里仍有 {legacy_count} 处未归并的 [ID:N] 角标")
        if merged_ids and not panel:
            problems.append("答案里有引用编号，但没有渲染引用证据面板")
    elif not short_circuit:
        # agent / retrieval 模式拿不到引用元数据，应保留原角标且不渲染面板
        if panel:
            problems.append(f"{settings.mode} 模式下不应渲染引用证据面板")

    if problems:
        print("\n❌ " + "；".join(problems))
        return 1
    print("\n✅ 冒烟测试通过")
    return 0


if __name__ == "__main__":
    question = sys.argv[1] if len(sys.argv) > 1 else "产假多少天"
    sys.exit(asyncio.run(main(question)))
