"""飞书机器人 → nanzi 知识库问答中转服务。

用飞书开放平台**长连接（WebSocket）**接入，因此本机无需公网地址。

事件流：飞书 im.message.receive_v1 → 入队 → 后台调 nanzi MCP → 回复原消息。

运行：``python bot.py``
自检（不连飞书，只验 nanzi 侧）：``python bot.py --selftest "你的问题"``
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

import httpx
import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackToast,
    P2CardActionTriggerResponse,
)

from nanzi_mcp import NanziClient, NanziMcpError
from citation_evidence import (
    CitationIndex,
    build_evidence_panel,
    strip_evidence_panel,
)

logger = logging.getLogger("feishu-gateway")

# ---------------------------------------------------------------- 配置

def load_env(path: str = ".env") -> None:
    """极简 .env 解析，避免额外依赖；已有环境变量优先。"""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_secret: str
    nanzi_endpoint: str
    nanzi_token: str
    agent_id: str
    knowledge_base_ids: list[str]
    reply_in_group_only_when_mentioned: bool
    max_question_chars: int
    mode: str          # agent | retrieval
    ack_first: bool    # 是否先回一条「查询中」
    top_k: int         # retrieval 模式返回的片段数
    card_mode: str             # off | template | raw
    card_template_id: str
    card_template_version: str
    card_raw_json: str
    card_raw_json_file: str
    card_var_answer: str       # 答案填入的模板变量名
    card_var_question: str     # 问题填入的模板变量名
    nanzi_base_url: str        # 平台根地址（v1 chat 用）
    nanzi_api_key: str         # v1 chat 的 API Key（流式模式用）
    stream_push_interval: float  # 打字机推送节流间隔（秒）
    stream_min_chars: int      # 每积累多少字符才推一帧（PATCH 要 ~580ms，帧数必须克制）
    agent_id_long: str         # 长版 Agent（意图路由命中时用）
    route_keywords: list[str]  # 命中即走长版的关键词
    placeholder_text: str      # 占位卡片上的提示文案
    citation_evidence_enabled: bool  # 是否展示引用证据折叠面板
    citation_max_chars: int    # 单条切片原文的展示上限（字符）
    card_max_bytes: int        # 卡片 content 字节上限（飞书硬上限 30KB）
    unanswered_text: str       # 未检索到相关内容时的固定回答
    irrelevant_shortcut: bool  # 无关问题是否直接短路回答（不询问 nanzi）
    mermaid_enabled: bool      # 是否把答案里的 mermaid 渲染成图片
    mermaid_timeout: float     # 单张 mermaid 渲染超时（秒）


def build_settings() -> Settings:
    load_env()
    missing = [
        name
        for name in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "NANZI_MCP_TOKEN")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(f"缺少必填环境变量: {', '.join(missing)}（见 .env）")
    kb_ids = [
        item.strip()
        for item in os.environ.get("NANZI_KNOWLEDGE_BASE_IDS", "").split(",")
        if item.strip()
    ]
    mode = os.environ.get("NANZI_MODE", "agent").strip().lower()
    if mode not in ("agent", "retrieval", "stream"):
        raise SystemExit("NANZI_MODE 只能是 agent / retrieval / stream")
    return Settings(
        app_id=os.environ["FEISHU_APP_ID"],
        app_secret=os.environ["FEISHU_APP_SECRET"],
        nanzi_endpoint=os.environ.get(
            "NANZI_MCP_ENDPOINT", "http://localhost:8001/mcp/platform"
        ),
        nanzi_token=os.environ["NANZI_MCP_TOKEN"],
        agent_id=os.environ.get("NANZI_AGENT_ID", "sys-agent-kb"),
        knowledge_base_ids=kb_ids,
        reply_in_group_only_when_mentioned=os.environ.get(
            "REPLY_IN_GROUP_ONLY_WHEN_MENTIONED", "1"
        )
        in ("1", "true", "yes"),
        max_question_chars=int(os.environ.get("MAX_QUESTION_CHARS", "2000")),
        mode=mode,
        ack_first=os.environ.get("ACK_FIRST", "1") in ("1", "true", "yes"),
        top_k=int(os.environ.get("RETRIEVAL_TOP_K", "5")),
        card_mode=os.environ.get("FEISHU_CARD_MODE", "off").strip().lower(),
        card_template_id=os.environ.get("FEISHU_CARD_TEMPLATE_ID", "").strip(),
        card_template_version=os.environ.get(
            "FEISHU_CARD_TEMPLATE_VERSION", "1.0.0"
        ).strip(),
        card_raw_json=os.environ.get("FEISHU_CARD_RAW_JSON", "").strip(),
        card_raw_json_file=os.environ.get("FEISHU_CARD_RAW_JSON_FILE", "").strip(),
        card_var_answer=os.environ.get("FEISHU_CARD_VAR_ANSWER", "content").strip(),
        card_var_question=os.environ.get("FEISHU_CARD_VAR_QUESTION", "question").strip(),
        nanzi_base_url=os.environ.get("NANZI_BASE_URL", "http://localhost:8001"),
        nanzi_api_key=os.environ.get("NANZI_API_KEY", "").strip(),
        stream_push_interval=float(os.environ.get("STREAM_PUSH_INTERVAL", "0.4")),
        stream_min_chars=int(os.environ.get("STREAM_MIN_CHARS", "150")),
        agent_id_long=os.environ.get("NANZI_AGENT_ID_LONG", "").strip(),
        route_keywords=[
            item.strip()
            for item in os.environ.get("NANZI_ROUTE_KEYWORDS", "").split(",")
            if item.strip()
        ],
        placeholder_text=os.environ.get("PLACEHOLDER_TEXT", "🔍 正在檢索知識庫…"),
        citation_evidence_enabled=os.environ.get(
            "CITATION_EVIDENCE_ENABLED", "1"
        )
        in ("1", "true", "yes"),
        citation_max_chars=int(os.environ.get("CITATION_MAX_CHARS", "400")),
        card_max_bytes=int(os.environ.get("CARD_MAX_BYTES", str(30 * 1024))),
        unanswered_text=os.environ.get(
            "UNANSWERED_TEXT", "当前知识库未检索到相关内容。"
        ),
        irrelevant_shortcut=os.environ.get("IRRELEVANT_SHORTCUT", "1")
        in ("1", "true", "yes"),
        mermaid_enabled=os.environ.get("MERMAID_ENABLED", "1") in ("1", "true", "yes"),
        mermaid_timeout=float(os.environ.get("MERMAID_TIMEOUT", "30")),
    )


# ---------------------------------------------------------------- 会话状态

class ConversationStore:
    """按飞书 chat_id 记住 nanzi 侧的 conversation_id，实现多轮追问。"""

    def __init__(self, ttl_seconds: int = 3600) -> None:
        self._data: dict[str, tuple[float, str]] = {}
        self._ttl = ttl_seconds

    def get(self, key: str) -> str | None:
        import time

        item = self._data.get(key)
        if not item:
            return None
        ts, conv = item
        if time.time() - ts > self._ttl:
            self._data.pop(key, None)
            return None
        return conv

    def set(self, key: str, conversation_id: str) -> None:
        import time

        self._data[key] = (time.time(), conversation_id)


# ---------------------------------------------------------------- 事件处理

@dataclass
class IncomingMessage:
    message_id: str
    chat_id: str
    chat_type: str
    text: str
    mentioned: bool


def _extract_text(content: str) -> str:
    """飞书文本消息的 content 是 JSON 字符串，取其中的 text。"""
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return (content or "").strip()
    text = data.get("text") if isinstance(data, dict) else None
    return (text or "").strip()


def _mentions_robot(event: P2ImMessageReceiveV1, robot_open_id: str | None) -> bool:
    """群里是否 @ 了机器人。"""
    message = event.event.message
    mentions = message.mentions or []
    if not mentions:
        return False
    if robot_open_id:
        for mention in mentions:
            if mention.id and getattr(mention.id, "open_id", None) == robot_open_id:
                return True
        return False
    # 拿不到 open_id 时，只要有人 @ 就当作在叫机器人
    return True


def append_feedback(record: dict[str, Any]) -> None:
    """把卡片按钮反馈追加到 feedback.jsonl。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feedback.jsonl")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        logger.exception("写入反馈文件失败")


