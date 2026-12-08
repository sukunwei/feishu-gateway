# EKA 知识问答后端 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 给 feishu-gateway 加一个 EKA（Enterprise-Knowledge-Agent）后端适配器，让飞书机器人在知识问答链路上跑 EKA 的问知识能力——打字机答案、`[ID:n]` 角标归并、引用证据折叠面板、可折叠思考过程、多轮追问。

**Architecture:** 新增 `backends/eka.py`，实现既有 `core.agent.AgentBackend` 协议：把 EKA `POST /api/chat/stream` 的 SSE 事件翻译成网关的 `AgentEvent`。核心层与渲染层不认识 EKA——除「思考过程面板」外全部复用现有渲染。编排层 `app.py` 只做四件事：接住新事件、记 conversation_id、错误原地覆盖、EKA 下跳过未命中压平。

**Tech Stack:** Python 3.11+、`httpx`（SSE 流）、`lark-oapi`（飞书，现状）、pytest（测试）、无新增第三方依赖。

**Spec:** `docs/superpowers/specs/2026-12-07-eka-backend-design.md`

## Global Constraints

- Python 3.11+，**不新增任何第三方依赖**（SSE 用 `httpx`，测试用 `httpx.MockTransport`）。
- 飞书卡片 `content` 硬上限 30KB——超限必须降级，**答案正文永远保留**。
- 引用角标约定 `[ID:n]`（EKA 的 prompt 与网关的归并规则共用），证据面板用**归并前**的原文定位切片。
- EKA 请求固定带 `mode="knowledge"`，把 ChatBI 查数据链路挡在门外。
- SSE 用**分项超时** `httpx.Timeout(connect=10.0, read=EKA_TIMEOUT, write=10.0, pool=10.0)`——统一小超时会切断长生成。
- 测试文件沿用现有风格：`sys.path.insert(0, ...)` + 顶层 `test_` 函数，可用 pytest 跑。
- 既有测试（`test_citation` / `test_ws_dispatch` / `test_mermaid_cache` / `test_tables`）必须保持全绿。

## Review Focus

以下情形是规格暗示、但最容易在实现里悄悄坏掉的，逐条在对应任务里有测试钉住：

1. **生成超过 30 秒时被客户端超时切断** → Task 2 断言分项超时（read 取 `EKA_TIMEOUT`）。
2. **思考文本超长撑爆 30KB 卡片** → Task 4：截断 + 「先摘思考面板、再摘证据面板」的降级顺序。
3. **EKA 的零命中/越界拒答文案被网关压平成一句固定提示** → Task 5：EKA 后端下原文案原样保留。
4. **越界/闲聊路径没有 `retrieval` 事件** → 拿不到 conversation_id → Task 5：第二轮不得带上上一轮的 id。
5. **误发 `kind="answer"` 事件** → 网关会用它覆盖累积正文，丢掉已到达的增量 → Task 2：事件序列里不得出现 `answer`。

---

### Task 1: EKA 事件翻译（纯函数）

**Files:**
- Create: `backends/eka.py`
- Test: `tests/test_eka_backend.py`

**Interfaces:**
- Consumes: `core.agent.AgentEvent`（`kind` 取值 `narration` / `citation` / `reasoning` / `status` / `meta` / `error`）、`core.agent.Citation.from_dict`
- Produces: `backends.eka.translate_event(event: dict) -> list[AgentEvent]`（模块级纯函数，后续任务复用）

事件映射（**逐条照抄，不要自由发挥**）：

| EKA `type` | 网关事件 |
| --- | --- |
| `delta` | `AgentEvent(kind="narration", text=event["content"])`；content 为空则不产出 |
| `citations` | `AgentEvent(kind="citation", citations=[Citation.from_dict(c) for c in event["citations"] if isinstance(c, dict)])` |
| `reasoning_content` | `AgentEvent(kind="reasoning", text=event["content"])` |
| `thinking` | `AgentEvent(kind="status", payload=event)` |
| `retrieval` | `AgentEvent(kind="meta", payload=event)` |
| `intent` | `AgentEvent(kind="meta", payload=event)` |
| `keepalive` | 不产出 |
| `error` | `AgentEvent(kind="error", text=str(event.get("message") or ""), payload={"stage": event.get("stage")})` |
| `done` | `AgentEvent(kind="status", payload=event)`（payload 含 `turn_id`，编排层记日志） |
| 其它 / 缺 `type` | 不产出 |

**注意**：`reasoning` 与 `status` 这两个 kind **已经存在**（`backends/nanzi.py` 在用），不要新造 `thinking` kind。

- [ ] **Step 1: 写失败的测试**

`tests/test_eka_backend.py`：

