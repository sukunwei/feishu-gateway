"""mermaid 本地缓存的测试。

验证：
1. 首次渲染会落盘缓存
2. 第二次同源码直接命中缓存，**不再调用渲染器**（这是缓存的全部意义）
3. 不同源码用不同缓存文件
4. 缓存损坏/丢失时能回退到真实渲染
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.mermaid import LocalMermaidRenderer  # noqa: E402


class _CountingRenderer(LocalMermaidRenderer):
    """统计真实渲染被调用了几次。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.render_calls = 0

    def _render_sync(self, code: str) -> bytes | None:
        self.render_calls += 1
        return b"fake-png-" + code.encode("utf-8")[:8]


async def _scenario() -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        renderer = _CountingRenderer(cache_dir=tmp)
        code = "flowchart TD\n  A[开始] --> B[结束]"

        first = await renderer.render(code)
        assert first == b"fake-png-flowchar", f"首次渲染结果不对: {first!r}"
        assert renderer.render_calls == 1, f"首次应渲染 1 次，实际 {renderer.render_calls}"

        cached = await renderer.render(code)
        assert cached == first, "缓存命中结果应与首次一致"
        assert renderer.render_calls == 1, (
            f"缓存命中不应再次渲染，实际渲染了 {renderer.render_calls} 次"
        )

        # 不同源码 → 不同缓存
        await renderer.render(code + "\n  C --> D")
        assert renderer.render_calls == 2, "不同源码应重新渲染"

        # 缓存文件确实落盘了
        files = os.listdir(tmp)
        assert len(files) == 2, f"缓存文件数不对: {files}"

        # 缓存丢失 → 回退真实渲染
        for name in files:
            os.remove(os.path.join(tmp, name))
        await renderer.render(code)
        assert renderer.render_calls == 3, "缓存丢失后应回退到真实渲染"

    return True


def test_mermaid_cache_roundtrip():
    ok = asyncio.run(_scenario())
    assert ok


def test_real_renderer_produces_png_and_reuses_cache():
    """真实渲染器（需要 mermaid-cli）：产出 PNG，且第二次命中缓存。"""
    import time

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    mmdc = os.path.join(
        project_root, "mermaid-renderer", "node_modules", ".bin", "mmdc"
    )
    if not os.path.exists(mmdc):
        print("  ⏭  跳过：未安装 mermaid-cli")
        return

    with tempfile.TemporaryDirectory() as tmp:
        renderer = LocalMermaidRenderer(cache_dir=tmp)
        code = "flowchart TD\n  A[开始] --> B[结束]"
        first = asyncio.run(renderer.render(code))
        assert first is not None, "真实渲染应产出 PNG"
        assert first[:8] == b"\x89PNG\r\n\x1a\n", "产物应为 PNG"
        started = time.monotonic()
        second = asyncio.run(renderer.render(code))
        elapsed = time.monotonic() - started
        assert second == first, "缓存命中应返回同一份内容"
        assert elapsed < 0.5, f"缓存命中应远快于渲染，实际 {elapsed:.3f}s"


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