def resolve_agent_id(settings: Settings, question: str) -> str:
    """意图路由：命中关键词就走长版 Agent，否则走速答。

    速答版快但覆盖面窄，长版慢但完整。关键词可在 .env 的
    ``NANZI_ROUTE_KEYWORDS`` 里调整，留空则关闭路由（永远用速答）。
    """
    if settings.agent_id_long and settings.agent_id_long != settings.agent_id:
        lowered = question.lower()
        for keyword in settings.route_keywords:
            if keyword.lower() in lowered:
                logger.info("意图路由：命中「%s」→ 长版 Agent", keyword)
                return settings.agent_id_long
    return settings.agent_id


# 与知识库主题完全无关的问题（天气、闲聊、自我介绍等）。
# 命中则不询问 nanzi，直接回固定句——省掉一次必然无果的检索。
_IRRELEVANT_RE = re.compile(
    r"(天气|气温|下雨|下雪|空气质量|紫外线|台风|"
    r"你好|您好|嗨|哈喽|hello|hi\b|在吗|在不在|早上好|中午好|晚上好|"
    r"你是谁|你叫什么|你能做什么|你能干什么|你会什么|介绍一下你自己|"
    r"谢谢|多谢|再见|拜拜|辛苦啦)"
)


# 知识库主题词：命中即判定为「相关」，即使同时命中了无关词。
# 防止「公司高温天气下的作业规定」这类问题被误判为无关。
_KB_TOPIC_RE = re.compile(
    r"(公司|京东|内部|制度|规定|流程|审批|报销|请假|考勤|薪酬|绩效|福利|假期|产假|陪产|"
    r"培训|入职|离职|转正|社保|公积金|邮箱|电脑|系统|平台|账号|权限|网络|VPN|"
    r"部门|员工|同事|报销单|发票|出差|加班|合同|手册|规范|政策)"
)


def is_irrelevant(question: str) -> bool:
    """判断问题是否与知识库主题完全无关。

    两级判断：
    1. 命中知识库主题词 → 相关，不短路（哪怕同时含「天气」等词）
    2. 否则，问题较短（不超过 20 字）且命中无关词 → 判为无关
    """
    text = (question or "").strip()
    if not text or len(text) > 20:
        return False
    if _KB_TOPIC_RE.search(text):
        return False
    return bool(_IRRELEVANT_RE.search(text.lower()))


def normalize_unanswered(text: str, settings: Settings) -> str:
    """把「未检索到」类回答归一化成固定的一句。

    模型偶尔会对「知识库没有相关内容」给出长篇解释，这里统一压成
    固定句。门槛是整段不超过 60 字——正常回答都带引用编号与要点，
    长度远超该门槛，不会被误伤。
    """
    stripped = (text or "").strip()
    if not stripped:
        return settings.unanswered_text
    if len(stripped) <= 60 and ("未检索到" in stripped or "没有检索到" in stripped):
        return settings.unanswered_text
    return stripped


