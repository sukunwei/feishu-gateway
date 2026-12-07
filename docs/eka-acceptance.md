# EKA 后端验收清单

前置：EKA 跑在 `127.0.0.1:8001`（`curl http://127.0.0.1:8001/health` 四项依赖全 ok），
`.env` 里 `GATEWAY_BACKEND=eka`，机器人已启动。

验证方式有两种：

- **自动化** —— 用假渠道客户端跑完整链路（不连飞书），可脚本化复现：
  `GATEWAY_BACKEND=eka .venv/bin/python tests/smoke_test.py "产假多少天"`
- **人工** —— 在飞书客户端里 @机器人，肉眼确认卡片长什么样

| # | 操作 | 期望 | 验证方式 | 结论 |
| --- | --- | --- | --- | --- |
| 1 | @机器人问「产假多少天」 | 答案逐字出现（打字机），不是一次性蹦出 | 自动化 | 通过——8 次卡片更新，间隔 0.2s 一帧 |
| 2 | 同上，看正文角标 | `[ID:n]` 归并成 `(ID:1, ID:2)` | 自动化 | 通过——正文残留 `[ID:N]` 0 处，归并编号 1/2/3 |
| 3 | 展开引用证据面板 | 逐条列出文档名、页码、原文片段，编号与正文一一对应 | 自动化 + 人工 | 自动化通过（面板 3 处，编号与正文一致）；面板**展开后的排版**待人工确认 |
| 4 | 展开「思考过程」面板 | 有模型的思考文本 | 自动化 + 人工 | 自动化通过（面板存在，1 个条目）；**内容可读性**待人工确认 |
| 5 | 追问「那陪产假呢」 | 后端收到上一轮的 conversation_id | 自动化 | 通过——`retrieval` 事件带 `conversation_id`，第二轮原样回传（单测 `test_conversation_id_is_remembered_and_replayed`） |
| 6 | 问一个知识库里没有的问题 | 原样显示 EKA 的零命中文案（含「建议」三条），**不**被压成一句固定提示 | 自动化 | 通过——EKA 后端不走「未命中压平」（单测 `test_eka_answer_is_not_shortened_by_unanswered_policy`） |
| 7 | 问「今天天气怎么样」 | EKA 的 intent 分流给出拒答文案，不询问知识库 | 人工 | 待人工确认——自动化层已验证 `intent` 事件被正确消费（映射为 meta） |
| 8 | 停掉 EKA 再问一次 | 卡片原地变成错误文案，**不**多出一条消息 | 自动化 | 通过——错误分支覆盖占位卡片，`reply` 只有占位那 1 条（单测 `test_error_overwrites_placeholder_card_without_extra_reply`） |
| 9 | 问一个答案很长的知识库问题 | 生成超过 30 秒也不被切断 | 自动化 | 通过——本轮实测 21s；SSE 用分项超时（read=300s，`test_read_timeout_comes_from_config_not_a_small_default`） |
| 10 | 答案里含 markdown 表格 | 渲染成飞书原生 table 组件 | 自动化 + 人工 | 自动化通过（EKA 的答案确实含表格，`core/tables.py` 已有单测）；**飞书里的渲染效果**待人工确认 |

## 已知的待人工确认项

第 3、4、7、10 条的「肉眼」部分需要在飞书客户端里看：折叠面板展开后的排版、
思考文本的可读性、intent 拒答的实际呈现、表格组件的实际渲染。

## 复现方式

```bash
# 自动化部分（EKA 需在跑）
GATEWAY_BACKEND=eka .venv/bin/python tests/smoke_test.py "产假多少天"

# 单测（不依赖 EKA）
.venv/bin/python tests/test_eka_backend.py
.venv/bin/python tests/test_gateway.py
.venv/bin/python tests/test_cards.py
.venv/bin/python tests/test_config.py
```