```python
"""EKA 后端的事件翻译与 SSE 消费测试（不依赖 EKA 在跑）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backends.eka import translate_event  # noqa: E402


def test_delta_becomes_narration():
    events = translate_event({"type": "delta", "content": "产假 128 天"})
    assert len(events) == 1
    assert events[0].kind == "narration"
    assert events[0].text == "产假 128 天"


def test_empty_delta_produces_nothing():
    assert translate_event({"type": "delta", "content": ""}) == []


def test_citations_become_citation_event():
    events = translate_event({
        "type": "citations",
        "citations": [{
            "id": "1", "doc_name": "jd-policy.pdf", "content": "原文片段",
            "page_no": 24, "similarity": 0.83,
        }],
    })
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
    events = translate_event({
        "type": "retrieval", "conversation_id": "c-1", "hit_count": 3,
    })
    assert events[0].kind == "meta"
    assert events[0].payload["conversation_id"] == "c-1"


def test_intent_becomes_meta_event():
    events = translate_event({"type": "intent", "intent": "OUT_OF_SCOPE", "allowed": False})
    assert events[0].kind == "meta"


def test_keepalive_produces_nothing():
    assert translate_event({"type": "keepalive"}) == []


def test_error_becomes_error_event_with_stage():
    events = translate_event({"type": "error", "stage": "retrieval", "message": "检索范围为空"})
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_eka_backend.py -v`
Expected: FAIL —— `ModuleNotFoundError: No module named 'backends.eka'`

- [ ] **Step 3: 实现 `backends/eka.py` 的翻译部分**

文件头写模块 docstring，说明「EKA 的 delta 就是答案正文，因此不产出 answer 事件」这条关键约定。

```python
def translate_event(event: dict[str, Any]) -> list[AgentEvent]:
    """EKA 的 SSE 事件 → 网关通用事件。"""
    etype = event.get("type")
    if etype == "delta":
        text = event.get("content") or ""
        return [AgentEvent(kind="narration", text=text)] if text else []
    if etype == "citations":
        return [AgentEvent(kind="citation", citations=[
            Citation.from_dict(item)
            for item in (event.get("citations") or [])
            if isinstance(item, dict)
        ])]
    if etype == "reasoning_content":
        text = event.get("content") or ""
        return [AgentEvent(kind="reasoning", text=text)] if text else []
    if etype in ("thinking", "done"):
        return [AgentEvent(kind="status", payload=event)]
    if etype in ("retrieval", "intent"):
        return [AgentEvent(kind="meta", payload=event)]
    if etype == "error":
        return [AgentEvent(kind="error", text=str(event.get("message") or ""),
                           payload={"stage": event.get("stage")})]
    return []
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_eka_backend.py -v`
Expected: PASS（13 个用例）

- [ ] **Step 5: 补 `core/agent.py` 的 `AgentEvent` 文档**

`AgentEvent` 的 docstring 目前只列了 `narration` / `answer` / `citation` / `meta` / `error`，
但代码里已经在用 `reasoning`（nanzi 的思考文本）与 `status`（运行状态）。把这两项补进
docstring 的 kind 取值列表，说明 `reasoning` = 模型思考文本增量、`status` = 状态帧
（payload 携带），避免后来人再造一个 `thinking` kind。

- [ ] **Step 6: 提交**

```bash
git add backends/eka.py core/agent.py tests/test_eka_backend.py
git commit -m "feat(eka): EKA 事件翻译为网关通用事件"
```

---

### Task 2: SSE 流消费与请求体

**Files:**
- Modify: `backends/eka.py`
- Test: `tests/test_eka_backend.py`

**Interfaces:**
- Consumes: Task 1 的 `translate_event`
- Produces: `backends.eka.EkaBackend`，签名：
  ```python
  class EkaBackend:
      name = "eka"
      def __init__(self, base_url: str, *, timeout: float = 300.0, mode: str = "knowledge",
                   knowledge_dataset_ids: list[str] | None = None,
                   transport: httpx.AsyncBaseTransport | None = None) -> None
      def _body(self, question: str, conversation_id: str | None) -> dict[str, Any]
      async def stream(self, question: str, *, conversation_id: str | None = None) -> AsyncIterator[AgentEvent]
      async def close(self) -> None
  ```

请求体固定为：

```python
{"question": question, "mode": self.mode}
# knowledge_dataset_ids 非空时加上 "knowledge_dataset_ids": [...]
# conversation_id 非空时加上 "conversation_id": conversation_id
```

- [ ] **Step 1: 写失败的测试**

追加到 `tests/test_eka_backend.py`：