def build_event_handler(settings: Settings, robot_open_id_holder: list[str]):
    """构造飞书事件处理器。回调必须**尽快返回**（SDK 返回即 ACK）。"""

    def handler(data: P2ImMessageReceiveV1) -> None:
        try:
            event = data.event
            message = event.message
            if message.message_type != "text":
                logger.info("忽略非文本消息: %s", message.message_type)
                return
            chat_type = message.chat_type
            text = _extract_text(message.content)
            if not text:
                return
            if settings.reply_in_group_only_when_mentioned and chat_type == "group":
                if not _mentions_robot(data, robot_open_id_holder[0] if robot_open_id_holder else None):
                    logger.info("群内消息未 @ 机器人，忽略")
                    return
            item = IncomingMessage(
                message_id=message.message_id,
                chat_id=message.chat_id,
                chat_type=chat_type,
                text=text,
                mentioned=chat_type == "group",
            )
            logger.info(
                "收到飞书消息: chat_type=%s chat_id=%s text=%s",
                chat_type,
                message.chat_id,
                text[:80],
            )
            HANDOFF.put(item)
        except Exception:  # noqa: BLE001 - 回调里绝不能抛，否则影响 ACK
            logger.exception("处理飞书事件时出错")

    def ignore_read_receipt(data: Any) -> None:
        """「已读回执」事件不关心，注册空处理器避免刷 processor not found 错误日志。"""
        return None

    def card_action(data: Any) -> Any:
        """卡片按钮回调（长连接模式下同样能收到，不需要公网回调地址）。"""
        try:
            event = data.event
            action = getattr(event, "action", None)
            operator = getattr(event, "operator", None)
            context = getattr(event, "context", None)
            value = dict(getattr(action, "value", None) or {})
            record = {
                "time": datetime.now().isoformat(timespec="seconds"),
                "action_tag": getattr(action, "tag", None),
                "action_name": getattr(action, "name", None),
                "action_value": value,
                "operator_open_id": getattr(operator, "open_id", None),
                "message_id": getattr(context, "open_message_id", None),
                "chat_id": getattr(context, "open_chat_id", None),
            }
            logger.info("卡片按钮点击: %s", json.dumps(record, ensure_ascii=False))
            append_feedback(record)
            return P2CardActionTriggerResponse(
                toast=CallBackToast(type="info", content="感謝您的回饋，已記錄 🙏")
            )
        except Exception:  # noqa: BLE001
            logger.exception("处理卡片回调时出错")
            return P2CardActionTriggerResponse(
                toast=CallBackToast(type="error", content="回饋處理失敗")
            )

    return (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(handler)
        .register_p2_im_message_message_read_v1(ignore_read_receipt)
        .register_p2_card_action_trigger(card_action)
        .build()
    )


# 主线程的事件循环，供 SDK 线程投递任务
LOOP: asyncio.AbstractEventLoop | None = None
# SDK 线程 → 主线程的消息队列
HANDOFF: queue.Queue[IncomingMessage] = queue.Queue()


# ---------------------------------------------------------------- 回复

# 飞书开放平台 REST 端点
FEISHU_BASE = "https://open.feishu.cn/open-apis"
_TOKEN_CACHE: dict[str, tuple[float, str]] = {}


def _tenant_access_token(app_id: str, app_secret: str) -> str:
    """取 tenant_access_token 并缓存（飞书有效期 2 小时，提前 5 分钟刷新）。"""
    import time

    cached = _TOKEN_CACHE.get("token")
    if cached and time.time() - cached[0] < 6600:
        return cached[1]
    resp = httpx.post(
        f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10.0,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 tenant_access_token 失败: {data.get('msg')}")
    token = data["tenant_access_token"]
    _TOKEN_CACHE["token"] = (time.time(), token)
    return token


def reply_text(settings: Settings, message_id: str, text: str) -> None:
    """同步回复原消息（纯文本）。"""
    _send_reply(settings, message_id, text, None)


_TEMPLATE_CACHE: dict[str, str] = {}


def _load_template(settings: Settings) -> str:
    """读取卡片模板并缓存（每帧都会用到，避免重复读盘）。"""
    key = settings.card_raw_json_file or "<inline>"
    cached = _TEMPLATE_CACHE.get(key)
    if cached is not None:
        return cached
    raw = settings.card_raw_json
    if not raw and settings.card_raw_json_file:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), settings.card_raw_json_file)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
    _TEMPLATE_CACHE[key] = raw
    return raw


def build_card_content(
    settings: Settings,
    variables: dict[str, str],
    citations: "CitationIndex | None" = None,
    mermaid_images: list[tuple[str, str]] | None = None,
) -> str | None:
    """构造卡片消息的 content JSON。

    三种模式：
    - template：引用飞书卡片搭建工具里的模板（template_id + 版本号 + 变量）
    - raw     ：本地卡片 JSON 模板
    返回 None 表示当前配置下不启用卡片，退回纯文本。

    raw 模式支持两级替换：
    1. 模板里有占位符（{{content}} / ${content} / {{ content }}）→ 精确替换
    2. 模板里没有占位符 → 按语义智能插入（问题填 header.subtitle，
       答案插到「免责声明 / 引用提示」块之前）

    ``citations`` 非空时，答案正文里的 ``[ID:N]`` 会被改写为来源标注，
    并在卡片底部追加引用原文折叠面板。
    """
    if settings.card_mode == "template" and settings.card_template_id:
        data = {
            "type": "template",
            "data": {
                "template_id": settings.card_template_id,
                "template_version_name": settings.card_template_version or "1.0.0",
                "template_variable": {k: str(v) for k, v in variables.items()},
            },
        }
        return json.dumps(data, ensure_ascii=False)
    if settings.card_mode == "raw":
        raw = _load_template(settings)
        if raw:
            return render_card_json(raw, variables, settings, citations, mermaid_images)
    return None


# 占位符：{{name}} / ${name}，允许内部空格
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][\w]*)\s*\}\}|\$\{\s*([A-Za-z_][\w]*)\s*\}")

# 「免责声明 / 引用提示」类语义锚点：答案块插在它之前
_ANCHOR_RE = re.compile(
    r"AI\s*生成|僅供參考|仅供参考|以上內容由|以上内容由|本文由|本內容由|内容由\s*AI"
)


