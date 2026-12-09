"""EKA 后端的事件翻译与 SSE 消费测试（不依赖 EKA 在跑）。

沿用仓库现有的「纯脚本」风格：``.venv/bin/python tests/test_eka_backend.py``。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backends.eka import EkaBackend, translate_event  # noqa: E402


# --- 事件翻译 ---


def test_delta_becomes_narration():
    events = translate_event({"type": "delta", "content": "产假 128 天"})
    assert len(events) == 1
    assert events[0].kind == "narration"
    assert events[0].text == "产假 128 天"


def test_empty_delta_produces_nothing():
    assert translate_event({"type": "delta", "content": ""}) == []


def test_citations_become_citation_event():
    events = translate_event(
        {
            "type": "citations",
            "citations": [
                {
                    "id": "1",
                    "doc_name": "jd-policy.pdf",
                    "content": "原文片段",
                    "page_no": 24,
                    "similarity": 0.83,
                }
            ],
        }
    )
    assert len(events) == 1
    assert events[0].kind == "citation"
    citation = events[0].citations[0]
    assert citation.id == "1"
    assert citation.doc_name == "jd-policy.pdf"
    assert citation.page_no == 24
    assert citation.similarity == 0.83


def test_reasoning_content_becomes_reasoning_event():
    events = translate_event({"type": "reasoning_content", "content": "先找制度"})
    assert events[0].kind == "reasoning"
    assert events[0].text == "先找制度"


def test_thinking_frame_becomes_status_event():
    payload = {"type": "thinking", "status": "continuing"}
    events = translate_event(payload)
    assert events[0].kind == "status"
    assert events[0].payload == payload


def test_retrieval_carries_conversation_id():
    events = translate_event(
        {"type": "retrieval", "conversation_id": "c-1", "hit_count": 3}
    )
    assert events[0].kind == "meta"
    assert events[0].payload["conversation_id"] == "c-1"


def test_intent_becomes_meta_event():
    events = translate_event(
        {"type": "intent", "intent": "OUT_OF_SCOPE", "allowed": False}
    )
    assert events[0].kind == "meta"


def test_keepalive_produces_nothing():
    assert translate_event({"type": "keepalive"}) == []


def test_error_becomes_error_event_with_stage():
    events = translate_event(
        {"type": "error", "stage": "retrieval", "message": "检索范围为空"}
    )
    assert events[0].kind == "error"
    assert events[0].text == "检索范围为空"
    assert events[0].payload == {"stage": "retrieval"}


def test_done_becomes_status_event_with_turn_id():
    events = translate_event({"type": "done", "turn_id": "t-1"})
    assert events[0].kind == "status"
    assert events[0].payload["turn_id"] == "t-1"


def test_unknown_type_produces_nothing():
    assert translate_event({"type": "whatever"}) == []
    assert translate_event({}) == []


def _sse(*payloads: dict) -> str:
    """拼一段 SSE 响应体。"""
    return "".join(f"data: {json.dumps(p, ensure_ascii=False)}\n\n" for p in payloads)


def _backend(handler, **kwargs) -> EkaBackend:
    return EkaBackend(
        "http://eka.test", transport=httpx.MockTransport(handler), **kwargs
    )


def _drain(backend: EkaBackend, question: str, conversation_id: str | None = None):
    """把事件流收成列表（同步外壳，方便断言）。"""

    async def _scenario():
        return [event async for event in backend.stream(question, conversation_id=conversation_id)]

    return asyncio.run(_scenario())


# --- SSE 消费与请求体 ---


def test_request_targets_chat_stream_with_knowledge_mode():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=_sse({"type": "done", "turn_id": "t-1"}))

    _drain(_backend(handler), "产假多少天", conversation_id="c-1")

    assert seen["url"] == "http://eka.test/api/chat/stream"
    assert seen["body"]["question"] == "产假多少天"
    assert seen["body"]["mode"] == "knowledge"
    assert seen["body"]["conversation_id"] == "c-1"


def test_dataset_ids_only_sent_when_configured():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=_sse({"type": "done"}))

    _drain(_backend(handler), "问题")
    assert "knowledge_dataset_ids" not in seen["body"]

    _drain(_backend(handler, knowledge_dataset_ids=["ds-1", "ds-2"]), "问题")
    assert seen["body"]["knowledge_dataset_ids"] == ["ds-1", "ds-2"]


def test_sse_events_are_translated_in_order():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=_sse(
                {"type": "intent", "intent": "KNOWLEDGE", "allowed": True},
                {"type": "retrieval", "conversation_id": "c-1", "hit_count": 2},
                {
                    "type": "citations",
                    "citations": [{"id": "1", "doc_name": "a.pdf", "content": "x"}],
                },
                {"type": "reasoning_content", "content": "想一下"},
                {"type": "delta", "content": "答案"},
                {"type": "done", "turn_id": "t-1"},
            ),
        )

    kinds = [event.kind for event in _drain(_backend(handler), "问题")]
    assert kinds == ["meta", "meta", "citation", "reasoning", "narration", "status"]


def test_no_answer_event_is_produced():
    """delta 就是答案正文；产出 answer 事件会覆盖累积正文。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse({"type": "delta", "content": "答案"}))

    kinds = [event.kind for event in _drain(_backend(handler), "问题")]
    assert "answer" not in kinds


def test_malformed_lines_are_skipped():
    body = (
        ": keepalive comment\n"
        "\n"
        "not-a-data-line\n"
        "data: {坏 JSON}\n" + _sse({"type": "delta", "content": "答案"})
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body)

    texts = [event.text for event in _drain(_backend(handler), "问题")]
    assert texts == ["答案"]


def test_http_error_raises_with_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="内部错误")

    backend = _backend(handler)
    try:
        _drain(backend, "问题")
    except RuntimeError as exc:
        assert "500" in str(exc)
        return
    raise AssertionError("HTTP 500 应当抛 RuntimeError")


def test_read_timeout_comes_from_config_not_a_small_default():
    """生成可能跑几分钟——read 超时必须取 EKA_TIMEOUT。"""
    backend = EkaBackend("http://eka.test", timeout=300.0)
    timeout = backend._timeout()
    assert timeout.read == 300.0
    assert timeout.connect == 10.0
    assert timeout.write == 10.0
    assert timeout.pool == 10.0


def test_timeout_error_mentions_the_exception_type():
    """httpx 的超时异常 ``str()`` 是空的——错误信息里要能看出原因。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    backend = _backend(handler)
    try:
        _drain(backend, "问题")
    except RuntimeError as exc:
        assert "ReadTimeout" in str(exc), f"错误信息没说出原因：{exc}"
        return
    raise AssertionError("超时应当抛 RuntimeError")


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
