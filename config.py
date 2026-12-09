"""配置。

分三块：**渠道**（飞书）、**后端**（agent 服务）、**呈现**（卡片与行为）。
换后端只改 ``GATEWAY_BACKEND``，其余配置不动。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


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
class ChannelConfig:
    """飞书渠道配置。"""

    app_id: str
    app_secret: str
    reply_only_when_mentioned: bool = True


@dataclass(frozen=True)
class BackendConfig:
    """agent 后端配置。

    ``kind`` 为 ``nanzi`` 或 ``openai_compat``；其余字段按 kind 取用。
    """

    kind: str = "nanzi"
    # nanzi
    base_url: str = "http://localhost:8001"
    api_key: str = ""
    agent_id: str = ""
    agent_id_long: str = ""
    route_keywords: list[str] = field(default_factory=list)
    knowledge_base_ids: list[str] = field(default_factory=list)
    mcp_endpoint: str = ""
    mcp_token: str = ""
    # openai 兼容
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = ""
    openai_system_prompt: str = ""
    # EKA（Enterprise-Knowledge-Agent，问知识链路）
    eka_base_url: str = "http://127.0.0.1:8001"
    eka_timeout: float = 300.0
    eka_mode: str = "knowledge"
    eka_knowledge_dataset_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RenderConfig:
    """呈现与行为配置。"""

    mode: str = "stream"  # stream | agent | retrieval
    card_template: str = ""  # 空 = 用 channels/feishu/cards.py 里的内置模板
    card_var_answer: str = "content"
    card_var_question: str = "question"
    evidence_enabled: bool = True
    max_chars_per_chunk: int = 400
    card_max_bytes: int = 30 * 1024
    placeholder_text: str = "🔍 正在檢索知識庫…"
    ack_first: bool = True
    unanswered_text: str = "当前知识库未检索到相关内容。"
    irrelevant_shortcut: bool = True
    stream_push_interval: float = 0.4
    stream_min_chars: int = 80
    min_frame_interval: float = 0.25   # 相邻两帧的最小间隔（秒）
    retrieval_top_k: int = 5
    mermaid_enabled: bool = True
    mermaid_timeout: float = 30.0
    mermaid_cache_dir: str = ""   # 空 = 用 ~/.cache/feishu-gateway/mermaid
    max_question_chars: int = 2000


@dataclass(frozen=True)
class Settings:
    channel: ChannelConfig
    backend: BackendConfig
    render: RenderConfig

    def agent_for(self, question: str) -> str:
        """意图路由：命中关键词走长版 agent，否则走速答版。"""
        target = self.backend.agent_id
        if self.backend.agent_id_long and self.backend.agent_id_long != target:
            lowered = question.lower()
            for keyword in self.backend.route_keywords:
                if keyword.lower() in lowered:
                    return self.backend.agent_id_long
        return target


def _split_list(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def build_settings(env_path: str = ".env") -> Settings:
    load_env(env_path)

    missing = [
        name
        for name in ("FEISHU_APP_ID", "FEISHU_APP_SECRET")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit(f"缺少必填环境变量: {', '.join(missing)}（见 .env）")

    mode = os.environ.get("NANZI_MODE", "stream").strip().lower()
    if mode not in ("agent", "retrieval", "stream"):
        raise SystemExit("NANZI_MODE 只能是 agent / retrieval / stream")

    eka_mode = os.environ.get("EKA_MODE", "knowledge").strip().lower()
    if eka_mode != "knowledge":
        # 查数据（ChatBI）链路本期没接：chatbi_* 事件没有翻译，配成 data
        # 会跑出一张空卡片（显示「未检索到」），那是误导而不是报错。
        # 要接查数据，先实现 chatbi 事件翻译再加这个取值。
        raise SystemExit(
            "EKA_MODE 只能是 knowledge（查数据链路尚未接入，EKA_MODE=data 会给出误导性回答）"
        )

    channel = ChannelConfig(
        app_id=os.environ["FEISHU_APP_ID"],
        app_secret=os.environ["FEISHU_APP_SECRET"],
        reply_only_when_mentioned=os.environ.get(
            "REPLY_IN_GROUP_ONLY_WHEN_MENTIONED", "1"
        )
        in ("1", "true", "yes"),
    )

    backend = BackendConfig(
        kind=os.environ.get("GATEWAY_BACKEND", "nanzi").strip().lower(),
        base_url=os.environ.get("NANZI_BASE_URL", "http://localhost:8001").rstrip("/"),
        api_key=os.environ.get("NANZI_API_KEY", "").strip(),
        agent_id=os.environ.get("NANZI_AGENT_ID", "").strip(),
        agent_id_long=os.environ.get("NANZI_AGENT_ID_LONG", "").strip(),
        route_keywords=_split_list(os.environ.get("NANZI_ROUTE_KEYWORDS", "")),
        knowledge_base_ids=_split_list(os.environ.get("NANZI_KNOWLEDGE_BASE_IDS", "")),
        mcp_endpoint=os.environ.get("NANZI_MCP_ENDPOINT", "").strip(),
        mcp_token=os.environ.get("NANZI_MCP_TOKEN", "").strip(),
        openai_base_url=os.environ.get("OPENAI_BASE_URL", "").strip(),
        openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
        openai_model=os.environ.get("OPENAI_MODEL", "").strip(),
        openai_system_prompt=os.environ.get("OPENAI_SYSTEM_PROMPT", "").strip(),
        eka_base_url=os.environ.get(
            "EKA_BASE_URL", "http://127.0.0.1:8001"
        ).rstrip("/"),
        eka_timeout=float(os.environ.get("EKA_TIMEOUT", "300")),
        eka_mode=eka_mode,
        eka_knowledge_dataset_ids=_split_list(
            os.environ.get("EKA_KNOWLEDGE_DATASET_IDS", "")
        ),
    )

    # 意图短路：与知识库完全无关的问题不询问后端。
    # EKA 服务端自己就有 intent 分流（越界/闲聊直接拒答），本地再短路一遍
    # 会与它打架——所以 EKA 后端下默认关闭，除非显式配置打开。
    irrelevant_raw = os.environ.get("IRRELEVANT_SHORTCUT", "").strip()
    if not irrelevant_raw:
        # 空字符串与未设置同义——.env 里留空就是「按后端默认」
        irrelevant_shortcut = backend.kind != "eka"
    else:
        irrelevant_shortcut = irrelevant_raw in ("1", "true", "yes")

    render = RenderConfig(
        mode=mode,
        card_template=os.environ.get("FEISHU_CARD_RAW_JSON_FILE", "").strip(),
        card_var_answer=os.environ.get("FEISHU_CARD_VAR_ANSWER", "content"),
        card_var_question=os.environ.get("FEISHU_CARD_VAR_QUESTION", "question"),
        evidence_enabled=os.environ.get("CITATION_EVIDENCE_ENABLED", "1")
        in ("1", "true", "yes"),
        max_chars_per_chunk=int(os.environ.get("CITATION_MAX_CHARS", "400")),
        card_max_bytes=int(os.environ.get("CARD_MAX_BYTES", str(30 * 1024))),
        placeholder_text=os.environ.get("PLACEHOLDER_TEXT", "🔍 正在檢索知識庫…"),
        ack_first=os.environ.get("ACK_FIRST", "1") in ("1", "true", "yes"),
        unanswered_text=os.environ.get(
            "UNANSWERED_TEXT", "当前知识库未检索到相关内容。"
        ),
        irrelevant_shortcut=irrelevant_shortcut,
        stream_push_interval=float(os.environ.get("STREAM_PUSH_INTERVAL", "0.4")),
        stream_min_chars=int(os.environ.get("STREAM_MIN_CHARS", "80")),
        min_frame_interval=float(os.environ.get("MIN_FRAME_INTERVAL", "0.25")),
        retrieval_top_k=int(os.environ.get("RETRIEVAL_TOP_K", "5")),
        mermaid_enabled=os.environ.get("MERMAID_ENABLED", "1") in ("1", "true", "yes"),
        mermaid_timeout=float(os.environ.get("MERMAID_TIMEOUT", "30")),
        mermaid_cache_dir=os.environ.get("MERMAID_CACHE_DIR", "").strip(),
        max_question_chars=int(os.environ.get("MAX_QUESTION_CHARS", "2000")),
    )

    return Settings(channel=channel, backend=backend, render=render)
