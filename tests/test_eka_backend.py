"""EKA 后端的事件翻译与 SSE 消费测试（不依赖 EKA 在跑）。

沿用仓库现有的「纯脚本」风格：``.venv/bin/python tests/test_eka_backend.py``。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backends.eka import translate_event  # noqa: E402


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
