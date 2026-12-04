"""Mermaid 图渲染（与渠道无关）。

飞书卡片的 markdown 组件不渲染 mermaid，浏览器端可以用 mermaid.js，
但服务端集成往往需要一张**图片**。本模块只负责「mermaid 源码 → 图片字节」，
图片怎么上传、怎么插入卡片由渠道决定。

**默认实现走本地渲染，不外传内容**——mermaid.ink / kroki 之类的公共渲染
服务会把图源码（可能含内部制度内容）发到公网，等于泄露。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import tempfile
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)

# 答案里的 mermaid 代码块
MERMAID_BLOCK_RE = re.compile(r"```mermaid[ \t]*\r?\n(.*?)```", re.S)

_RENDERER_DIR = "mermaid-renderer"
_DEFAULT_PUPPETEER_CONFIG = {
    "executablePath": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "args": ["--no-sandbox", "--disable-setuid-sandbox"],
}


def extract_mermaid_blocks(text: str) -> list[str]:
    """取出文本里所有 mermaid 代码块。"""
    return [match.group(1) for match in MERMAID_BLOCK_RE.finditer(text or "")]


def split_parts(text: str) -> list[tuple[str, str]]:
    """把文本拆成 ``[("text", s), ("mermaid", code), ...]``，保持原顺序。"""
    parts: list[tuple[str, str]] = []
    cursor = 0
    for match in MERMAID_BLOCK_RE.finditer(text or ""):
        before = text[cursor : match.start()]
        if before.strip():
            parts.append(("text", before.strip()))
        parts.append(("mermaid", match.group(1).strip()))
        cursor = match.end()
    tail = text[cursor:]
    if tail.strip():
        parts.append(("text", tail.strip()))
    return parts


@runtime_checkable
class MermaidRenderer(Protocol):
    """把 mermaid 源码渲染成图片字节。"""

    async def render(self, code: str) -> bytes | None:
        """渲染失败时返回 None（调用方负责降级）。"""
        ...


class LocalMermaidRenderer:
    """用本地 mermaid-cli 渲染（需要 ``mermaid-renderer/`` 下的依赖）。

    渲染产物按**源码 hash 缓存**到本地 PNG：知识库问答里同一张流程图会被
    反复问到（不同的人问同一个制度），缓存能省掉每次约 3 秒的渲染。

    缓存的是 PNG 而不是飞书的 image_key——image_key 有有效期且与应用绑定，
    缓存它容易在几天后变成失效引用。
    """

    def __init__(
        self,
        renderer_dir: str = _RENDERER_DIR,
        *,
        scale: int = 2,
        background: str = "white",
        timeout: float = 30.0,
        cache_dir: str | None = None,
    ) -> None:
        # 相对路径按**工程根**解析并转成绝对路径：命令执行时 cwd 设为
        # renderer_dir，若这里仍用相对路径会拼成
        # 「mermaid-renderer/mermaid-renderer/...」而找不到可执行文件。
        if not os.path.isabs(renderer_dir):
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            renderer_dir = os.path.join(project_root, renderer_dir)
        self.renderer_dir = renderer_dir
        self.scale = scale
        self.background = background
        self.timeout = timeout
        self.cache_dir = cache_dir or os.path.expanduser(
            "~/.cache/feishu-gateway/mermaid"
        )

    def _mmdc_path(self) -> str:
        return os.path.join(self.renderer_dir, "node_modules", ".bin", "mmdc")

    def _cache_path(self, code: str) -> str:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.cache_dir, f"{digest}.png")

    @staticmethod
    def _read_cache(path: str) -> bytes | None:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    @staticmethod
    def _write_cache(path: str, data: bytes) -> None:
        """原子写入，避免并发渲染时读到半截文件。"""
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            temp_path = f"{path}.{os.getpid()}.tmp"
            with open(temp_path, "wb") as fh:
                fh.write(data)
            os.replace(temp_path, path)
        except OSError:
            logger.warning("写入 mermaid 缓存失败: %s", path)

    def _render_sync(self, code: str) -> bytes | None:
        mmdc = self._mmdc_path()
        if not os.path.exists(mmdc):
            logger.warning("未安装 mermaid 渲染器：%s", mmdc)
            return None
        config_path = os.path.join(self.renderer_dir, "puppeteer-config.json")
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "diagram.mmd")
            target = os.path.join(tmp, "diagram.png")
            with open(source, "w", encoding="utf-8") as fh:
                fh.write(code)
            command = [
                mmdc,
                "-i", source,
                "-o", target,
                "-b", self.background,
                "-s", str(self.scale),
            ]
            if os.path.exists(config_path):
                command += ["-p", config_path]
            try:
                result = subprocess.run(
                    command, capture_output=True, timeout=self.timeout, cwd=self.renderer_dir
                )
            except subprocess.TimeoutExpired:
                logger.warning("mermaid 渲染超时（%.0fs）", self.timeout)
                return None
            except OSError as exc:
                logger.warning("mermaid 渲染器无法启动: %s", exc)
                return None
            if result.returncode != 0 or not os.path.exists(target):
                logger.warning(
                    "mermaid 渲染失败: %s",
                    result.stderr.decode("utf-8", "replace")[:300],
                )
                return None
            with open(target, "rb") as fh:
                return fh.read()

    async def render(self, code: str) -> bytes | None:
        cache_path = self._cache_path(code)
        cached = await asyncio.to_thread(self._read_cache, cache_path)
        if cached:
            logger.info("命中 mermaid 缓存: %s", os.path.basename(cache_path))
            return cached
        data = await asyncio.to_thread(self._render_sync, code)
        if data:
            await asyncio.to_thread(self._write_cache, cache_path, data)
        return data