```python
import httpx
import pytest

from backends.eka import EkaBackend


def _sse(*payloads: dict) -> str:
    """拼一段 SSE 响应体。"""
    return "".join(f"data: {json.dumps(p, ensure_ascii=False)}\n\n" for p in payloads)


def _backend(handler, **kwargs) -> EkaBackend:
    return EkaBackend("http://eka.test", transport=httpx.MockTransport(handler), **kwargs)


@pytest.mark.asyncio
async def test_request_targets_chat_stream_with_knowledge_mode():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=_sse({"type": "done", "turn_id": "t-1"}))

    backend = _backend(handler)
    async for _ in backend.stream("产假多少天", conversation_id="c-1"):
        pass

    assert seen["url"] == "http://eka.test/api/chat/stream"
    assert seen["body"]["question"] == "产假多少天"
    assert seen["body"]["mode"] == "knowledge"
    assert seen["body"]["conversation_id"] == "c-1"


@pytest.mark.asyncio
async def test_dataset_ids_only_sent_when_configured():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=_sse({"type": "done"}))

    backend = _backend(handler)
    async for _ in backend.stream("问题"):
        pass
    assert "knowledge_dataset_ids" not in seen["body"]

    backend = _backend(handler, knowledge_dataset_ids=["ds-1", "ds-2"])
    async for _ in backend.stream("问题"):
        pass
    assert seen["body"]["knowledge_dataset_ids"] == ["ds-1", "ds-2"]


@pytest.mark.asyncio
async def test_sse_events_are_translated_in_order():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse(
            {"type": "intent", "intent": "KNOWLEDGE", "allowed": True},
            {"type": "retrieval", "conversation_id": "c-1", "hit_count": 2},
            {"type": "citations", "citations": [{"id": "1", "doc_name": "a.pdf", "content": "x"}]},
            {"type": "reasoning_content", "content": "想一下"},
            {"type": "delta", "content": "答案"},
            {"type": "done", "turn_id": "t-1"},
        ))

    kinds = [e.kind async for e in _backend(handler).stream("问题")]
    assert kinds == ["meta", "meta", "citation", "reasoning", "narration", "status"]


@pytest.mark.asyncio
async def test_no_answer_event_is_produced():
    """delta 就是答案正文；产出 answer 事件会覆盖累积正文。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse({"type": "delta", "content": "答案"}))

    kinds = [e.kind async for e in _backend(handler).stream("问题")]
    assert "answer" not in kinds


@pytest.mark.asyncio
async def test_malformed_lines_are_skipped():
    body = (
        ": keepalive comment\n"
        "\n"
        "not-a-data-line\n"
        "data: {坏 JSON}\n"
        + _sse({"type": "delta", "content": "答案"})
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body)

    texts = [e.text async for e in _backend(handler).stream("问题")]
    assert texts == ["答案"]


@pytest.mark.asyncio
async def test_http_error_raises_with_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="内部错误")

    backend = _backend(handler)
    with pytest.raises(RuntimeError) as excinfo:
        async for _ in backend.stream("问题"):
            pass
    assert "500" in str(excinfo.value)


@pytest.mark.asyncio
async def test_read_timeout_comes_from_config_not_a_small_default():
    """生成可能跑几分钟——read 超时必须取 EKA_TIMEOUT。"""
    backend = EkaBackend("http://eka.test", timeout=300.0)
    timeout = backend._timeout()
    assert timeout.read == 300.0
    assert timeout.connect == 10.0
    assert timeout.write == 10.0
    assert timeout.pool == 10.0
```

