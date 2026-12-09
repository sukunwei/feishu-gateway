# feishu-gateway

**飞书渠道的 agent 网关**——把任意 agent 后端的流式回答，适配成飞书卡片。

渠道固定是飞书，**后端可换**：nanzi 平台、任何兼容 OpenAI Chat Completions 协议的服务、
或你自己的 agent 服务。

```mermaid
flowchart TD
    U["飞书用户 @机器人"] -->|"长连接 WebSocket<br/>（SDK 主动连出去，本机无需公网 IP）"| G["feishu-gateway<br/>core / backends / channels"]
    G -->|"POST {后端}/chat/completions（SSE）"| B["agent 后端<br/>nanzi · openai 兼容 · 你的服务"]
    B -->|"增量文本 / 引用证据"| G
    G -->|"本地渲染 mermaid → PNG<br/>（不外传内容）"| C["飞书卡片<br/>（原地更新，全程只有一条消息）"]
```

## 特性

- **打字机效果**：答案逐字长出来，同一张卡片原地更新（不产生第二条消息）。
  平台的 narration 事件常在生成末尾批量到达，故设了**最小帧间隔**
  （`MIN_FRAME_INTERVAL`，默认 0.25s）把帧拉开——否则几帧挤在一瞬间，看不到渐进效果
- **引用证据**：角标归并为 `(ID:1, ID:2)`，折叠面板展开原文片段与来源（文档名 + 页码）
- **表格**：markdown 表格与 HTML `<table>` 都转成飞书原生 `table` 组件（真表格，可选中可搜索）
- **Mermaid 图**：本地渲染成 PNG 插入卡片（**不外传内容**，见下）
- **意图短路**：天气、闲聊这类与知识库无关的问题，直接回固定句，不询问后端
- **多轮上下文**：按会话记住后端的 conversation_id
- **卡片按钮回调**：长连接模式下也能收到（不需要公网回调地址）

## 分层

```
feishu-gateway/
├── core/                 渠道无关 + 后端无关，零框架依赖
│   ├── agent.py          AgentBackend 协议 + Citation / AgentEvent 数据模型
│   ├── citation.py       引用格式化规则（角标归并、来源标注、原文净化与截断）
│   ├── mermaid.py        Mermaid 渲染接口 + 本地实现
│   └── session.py        会话上下文与未命中策略
├── backends/             agent 后端适配器
│   ├── nanzi.py          nanzi 平台（SSE 流式 + MCP 一次性/检索）
│   ├── eka.py            EKA 企业知识问答服务（SSE 流式，问知识链路）
│   └── openai_compat.py  OpenAI Chat Completions 兼容端点
├── channels/feishu/      飞书渠道适配器
│   ├── client.py         飞书 API（发消息 / 原地更新 / 上传图片）
│   ├── cards.py          卡片组装（引用面板、mermaid 图片组件）
│   └── ws.py             长连接事件源
├── app.py                编排层
├── config.py             渠道 / 后端 / 呈现 三块配置
└── tests/                单元测试与端到端冒烟测试

卡片模板内置在 ``channels/feishu/cards.py`` 的 ``DEFAULT_TEMPLATE``；
要用自己的模板，把 JSON 放进工程并设置 ``FEISHU_CARD_RAW_JSON_FILE`` 指向它。
```

## 快速开始

### 依赖

