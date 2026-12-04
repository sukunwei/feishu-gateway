# 飞书机器人 → nanzi 知识库问答（中转服务）

飞书里 @机器人提问 → nanzi 平台查知识库 → 答案回传到原消息。

## 架构

```
飞书用户 @机器人
   ↓ 飞书长连接 WebSocket（出站，无需公网 IP）
本服务 bot.py（Python + lark-oapi ws.Client）
   ↓ POST http://localhost:8001/mcp/platform  (Bearer access_token)
nanzi 平台 MCP → agent_invoke(sys-agent-kb) → search_knowledge_base → RAGFlow
   ↓ 答案
本服务 → POST open.feishu.cn/open-apis/im/v1/messages/{id}/reply
```

选**长连接**而非 Webhook 回调，是为了适配 nanzi 的本地部署：飞书 SDK 主动连出去，本机不需要公网地址，也不需要内网穿透。

## 前置条件

| 项 | 状态 |
| --- | --- |
| nanzi 平台运行在 `http://localhost:8001` | 必需 |
| 飞书应用已添加「机器人」能力、已发布 | 必需 |
| 飞书事件订阅选「长连接」并订阅 `im.message.receive_v1` | 必需 |
| 飞书权限：`im:message`、`im:message:send_as_bot` | 必需 |
| nanzi 平台 MCP 开关：`platform_enabled` + `knowledge_enabled` + `agent_enabled` | 必需 |
| nanzi MCP access_token（scope 含 `agent:invoke`） | 必需，见 `.env` |

## 运行

```bash
cd ~/project/feishu-gateway
.venv/bin/python bot.py
```

自检（不连飞书，只验 nanzi 侧链路）：

```bash
.venv/bin/python bot.py --selftest "京东是什么时候成立的？"
```

**冒烟测试**（改完代码必跑，端到端跑完整链路，不连飞书）：

```bash
.venv/bin/python smoke_test.py "产假多少天"
```

会打印占位卡片、中间帧、最终答案的推送时序。**改完 `bot.py` 一定要跑它**——参数名写错这类错误只有走完整链路才会暴露（曾经因为 `knowledge_base_ids` 拼错导致机器人收到第一条消息就崩溃）。

日志出现 `connected to wss://msg-frontier.feishu.cn/ws/v2` 且无报错即就绪。

## 配置（.env）

| 变量 | 说明 |
| --- | --- |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 飞书应用凭据 |
| `NANZI_MCP_ENDPOINT` | 平台 MCP 端点。**Host 必须与 nanzi 的 `APP_PUBLIC_URL` 一致**，否则被 DNS 重绑定保护拦为 421 |
| `NANZI_MCP_TOKEN` | 个人 MCP Access Token，scope 需含 `agent:invoke` |
| `NANZI_AGENT_ID` | 默认智能体（速答版），命中路由关键词时改用 `NANZI_AGENT_ID_LONG` |
| `NANZI_AGENT_ID_LONG` | 长版智能体（完整梳理用），留空则关闭路由 |
| `NANZI_ROUTE_KEYWORDS` | 意图路由关键词，逗号分隔。命中任一即走长版；留空 = 关闭路由 |
| `NANZI_KNOWLEDGE_BASE_IDS` | 逗号分隔的知识库 id（降级检索用） |
| `REPLY_IN_GROUP_ONLY_WHEN_MENTIONED` | `1`=群里仅 @ 时回复；`0`=群里所有文本都回 |
| `MAX_QUESTION_CHARS` | 单次提问长度上限 |
| `ACK_FIRST` | `1`=先发「检索中」占位卡片，拿到答案后**原地覆盖**（对话里始终只有一条消息） |
| `NANZI_MODE` | `agent`=跑智能体出人话答案；`retrieval`=只检索返回原文片段（~1s）；`stream`=**打字机流式** |
| `NANZI_BASE_URL` / `NANZI_API_KEY` | v1 chat 的平台地址与 API Key（`stream` 模式必需） |
| `STREAM_PUSH_INTERVAL` | 打字机推送节流间隔（秒），默认 0.4。飞书卡片更新约 10 次/秒上限 |
| `FEISHU_CARD_MODE` | `off`=纯文本；`raw`=本地卡片 JSON；`template`=飞书搭建工具的模板 |
| `FEISHU_CARD_RAW_JSON_FILE` | raw 模式用的卡片 JSON 文件 |
| `FEISHU_CARD_VAR_ANSWER` / `FEISHU_CARD_VAR_QUESTION` | 答案 / 问题填入哪个模板变量 |

