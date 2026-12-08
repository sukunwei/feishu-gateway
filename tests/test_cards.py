"""卡片渲染测试（思考过程面板与体积降级）。

沿用仓库现有的「纯脚本」风格：``.venv/bin/python tests/test_cards.py``。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from channels.feishu.cards import FeishuCardRenderer  # noqa: E402
from core.agent import Citation  # noqa: E402
from core.citation import CitationIndex  # noqa: E402


def _panels(card: dict) -> list[dict]:
    return [
        element
        for element in (card.get("body") or {}).get("elements") or []
        if isinstance(element, dict) and element.get("tag") == "collapsible_panel"
    ]


def _panel_titles(card: dict) -> list[str]:
    return [
        str((panel.get("header") or {}).get("title", {}).get("content") or "")
        for panel in _panels(card)
    ]


def _index() -> CitationIndex:
    return CitationIndex(
        [
            Citation.from_dict(
                {
                    "id": "1",
                    "doc_name": "a.pdf",
                    "content": "原文片段",
                    "page_no": 3,
                }
            )
        ]
    )


def test_no_thinking_text_means_no_thinking_panel():
    card = json.loads(FeishuCardRenderer().render(answer="答案", question="问题"))
    assert _panel_titles(card) == []


def test_thinking_text_becomes_collapsed_panel():
    card = json.loads(
        FeishuCardRenderer().render(
            answer="答案", question="问题", thinking_text="先找制度，再核对页码"
        )
    )
    titles = _panel_titles(card)
    assert titles == ["🤔 思考过程"]
    panel = _panels(card)[0]
    assert panel["expanded"] is False
    assert "先找制度" in panel["elements"][0]["content"]


def test_thinking_panel_is_below_evidence_panel():
    """面板顺序：答案 → 引用证据 → 思考过程。

    ``tests/smoke_test.py`` 的 ``_find_panel`` 取第一个折叠面板当证据面板，
    顺序变了会把它认成思考面板。
    """
    card = json.loads(
        FeishuCardRenderer().render(
            answer="结论[ID:1]",
            question="问题",
            citations=_index(),
            thinking_text="思考",
        )
    )
    assert _panel_titles(card) == ["📄 查看引用原文片段 (共1处)", "🤔 思考过程"]


def test_long_thinking_text_is_truncated():
    card = json.loads(
        FeishuCardRenderer().render(
            answer="答案", question="问题", thinking_text="很长的思考" * 500
        )
    )
    content = _panels(card)[0]["elements"][0]["content"]
    assert "已截断" in content
    assert len(content) < 3000


def test_oversized_card_drops_thinking_before_evidence():
    renderer = FeishuCardRenderer(max_bytes=4000)
    card = json.loads(
        renderer.render(
            answer="结论[ID:1]" + "答案正文" * 200,
            question="问题",
            citations=_index(),
            thinking_text="思考" * 2000,
        )
    )
    titles = _panel_titles(card)
    assert "🤔 思考过程" not in titles
    assert any("引用原文片段" in title for title in titles)


def test_answer_body_survives_every_degradation():
    renderer = FeishuCardRenderer(max_bytes=2000)
    card = json.loads(
        renderer.render(
            answer="结论[ID:1]" + "答案正文" * 200,
            question="问题",
            citations=_index(),
            thinking_text="思考" * 2000,
        )
    )
    body = json.dumps(card, ensure_ascii=False)
    assert "答案正文" in body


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