| 依赖 | 版本 | 用途 |
| --- | --- | --- |
| Python | 3.11+ | 运行时 |
| [lark-oapi](https://pypi.org/project/lark-oapi/) | ≥1.2 | 飞书长连接与开放平台 API |
| [httpx](https://pypi.org/project/httpx/) | ≥0.27 | 调用 agent 后端与飞书 API |
| [mermaid-cli](https://www.npmjs.com/package/@mermaid-js/mermaid-cli) | 任意 | **可选**：渲染 mermaid 图（需 Node） |

### 安装

```bash
git clone https://github.com/sukunwei/feishu-gateway.git
cd feishu-gateway

python3.11 -m venv .venv
.venv/bin/pip install "lark-oapi>=1.2.0" "httpx>=0.27.0"

cp .env.example .env      # 填入飞书凭据与后端配置

# mermaid 渲染（可选，不用画图可跳过）
cd mermaid-renderer
PUPPETEER_SKIP_DOWNLOAD=true npm install @mermaid-js/mermaid-cli --cache ../.npm-cache
cd ..

.venv/bin/python app.py
```

日志出现 `connected to wss://msg-frontier.feishu.cn/ws/v2` 即就绪。

## 配置

完整清单见 [`.env.example`](.env.example)，分三块：

| 块 | 关键变量 |
| --- | --- |
| **渠道** | `FEISHU_APP_ID` / `FEISHU_APP_SECRET` |
| **后端** | `GATEWAY_BACKEND`（`nanzi` / `openai_compat` / `eka`）、`NANZI_*`、`OPENAI_*` 或 `EKA_*` |
| **呈现** | `NANZI_MODE`（`stream`/`agent`/`retrieval`）、`CITATION_*`、`MERMAID_*` |

### 接入一个 OpenAI 兼容的 agent 服务

```bash
GATEWAY_BACKEND=openai_compat
OPENAI_BASE_URL=http://127.0.0.1:8000
OPENAI_API_KEY=sk-xxx
OPENAI_MODEL=my-agent
OPENAI_SYSTEM_PROMPT=你是企业内部知识助手。
```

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

- **请求固定带 `mode=knowledge`**——查数据（ChatBI）链路本期不接（配 `EKA_MODE=data` 会直接启动失败，
  而不是跑出一张误导性的空卡片）
- **引用角标约定与网关一致**（`[ID:n]`），引用证据面板直接复用，一行渲染逻辑没改
- **意图判定交给 EKA**：EKA 服务端自带 intent 分流（越界/闲聊直接拒答并给建议），
  所以 EKA 后端下网关本地的「意图短路」默认关闭（`IRRELEVANT_SHORTCUT` 留空即按后端默认）
- **多轮上下文**：EKA 的 `conversation_id` 从 `retrieval` 事件取，按飞书会话记住，
  下一轮原样回传
- **思考过程**：模型思考文本折成可展开的「思考过程」面板，只在最终帧出现
- **未命中文案原样透传**：EKA 的零命中回答带三条建议，网关不再压平成一句固定提示
- **错误原地覆盖占位卡片**，不额外发第二条消息
- **超时是分项的**：SSE 长连接用 `read=EKA_TIMEOUT`（默认 300 秒），别调小

### 接入一个新的后端（代码）

实现 `core.agent.AgentBackend` 协议即可，编排层无需改动：

```python
from core.agent import AgentEvent

class MyBackend:
    name = "my_backend"

    async def stream(self, question, *, conversation_id=None):
        async for token in my_agent.stream(question):
            yield AgentEvent(kind="narration", text=token)
        yield AgentEvent(kind="answer", text=full_answer, final=True)
```

然后在 `app.build_backend()` 里按 `GATEWAY_BACKEND` 分发。

### 接入一个新的渠道（代码）

实现 `channels/feishu/client.py` 里的同类接口（`reply` / `update_message` /
`upload_image`）与一个事件源，把 `app.Gateway` 的渠道依赖换成它即可。
当前只实现了飞书，因为需求如此——不预置空骨架。

## 引用证据

数据来自后端 SSE 的 `citation` 事件（nanzi 的约定：`data[].id` ↔ 答案里的 `[ID:n]`）。

- **正文**：连续的角标归并为 `(ID:1, ID:2)`
- **证据区**：折叠面板逐条列出 `- ID:1 - 《jd-policy.pdf》第24页` + 原文片段

编号在两边一一对应，因此正文的编号能直接定位到证据条目。

## Mermaid

飞书卡片的 markdown 组件不渲染 mermaid，因此本地渲染成 PNG 再以 `img` 组件插入。

**本地渲染，不外传内容**——mermaid.ink / kroki 之类的公共渲染服务会把图源码
（可能含内部制度内容）发到公网，这里一律走本地 mermaid-cli + 系统 Chrome。

渲染失败时降级为原始代码块，内容不丢。

**本地缓存**：渲染产物按源码 hash 缓存到 `~/.cache/feishu-gateway/mermaid/`（可用
`MERMAID_CACHE_DIR` 改）。同一张图被反复问到时，第二次直接命中缓存（实测 1.3s → 0.000s），
省掉渲染但仍会重新上传飞书（image_key 有有效期，不适合缓存）。

## 已知限制

- 飞书卡片当前版本的 `img` 组件只接受 `img_key`/`alt`/`title`/`preview`：
  带 `size` 报 `img size is not allowed`，带 `scale_type` 报 `invalid scale_type`
- 卡片 `content` 硬上限 30KB，超限会**降级为不展示引用证据面板**（答案必须保留）
- 撤回消息会留下「XX 撤回了一条消息」的系统提示且无法关闭，因此占位消息用**原地覆盖**而非撤回
- 长连接只支持单实例，事件只会投给其中一个进程
- Mermaid 渲染是同步的（每张约 3 秒），会延后最终答案的显示

## 测试

```bash
.venv/bin/python tests/test_citation.py      # core 层单元测试
.venv/bin/python tests/test_ws_dispatch.py   # 事件分发层
.venv/bin/python tests/test_mermaid_cache.py # mermaid 渲染与缓存
.venv/bin/python tests/test_tables.py         # 表格解析
.venv/bin/python tests/smoke_test.py "产假多少天"   # 端到端（不连飞书）
```

改完代码**务必跑 smoke_test**——它走完整链路，参数名写错这类错误只有走完整
链路才会暴露（曾因此让机器人收到第一条消息就崩溃）。