## 输出形态

### 卡片模板

`card_template2.json` 是精简版（标题 + 问题 + markdown 答案），`card_template2.full.json` 是原始完整版（欢迎语 + 推荐资料 + 反馈按钮）。

两级替换策略：

1. **精确替换** —— 模板里有 `{{content}}` / `${content}` / `{{ content }}` 就直接替换
2. **语义智能插入** —— 模板里没有占位符时：问题填 `header.subtitle`，答案作为新 markdown 块插到「免责声明 / 引用提示」之前（锚点正则能穿透嵌套）

### HTML 清洗

nanzi 的答案含 `<table>` 等 HTML，而飞书卡片的 markdown 组件既不解析 HTML、也不支持 markdown 表格语法。`sanitize_for_card()` 会把表格转成「单元格 ｜ 单元格」的分隔文本行，`&nbsp;` 转成正常空格。

### 占位消息

收到问题 → 立刻发一张「检索中」占位卡片 → 答案到手后 `PATCH` **原地覆盖**同一张卡片。

**不用撤回**：飞书的 `DELETE /im/v1/messages/{id}` 就是撤回，会在聊天里显示「XX 撤回了一条消息」的系统提示，这是平台行为、无法关闭。所以走原地覆盖——占位内容被答案替换，等效于「从没出现过占位」。

### 卡片按钮回调

长连接模式下也能收到 `card.action.trigger`（**不需要公网回调地址**）。反馈写入 `feedback.jsonl`，并弹 toast「感謝您的回饋」。

### 卡片做不到的事

| 想做的 | 结果 |
| --- | --- |
| loading 转圈动画 | ❌ 飞书不支持 `loading` 组件（200621 not support tag: loading） |
| 打字机逐字浮现 | ⚠️ 需要 `cardkit:card:write` 权限 + 模板开 `streaming_mode` + 数据源换成 v1 chat 的 SSE |
| 无痕删除消息 | ❌ 撤回必有系统提示，只能用原地覆盖 |

## 性能

实测（同一问题「公司产假怎么休？」，知识库 = 京东企业知识库）：

| 配置 | 端到端耗时 | 说明 |
| --- | --- | --- |
| 输出不限（改动前） | 11~79s，**中位 ~20s** | 慢在模型输出 4241 token（system prompt 强制"分章节+表格+追问建议"，对 IM 场景是浪费） |
| **`max_output_tokens=2048`（当前）** | **~21s** | 削掉长尾：最坏情况 79s → 21s，答案核心完整 |
| `NANZI_MODE=retrieval` | **0.2~0.9s** | 只检索不做总结，返回原文片段 + 文档名 + 页码 |

耗时构成（`max_output_tokens=2048` 前的一次 trace）：

| 步骤 | 耗时 |
| --- | --- |
| 知识库检索 ×3 | 2.2s |
| 首轮 model_call（决定调工具，prompt 19.7k） | 8.7s |
| 末轮 model_call（生成答案） | 68.4s ← 87% 的时间 |

优化手段：

- **平台侧**：`max_output_tokens=2048`（模型管理页）。这是全局设置，Web UI 的回答也会变短。
- **中转侧**：`ACK_FIRST=1` 先回「正在查询知识库…」消除沉默感；`NANZI_MODE=retrieval` 切到 1 秒纯检索。

若要再快，只能放弃 LLM 总结（走检索模式），或为飞书单独建一个短 prompt 的速答 Agent。

## 意图路由：速答 vs 长版

平台上有两个知识库智能体，各有取舍：

| | 速答 `feishu-quick-answer` | 长版 `sys-agent-kb` |
| --- | --- | --- |
| 耗时 | 8~12s | 15~25s |
| 答案长度 | 275~550 字符 | 1300~2800 字符 |
| 表格 / 追问建议 | 无 | 有 |
| 适用 | 单点事实查询（日常） | 完整梳理、横向对比 |

