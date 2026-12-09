# feishu-gateway 对接 Enterprise-Knowledge-Agent（知识问答链路）

日期：2026-12-07
状态：待实现

## 1. 背景与目标

feishu-gateway 是飞书渠道的 agent 网关：把后端的流式回答适配成飞书卡片（打字机、
引用证据折叠面板、表格、mermaid 图）。后端可换——现有 `backends/nanzi.py`（nanzi 平台）
与 `backends/openai_compat.py`。

现在要把知识问答链路的后端换成 **Enterprise-Knowledge-Agent（EKA）**——一个独立的
FastAPI 服务，本机监听 `http://127.0.0.1:8001`，提供企业知识库的问答、检索、ChatBI 问数
与执行详情。

**本期目标**：只做「问知识」链路。飞书里 @机器人问知识库问题，能拿到：

- 逐字长出来的答案（沿用现有打字机渲染）
- 正文里的 `[ID:n]` 角标归并成 `(ID:1, ID:2)`
- 折叠面板形式的引用证据（文档名 + 页码 + 原文片段）
- 可折叠的「思考过程」（模型 reasoning 文本）
- 多轮追问（同一飞书会话复用 EKA 的 conversation_id）

**非目标**（本期不做，留作后续）：

- ChatBI 查数据链路（表格结果、ECharts 图表、SQL 计划）
- 执行详情（`GET /api/turns/{turn_id}/execution`）
- 引用导出、会话管理界面等 EKA 的其它接口

## 2. 已确认的决定

| 决定 | 内容 | 原因 |
| --- | --- | --- |
| 后端注册方式 | 新增 `GATEWAY_BACKEND=eka` 选项，**保留** nanzi 与 openai_compat | EKA 调不通时有退路，改一个环境变量即可切回 |
| 意图判定 | **关掉**网关本地的「意图短路」，全部交给 EKA 服务端的 intent 分流 | 两套口径会打架；EKA 侧本来就有（越界/闲聊直接拒答并给建议） |
| 思考过程 | 折成可展开的「思考过程」折叠面板 | 与 EKA 前端一致；长等待时用户能看见系统在忙 |
| 零命中/拒答文案 | **原样透传** EKA 的文案，不做压平 | 与 EKA 前端一字不差，用户看到的是同一套口径 |

## 3. 整体方案

```
飞书用户 @机器人
   │
   ▼
feishu-gateway (channels/feishu + core + app.py)
   │  POST {EKA_BASE_URL}/api/chat/stream   (SSE)
   ▼
Enterprise-Knowledge-Agent  (127.0.0.1:8001)
   │  intent → retrieval → citations → delta* → done
   ▼
飞书卡片（原地更新）
   答案正文 + 思考过程面板 + 引用证据面板
```

网关侧新增一个后端适配器 `backends/eka.py`，实现既有的 `core.agent.AgentBackend`
协议（`stream()` 吐 `AgentEvent`）。**核心层不需要认识 EKA**——事件翻译全部收在适配器里。

请求体固定带上 `mode: "knowledge"`：EKA 的 `mode` 一旦选定就不再自动判定轮次类型，
这正好把查数据链路挡在门外（本期范围）。EKA 服务不做认证，问知识链路也不需要
`X-API-Key`（那是 ChatBI 才要的）。

## 4. 事件映射

EKA 的 SSE 事件（每行 `data: {...}`）到网关 `AgentEvent` 的映射：

| EKA 事件 | 网关事件 | 说明 |
| --- | --- | --- |
| `delta` | `kind="narration"` | 增量正文，直接喂给打字机 |
| `citations` | `kind="citation"` | 引用列表，`citations` 字段带 `Citation` 对象 |
| `reasoning_content` | `kind="thinking"` | 模型思考文本增量，累积到最终帧展示 |
| `thinking` | `kind="thinking"`（空文本） | 状态帧：模型仍在思考 |
| `retrieval` | `kind="meta"` | 载荷含 `conversation_id` / `hit_count` / `dataset_ids` / `scope_source` |
| `intent` | `kind="meta"` | 载荷含 `intent` / `allowed` / `reason` / `suggested_question` |
| `keepalive` | 忽略 | 保活帧，无内容 |
| `error` | `kind="error"` | `text` 取 `message`，`stage` 放进 payload |
| `done` | 流结束 | 不单独产出事件 |