（若环境里没有 `pytest-asyncio`，改用 `asyncio.run(...)` 包一层同步测试函数——保持与仓库现有测试一致用 `asyncio.run` 更稳：`def test_x(): asyncio.run(_scenario())`，照 `tests/test_ws_dispatch.py` 的写法。）

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_eka_backend.py -v`
Expected: FAIL —— `AttributeError: module 'backends.eka' has no attribute 'EkaBackend'`

- [ ] **Step 3: 实现 `EkaBackend`**

```python
class EkaBackend:
    """EKA（Enterprise-Knowledge-Agent）后端适配器。"""

    name = "eka"

    def __init__(self, base_url, *, timeout=300.0, mode="knowledge",
                 knowledge_dataset_ids=None, transport=None) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.mode = mode
        self.knowledge_dataset_ids = knowledge_dataset_ids or []
        self.transport = transport

    def _timeout(self) -> httpx.Timeout:
        """分项超时：SSE 长连接不能用统一小超时，否则生成中途被切断。"""
        return httpx.Timeout(connect=10.0, read=self.timeout, write=10.0, pool=10.0)

    def _body(self, question: str, conversation_id: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question, "mode": self.mode}
        if self.knowledge_dataset_ids:
            body["knowledge_dataset_ids"] = self.knowledge_dataset_ids
        if conversation_id:
            body["conversation_id"] = conversation_id
        return body

    async def stream(self, question, *, conversation_id=None):
        url = f"{self.base_url}/api/chat/stream"
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        try:
            async with httpx.AsyncClient(timeout=self._timeout(), transport=self.transport) as client:
                async with client.stream("POST", url, headers=headers,
                                        json=self._body(question, conversation_id)) as resp:
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                        raise RuntimeError(f"EKA chat 返回 HTTP {resp.status_code}: {detail}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        for produced in translate_event(event):
                            yield produced
        except httpx.HTTPError as exc:
            raise RuntimeError(f"调用 EKA chat 失败: {exc}") from exc

    async def close(self) -> None:
        """无长连接资源，无需清理。"""
        return None
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_eka_backend.py -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add backends/eka.py tests/test_eka_backend.py
git commit -m "feat(eka): SSE 流消费与请求体（mode=knowledge）"
```

---

### Task 3: 配置层

**Files:**
- Modify: `config.py`（`BackendConfig` 加字段、`build_settings` 解析）
- Modify: `.env.example`（加 EKA 配置块）
- Test: `tests/test_config.py`（新建）

**Interfaces:**
- Produces: `config.BackendConfig` 新增字段
  ```python
  eka_base_url: str = "http://127.0.0.1:8001"
  eka_timeout: float = 300.0
  eka_mode: str = "knowledge"
  eka_knowledge_dataset_ids: list[str] = field(default_factory=list)
  ```
  以及 `Settings.render.irrelevant_shortcut` 在 kind=="eka" 时默认 `False`。

- [ ] **Step 1: 写失败的测试**

`tests/test_config.py`：

```python
"""配置层测试（后端选择与 EKA 参数解析）。"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import build_settings  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret")
    for name in ("GATEWAY_BACKEND", "EKA_BASE_URL", "EKA_TIMEOUT", "EKA_MODE",
                 "EKA_KNOWLEDGE_DATASET_IDS", "IRRELEVANT_SHORTCUT"):
        monkeypatch.delenv(name, raising=False)


def _settings(**env):
    for key, value in env.items():
        os.environ[key] = value
    return build_settings(env_path="/nonexistent/.env")


def test_eka_defaults():
    settings = _settings(GATEWAY_BACKEND="eka")
    assert settings.backend.kind == "eka"
    assert settings.backend.eka_base_url == "http://127.0.0.1:8001"
    assert settings.backend.eka_timeout == 300.0
    assert settings.backend.eka_mode == "knowledge"
    assert settings.backend.eka_knowledge_dataset_ids == []


def test_eka_values_are_parsed():
    settings = _settings(
        GATEWAY_BACKEND="eka",
        EKA_BASE_URL="http://10.0.0.5:8001/",
        EKA_TIMEOUT="120",
        EKA_MODE="knowledge",
        EKA_KNOWLEDGE_DATASET_IDS="ds-1, ds-2",
    )
    assert settings.backend.eka_base_url == "http://10.0.0.5:8001"
    assert settings.backend.eka_timeout == 120.0
    assert settings.backend.eka_knowledge_dataset_ids == ["ds-1", "ds-2"]


def test_eka_disables_local_irrelevant_shortcut_by_default():
    assert _settings(GATEWAY_BACKEND="eka").render.irrelevant_shortcut is False


def test_other_backends_keep_irrelevant_shortcut_enabled():
    assert _settings(GATEWAY_BACKEND="nanzi").render.irrelevant_shortcut is True


def test_explicit_env_overrides_eka_default():
    settings = _settings(GATEWAY_BACKEND="eka", IRRELEVANT_SHORTCUT="1")
    assert settings.render.irrelevant_shortcut is True


def test_invalid_eka_mode_exits():
    with pytest.raises(SystemExit):
        _settings(GATEWAY_BACKEND="eka", EKA_MODE="chat")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_config.py -v`
Expected: FAIL —— `BackendConfig` 没有 `eka_base_url` 等字段

- [ ] **Step 3: 实现配置解析**

`config.py` 的 `BackendConfig` 追加上面四个字段；`build_settings` 里：

```python
    kind = os.environ.get("GATEWAY_BACKEND", "nanzi").strip().lower()
    ...
    eka_mode = os.environ.get("EKA_MODE", "knowledge").strip().lower()
    if eka_mode not in ("knowledge", "data"):
        raise SystemExit("EKA_MODE 只能是 knowledge / data")
```

`irrelevant_shortcut` 的取值改为：先读环境变量；**未设置时**按后端种类取默认——`eka` 为关，其余为开。

```python
    irrelevant_raw = os.environ.get("IRRELEVANT_SHORTCUT")
    if irrelevant_raw is None:
        irrelevant_shortcut = backend.kind != "eka"
    else:
        irrelevant_shortcut = irrelevant_raw in ("1", "true", "yes")
```

（注意：`irrelevant_shortcut` 在 `build_settings` 里位于 `backend` 构造之后，保持这个顺序。）

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_config.py -v`
Expected: PASS（7 个用例）

- [ ] **Step 5: 更新 `.env.example`**

在「后端（agent）」块里加：

```
# nanzi | openai_compat | eka
GATEWAY_BACKEND=nanzi

# --- EKA（Enterprise-Knowledge-Agent，问知识链路） ---
EKA_BASE_URL=http://127.0.0.1:8001
EKA_TIMEOUT=300
# knowledge（问知识） | data（查数据）
EKA_MODE=knowledge
EKA_KNOWLEDGE_DATASET_IDS=
```

并在 `IRRELEVANT_SHORTCUT` 那行注明「EKA 后端默认关闭（意图判定交给 EKA）」。

- [ ] **Step 6: 提交**

```bash
git add config.py .env.example tests/test_config.py
git commit -m "feat(config): EKA 后端配置项与意图短路默认值"
```

---

### Task 4: 卡片 —— 思考过程面板与超限降级

**Files:**
- Modify: `channels/feishu/cards.py`
- Test: `tests/test_cards.py`（新建）

**Interfaces:**
- Produces:
  ```python
  def build_thinking_panel(text: str, *, max_chars: int = 2000,
                            title: str = "🤔 思考过程") -> dict[str, Any] | None
  ```
  `FeishuCardRenderer.render(*, answer, question, citations=None, mermaid_images=None,
  thinking_text: str | None = None) -> str`

  面板顺序固定为：**答案正文 → 引用证据面板 → 思考过程面板**（思考过程垫底；证据面板紧跟答案）。

- [ ] **Step 1: 写失败的测试**

`tests/test_cards.py`：

```python
"""卡片渲染测试（思考过程面板与体积降级）。"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from channels.feishu.cards import FeishuCardRenderer  # noqa: E402
from core.agent import Citation  # noqa: E402
from core.citation import CitationIndex  # noqa: E402


def _panels(card: dict) -> list[dict]:
    return [e for e in (card.get("body") or {}).get("elements") or []
            if isinstance(e, dict) and e.get("tag") == "collapsible_panel"]


def _panel_titles(card: dict) -> list[str]:
    return [str((p.get("header") or {}).get("title", {}).get("content") or "")
            for p in _panels(card)]


def _index() -> CitationIndex:
    return CitationIndex([Citation.from_dict({
        "id": "1", "doc_name": "a.pdf", "content": "原文片段", "page_no": 3,
    })])


def test_no_thinking_text_means_no_thinking_panel():
    card = json.loads(FeishuCardRenderer().render(answer="答案", question="问题"))
    assert _panel_titles(card) == []


def test_thinking_text_becomes_collapsed_panel():
    card = json.loads(FeishuCardRenderer().render(
        answer="答案", question="问题", thinking_text="先找制度，再核对页码"))
    titles = _panel_titles(card)
    assert titles == ["🤔 思考过程"]
    panel = _panels(card)[0]
    assert panel["expanded"] is False
    assert "先找制度" in panel["elements"][0]["content"]


def test_thinking_panel_is_below_evidence_panel():
    card = json.loads(FeishuCardRenderer().render(
        answer="结论[ID:1]", question="问题", citations=_index(),
        thinking_text="思考"))
    assert _panel_titles(card) == ["📄 查看引用原文片段 (共1处)", "🤔 思考过程"]


def test_long_thinking_text_is_truncated():
    renderer = FeishuCardRenderer()
    card = json.loads(renderer.render(
        answer="答案", question="问题", thinking_text="很长的思考" * 500))
    content = _panels(card)[0]["elements"][0]["content"]
    assert "已截断" in content
    assert len(content) < 3000


def test_oversized_card_drops_thinking_before_evidence():
    renderer = FeishuCardRenderer(max_bytes=4000)
    card = json.loads(renderer.render(
        answer="结论[ID:1]" + "答案正文" * 200, question="问题",
        citations=_index(), thinking_text="思考" * 2000))
    titles = _panel_titles(card)
    assert "🤔 思考过程" not in titles
    assert any("引用原文片段" in t for t in titles)


def test_answer_body_survives_every_degradation():
    renderer = FeishuCardRenderer(max_bytes=2000)
    card = json.loads(renderer.render(
        answer="结论[ID:1]" + "答案正文" * 200, question="问题",
        citations=_index(), thinking_text="思考" * 2000))
    body = json.dumps(card, ensure_ascii=False)
    assert "答案正文" in body
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_cards.py -v`
Expected: FAIL —— `render()` 不接受 `thinking_text` 参数

- [ ] **Step 3: 实现思考过程面板**

在 `cards.py` 里新增：

```python
#: 思考过程文本的截断上限（卡片 30KB 硬上限，超了要降级）
THINKING_MAX_CHARS = 2000


def build_thinking_panel(text: str, *, max_chars: int = THINKING_MAX_CHARS,
                         title: str = "🤔 思考过程") -> dict[str, Any] | None:
    """构造「思考过程」折叠面板；无内容时返回 None。"""
    body = (text or "").strip()
    if not body:
        return None
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n…（已截断）"
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "background_color": "grey",
            "padding": "8px 8px 8px 8px",
            "position": "top",
        },
        "elements": [{"tag": "markdown", "content": body}],
    }
