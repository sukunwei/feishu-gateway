"""core.citation 的单元测试（引用格式化规则，渠道无关）。

可用 pytest 跑，也可直接 ``.venv/bin/python test_citation.py``。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.agent import Citation  # noqa: E402
from core.citation import (  # noqa: E402
    ELLIPSIS,
    CitationIndex,
    count_references,
    excerpt,
    neutralize_links,
    sanitize_html_text,
    source_heading,
    truncate,
)


def _citation(chunk_id: str = "11", **kwargs) -> Citation:
    base = {
        "id": chunk_id,
        "content": "7. 产假\n7.1 北京地区员工享有128天的产假。",
        "doc_name": "jd-policy.pdf",
        "page_no": 24,
        "chunk_id": "c" + chunk_id,
        "similarity": 0.5,
    }
    base.update(kwargs)
    return Citation.from_dict(base)


def _index(*citations: Citation) -> CitationIndex:
    return CitationIndex(citations)


# --- 角标归并 ---

def test_annotate_merges_single_marker():
    assert _index(_citation("11")).annotate("产假 128 天[ID:11]") == "产假 128 天(ID:11)"


def test_annotate_merges_consecutive_markers():
    index = _index(_citation("1"), _citation("2"))
    assert index.annotate("结论[ID:1][ID:2]。") == "结论(ID:1, ID:2)。"


def test_annotate_merges_duplicate_ids_once():
    assert _index(_citation("1")).annotate("a[ID:1]b[ID:1]") == "a(ID:1)b(ID:1)"


def test_annotate_works_without_index():
    assert _index().annotate("a[ID:1]b[ID:2]") == "a(ID:1)b(ID:2)"


def test_hallucinated_marker_is_removed_when_index_present():
    """索引非空时，匹配不到切片的角标是幻觉，应移除（与平台过滤行为一致）。"""
    index = _index(_citation("1"))
    assert index.annotate("结论[ID:999]") == "结论"
    # 中间的普通文字保留，只有无效角标本身被去掉
    assert index.annotate("a[ID:1]b[ID:999]c") == "a(ID:1)bc"


# --- 引用定位 ---

def test_referenced_ids_dedupes_in_order():
    index = _index(_citation("1"), _citation("2"), _citation("3"))
    assert index.referenced_ids("x[ID:2]y[ID:1]z[ID:2]") == ["2", "1"]


def test_referenced_citations_skips_unknown_ids():
    index = _index(_citation("1"))
    result = index.referenced_citations("答案[ID:1]与[ID:999]")
    assert [c.id for c in result] == ["1"]


def test_count_references_counts_distinct_ids():
    assert count_references("a[ID:1]b[ID:1]c[ID:2]") == 2


# --- 来源标注 ---

def test_source_label_with_page():
    assert _citation("11").source_label == "《jd-policy.pdf》第24页"


def test_source_label_without_page():
    assert _citation("3", page_no=None).source_label == "《jd-policy.pdf》"


def test_source_heading_includes_id():
    assert source_heading(_citation("11")) == "- **ID:11** - 《jd-policy.pdf》第24页"


def test_to_source_map():
    index = _index(_citation("1"), _citation("2"))
    assert index.to_source_map()["1"] == "《jd-policy.pdf》第24页"


# --- 原文净化与截断 ---

def test_neutralize_links_keeps_text_only():
    assert neutralize_links("见 [文档](https://example.com/x)") == "见 文档"


def test_truncate_marks_ellipsis():
    result = truncate("很长的原文" * 100, 50)
    assert ELLIPSIS in result
    assert len(result) < 100


def test_excerpt_flattens_and_truncates():
    citation = _citation("1", content="<table><tr><td>格子</td></tr></table>" + "长" * 500)
    result = excerpt(citation, sanitize=sanitize_html_text, max_chars=100)
    assert "<table>" not in result
    assert ELLIPSIS in result


def test_sanitize_html_text_flattens_table():
    cleaned = sanitize_html_text("<table><tr><td>甲</td><td>乙</td></tr></table>")
    assert "<td>" not in cleaned
    assert "甲" in cleaned and "乙" in cleaned


def test_sanitize_html_text_unescapes_nbsp():
    assert sanitize_html_text("a&nbsp;b") == "a b"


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