### 4.1 delta 就是答案正文

nanzi 把「过程叙述」与「最终答案」分成两种事件，网关靠 `answer` 事件拿最终答案。
**EKA 的 `delta` 本身就是最终答案的增量**，没有独立的 answer 事件。

因此适配器只把 `delta` 映射成 `narration`，不额外发 `answer` 事件——网关现有的
`answer_text = "".join(buffer)` 兜底路径会得到与 EKA 完全相同的正文。

这条路径顺带保证了：EKA 侧的「无效角标实时过滤」（`CitationStreamFilter`）在到达网关前
已经生效，正文里不会出现指向不存在切片的 `[ID:n]`。

### 4.2 引用

EKA 的引用字段：`id` / `doc_name` / `content` / `similarity` / `chunk_id` / `doc_id` /
`dataset_id` / `dataset_name` / `page_no`。

网关的 `Citation.from_dict` 认得其中除 `dataset_name` 外的全部字段（`dataset_name`
只用于展示知识库名，本期不展示，忽略即可）。`page_no` 在 EKA 侧类型是 `Any`，网关只接受
`int`，非整数时按「无页码」处理——不影响展示（来源标注退化为 `《文档名》`）。

EKA 的 prompt（`backend/app/prompts/knowledge.py:24`）要求模型用 `[ID:n]` 标注来源，
与网关 `core/citation.py` 的角标归并规则**完全一致**，引用证据面板无需改动即可复用。

### 4.3 多轮会话

EKA 的 `conversation_id` 从 `retrieval` 事件里取（`chat_service.py` 在该事件中下发）。
网关用现成的 `core.session.ConversationStore` 存——键是飞书 `chat_id`，值是 EKA 的
`conversation_id`，TTL 1 小时。下一轮提问时作为 `conversation_id` 回传。

**已知降级**：EKA 的 intent 越界/闲聊路径不下发 `retrieval` 事件，因此这一轮拿不到
`conversation_id`、不会被记入会话——下一次提问会新开一个会话。EKA 前端有同样的行为。

### 4.4 零命中与拒答

EKA 的零命中文案（`NO_HIT_ANSWER`）与 intent 拒答文案都通过 `delta` 原样到达网关。

网关现有的 `UnansweredPolicy.normalize` 会把「≤60 字且含『未检索到』」的答案压成一句固定
提示。EKA 的文案更长，天然不会被压到；但为了**确定性地**满足「原样透传」这条决定，
EKA 后端下**不调用** `normalize`（答案为空时仍用固定提示兜底）。

## 5. 「思考过程」折叠面板

卡片新增一个折叠面板，标题 `🤔 思考过程`，内容是累积的 reasoning 文本。

- **只在最终帧出现**：与引用证据面板一致，中间帧不挂，避免刷屏。
- **文本上限**：思考文本可能很长，卡片 `content` 有 30KB 硬上限。截断到
  `THINKING_MAX_CHARS`（默认 2000 字，超出追加「…（已截断）」）。
- **降级顺序**：卡片体积超限时，先摘掉思考过程面板，再摘引用证据面板——答案正文必须保留。
  （现有的 `strip_evidence_panel` 会摘掉**所有** `collapsible_panel`，因此需要改成按
  标题/顺序精确摘除。）

### 占位文案

收到 `thinking` 帧、且还没收到任何 `delta` 时，把卡片答案区显示为 `🤔 正在思考…`
（只替换一次，不逐帧刷）。占位卡片本身仍在收到消息时立即发出，文案是
`🔍 正在檢索知識庫…`。

## 5.1 面板顺序与出错时的呈现

**面板顺序**：答案正文 → 引用证据面板 → 思考过程面板。证据面板紧跟答案（角标与证据一一
对应，越近越好找）；思考过程是最不重要的，放在最后。

**出错时**：现在的实现收到后端错误会**额外发一条纯文本消息**，而占位卡片停在
「🔍 正在檢索知識庫…」不动——用户会同时看到一条卡在半截的卡片和一条报错。EKA 的错误
路径更多（检索范围为空、生成超时、RAGFlow 失联），这个毛病会更常见。