```

`render()` 增加 `thinking_text: str | None = None`，并在**引用证据面板之后**追加思考面板。

- [ ] **Step 4: 实现按顺序精确降级**

现在的 `strip_evidence_panel` 会摘掉**所有** `collapsible_panel`——思考面板也会被误摘。改成按对象身份精确摘除：

```python
def strip_panels(card: dict[str, Any], *panels: dict[str, Any] | None) -> None:
    """按对象身份精确摘除指定的面板（不影响其它折叠面板）。"""
    body = card.get("body")
    if not isinstance(body, dict):
        return
    elements = body.get("elements")
    if not isinstance(elements, list):
        return
    targets = {id(p) for p in panels if p is not None}
    body["elements"] = [e for e in elements if id(e) not in targets]
```

（保留 `strip_evidence_panel` 作为兼容入口，内部改为调用 `strip_panels`。）

`render()` 里的体积控制改成：

```python
        rendered = json.dumps(card, ensure_ascii=False)
        if len(rendered.encode("utf-8")) > self.max_bytes and thinking_panel is not None:
            # 先摘「思考过程」——它是最不重要的可选项
            strip_panels(card, thinking_panel)
            rendered = json.dumps(card, ensure_ascii=False)
        if len(rendered.encode("utf-8")) > self.max_bytes and evidence_panel is not None:
            strip_panels(card, evidence_panel)
            rendered = json.dumps(card, ensure_ascii=False)
            logger.warning("卡片超过 %d 字节，引用证据区已降级移除", self.max_bytes)