路由规则：问题命中 `NANZI_ROUTE_KEYWORDS` 任一关键词即走长版，否则走速答。命中情况会记在日志里（`意图路由：命中「xxx」→ 长版 Agent`）。

默认关键词：所有、全部、完整、详细、梳理、对比、分别、逐条、每个、全览、汇总。

**「有哪些」默认不在列表里**——它太常见，加进去会让日常问题普遍慢 3~5 秒。想让聚合类问题也走长版，把 `有哪些` 加进 `NANZI_ROUTE_KEYWORDS` 即可。

## 打字机模式（stream）

`NANZI_MODE=stream` 走 `POST /api/v1/chat/completions` 的 **SSE**，把 Agent 的输出增量按节流间隔 PATCH 到同一张卡片上，形成文字逐渐浮现的效果。

### SSE 事件语义（实测）

| 事件 | 内容 | 用途 |
| --- | --- | --- |
| `process_narration` | 逐字增量（含思考叙述与答案正文） | **打字机的燃料** |
| `process_narration_commit` | 过程叙述定稿 | 备用 |
| `process_narration_promote` | **最终答案全文** | 收尾替换 |
| `reasoning_content` | 模型英文内部思考 | 默认不外露 |
| `citation` | 命中的文档片段 | 可用于来源展示 |
| `agent_reply` | phase=start/end | 仅状态标记，**不带内容** |
| `meta` / `run_status` / `keepalive` | 用量 / 状态 / 心跳 | — |

### 为什么用节流 PATCH 而不是原生流式

飞书**原生**卡片流式（逐字上屏）需要三样东西：

1. 权限 `im:app_feed_card:write`（创建/更新应用消息流卡片）
2. 权限 `cardkit:card:write`（创建卡片实体 + 流式更新文本组件）
3. 应用能力：开发者后台添加「**消息流卡片**」——**不加的话卡片会渲染成「请升级至最新版本客户端，以查看内容」**

当前实现用「节流 PATCH 卡片」模拟，**零额外权限**，效果接近。权限到位后可升级为原生流式。

### 注意

- 流式模式下 API Key 绑定的用户必须**同时有**智能体与知识库授权（`v1 chat` 按用户鉴权，与 MCP 的 token 鉴权是两套体系）
- 打字机阶段的文本来自 `process_narration`，是「思考叙述 + 答案正文」的混合体；收尾时会被 `process_narration_promote` 的正式答案整体替换

## 引用证据（角标 → 来源 → 原文）

知识库问答的答案原本只有 `[ID:11]` 这样的角标，读者既不知道出处是哪个文件、哪一页，也没法核对原文。现在卡片会把证据亮出来：

- **角标改写**：`[ID:11]` → `[《jd-policy.pdf》第24页]`；切片没有页码时退化为 `[《jd-policy.pdf》]`
- **折叠面板**：卡片底部追加 `📄 查看引用原文片段 (共N处)`，展开后逐条显示命中切片的原文段落及来源。N 以**答案正文里实际出现的角标数**为准，不是切片总数
- **匹配不到就保持原样**：角标在索引里找不到对应切片时保留 `[ID:N]`，不抛错、不阻断回答

### 数据来源契约

数据来自 nanzi `POST /api/v1/chat/completions` 的 **SSE `citation` 事件**（不是直接调 RAGFlow）。载荷形如：

```json
{"type": "citation", "tool_call_id": "...", "data": [{
  "id": "11",                    // ← 与答案里的 [ID:11] 对应
  "doc_name": "jd-policy.pdf",
  "content": "5. 婚假\n5.1 ...",
  "page_no": 24,
  "positions": [[25, 63, 494, 258, 262], ...],
  "chunk_id": "1e67a64f50ce8ef2",
  "doc_id": "a16f6b1b...", "similarity": 0.47
}]}
```

**映射规则：`data[]` 元素的 `id` 字段 ↔ 答案里的 `[ID:N]`，不是数组下标**（检索条数会随轮次变化，下标不可靠）。