改为：**用错误文案原地覆盖占位卡片**，不额外发第二条消息（与「全程只有一条消息」的既有
设计一致）。该改动对所有后端生效（nanzi 同样受益）。

## 6. 代码改动清单

| 文件 | 改动 |
| --- | --- |
| `backends/eka.py` | **新增**。`EkaBackend`，实现 `AgentBackend`：SSE 解析 + 事件映射 + `conversation_id` 捕获 |
| `core/agent.py` | `AgentEvent` 增加 `kind="thinking"` 的语义说明（复用 `text` 字段，不加新字段） |
| `app.py` | `build_backend` 增加 `eka` 分支；`_answer_stream` 收集 thinking 事件并在最终帧传入渲染器；EKA 后端下跳过 `policy.normalize` |
| `channels/feishu/cards.py` | `render()` 增加 `thinking_text` 参数 → 新增 `build_thinking_panel()`；体积超限的降级改为按顺序精确摘除面板 |
| `config.py` | `BackendConfig` 增加 EKA 字段；`build_settings` 解析 `EKA_*`；`kind=="eka"` 时 `irrelevant_shortcut` 默认关 |
| `.env.example` | 新增 EKA 配置项 |
| `README.md` | 补 EKA 后端的配置与接入说明 |
| `tests/test_eka_backend.py` | **新增**。SSE 解析与事件映射的单测 |
| `tests/smoke_test.py` | 增加 EKA 端到端冒烟（需要 EKA 在跑） |

## 7. 配置项

```bash
GATEWAY_BACKEND=eka
EKA_BASE_URL=http://127.0.0.1:8001     # EKA 后端地址
EKA_TIMEOUT=300                        # 单轮问答超时（秒）
EKA_KNOWLEDGE_DATASET_IDS=             # 可选，显式指定知识库（逗号分隔）；空 = 用 EKA 侧默认
```

`kind == "eka"` 时：

- `IRRELEVANT_SHORTCUT` **默认关**（显式设置 `1` 可打开）
- `NANZI_*` 相关配置一律忽略

### HTTP 客户端超时

SSE 是长连接：生成一段答案可能跑几分钟。**不能**用统一的小超时（如 30s），否则会在
生成中途被切断。适配器用分项超时：

```python
httpx.Timeout(connect=10.0, read=EKA_TIMEOUT, write=10.0, pool=10.0)
```

`EKA_TIMEOUT` 是 **read** 超时（两次数据之间的最大间隔），默认 300 秒，与 EKA 侧
`LLM_FIRST_TOKEN_TIMEOUT_SECONDS`（默认 180 秒）配套——服务端先超时，客户端后超时。

## 6.1 轮次标识

EKA 的 `done` 事件带 `turn_id`（轮次标识，将来接执行详情要用）。本期不用，但记进日志
（`轮次 turn_id=%s`），将来加执行详情时不用改数据流。

## 8. 测试策略

**单元测试**（`tests/test_eka_backend.py`，**不依赖 EKA 在跑**）：

用 `httpx.MockTransport` 注入假的 SSE 响应体，不起真服务：

- SSE 文本 → 事件序列的映射：`delta` / `citations` / `reasoning_content` / `thinking` /
  `keepalive` / `error` / `done` 各自产出什么
- 分片落在 SSE 行中间的 JSON、注释行、空行、`data:` 前缀的多种形态
- `retrieval` 事件里的 `conversation_id` 被正确捕获
- 请求体带上 `mode="knowledge"` 与 `conversation_id`

**回归**：`tests/test_citation.py`、`test_ws_dispatch.py`、`test_mermaid_cache.py`、
`test_tables.py` 全绿——本次不改动这些模块的行为。

**端到端**：`python app.py --selftest "产假多少天"`（需要 EKA 在 `127.0.0.1:8001` 跑着，
且 EKA 的知识库里有相关资料）。这是必须跑的一条：参数名写错这类错误只有走完整链路才暴露。

## 9. 风险与已知限制