```

- [ ] **Step 5: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_cards.py -v`
Expected: PASS（6 个用例）

- [ ] **Step 6: 跑既有测试确认没坏**

Run: `.venv/bin/python -m pytest tests/test_citation.py tests/test_tables.py tests/test_mermaid_cache.py tests/test_ws_dispatch.py -v`
Expected: PASS

- [ ] **Step 7: 提交**

```bash
git add channels/feishu/cards.py tests/test_cards.py
git commit -m "feat(cards): 思考过程折叠面板与按顺序精确降级"
```

---

### Task 5: 编排层接线

**Files:**
- Modify: `app.py`（`build_backend` / `_answer_stream`）
- Test: `tests/test_gateway.py`（新建）

**Interfaces:**
- Consumes: `backends.eka.EkaBackend`（Task 2）、`FeishuCardRenderer.render(thinking_text=...)`（Task 4）、`core.session.ConversationStore`
- Produces: `app.build_backend(settings)` 支持 `kind == "eka"`；`Gateway` 的行为变化（见下）

行为变化：

1. `build_backend`：`kind == "eka"` 时构造 `EkaBackend(backend.eka_base_url, timeout=backend.eka_timeout, mode=backend.eka_mode, knowledge_dataset_ids=backend.eka_knowledge_dataset_ids)`。
2. `kind == "eka"` 时**强制** `render.mode == "stream"`（EKA 只实现流式；配置写了别的也忽略，并记一条 warning）。
3. `_answer_stream` 新增四件事：
   - `reasoning` 事件累积进 `reasoning_parts`；**最终帧**把 `"".join(reasoning_parts).strip()` 作为 `thinking_text` 传给渲染器。
   - `status` 事件里若 payload 含 `turn_id`，记日志 `轮次 turn_id=%s`。
   - `meta` 事件里若 payload 含 `conversation_id`，`self.store.set(item.chat_id, conversation_id)`。
   - 收到 `reasoning`/`status` 且还没有任何正文时，卡片正文区显示占位文案「🤔 正在思考…」（只替换一次，不逐帧刷）。
4. **错误原地覆盖**：收到 `error` 事件（或抛异常）时，用错误文案**覆盖占位卡片**，不再额外发第二条纯文本消息。
5. **EKA 下不压平未命中**：后端是 EKA 时，最终答案**不经过** `UnansweredPolicy.normalize`（原文案原样透传）；答案为空时才用固定提示兜底。

- [ ] **Step 1: 写失败的测试**

`tests/test_gateway.py`：

