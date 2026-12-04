"""表格解析的单元测试（core.tables，渠道无关）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.tables import Table, split_text_and_tables, table_to_text  # noqa: E402


def test_markdown_table_is_parsed():
    parts = split_text_and_tables(
        "前文\n\n| 职级 | 天数 |\n| --- | --- |\n| M3 | 10 |\n| M4 | 15 |\n\n后文"
    )
    assert [kind for kind, _ in parts] == ["text", "table", "text"], parts
    table = parts[1][1]
    assert table.header == ["职级", "天数"], table.header
    assert table.rows == [["M3", "10"], ["M4", "15"]], table.rows


def test_html_table_is_parsed():
    parts = split_text_and_tables(
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
    )
    assert [kind for kind, _ in parts] == ["table"], parts
    table = parts[0][1]
    assert table.header == ["A", "B"], table.header
    assert table.rows == [["1", "2"]], table.rows


def test_text_without_table_stays_text():
    parts = split_text_and_tables("就是一段普通文字")
    assert parts == [("text", "就是一段普通文字")], parts


def test_pipes_without_separator_row_are_not_a_table():
    """| a | b | 但没有分隔行 → 不是表格，保持文本。"""
    parts = split_text_and_tables("| a | b |\n| c | d |")
    assert [kind for kind, _ in parts] == ["text"], parts


def test_ragged_rows_are_padded():
    parts = split_text_and_tables("| a | b | c |\n| --- | --- | --- |\n| 1 |")
    table = parts[0][1]
    assert table.rows == [["1", "", ""]], table.rows


def test_table_to_text_flattens():
    table = Table(header=["A", "B"], rows=[["1", "2"]])
    text = table_to_text(table)
    assert "A ｜ B" in text, text
    assert "1 ｜ 2" in text, text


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