- **EKA 必须在飞书机器人所在的机器上可达**。当前是本机 `127.0.0.1:8001`；若 EKA 部署到
  别的机器，改 `EKA_BASE_URL` 即可，但要注意 EKA 侧**不做认证**、不要直接暴露公网。
- **卡片 30KB 上限**：思考过程与引用证据都会占体积，摘面板后仍超限则只保留答案正文。
- **飞书长连接单实例**：与现状一致，本次不涉及。
- **EKA 侧零命中文案提到「知识库门户」「检索测试页」**，这些是 Web 语境，飞书用户到不了
  那些页面。这是「原样透传」这条决定的已知代价。
- **`page_no` 非整数时来源标注退化为 `《文档名》`**，不会报错。
- **同一飞书群里多人 @ 机器人会共享同一个会话**：网关按 `chat_id`（群 ID）记
  conversation_id，多人的追问会串进同一个上下文。这是既有行为（nanzi 也一样），本期不改。

## 10. 留给实现者的

以下不影响方案，实现时可自行决定：具体代码组织、SSE 解析用 `httpx` 的
`aiter_lines` 还是自己拆包、思考面板标题文案的确切措辞。

需要实现者特别注意的两点：

1. **`delta` 不发 `answer` 事件**——否则网关会用 `answer` 事件的文本覆盖 buffer 累积，
   在 EKA 只发增量的情况下会丢掉正文。
2. **体积降级要按顺序精确摘面板**——现有 `strip_evidence_panel` 会摘掉所有
   `collapsible_panel`，若思考过程面板也在卡片里，会被一起误摘。

---

## 附：实施记录（裁定与偏离）

实施过程中偏离设计文档、或设计文档没写清的地方，都记在这里。完整 ledger 随分支历史。

| # | 裁定 | 原因 | 猜错的代价 |
| --- | --- | --- | --- |
| 1 | 测试沿用仓库现有的「纯脚本 + `_run_all()`」风格，不用 pytest | 引入 pytest 就是新增依赖，违反「不新增第三方依赖」；`.venv` 里也没装 | 不能 `pytest tests/`，改用 `.venv/bin/python tests/test_x.py` |
| 2 | `.env` 里 `IRRELEVANT_SHORTCUT` 留空按「未设置」处理 | 空字符串不等于未设置，否则 nanzi 的意图短路会被误关 | 多一个分支 |
| 3 | 删掉 `strip_evidence_panel`，只留按对象身份精确摘除的 `strip_panels` | 全仓库没有别的调用方，留着是死代码 | 外部 import 过它的代码会断 |
| 4 | 把「未命中压平」挪到最终帧推送**之前** | 原代码在推送之后才 normalize，导致最终卡片与 mermaid 补发卡片文案不一致（既有缺陷） | nanzi 的最终卡片在「≤60 字且含未检索到」时文案会变（与它自己的补发卡片一致了） |
| 5 | 错误卡片用串行化 + 停止标志保证排在所有在途帧之后 | `asyncio.to_thread` 不可取消，在途帧 PATCH 会落在错误卡片之后，把错误文案盖成半截答案 | 无 |
| 6 | `EKA_MODE` 只允许 `knowledge` | 查数据链路没接，配成 `data` 会跑出一张误导性的空卡片；宁可启动失败 | 想要查数据得先实现 chatbi 事件翻译 |
| 7 | 接受 nanzi 也显示思考过程面板 | 同一套能力，nanzi 侧只是多了个面板 | nanzi 卡片体积变大 |
| 8 | SSE 未按帧聚合 `data:` 行（U+2028 边界）——不修 | EKA 的载荷确认是单行 JSON，httpx 也不按 U+2028 断行，实际不会触发 | 若 EKA 改用多行 data 事件会丢整帧 |
| 9 | `EKA_TIMEOUT=` 空值会启动失败——不修 | 与既有 `STREAM_PUSH_INTERVAL` 等同样风格 | 配置写空会崩 |
| 10 | 代码里的 `EKA_BASE_URL` 默认值仍是 8001（EKA 文档默认），本地 `.env` 指向实例实际端口 | 本机 8001 被 nanzi 平台占用，EKA 实例跑在 8011 | 换机器要改 `.env` |
