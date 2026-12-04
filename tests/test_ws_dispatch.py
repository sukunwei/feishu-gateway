"""飞书事件分发层的测试。

补的是「事件层」这块盲区：冒烟测试直接调 ``Gateway.answer()``，绕过了
WebSocket 回调 → 事件循环的投递路径。

曾在这里出过一个真实 bug：SDK 回调运行在独立线程，若直接调用
``asyncio.Queue.put_nowait``（非线程安全），事件会进队列但事件循环收不到
唤醒——表现为「发了消息没反应」，而所有其它测试都是绿的。

本测试模拟 SDK 事件，验证事件能真正到达事件循环线程。
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from channels.feishu.ws import FeishuEventSource  # noqa: E402


class _FakeMessage:
    def __init__(self, message_id: str, chat_id: str, chat_type: str, content: str):
        self.message_id = message_id
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.content = content
        self.message_type = "text"
        self.mentions = []


class _FakeEvent:
    def __init__(self, message: _FakeMessage):
        self.message = message


class _FakeData:
    def __init__(self, message: _FakeMessage):
        self.event = _FakeEvent(message)


async def _scenario() -> bool:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    received: list = []

    source = FeishuEventSource(
        "app",
        "secret",
        on_message=queue.put_nowait,
        loop=loop,
    )

    data = _FakeData(
        _FakeMessage("om_1", "oc_1", "p2p", '{"text": "产假多少天"}')
    )

    # 模拟 SDK：从**另一个线程**投递事件（真实情况就是这样）
    def from_sdk_thread() -> None:
        source._handle_message(data)

    thread = threading.Thread(target=from_sdk_thread)
    thread.start()
    thread.join()

    # 关键：必须**挂起等待**（await queue.get()），而不是轮询队列是否为空。
    # 真实症状是「事件进了队列但事件循环没被唤醒」——轮询能发现消息，
    # 挂起等待才能暴露唤醒失效。
    try:
        item = await asyncio.wait_for(queue.get(), timeout=3)
    except asyncio.TimeoutError:
        print("  ❌ 事件未唤醒事件循环（跨线程投递失效，worker 会一直等）")
        return False

    received.append(item)
    print(f"  ✅ 事件已送达: text={item.text!r} chat_type={item.chat_type}")

    if item.text != "产假多少天":
        print(f"  ❌ 文本解析错误: {item.text!r}")
        return False
    return True


def test_event_from_sdk_thread_reaches_event_loop():
    """SDK 线程里的事件必须能送达事件循环。"""
    ok = asyncio.run(_scenario())
    assert ok, "事件未从 SDK 线程送达事件循环"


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