```python
"""编排层测试（EKA 链路的接线行为）。"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import Gateway  # noqa: E402
from config import build_settings  # noqa: E402
from core.agent import AgentEvent, Citation  # noqa: E402
from core.session import IncomingMessage  # noqa: E402


class FakeClient:
    def __init__(self) -> None:
        self.replies: list[str] = []
        self.updates: list[str] = []

    def reply(self, message_id, content, *, msg_type="text"):
        self.replies.append(content)
        return "fake_msg"

    def update_message(self, message_id, content):
        self.updates.append(content)

    def upload_image(self, image_bytes, *, filename="diagram.png"):
        return "img_fake"


class FakeBackend:
    name = "eka"

    def __init__(self, events_per_call: list[list[AgentEvent]]) -> None:
        self.events_per_call = events_per_call
        self.calls: list[str | None] = []

    async def stream(self, question, *, conversation_id=None):
        self.calls.append(conversation_id)
        for event in self.events_per_call[min(len(self.calls) - 1, len(self.events_per_call) - 1)]:
            yield event

    async def close(self):
        return None


def _gateway(events_per_call) -> tuple[Gateway, FakeClient, FakeBackend]:
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret"
    os.environ["GATEWAY_BACKEND"] = "eka"
    settings = build_settings(env_path="/nonexistent/.env")
    gateway = Gateway(settings)
    client = FakeClient()
    backend = FakeBackend(events_per_call)
    gateway.client = client
    gateway.backend = backend
    return gateway, client, backend


def _item(text="产假多少天"):
    return IncomingMessage(message_id="om_1", chat_id="oc_1", chat_type="p2p", text=text)


def _last_card(client: FakeClient) -> dict:
    return json.loads(client.updates[-1]) if client.updates else {}


def _panel_titles(card: dict) -> list[str]:
    return [str((e.get("header") or {}).get("title", {}).get("content") or "")
            for e in (card.get("body") or {}).get("elements") or []
            if isinstance(e, dict) and e.get("tag") == "collapsible_panel"]


def test_thinking_panel_appears_on_final_card():
    gateway, client, _ = _gateway([[
        AgentEvent(kind="reasoning", text="先找制度"),
        AgentEvent(kind="narration", text="结论[ID:1]"),
        AgentEvent(kind="citation", citations=[Citation.from_dict({
            "id": "1", "doc_name": "a.pdf", "content": "原文", "page_no": 3})]),
    ]])

    asyncio.run(gateway.answer(_item()))
    titles = _panel_titles(_last_card(client))
    assert "🤔 思考过程" in titles


def test_error_overwrites_placeholder_card_without_extra_reply():
    gateway, client, _ = _gateway([[AgentEvent(kind="error", text="检索范围为空")]])

    asyncio.run(gateway.answer(_item()))

    assert client.replies == []          # 不再额外发第二条消息
    assert client.updates
    assert "检索范围为空" in client.updates[-1]


def test_conversation_id_is_remembered_and_replayed():
    gateway, client, backend = _gateway([[
        AgentEvent(kind="meta", payload={"conversation_id": "c-1"}),
        AgentEvent(kind="narration", text="答案"),
    ]])

    asyncio.run(gateway.answer(_item()))
    asyncio.run(gateway.answer(_item("那陪产假呢")))

    assert backend.calls[0] is None
    assert backend.calls[1] == "c-1"


def test_missing_conversation_id_is_not_invented():
    """越界/闲聊路径没有 retrieval 事件 → 不得凭空造 conversation_id。"""
    gateway, client, backend = _gateway([[AgentEvent(kind="narration", text="拒答")]])

    asyncio.run(gateway.answer(_item()))
    asyncio.run(gateway.answer(_item()))

    assert backend.calls == [None, None]


def test_eka_answer_is_not_shortened_by_unanswered_policy():
    long_refusal = "未在所选知识库中检索到与该问题相关的资料。" + "建议补充关键词。" * 10
    gateway, client, _ = _gateway([[AgentEvent(kind="narration", text=long_refusal)]])

    asyncio.run(gateway.answer(_item()))
    card = json.dumps(_last_card(client), ensure_ascii=False)
    assert long_refusal in card
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_gateway.py -v`
Expected: FAIL —— 思考面板不存在 / 错误仍发第二条消息 / conversation_id 未记住

- [ ] **Step 3: 实现 `build_backend` 的 eka 分支与 stream 模式强制**

```python
    if backend.kind == "eka":
        from backends.eka import EkaBackend

        return EkaBackend(
            backend.eka_base_url,
            timeout=backend.eka_timeout,
            mode=backend.eka_mode,
            knowledge_dataset_ids=backend.eka_knowledge_dataset_ids,
        )
```

在 `Gateway.__init__` 里加一个实例属性，并在 `answer()` 里改用它（`Settings.render` 是
frozen dataclass，不能改；`answer()` 现在直接读 `settings.render.mode`）：

```python
        # EKA 只实现流式；配置里写了别的模式也按流式跑
        self.mode = settings.render.mode
        if settings.backend.kind == "eka" and self.mode != "stream":
            logger.warning("EKA 后端只支持 stream 模式，忽略配置的 mode=%s", self.mode)
            self.mode = "stream"
```

`answer()` 里把 `if settings.render.mode == "retrieval":` / `"agent"` / 最后的 stream 分支
全部改成读 `self.mode`。

- [ ] **Step 4: 实现 `_answer_stream` 的四件事**

在 `_answer_stream` 里加：

```python
        reasoning_parts: list[str] = []
        thinking_hint = [""]      # 还没出正文时的状态文案
```

事件循环里加分支：

```python
                elif event.kind == "reasoning":
                    reasoning_parts.append(event.text)
                    if not latest[0] and not thinking_hint[0]:
                        thinking_hint[0] = "🤔 正在思考…"
                        wakeup.set()
                elif event.kind == "status":
                    turn_id = (event.payload or {}).get("turn_id")
                    if turn_id:
                        logger.info("轮次 turn_id=%s", turn_id)
                elif event.kind == "meta":
                    conversation_id = (event.payload or {}).get("conversation_id")
                    if conversation_id:
                        self.store.set(item.chat_id, str(conversation_id))
```

`push()` 里正文取 `text or thinking_hint[0]`；`pusher()` 的「内容没变就跳过」比较的也是这个显示文本（不是原始 text），否则提示语会被跳过。

最终帧推卡片时带上思考文本：

```python
                card = self.renderer.render(
                    answer=body,
                    question=question,
                    citations=citations if is_final[0] else None,
                    mermaid_images=images if is_final[0] else None,
                    thinking_text=thinking_text if is_final[0] else None,
                )
```

其中 `thinking_text = "".join(reasoning_parts).strip()` 在最终帧前算好。

- [ ] **Step 5: 实现错误原地覆盖**

事件循环里的 `error` 分支改成：

