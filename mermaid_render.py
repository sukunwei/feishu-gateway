"""Mermaid 图渲染与飞书图片上传。

nanzi 的回答里可能带 ```mermaid 代码块（流程图、状态图等）。飞书卡片的
markdown 组件不渲染 mermaid，因此这里在本地把它渲染成 PNG，上传到飞书
换取 image_key，再以 ``img`` 组件插入卡片。

**本地渲染，不外传内容**：mermaid.ink 之类的公共渲染服务会把图源码
（可能含内部制度内容）发到公网，这里一律走本地 mermaid-cli + 系统 Chrome。

依赖：``mermaid-renderer/`` 下的 @mermaid-js/mermaid-cli（见 README）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import tempfile
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# 答案里的 mermaid 代码块
MERMAID_BLOCK_RE = re.compile(r"```mermaid[ \t]*\r?\n(.*?)```", re.S)

_RENDERER_DIR = "mermaid-renderer"
_PUPPETEER_CONFIG = {
    "executablePath": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "args": ["--no-sandbox", "--disable-setuid-sandbox"],
}


def extract_mermaid_blocks(text: str) -> list[str]:
    """取出答案里所有 mermaid 代码块。"""
    return [match.group(1) for match in MERMAID_BLOCK_RE.finditer(text or "")]


def split_answer_parts(text: str) -> list[tuple[str, str]]:
    """把答案拆成 ``[("text", s), ("mermaid", code), ...]``，保持原顺序。"""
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


def _render_to_png(code: str, timeout: float) -> bytes | None:
    """同步渲染 mermaid 为 PNG 字节；失败返回 None。"""
    renderer_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), _RENDERER_DIR)
    mmdc = os.path.join(renderer_dir, "node_modules", ".bin", "mmdc")
    if not os.path.exists(mmdc):
        logger.warning("未安装 mermaid 渲染器：%s", mmdc)
        return None

    config_path = os.path.join(renderer_dir, "puppeteer-config.json")
    with tempfile.TemporaryDirectory() as tmp:
        source = os.path.join(tmp, "diagram.mmd")
        target = os.path.join(tmp, "diagram.png")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(code)
        command = [
            mmdc,
            "-i", source,
            "-o", target,
            "-b", "white",
            "-s", "2",
        ]
        if os.path.exists(config_path):
            command += ["-p", config_path]
        try:
            result = subprocess.run(
                command, capture_output=True, timeout=timeout, cwd=renderer_dir
            )
        except subprocess.TimeoutExpired:
            logger.warning("mermaid 渲染超时（%.0fs）", timeout)
            return None
        except OSError as exc:
            logger.warning("mermaid 渲染器无法启动: %s", exc)
            return None
        if result.returncode != 0 or not os.path.exists(target):
            logger.warning(
                "mermaid 渲染失败: %s", result.stderr.decode("utf-8", "replace")[:300]
            )
            return None
        with open(target, "rb") as fh:
            return fh.read()


async def render_mermaid_to_png(code: str, timeout: float = 30.0) -> bytes | None:
    """异步渲染（放到线程里执行，不阻塞事件循环）。"""
    return await asyncio.to_thread(_render_to_png, code, timeout)


def upload_image(settings: Any, image_bytes: bytes) -> str | None:
    """上传图片到飞书，返回 image_key。"""
    from bot import _tenant_access_token

    token = _tenant_access_token(settings.app_id, settings.app_secret)
    resp = httpx.post(
        "https://open.feishu.cn/open-apis/im/v1/images",
        headers={"Authorization": f"Bearer {token}"},
        data={"image_type": "message"},
        files={"image": ("diagram.png", image_bytes, "image/png")},
        timeout=30.0,
    )
    data = resp.json()
    if data.get("code") != 0:
        logger.warning("飞书图片上传失败: %s", data.get("msg"))
        return None
    return (data.get("data") or {}).get("image_key")


async def prepare_mermaid_images(
    settings: Any, text: str
) -> list[tuple[str, str]]:
    """把答案里的 mermaid 块渲染并上传。

    返回与 :func:`split_answer_parts` 对应的序列，mermaid 段的 payload 为
    image_key；渲染或上传失败时 payload 为空串（调用方降级为代码块展示）。
    """
    blocks = extract_mermaid_blocks(text)
    if not blocks:
        return []
    if not getattr(settings, "mermaid_enabled", True):
        logger.info("mermaid 渲染已关闭，跳过")
        return [("mermaid", "") for _ in blocks]

    timeout = float(getattr(settings, "mermaid_timeout", 30.0))
    rendered = await asyncio.gather(
        *(render_mermaid_to_png(code, timeout) for code in blocks),
        return_exceptions=True,
    )
    results: list[tuple[str, str]] = []
    for index, item in enumerate(rendered):
        if isinstance(item, Exception) or item is None:
            logger.warning("第 %d 个 mermaid 图渲染失败", index + 1)
            results.append(("mermaid", ""))
            continue
        try:
            image_key = upload_image(settings, item)
        except Exception:  # noqa: BLE001
            logger.exception("第 %d 个 mermaid 图上传失败", index + 1)
            image_key = None
        results.append(("mermaid", image_key or ""))
    return results


def build_image_element(image_key: str, title: str = "流程图") -> dict[str, Any]:
    """飞书卡片的图片组件。

    实测：当前卡片版本只接受 ``img_key`` / ``alt`` / ``title`` / ``preview``，
    带 ``size`` 会报 "img size is not allowed"，带 ``scale_type`` 会报
    "invalid scale_type"。图片按原始比例自适应显示。
    """
    return {
        "tag": "img",
        "img_key": image_key,
        "alt": {"tag": "plain_text", "content": title},
        "title": {"tag": "plain_text", "content": title},
        "preview": False,
    }
