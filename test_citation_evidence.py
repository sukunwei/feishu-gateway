"""引用元数据与证据渲染的单元测试。

可用 pytest 跑，也可直接 ``.venv/bin/python test_citation_evidence.py``。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from citation_evidence import (  # noqa: E402
    ELLIPSIS,
    CitationIndex,
    build_evidence_panel,
    strip_evidence_panel,
)


def _sanitize(text: str) -> str:
    """与中转服务一致的简化版清洗（真实实现见 bot.sanitize_for_card）。"""
    import re

    cleaned = text.replace("&nbsp;", " ")
    cleaned = re.sub(r"<table>.*?</table>", "表 格 内 容", cleaned, flags=re.S)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return cleaned.strip()


def _chunk(chunk_id: str, **kwargs) -> dict:
    base = {
        "id": chunk_id,
        "doc_name": "jd-policy.pdf",
        "content": "7. 产假\n7.1 北京地区员工享有128天的产假。",
        "page_no": 24,
        "chunk_id": "c" + chunk_id,
        "doc_id": "d",
        "similarity": 0.5,
    }
    base.update(kwargs)
    return base


# --- 2.1 角标 → 编号引用 ---

def test_annotate_merges_single_marker():
    index = CitationIndex([_chunk("11")])
    assert index.annotate("产假 128 天[ID:11]") == "产假 128 天(ID:11)"


def test_annotate_merges_consecutive_markers():
    index = CitationIndex([_chunk("1"), _chunk("2")])
    assert index.annotate("结论[ID:1][ID:2]。") == "结论(ID:1, ID:2)。"


def test_annotate_merges_duplicate_ids_once():
    index = CitationIndex([_chunk("1")])
    assert index.annotate("a[ID:1]b[ID:1]") == "a(ID:1)b(ID:1)"


def test_annotate_keeps_markers_even_without_index():
    """正文统一用编号，索引里没有的编号也照样归并（来源查不到就不展示原文）。"""
    index = CitationIndex([])
    assert index.annotate("a[ID:1]b[ID:2]") == "a(ID:1)b(ID:2)"


def test_empty_index_still_merges_markers():
    index = CitationIndex([])
    assert index.annotate("a[ID:1]b[ID:2]") == "a(ID:1)b(ID:2)"


def test_panel_entry_shows_id_then_source():
    """证据面板条目格式：- ID:N - 《文档名》第X页"""
    index = CitationIndex([_chunk("11")])
    panel = build_evidence_panel(index, "答案[ID:11]", sanitize=_sanitize)
    content = panel["elements"][0]["content"]
    assert content.startswith("- **ID:11** - 《jd-policy.pdf》第24页")


def test_panel_entry_without_page_shows_doc_name_only():
    index = CitationIndex([_chunk("3", page_no=None)])
    panel = build_evidence_panel(index, "答案[ID:3]", sanitize=_sanitize)
    content = panel["elements"][0]["content"]
    assert content.startswith("- **ID:3** - 《jd-policy.pdf》")
    assert "第" not in content.split("\n")[0]


# --- 3.3 处数与答案角标一致 ---

def test_referenced_ids_dedupes_in_order():
    index = CitationIndex([_chunk("1"), _chunk("2"), _chunk("3")])
    assert index.referenced_ids("x[ID:2]y[ID:1]z[ID:2]") == ["2", "1"]


def test_panel_count_follows_answer_markers_not_chunk_count():
    index = CitationIndex([_chunk("1"), _chunk("2"), _chunk("3"), _chunk("4")])
    panel = build_evidence_panel(index, "答案[ID:2]和[ID:4]", sanitize=_sanitize)
    assert panel is not None
    title = panel["header"]["title"]["content"]
    assert "共2处" in title
    assert len(panel["elements"]) == 2


# --- 3.1 面板结构 ---

def test_panel_is_collapsed_and_has_no_unsupported_border_field():
    index = CitationIndex([_chunk("1")])
    panel = build_evidence_panel(index, "答案[ID:1]", sanitize=_sanitize)
    assert panel["tag"] == "collapsible_panel"
    assert panel["expanded"] is False
    # 飞书不接受 border.is_outer_border，带上会报 200621
    assert "is_outer_border" not in json.dumps(panel, ensure_ascii=False)


# --- 4.1 单条截断 ---

def test_long_chunk_is_truncated_with_ellipsis():
    index = CitationIndex([_chunk("1", content="很长的原文" * 500)])
    panel = build_evidence_panel(
        index, "答案[ID:1]", sanitize=_sanitize, max_chars_per_chunk=100
    )
    body = panel["elements"][0]["content"]
    assert ELLIPSIS in body
    # 截断后正文长度受限（截断点 100 字符 + 省略标注 + 标题）
    assert len(body) < 200


# --- 4.3 内容净化 ---

def test_chunk_html_is_flattened_and_not_linkified():
    index = CitationIndex(
        [
            _chunk(
                "1",
                content="<table><tr><td>格子</td></tr></table>\n"
                "[链接](https://example.com/evil)",
            )
        ]
    )
    panel = build_evidence_panel(index, "答案[ID:1]", sanitize=_sanitize)
    body = panel["elements"][0]["content"]
    assert "<table>" not in body
    assert "<td>" not in body
    assert "https://example.com/evil" not in body


# --- 4.2 体积降级 ---

def test_strip_evidence_panel_removes_only_the_panel():
    card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {"tag": "markdown", "content": "答案正文"},
                {"tag": "collapsible_panel", "expanded": False, "elements": []},
                {"tag": "hr"},
            ]
        },
    }
    strip_evidence_panel(card)
    tags = [element["tag"] for element in card["body"]["elements"]]
    assert "collapsible_panel" not in tags
    assert "markdown" in tags and "hr" in tags


def test_no_panel_when_no_citations():
    index = CitationIndex([])
    assert build_evidence_panel(index, "没有角标的答案", sanitize=_sanitize) is None


def test_no_panel_when_markers_have_no_matching_chunk():
    index = CitationIndex([_chunk("1")])
    assert build_evidence_panel(index, "答案[ID:777]", sanitize=_sanitize) is None


def test_card_over_size_limit_drops_evidence_panel():
    """卡片超过飞书 30KB 上限时，降级为不含折叠面板（答案与来源标注保留）。"""
    import bot

    settings = bot.build_settings()
    # 造一个必然超限的场景：100 条切片 × 400 字上限
    chunks = [
        _chunk(str(i), content="原文内容" * 2000) for i in range(1, 101)
    ]
    index = CitationIndex(chunks)
    markers = "".join(f"[ID:{i}]" for i in range(1, 101))
    variables = {
        settings.card_var_answer: f"答案{markers}",
        settings.card_var_question: "问题",
    }
    raw = bot._load_template(settings)
    content = bot.render_card_json(raw, variables, settings, index)
    card = json.loads(content)
    tags = [element.get("tag") for element in (card.get("body") or {}).get("elements") or []]
    assert "collapsible_panel" not in tags
    # 答案正文必须保留（含归并后的编号引用）
    body_text = json.dumps(card, ensure_ascii=False)
    assert "ID:1" in body_text
    assert len(content.encode("utf-8")) <= settings.card_max_bytes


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