class _HtmlToCardText(HTMLParser):
    """把 nanzi 答案里的 HTML 片段转成飞书卡片能渲染的纯文本。

    飞书卡片的 markdown 组件不解析 HTML，也不支持 markdown 表格语法，
    所以 <table> 会被转成「单元格 ｜ 单元格」的分隔文本行。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.tables: dict[int, list[list[str]]] = {}
        self._table_index = -1
        self._rows: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "table":
            self._table_index += 1
            self._rows = []
            self.tables[self._table_index] = self._rows
            self.chunks.append(f"\n__CARD_TABLE_{self._table_index}__\n")
        elif tag == "tr" and self._rows is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br":
            self.chunks.append("\n")
        elif tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "caption"):
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "table":
            self._rows = None
            self._row = None
            self._cell = None
        elif tag == "tr" and self._row is not None and self._rows is not None:
            self._rows.append(self._row)
            self._row = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._cell is not None:
            self._cell.append(data)
        else:
            self.chunks.append(data)

    def result(self) -> str:
        text = "".join(self.chunks)
        for index, rows in self.tables.items():
            placeholder = f"__CARD_TABLE_{index}__"
            if placeholder not in text:
                continue
            text = text.replace(placeholder, _table_to_text(rows))
        return text


def _table_to_text(rows: list[list[str]]) -> str:
    """把 HTML 表格转成飞书能显示的分隔文本行。"""
    if not rows:
        return ""
    lines = []
    width = max(len(row) for row in rows)
    for index, row in enumerate(rows):
        cells = list(row) + [""] * (width - len(row))
        lines.append(" ｜ ".join(cells))
        if index == 0:
            lines.append("―" * (width * 4))
    return "\n".join(lines)


def sanitize_for_card(text: str) -> str:
    """清洗答案：HTML 片段转纯文本，&nbsp; 转空格，压缩多余空行。"""
    if not text:
        return ""
    cleaned = text.replace("&nbsp;", " ")
    if "<" in cleaned and ">" in cleaned:
        parser = _HtmlToCardText()
        try:
            parser.feed(cleaned)
            parser.close()
            cleaned = parser.result()
        except Exception:  # noqa: BLE001 - 解析失败就原样返回
            logger.exception("清洗 HTML 失败，回退为原文")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _iter_strings(node: Any):
    """递归产出节点里所有字符串值。"""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _iter_strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_strings(item)


def _replace_placeholders(node: Any, variables: dict[str, str]) -> bool:
    """就地替换所有占位符，返回是否发生过替换。"""
    replaced = False

    def _sub(match: re.Match) -> str:
        nonlocal replaced
        name = match.group(1) or match.group(2)
        if name in variables:
            replaced = True
            return str(variables[name])
        return match.group(0)

    if isinstance(node, dict):
        for key, value in node.items():
            if key == "content" and isinstance(value, str):
                node[key] = _PLACEHOLDER_RE.sub(_sub, value)
            else:
                _replace_placeholders(value, variables)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            if isinstance(item, str):
                node[index] = _PLACEHOLDER_RE.sub(_sub, item)
            else:
                _replace_placeholders(item, variables)
    return replaced


def _contains_placeholder(card: dict, name: str) -> bool:
    pattern = re.compile(
        r"\{\{\s*" + re.escape(name) + r"\s*\}\}|\$\{\s*" + re.escape(name) + r"\s*\}"
    )
    return any(pattern.search(text) for text in _iter_strings(card))


def _smart_insert(card: dict, variables: dict[str, str], settings: Settings) -> bool:
    """模板里没有占位符时的语义插入。

    - 问题 → header.subtitle（该模板正好留空）
    - 答案 → 作为新的 markdown 元素，插到「免责声明 / 引用提示」之前；
      找不到锚点则追加到 body 末尾。
    """
    question = variables.get(settings.card_var_question, "")
    answer = variables.get(settings.card_var_answer, "")

    header = card.setdefault("header", {})
    subtitle = header.get("subtitle")
    if isinstance(subtitle, dict) and not (subtitle.get("content") or "").strip():
        subtitle["content"] = question
    elif not isinstance(subtitle, dict):
        header["subtitle"] = {"tag": "plain_text", "content": question}

    body = card.get("body")
    if not isinstance(body, dict):
        body = card["body"] = {}
    elements = body.get("elements")
    if not isinstance(elements, list):
        elements = body["elements"] = []

    answer_element = {
        "tag": "markdown",
        "content": f"**問：** {question}\n\n{answer}",
        "text_align": "left",
        "text_size": "normal",
        "margin": "8px 0px 0px 0px",
    }

    insert_at = None
    for index, element in enumerate(elements):
        text = " ".join(_iter_strings(element))
        if _ANCHOR_RE.search(text):
            insert_at = index
            break
    if insert_at is None:
        elements.append(answer_element)
    else:
        elements.insert(insert_at, answer_element)
    body["elements"] = elements
    return True


def render_card_json(
    raw: str,
    variables: dict[str, str],
    settings: Settings,
    citations: "CitationIndex | None" = None,
    mermaid_images: list[tuple[str, str]] | None = None,
) -> str:
    """把卡片 JSON 模板渲染成最终 content。

    ``citations`` 非空时：
    1. 答案正文里的 ``[ID:N]`` 改写为 ``[《文档名》第X页]``（匹配不到则保留原样）
    2. 卡片底部追加引用原文折叠面板
    3. 整体超过飞书 30KB 上限时，降级为不含折叠面板（答案与来源标注保留）
    """
    try:
        card = json.loads(raw)
    except json.JSONDecodeError:
        # 不是合法 JSON 就退回纯文本替换
        for key, value in variables.items():
            raw = raw.replace("{{" + key + "}}", str(value))
        return raw

    answer_var = settings.card_var_answer
    has_answer_slot = _contains_placeholder(card, answer_var)
    question_var = settings.card_var_question
    has_question_slot = _contains_placeholder(card, question_var)

    # 答案先清洗（HTML → 飞书可渲染的纯文本），再填进卡片
    evidence_panel = None
    if answer_var in variables:
        variables = dict(variables)
        original_answer = sanitize_for_card(variables[answer_var])
        annotated_answer = original_answer
        if citations and settings.citation_evidence_enabled:
            # 角标 → 来源标注。必须在填入模板**之前**改写，否则占位符已被替换，
            # 再写一次会把内容追加重复。
            annotated_answer = citations.annotate(original_answer)
        variables[answer_var] = annotated_answer

        if citations and settings.citation_evidence_enabled:
            # 用改写前的正文定位引用（改写后已无 [ID:N]）
            evidence_panel = build_evidence_panel(
                citations,
                original_answer,
                sanitize=sanitize_for_card,
                max_chars_per_chunk=settings.citation_max_chars,
            )

    if has_answer_slot or has_question_slot:
        _replace_placeholders(card, variables)
    else:
        _smart_insert(card, variables, settings)

    # ---- mermaid 图：把代码块换成图片组件 ----
    if mermaid_images:
        _inject_mermaid_images(card, variables.get(answer_var, ""), mermaid_images)

    if evidence_panel is not None:
        body = card.get("body")
        if isinstance(body, dict) and isinstance(body.get("elements"), list):
            body["elements"].append(evidence_panel)

    rendered = json.dumps(card, ensure_ascii=False)
    if evidence_panel is not None and len(rendered.encode("utf-8")) > settings.card_max_bytes:
        # 体积超限：降级为不含折叠面板，答案与来源标注必须保留
        strip_evidence_panel(card)
        rendered = json.dumps(card, ensure_ascii=False)
        logger.warning("卡片超过 %d 字节，引用证据区已降级移除", settings.card_max_bytes)

    return rendered


def _inject_mermaid_images(
    card: dict[str, Any],
    answer_text: str,
    mermaid_images: list[tuple[str, str]],
) -> None:
    """把答案里的 mermaid 代码块替换成图片组件。

    答案元素会被拆成「文字段 / 图片 / 文字段…」的序列；渲染或上传失败的
    图降级为原始代码块（飞书 markdown 会显示成代码样式，不丢内容）。
    """
    from mermaid_render import build_image_element, split_answer_parts

    body = card.get("body")
    if not isinstance(body, dict):
        return
    elements = body.get("elements")
    if not isinstance(elements, list) or not answer_text:
        return

    parts = split_answer_parts(answer_text)
    if not any(kind == "mermaid" for kind, _ in parts):
        return

    # 找到承载答案的元素
    target = None
    for element in elements:
        if isinstance(element, dict) and element.get("tag") == "markdown":
            content = str(element.get("content") or "")
            if content and (content in answer_text or answer_text in content):
                target = element
                break
    if target is None:
        return

    image_index = 0
    new_elements: list[Any] = []
    for kind, payload in parts:
        if kind == "text":
            new_elements.append({"tag": "markdown", "content": payload})
            continue
        image_key = ""
        if image_index < len(mermaid_images):
            image_key = mermaid_images[image_index][1]
        image_index += 1
        if image_key:
            new_elements.append(build_image_element(image_key))
        else:
            # 渲染失败：降级展示代码块，保留内容
            new_elements.append(
                {"tag": "markdown", "content": f"```mermaid\n{payload}\n```"}
            )

    position = elements.index(target)
    body["elements"] = elements[:position] + new_elements + elements[position + 1 :]


def _send_reply(
    settings: Settings,
    message_id: str,
    text: str,
    variables: dict[str, str] | None,
) -> str | None:
    """发送回复；配置了卡片且传了 variables 就发卡片，否则发文本。

    返回新消息的 message_id（用于后续原地更新卡片）。
    """
    content = None
    msg_type = "text"
    if variables:
        content = build_card_content(settings, variables)
        if content is not None:
            msg_type = "interactive"
    if content is None:
        content = json.dumps({"text": text}, ensure_ascii=False)
    return _post_reply(settings, message_id, content, msg_type)


def _post_reply(
    settings: Settings,
    message_id: str,
    content: str,
    msg_type: str,
) -> str | None:
    """回复原消息，返回新消息的 message_id。"""
    token = _tenant_access_token(settings.app_id, settings.app_secret)
    resp = httpx.post(
        f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply",
        headers={"Authorization": f"Bearer {token}"},
        json={"content": content, "msg_type": msg_type},
        timeout=15.0,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"回复飞书消息失败: {data.get('msg')}")
    return (data.get("data") or {}).get("message_id")


def build_placeholder_card(settings: Settings, question: str) -> str | None:
    """「检索中」占位卡片，复用同一套模板，只换内容。"""
    if settings.card_mode == "off":
        return None
    raw = _load_template(settings)
    if not raw:
        return None
    return render_card_json(
        raw,
        {
            settings.card_var_answer: "🔍 正在檢索知識庫…",
            settings.card_var_question: question,
        },
        settings,
    )


# PATCH 卡片更新的实现，测试时可替换为假实现（避免真连飞书）
PATCH_IMPL = None


def patch_card(settings: Settings, message_id: str, content: str) -> None:
    """原地更新已发出的卡片内容（不产生新消息）。"""
    token = _tenant_access_token(settings.app_id, settings.app_secret)
    resp = httpx.patch(
        f"{FEISHU_BASE}/im/v1/messages/{message_id}",
        headers={"Authorization": f"Bearer {token}"},
        json={"content": content},
        timeout=15.0,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"更新卡片失败: {data.get('msg')}")


def fetch_robot_open_id(settings: Settings) -> str | None:
    """取机器人自身 open_id，用于识别群里是否 @ 了自己。"""
    try:
        token = _tenant_access_token(settings.app_id, settings.app_secret)
        resp = httpx.get(
            f"{FEISHU_BASE}/bot/v3/info",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        data = resp.json()
        if data.get("code") == 0:
            return (data.get("bot") or {}).get("open_id")
        logger.error("获取机器人 open_id 失败: %s", data.get("msg"))
    except Exception:  # noqa: BLE001
        logger.exception("获取机器人 open_id 失败")
    return None


# ---------------------------------------------------------------- 主流程

async def answer(
    settings: Settings,
    nanzi: NanziClient,
    store: ConversationStore,
    item: IncomingMessage,
    reply: Any,
) -> None:
    question = item.text[: settings.max_question_chars]
    agent_id = resolve_agent_id(settings, question)

    def card_vars(answer: str) -> dict[str, str]:
        return {
            settings.card_var_answer: answer,
            settings.card_var_question: question,
        }

    # 与知识库完全无关的问题（天气、闲聊等）：直接回固定句，不询问 nanzi。
    # 既省掉一次必然无果的检索，也避免模型给出冗长的「未检索到」解释。
    if settings.irrelevant_shortcut and is_irrelevant(question):
        logger.info("意图短路：问题与知识库无关 → 直接回固定句")
        await reply(
            item.message_id,
            settings.unanswered_text,
            card_vars(settings.unanswered_text),
        )
        return

    if settings.mode == "retrieval":
        # 纯检索：约 1 秒返回原始片段 + 来源，不跑 Agent、不做总结
        started = time.monotonic()
        try:
            result = await nanzi.search_knowledge(question, top_k=settings.top_k)
        except NanziMcpError as exc:
            logger.error("检索失败: %s", exc)
            await reply(item.message_id, f"❌ 知识库查询失败：{exc}")
            return
        elapsed = time.monotonic() - started
        content = format_chunks(result)
        logger.info("检索模式回复: 片段数=%d 耗时=%.2fs", len(result.get("results") or []), elapsed)
        await reply(item.message_id, content, card_vars(content))
        return

    conversation_id = store.get(item.chat_id)

    if settings.mode == "stream":
        await answer_stream(settings, store, item, reply, question, conversation_id, agent_id)
        return

    placeholder_id: str | None = None
    if settings.ack_first:
        # 先回一张「检索中」占位卡片，拿到答案后原地替换，不产生第二条消息
        placeholder_id = await reply(
            item.message_id,
            settings.placeholder_text,
            {
                settings.card_var_answer: settings.placeholder_text,
                settings.card_var_question: question,
            },
        )
        logger.info("已发送占位卡片: message_id=%s", placeholder_id)

    try:
        result = await nanzi.ask_agent(
            question, conversation_id=conversation_id, agent_id=agent_id
        )
    except NanziMcpError as exc:
        logger.error("调用 nanzi 失败: %s", exc)
        await reply(item.message_id, f"❌ 知识库查询失败：{exc}")
        if placeholder_id:
            await update_placeholder(settings, placeholder_id, f"❌ 查詢失敗：{exc}")
        return
    except Exception:  # noqa: BLE001
        logger.exception("查询过程异常")
        await reply(item.message_id, "❌ 查询过程出错，请稍后重试。")
        return

    new_conversation_id = result.get("conversation_id")
    if new_conversation_id:
        store.set(item.chat_id, new_conversation_id)
    content = normalize_unanswered(
        (result.get("content") or "").strip(), settings
    )
    logger.info("回复飞书消息: message_id=%s 长度=%d", item.message_id, len(content))

    if placeholder_id and settings.card_mode != "off":
        # 原地把占位卡片换成答案卡片（占位内容被覆盖，不留第二条消息）
        # 不用撤回：飞书撤回会显示「XX 撤回了一条消息」的系统提示，无法去掉。
        card_content = build_card_content(settings, card_vars(content))
        if card_content:
            await update_placeholder(settings, placeholder_id, card_content)
            return
    await reply(item.message_id, content, card_vars(content))


async def update_placeholder(settings: Settings, message_id: str, content: str) -> None:
    """原地更新卡片。content 传普通文本则渲染成一张简单卡片。"""
    try:
        if content.lstrip().startswith("{"):
            payload = content
        else:
            card = {
                "schema": "2.0",
                "header": {
                    "title": {"tag": "plain_text", "content": "📚 知識庫問答"},
                    "template": "blue",
                },
                "body": {"elements": [{"tag": "markdown", "content": content}]},
            }
            payload = json.dumps(card, ensure_ascii=False)
        impl = PATCH_IMPL or patch_card
        await LOOP.run_in_executor(None, impl, settings, message_id, payload)
    except Exception:  # noqa: BLE001
        logger.exception("更新占位卡片失败")


async def answer_stream(
    settings: Settings,
    store: ConversationStore,
    item: IncomingMessage,
    reply: Any,
    question: str,
    conversation_id: str | None,
    agent_id: str,
) -> None:
    """流式（打字机）模式。

    读 nanzi v1 chat 的 SSE，把增量文本推送到同一张卡片上。

    关键设计（实测飞书 PATCH 单次往返 582ms，是固定开销，无法优化）：
    - **推送与消费解耦**：SSE 消费只更新「最新快照」并唤醒后台推送任务，
      绝不在消费循环里 await 网络请求，否则 PATCH 延迟会拖慢模型生成。
    - **只保留最新快照**：快照式推送天然丢弃过期帧，不会越推越慢。
    - **按字符数节流**：PATCH 一帧要 582ms，帧数必须克制（每增长 N 字符才推）。
    - **最终答案抢占**：promote 到达时立即推正式答案，不等中间帧推完。
    """
    from nanzi_stream import NanziStreamClient
    from mermaid_render import prepare_mermaid_images

    if not settings.nanzi_api_key:
        await reply(item.message_id, "❌ 流式模式需要配置 NANZI_API_KEY")
        return

    client = NanziStreamClient(
        settings.nanzi_base_url,
        settings.nanzi_api_key,
        agent_id=settings.agent_id,
        knowledge_dataset_ids=settings.knowledge_base_ids,
    )

    placeholder_content = build_placeholder_card(settings, question)
    message_id: str | None = None
    if placeholder_content:
        # 走 reply 回调发送，测试时可替换（不直连飞书 API）
        message_id = await reply(
            item.message_id,
            settings.placeholder_text,
            {
                settings.card_var_answer: settings.placeholder_text,
                settings.card_var_question: question,
            },
        )
        logger.info("已发送占位卡片: message_id=%s", message_id)

    def card_vars(answer: str) -> dict[str, str]:
        return {
            settings.card_var_answer: answer,
            settings.card_var_question: question,
        }

    # 引用元数据：citation 事件的 data[] 元素（id ↔ 答案里的 [ID:N]）
    citation_chunks: list[dict[str, Any]] = []
    citation_index = CitationIndex()
    # mermaid 图片：最终答案里若有 ```mermaid 块，渲染成图片后随最终帧推送
    mermaid_images: list[tuple[str, str]] = []
    rendered_mermaid_for: list[str] = [""]

    async def push(
        text: str, cursor: bool = False, with_evidence: bool = False
    ) -> None:
        if not message_id:
            return
        body = text + ("▍" if cursor else "")
        # 只有最终答案才带引用证据：中间帧是逐字增量，角标可能尚未成型，
        # 替换会错乱（见 design.md D3）
        citations = citation_index if with_evidence else None
        images = mermaid_images if with_evidence else None
        content = build_card_content(settings, card_vars(body), citations, images)
        if content:
            await update_placeholder(settings, message_id, content)

    # 快照式推送：latest 是最新文本，wakeup 唤醒后台推送任务
    latest = [""]
    is_final = [False]
    final_answer_holder = [None]
    final_pushed = asyncio.Event()
    wakeup = asyncio.Event()

    async def pusher() -> None:
        last_pushed = ""
        while True:
            await wakeup.wait()
            wakeup.clear()
            text = latest[0]
            if text == last_pushed:
                continue
            if (
                not is_final[0]
                and last_pushed
                and len(text) - len(last_pushed) < settings.stream_min_chars
            ):
                # 增量太小，等下一次唤醒（新的内容到达会再唤醒）。
                # 首帧无条件推——否则用户会盯着空白卡片等到累积够字数。
                continue
            await push(text, cursor=not is_final[0], with_evidence=is_final[0])
            last_pushed = text
            if is_final[0] and text == final_answer_holder[0]:
                final_pushed.set()

    pusher_task = asyncio.create_task(pusher())

    buffer: list[str] = []
    final_answer: str | None = None
    try:
        async for event in client.stream(
            question, conversation_id=conversation_id, agent_id=agent_id
        ):
            if event.kind == "narration":
                buffer.append(event.text)
                if not is_final[0]:
                    # 已经拿到答案后，后续叙述不再覆盖卡片（否则会把答案冲掉）
                    latest[0] = "".join(buffer)
                    wakeup.set()
            elif event.kind == "citation":
                # 引用元数据：与答案同源的一次检索结果，id 与答案里的 [ID:N] 对应
                for chunk in event.payload or []:
                    if isinstance(chunk, dict):
                        citation_chunks.append(chunk)
            elif event.kind == "answer":
                # 长版 Agent 会多次 promote（分段提升），**不能**在第一个就收流，
                # 否则答案会被截断。这里先推一次让用户早看到，继续读到流尾，
                # 用最后一个（最完整）的 promote 作为最终答案。
                # 先用已收集的 citation 建索引，再唤醒推送（保证最终帧带证据）
                citation_index = CitationIndex(citation_chunks)
                logger.info(
                    "收集到引用元数据 %d 条（答案引用 %d 处）",
                    len(citation_index),
                    len(citation_index.referenced_ids(event.text)),
                )
                logger.debug(
                    "引用元数据明细: %s",
                    [
                        {
                            "id": chunk.get("id"),
                            "doc_name": chunk.get("doc_name"),
                            "page_no": chunk.get("page_no"),
                        }
                        for chunk in citation_chunks
                    ],
                )
                final_answer = normalize_unanswered(event.text, settings)
                # mermaid 渲染在推帧前完成（每张约 3 秒），这样用户看到的就是
                # 带图的最终卡片，不会先看到代码块再被覆盖
                if final_answer != rendered_mermaid_for[0]:
                    rendered_mermaid_for[0] = final_answer
                    mermaid_images = await prepare_mermaid_images(
                        settings, final_answer
                    )
                    if mermaid_images:
                        logger.info(
                            "已渲染 mermaid 图 %d 张", len(mermaid_images)
                        )
                final_answer_holder[0] = final_answer
                latest[0] = final_answer
                is_final[0] = True
                wakeup.set()
            elif event.kind == "error":
                await reply(item.message_id, f"❌ {event.text}")
                pusher_task.cancel()
                return
    except Exception as exc:  # noqa: BLE001
        logger.exception("流式调用失败: %s", exc)
        await reply(item.message_id, f"❌ 流式查询失败：{exc}")
        pusher_task.cancel()
        return

    if final_answer:
        logger.info("流式完成: 增量 %d 段, 答案 %d 字符", len(buffer), len(final_answer))
        latest[0] = final_answer
        final_answer_holder[0] = final_answer
        is_final[0] = True
        wakeup.set()
        try:
            await asyncio.wait_for(final_pushed.wait(), timeout=20)
        except asyncio.TimeoutError:
            logger.warning("最终答案推送超时")
    else:
        latest[0] = "".join(buffer).strip() or settings.unanswered_text
        final_answer_holder[0] = latest[0]
        is_final[0] = True
        wakeup.set()
        try:
            await asyncio.wait_for(final_pushed.wait(), timeout=20)
        except asyncio.TimeoutError:
            logger.warning("兜底答案推送超时")

    pusher_task.cancel()


def format_chunks(result: dict[str, Any]) -> str:
    """把 knowledge_search 的片段整理成可读文本，带文档名与页码。"""
    chunks = result.get("results") or []
    if not chunks:
        return "🔍 知识库里没有找到相关内容。"
    lines = [f"🔍 知识库检索结果（{len(chunks)} 条片段）："]
    for index, chunk in enumerate(chunks, 1):
        doc = chunk.get("doc_name") or "未知文档"
        page = chunk.get("page_no")
        similarity = chunk.get("similarity")
        location = f"{doc}" + (f" p.{page}" if page else "")
        score = f" · 相似度 {similarity:.3f}" if isinstance(similarity, (int, float)) else ""
        content = (chunk.get("content") or "").strip()
        lines.append(f"\n**{index}. {location}**{score}\n{content}")
    lines.append("\n——以上为知识库原文片段，未做归纳。")
    return "\n".join(lines)


async def run(settings: Settings) -> None:
    nanzi = NanziClient(
        settings.nanzi_endpoint,
        settings.nanzi_token,
        agent_id=settings.agent_id,
        knowledge_base_ids=settings.knowledge_base_ids,
    )
    store = ConversationStore()

    robot_open_id_holder: list[str] = []
    event_handler = build_event_handler(settings, robot_open_id_holder)
    ws_client = lark.ws.Client(
        settings.app_id,
        settings.app_secret,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )

    async def reply(message_id: str, text: str, variables: dict[str, str] | None = None) -> str | None:
        return await LOOP.run_in_executor(
            None, lambda: _send_reply(settings, message_id, text, variables)
        )

    async def worker() -> None:
        while True:
            item = await LOOP.run_in_executor(None, HANDOFF.get)
            # 单条消息的异常绝不能带崩整个服务——否则机器人会在收到第一条
            # 消息时静默退出，用户只看到「发了消息没反应」。
            try:
                await answer(settings, nanzi, store, item, reply)
            except Exception:  # noqa: BLE001
                logger.exception("处理消息时出错（已隔离，服务继续运行）")
                try:
                    await reply(item.message_id, "❌ 处理消息时出错，请稍后重试。")
                except Exception:  # noqa: BLE001
                    logger.exception("回复错误提示失败")

    worker_task = asyncio.create_task(worker())

    # SDK 的长连接在独立线程里跑（client.start() 阻塞）
    def run_sdk() -> None:
        try:
            ws_client.start()
        except Exception:  # noqa: BLE001
            logger.exception("飞书长连接异常退出")

    threading.Thread(target=run_sdk, name="lark-ws", daemon=True).start()

    open_id = await LOOP.run_in_executor(None, fetch_robot_open_id, settings)
    if open_id:
        robot_open_id_holder.append(open_id)
        logger.info("机器人 open_id: %s", open_id)
    else:
        logger.warning("未能获取机器人 open_id，群聊中将按「有 @ 即响应」处理")

    logger.info("服务已启动，等待飞书消息…（Ctrl+C 退出）")
    try:
        await worker_task
    except asyncio.CancelledError:
        pass


async def cardtest(settings: Settings, chat_id: str, question: str | None = None) -> int:
    """往指定会话发一张测试卡片。

    不带 question 时用假数据；带 question 时走真实 nanzi 检索，填入真实答案。
    """
    if question:
        nanzi = NanziClient(
            settings.nanzi_endpoint,
            settings.nanzi_token,
            agent_id=settings.agent_id,
            knowledge_base_ids=settings.knowledge_base_ids,
        )
        started = time.monotonic()
        try:
            result = await nanzi.ask_agent(question)
        except NanziMcpError as exc:
            print(f"调用 nanzi 失败: {exc}")
            return 1
        answer = (result.get("content") or "").strip()
        print(f"真实答案已获取（{len(answer)} 字符，耗时 {time.monotonic() - started:.1f}s）")
    else:
        answer = "这是测试答案。真实运行时会填入知识库检索结果。"

    content = build_card_content(
        settings,
        {
            settings.card_var_answer: answer,
            settings.card_var_question: question or "这是测试问题。",
        },
    )
    if content is None:
        print("卡片未启用：检查 FEISHU_CARD_MODE / FEISHU_CARD_TEMPLATE_ID 配置")
        return 1
    token = _tenant_access_token(settings.app_id, settings.app_secret)
    resp = httpx.post(
        f"{FEISHU_BASE}/im/v1/messages?receive_id_type=chat_id",
        headers={"Authorization": f"Bearer {token}"},
        json={"receive_id": chat_id, "msg_type": "interactive", "content": content},
        timeout=15.0,
    )
    data = resp.json()
    if data.get("code") != 0:
        print(f"发送失败: {data.get('code')} {data.get('msg')}")
        return 1
    print("卡片已发送到", chat_id)
    print("message_id:", (data.get("data") or {}).get("message_id"))
    return 0


def cardpreview(settings: Settings, question: str, answer: str) -> int:
    """本地预览渲染结果，不发飞书。"""
    raw = settings.card_raw_json
    if not raw and settings.card_raw_json_file:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), settings.card_raw_json_file)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
    if not raw:
        print("没有找到卡片模板，检查 FEISHU_CARD_RAW_JSON_FILE")
        return 1
    rendered = render_card_json(
        raw,
        {
            settings.card_var_answer: answer,
            settings.card_var_question: question,
        },
        settings,
    )
    card = json.loads(rendered)
    header = card.get("header") or {}
    print("header.title   :", (header.get("title") or {}).get("content"))
    print("header.subtitle:", (header.get("subtitle") or {}).get("content"))
    print("body 元素顺序:")
    elements = (card.get("body") or {}).get("elements") or []
    for index, element in enumerate(elements):
        tag = element.get("tag")
        texts = [t for t in _iter_strings(element)]
        preview = " | ".join(t.strip().replace("\n", " ") for t in texts if t.strip())[:70]
        print(f"  [{index}] {tag:<12} {preview}")
    print(f"\n渲染后长度: {len(rendered)} 字符")
    return 0


async def selftest(settings: Settings, question: str) -> int:
    nanzi = NanziClient(
        settings.nanzi_endpoint,
        settings.nanzi_token,
        agent_id=settings.agent_id,
        knowledge_base_ids=settings.knowledge_base_ids,
    )
    try:
        result = await nanzi.ask_agent(question)
    except NanziMcpError as exc:
        logger.error("自检失败: %s", exc)
        return 1
    print(result.get("content", ""))
    print(f"\n[conversation_id] {result.get('conversation_id')}")
    return 0


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="飞书 → nanzi 知识库问答中转服务")
    parser.add_argument("--selftest", nargs="?", const="你好", help="只测 nanzi 侧，不连飞书")
    parser.add_argument("--cardtest", metavar="CHAT_ID", help="往指定会话发一张测试卡片")
    parser.add_argument("--question", help="配合 --cardtest 使用：填入真实答案而非假数据")
    parser.add_argument("--cardpreview", metavar="QUESTION", help="本地预览卡片渲染结果，不发送")
    args = parser.parse_args()

    settings = build_settings()
    if args.cardpreview:
        return cardpreview(
            settings,
            args.cardpreview,
            "這是預覽用的答案內容，用於確認智慧插入的位置是否正確。",
        )
    if args.cardtest:
        return asyncio.run(cardtest(settings, args.cardtest, args.question))
    if args.selftest is not None:
        return asyncio.run(selftest(settings, args.selftest))

    global LOOP
    LOOP = asyncio.new_event_loop()
    asyncio.set_event_loop(LOOP)
    try:
        LOOP.run_until_complete(run(settings))
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，退出")
    finally:
        LOOP.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