该契约由 nanzi 平台提供，中转服务只消费。平台侧若变更 `citation` 事件结构，映射会失效——表现是角标保持原样、证据区不出现（静默降级，不会报错）。

### 可用范围

| 模式 | 有证据区？ | 原因 |
| --- | --- | --- |
| `stream`（打字机） | ✅ | SSE 携带 `citation` 事件 |
| `agent`（MCP） | ❌ | MCP `agent_invoke` 返回的 `citations` 实测为空数组 |
| `retrieval` | ❌ | 该模式不走 Agent，无引用角标 |

### 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CITATION_EVIDENCE_ENABLED` | `1` | 是否展示证据区并改写角标 |
| `CITATION_MAX_CHARS` | `400` | 单条切片原文的展示上限，超出截断并标注省略 |
| `CARD_MAX_BYTES` | `30720` | 卡片 `content` 字节上限（飞书硬上限 30KB），超出则**降级为不展示证据区**，答案与来源标注保留 |

### 安全

切片原文来自用户上传的文档，属不可信输入：渲染前会做 HTML 清洗（`<table>` 等标签转纯文本行、实体还原），并**去掉 markdown 链接的跳转目标**，只保留文字——原文不会变成可点击的外部跳转。

## Mermaid 图渲染

nanzi 的回答里可能带 ` ```mermaid ` 代码块（流程图、状态图等）。飞书卡片的 markdown 组件不渲染 mermaid，因此中转服务会：

1. 识别答案里的 mermaid 代码块
2. **本地渲染**成 PNG（`mermaid-renderer/` 下的 mermaid-cli + 系统 Chrome）
3. 上传到飞书换取 `image_key`
4. 以 `img` 组件插入卡片（答案文本被拆成「文字段 / 图片 / 文字段」）

**本地渲染，不外传内容**——mermaid.ink 之类的公共渲染服务会把图源码（可能含内部制度内容）发到公网，这里一律走本地。

### 依赖

```bash
cd mermaid-renderer
PUPPETEER_SKIP_DOWNLOAD=true npm install @mermaid-js/mermaid-cli --cache ../.npm-cache
```

`puppeteer-config.json` 指向系统 Chrome（不下载 chromium）。渲染一张约 3 秒。

### 降级

渲染或上传失败时，该图**降级为原始代码块**（飞书显示成代码样式），内容不丢；其余部分正常展示。

### 已知限制

- 飞书卡片当前版本只接受 `img_key` / `alt` / `title` / `preview`，带 `size` 会报 `img size is not allowed`，带 `scale_type` 会报 `invalid scale_type`
- 渲染是同步完成的（每张约 3 秒），会延后最终答案的显示

### 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MERMAID_ENABLED` | `1` | 是否渲染 mermaid 为图片 |
| `MERMAID_TIMEOUT` | `30` | 单张渲染超时（秒） |

## 注意事项

- **长连接只支持单实例**：别同时开多个 `bot.py`，事件只会投给其中一个。
- **token 会过期**：MCP access_token 有效期由签发时决定（当前签的是 **1 年**）。过期后调 `/api/portal/mcp-service/clients/{client_id}/user-access-token` 重新签发，更新 `.env`。
- **平台侧上限已放宽到 1 年**：`MAX_ACCESS_TOKEN_TTL_SECONDS` 与服务台接口的 `expires_in` 上限同步改为 365 天；前端【MCP 服务台】的「有效期」下拉新增「1 年」选项。
- **多轮上下文**：服务按飞书 `chat_id` 记住 nanzi 的 `conversation_id`，1 小时内追问会带上上文。
- **回答耗时约 10~15 秒**（完整 Agent + 检索），飞书侧表现为收到消息后延迟回复。
- **知识库权限跟着用户走**：`agent_invoke` 以 access_token 所属用户身份执行，该用户须被授权目标知识库与智能体。

## 换用纯检索模式

若不想跑 Agent（更快、但没有总结），把 `bot.py` 中 `answer()` 里的 `nanzi.ask_agent(...)` 换成 `nanzi.search_knowledge(...)`，自行拼装片段。`knowledge_search` 需要 token 含 `knowledge:search` scope。