```python
                elif event.kind == "error":
                    if placeholder_id:
                        await self._update(placeholder_id, self._error_card(event.text))
                    else:
                        await self._reply(item, f"❌ {event.text}")
                    pusher_task.cancel()
                    return
```

异常分支同样处理（有占位卡片就覆盖它）。

- [ ] **Step 6: 实现 EKA 下不压平未命中**

```python
        if self.backend.name == "eka":
            answer_text = answer_text.strip() or settings.render.unanswered_text
        else:
            answer_text = self.policy.normalize(answer_text)
```

- [ ] **Step 7: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_gateway.py -v`
Expected: PASS（5 个用例）

- [ ] **Step 8: 跑全量测试**

Run: `.venv/bin/python -m pytest tests/ -v`
Expected: PASS（既有 4 个测试文件 + 新增 4 个）

- [ ] **Step 9: 提交**

```bash
git add app.py tests/test_gateway.py
git commit -m "feat(app): 接入 EKA 后端——思考面板、conversation_id、错误原地覆盖"
```

---

### Task 6: 文档与人工验收清单

**Files:**
- Modify: `README.md`（新增「接入 EKA」小节）
- Create: `docs/eka-acceptance.md`
- Modify: `tests/smoke_test.py`（思考面板不干扰既有断言）

**Interfaces:**
- Consumes: Task 5 的全部行为

- [ ] **Step 1: 确认既有冒烟测试不受思考面板影响**

`tests/smoke_test.py` 的 `_find_panel` 取**第一个**折叠面板——面板顺序是「证据 → 思考」，所以它仍取到证据面板。跑一遍确认：

Run: `.venv/bin/python tests/smoke_test.py "产假多少天"`
Expected: 与改动前同样的结果（EKA 未启动时会报错——这是环境问题，不是本次改动引入；至少要确认 nanzi 后端下的行为不变）

- [ ] **Step 2: 写人工验收清单 `docs/eka-acceptance.md`**

逐条写清楚、每条留「通过 / 不通过」结论位：

```markdown
# EKA 后端验收清单

前置：EKA 跑在 127.0.0.1:8001，`.env` 里 `GATEWAY_BACKEND=eka`，机器人已启动。

| # | 操作 | 期望 | 结论 |
| --- | --- | --- | --- |
| 1 | @机器人问「产假多少天」 | 答案逐字出现（打字机），不是一次性蹦出 | |
| 2 | 同上，看正文角标 | `[ID:n]` 归并成 `(ID:1, ID:2)` | |
| 3 | 展开引用证据面板 | 逐条列出文档名、页码、原文片段，编号与正文一一对应 | |
| 4 | 展开「思考过程」面板 | 有模型的思考文本 | |
| 5 | 追问「那陪产假呢」 | 后端收到上一轮的 conversation_id（看日志「轮次 turn_id=」） | |
| 6 | 问一个知识库里没有的问题 | 原样显示 EKA 的零命中文案（含「建议」三条），**不**被压成一句固定提示 | |
| 7 | 问「今天天气怎么样」 | EKA 的 intent 分流给出拒答文案，不询问知识库 | |
| 8 | 停掉 EKA 再问一次 | 卡片原地变成错误文案，**不**多出一条消息 | |
| 9 | 问一个答案很长的知识库问题 | 生成超过 30 秒也不被切断（read 超时 300s） | |
| 10 | 答案里含 markdown 表格 | 渲染成飞书原生 table 组件 | |
```

- [ ] **Step 3: README 增加「接入 EKA」小节**

写在「接入一个 OpenAI 兼容的 agent 服务」之后：

```markdown
### 接入 Enterprise-Knowledge-Agent（EKA）

EKA 是独立的企业知识问答服务，问知识链路走 `POST /api/chat/stream`（SSE）。

```bash
GATEWAY_BACKEND=eka
EKA_BASE_URL=http://127.0.0.1:8001
EKA_TIMEOUT=300
EKA_MODE=knowledge
EKA_KNOWLEDGE_DATASET_IDS=
```

要点：

- **请求固定带 `mode=knowledge`**——查数据（ChatBI）链路本期不接
- **引用角标约定与网关一致**（`[ID:n]`），引用证据面板直接复用
- **意图判定交给 EKA**：EKA 后端下网关本地的「意图短路」默认关闭
- **多轮上下文**：EKA 的 `conversation_id` 从 `retrieval` 事件取，按飞书会话记住
- **思考过程**：折成可展开的「思考过程」面板，只在最终帧出现
- **错误原地覆盖占位卡片**，不额外发第二条消息
```

- [ ] **Step 4: 提交**

```bash
git add README.md docs/eka-acceptance.md tests/smoke_test.py
git commit -m "docs: EKA 接入说明与人工验收清单"
```

---

## 收尾

- [ ] **全量测试**：`.venv/bin/python -m pytest tests/ -v` 全绿
- [ ] **人工验收**：按 `docs/eka-acceptance.md` 逐条走查并填结论
- [ ] **归档设计文档**：`docs/superpowers/specs/2026-12-07-eka-backend-design.md` 与本计划一并留在仓库里
