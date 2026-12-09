"""编排层：把「渠道事件 → agent 回答 → 渠道渲染」串起来。

组装关系：

    飞书事件源 ──▶ Gateway.answer ──▶ 后端（各种 agent）
                          │
                          ├─ 意图短路（无关问题直接给固定句）
                          ├─ 意图路由（速答 / 长版 agent）
                          └─ 渲染：角标归并 + 引用证据面板 + mermaid 图片
                                       │
                                       ▼
                            飞书卡片（原地更新，不产生第二条消息）
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any

from channels.feishu.cards import FeishuCardRenderer
from channels.feishu.client import FeishuClient
from channels.feishu.ws import FeishuEventSource
from config import Settings, build_settings
from core.agent import AgentBackend, AgentEvent, Citation
from core.citation import CitationIndex
from core.mermaid import LocalMermaidRenderer
from core.session import ConversationStore, IncomingMessage, UnansweredPolicy

logger = logging.getLogger("feishu-gateway")

# 与知识库主题完全无关的问题（天气、闲聊、自我介绍等）。
# 命中则不询问后端，直接回固定句——省掉一次必然无果的检索。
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

    1. 命中知识库主题词 → 相关，不短路
    2. 否则问题较短（≤20 字）且命中无关词 → 判为无关
    """
    text = (question or "").strip()
    if not text or len(text) > 20:
        return False
    if _KB_TOPIC_RE.search(text):
        return False
    return bool(_IRRELEVANT_RE.search(text.lower()))


def sanitize_for_card(text: str) -> str:
    """把答案里的 HTML 拍平成飞书可渲染的纯文本。"""
    from core.citation import sanitize_html_text

    return sanitize_html_text(text)


def build_backend(settings: Settings) -> AgentBackend:
    """按配置构造后端适配器。"""
    backend = settings.backend
    if backend.kind == "openai_compat":
        from backends.openai_compat import OpenAICompatBackend

        return OpenAICompatBackend(
            backend.openai_base_url,
            backend.openai_api_key,
            model=backend.openai_model,
            system_prompt=backend.openai_system_prompt or None,
        )
    if backend.kind == "eka":
        from backends.eka import EkaBackend

        return EkaBackend(
            backend.eka_base_url,
            timeout=backend.eka_timeout,
            mode=backend.eka_mode,
            knowledge_dataset_ids=backend.eka_knowledge_dataset_ids,
        )
    from backends.nanzi import NanziBackend

    return NanziBackend(
        backend.base_url,
        backend.api_key,
        agent_id=backend.agent_id,
        knowledge_base_ids=backend.knowledge_base_ids,
        mcp_endpoint=backend.mcp_endpoint,
        mcp_token=backend.mcp_token,
    )


class Gateway:
    """渠道与后端之间的编排器。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = FeishuClient(settings.channel.app_id, settings.channel.app_secret)
        self.backend = build_backend(settings)
        self.renderer = FeishuCardRenderer(
            settings.render.card_template,
            card_var_answer=settings.render.card_var_answer,
            card_var_question=settings.render.card_var_question,
            evidence_enabled=settings.render.evidence_enabled,
            max_chars_per_chunk=settings.render.max_chars_per_chunk,
            max_bytes=settings.render.card_max_bytes,
            sanitize=sanitize_for_card,
        )
        self.store = ConversationStore()
        self.policy = UnansweredPolicy(settings.render.unanswered_text)
        # EKA 只实现流式；配置里写了别的模式也按流式跑
        self.mode = settings.render.mode
        if settings.backend.kind == "eka" and self.mode != "stream":
            logger.warning(
                "EKA 后端只支持 stream 模式，忽略配置的 mode=%s", self.mode
            )
            self.mode = "stream"
        # 最近一次处理收到的引用元数据条数（供测试区分「平台偶发没给」与「真 bug」）
        self.last_citation_count = 0
        self.mermaid = (
            LocalMermaidRenderer(
                timeout=settings.render.mermaid_timeout,
                cache_dir=settings.render.mermaid_cache_dir or None,
            )
            if settings.render.mermaid_enabled
            else None
        )

    # ------------------------------------------------------------ 发送帮手

    async def _reply(self, item: IncomingMessage, text: str, card: str | None = None) -> str | None:
        """回复一条消息；给了 card 就发卡片，否则发文本。

        注意：``FeishuClient.reply`` 的 ``msg_type`` 是 keyword-only，必须用
        partial/lambda 按关键字传——按位置传会 TypeError。
        """
        if card is not None:
            return await asyncio.to_thread(
                lambda: self.client.reply(item.message_id, card, msg_type="interactive")
            )
        return await asyncio.to_thread(
            lambda: self.client.reply(
                item.message_id, _text_content(text), msg_type="text"
            )
        )

    async def _update(self, message_id: str, card: str) -> None:
        await asyncio.to_thread(self.client.update_message, message_id, card)

    async def _placeholder(self, item: IncomingMessage, question: str) -> str | None:
        """发一张「检索中」占位卡片。"""
        if not self.settings.render.ack_first:
            return None
        card = self.renderer.render(answer=self.settings.render.placeholder_text, question=question)
        return await self._reply(item, self.settings.render.placeholder_text, card)

    # -------------------------------------------------------------- 答案流

    async def answer(self, item: IncomingMessage) -> None:
        """处理一条用户消息。"""
        settings = self.settings
        question = item.text[: settings.render.max_question_chars]

        # 与知识库完全无关的问题：直接回固定句，不询问后端
        if settings.render.irrelevant_shortcut and is_irrelevant(question):
            logger.info("意图短路：问题与知识库无关 → 直接回固定句")
            card = self.renderer.render(
                answer=settings.render.unanswered_text, question=question
            )
            await self._reply(item, settings.render.unanswered_text, card)
            return

        if self.mode == "retrieval":
            await self._answer_retrieval(item, question)
            return
        if self.mode == "agent":
            await self._answer_agent(item, question)
            return
        await self._answer_stream(item, question)

    async def _answer_retrieval(self, item: IncomingMessage, question: str) -> None:
        """纯检索：约 1 秒返回原文片段，不跑 agent。"""
        backend = self.backend
        search = getattr(backend, "search_knowledge", None)
        if search is None:
            await self._reply(item, "❌ 当前后端不支持纯检索模式")
            return
        started = time.monotonic()
        try:
            citations = await search(question, top_k=self.settings.render.retrieval_top_k)
        except Exception as exc:  # noqa: BLE001
            logger.error("检索失败: %s", exc)
            await self._reply(item, f"❌ 知识库查询失败：{exc}")
            return
        elapsed = time.monotonic() - started
        logger.info("检索模式回复: 片段数=%d 耗时=%.2fs", len(citations), elapsed)
        content = _format_chunks(citations)
        card = self.renderer.render(answer=content, question=question)
        await self._reply(item, content, card)

    async def _answer_agent(self, item: IncomingMessage, question: str) -> None:
        """一次性问答：占位卡片 → 拿答案 → 原地覆盖。"""
        placeholder_id = await self._placeholder(item, question)
        backend = self.backend
        ask = getattr(backend, "ask_agent", None)
        try:
            if ask is None:
                answer = ""
                async for event in backend.stream(question):
                    if event.kind == "answer":
                        answer = event.text
            else:
                answer = await ask(
                    question,
                    conversation_id=self.store.get(item.chat_id),
                    agent_id=self.settings.agent_for(question),
                )
        except Exception as exc:  # noqa: BLE001
            logger.error("调用后端失败: %s", exc)
            await self._reply(item, f"❌ 知识库查询失败：{exc}")
            if placeholder_id:
                await self._update(placeholder_id, self._error_card(str(exc)))
            return

        answer = self.policy.normalize(answer)
        card = self.renderer.render(answer=answer, question=question)
        if placeholder_id:
            await self._update(placeholder_id, card)
        else:
            await self._reply(item, answer, card)

    async def _answer_stream(self, item: IncomingMessage, question: str) -> None:
        """流式（打字机）模式。

        关键设计（实测飞书 PATCH 单次往返 582ms，是固定开销）：
        - **推送与消费解耦**：SSE 消费只更新「最新快照」并唤醒后台推送任务，
          绝不在消费循环里 await 网络请求，否则 PATCH 延迟会拖慢模型生成
        - **只保留最新快照**：快照式推送天然丢弃过期帧，不会越推越慢
        - **按字符数节流**：PATCH 一帧要 582ms，帧数必须克制
        - **最终答案抢占**：答案到达就推正式答案，不等中间帧推完
        """
        settings = self.settings
        placeholder_id = await self._placeholder(item, question)

        latest = [""]
        is_final = [False]
        final_text = [None]
        final_pushed = asyncio.Event()
        wakeup = asyncio.Event()
        citations = CitationIndex()
        images: list[str] = []
        # 思考文本（EKA 的 reasoning_content）——累积到最终帧折成面板
        reasoning_parts: list[str] = []
        thinking_text = [""]
        # 正文还没出来时的状态文案（模型在思考）
        thinking_hint = [""]
        # 卡片更新串行化 + 停止标志：
        # 写错误卡片要 await，await 期间推帧任务可能又发一帧——那帧 PATCH
        # 会在错误卡片之后落地，把错误文案盖成半截答案 + 光标。
        # 串行化保证「错误卡片排在所有在途帧之后」，停止标志保证不再有新帧。
        update_lock = asyncio.Lock()
        stopped = [False]

        async def push(text: str, cursor: bool = False) -> None:
            if not placeholder_id:
                return
            display = text or thinking_hint[0]
            body = display + ("▍" if cursor else "")
            card = self.renderer.render(
                answer=body,
                question=question,
                citations=citations if is_final[0] else None,
                mermaid_images=images if is_final[0] else None,
                thinking_text=thinking_text[0] if is_final[0] else None,
            )
            async with update_lock:
                if stopped[0]:
                    return
                await self._update(placeholder_id, card)

        async def pusher() -> None:
            last_pushed = ""      # 上次推的**显示**文本（正文或提示语）
            last_text_len = 0     # 上次推的**正文**长度（增量阈值只看它）
            while True:
                await wakeup.wait()
                wakeup.clear()
                text = latest[0]
                display = text or thinking_hint[0]
                if is_final[0]:
                    # 最终帧**无条件推**：平台的 promote 答案有时与 narration
                    # 累积内容完全相同，此时 text == last_pushed，若按「内容没
                    # 变就跳过」处理，最终帧会被吃掉——而只有最终帧才带引用
                    # 证据面板，用户看到的就是「停在没有面板的中间帧」。
                    await push(text, cursor=False)
                    last_pushed = display
                    final_pushed.set()
                    return
                if display == last_pushed:
                    continue
                if (
                    last_text_len
                    and len(text) - last_text_len < settings.render.stream_min_chars
                ):
                    # 增量太小，等下一次唤醒；首帧无条件推。
                    # 阈值只看**正文**长度：提示语「🤔 正在思考…」不该算进来，
                    # 否则提示之后的正文要攒够一整段才推第一帧。
                    continue
                await push(text, cursor=True)
                last_pushed = display
                last_text_len = len(text)
                # 帧间隔下限：平台的 narration 事件常在生成末尾批量到达，
                # 不加限制的话几帧挤在一瞬间，用户看不到渐进效果。
                if settings.render.min_frame_interval > 0:
                    await asyncio.sleep(settings.render.min_frame_interval)

        pusher_task = asyncio.create_task(pusher())

        buffer: list[str] = []
        pending_citations: list[Citation] = []
        answer_text = ""
        try:
            async for event in self.backend.stream(
                question, conversation_id=self.store.get(item.chat_id)
            ):
                if event.kind == "narration":
                    buffer.append(event.text)
                    if not is_final[0]:
                        latest[0] = "".join(buffer)
                        wakeup.set()
                elif event.kind == "citation":
                    pending_citations.extend(event.citations)
                elif event.kind == "reasoning":
                    # 模型的思考文本——不进入正文，最终帧折成「思考过程」面板
                    reasoning_parts.append(event.text)
                    if not latest[0] and not thinking_hint[0]:
                        thinking_hint[0] = "🤔 正在思考…"
                        wakeup.set()
                elif event.kind == "status":
                    payload = event.payload or {}
                    turn_id = payload.get("turn_id")
                    if turn_id:
                        logger.info("轮次 turn_id=%s", turn_id)
                    if (
                        payload.get("type") == "thinking"
                        and not latest[0]
                        and not thinking_hint[0]
                    ):
                        thinking_hint[0] = "🤔 正在思考…"
                        wakeup.set()
                elif event.kind == "meta":
                    # EKA 的 retrieval 事件带 conversation_id——多轮上下文靠它
                    conversation_id = (event.payload or {}).get("conversation_id")
                    if conversation_id:
                        self.store.set(item.chat_id, str(conversation_id))
                elif event.kind == "answer":
                    # 只记录，不立即推：平台大多数时候 citation 在 answer 之前，
                    # 但偶尔会晚到——流尾再推能把晚到的 citation 一并收齐，
                    # 否则会出现「角标没归并 / 证据面板缺失」的偶发不一致。
                    answer_text = event.text
                elif event.kind == "error":
                    # 先停推帧，再写错误卡片（原地覆盖占位卡片，不额外发第二条
                    # 消息——全程只有一条消息）
                    stopped[0] = True
                    if placeholder_id:
                        async with update_lock:
                            await self._update(
                                placeholder_id, self._error_card(event.text)
                            )
                    else:
                        await self._reply(item, f"❌ {event.text}")
                    pusher_task.cancel()
                    return
        except Exception as exc:  # noqa: BLE001
            logger.exception("流式调用失败: %s", exc)
            stopped[0] = True
            if placeholder_id:
                async with update_lock:
                    await self._update(
                        placeholder_id, self._error_card(f"流式查询失败：{exc}")
                    )
            else:
                await self._reply(item, f"❌ 流式查询失败：{exc}")
            pusher_task.cancel()
            return

        if not answer_text:
            answer_text = "".join(buffer).strip()

        # 未命中压平：nanzi 等后端把「未检索到」类回答统一成一句固定提示。
        # EKA 的文案有自己的口径（零命中带三条建议），**原样透传**。
        # 注意必须在最终帧推送**之前**算完——否则最终卡片与 mermaid 补发卡片
        # 的文案会不一致（一个压平过、一个没压）。
        if self.backend.name == "eka":
            answer_text = answer_text.strip() or settings.render.unanswered_text
        else:
            answer_text = self.policy.normalize(answer_text)

        citations = CitationIndex(pending_citations)
        self.last_citation_count = len(citations)
        logger.info(
            "收集到引用元数据 %d 条（答案引用 %d 处）",
            len(citations),
            len(citations.referenced_ids(answer_text)),
        )
        # 先推最终答案，**不**等 mermaid 渲染——渲染要几秒，等它会让用户
        # 盯着停在中间帧的卡片。渲染完再补一次带图的卡片。
        final_text[0] = answer_text
        latest[0] = answer_text
        is_final[0] = True
        thinking_text[0] = "".join(reasoning_parts).strip()
        wakeup.set()

        try:
            await asyncio.wait_for(final_pushed.wait(), timeout=20)
        except asyncio.TimeoutError:
            logger.warning("最终答案推送超时")
        pusher_task.cancel()

        # mermaid 图后补：答案已经推完了，渲染完再把带图的卡片补发一次
        images = await self._render_mermaid(answer_text)
        if images and placeholder_id:
            try:
                card = self.renderer.render(
                    answer=answer_text,
                    question=question,
                    citations=citations,
                    mermaid_images=images,
                    # 补发的这张卡片会盖掉最终帧——思考过程面板必须一起带上，
                    # 否则流程类问题（EKA 会出 mermaid）恰好看不到思考过程
                    thinking_text=thinking_text[0],
                )
                await self._update(placeholder_id, card)
                logger.info("已补发带 mermaid 图的卡片")
            except Exception:  # noqa: BLE001
                logger.exception("补发带 mermaid 图的卡片失败")

    async def _render_mermaid(self, answer: str) -> list[str]:
        """渲染答案里的 mermaid 并上传，返回 image_key 列表。"""
        if not self.mermaid or not answer:
            return []
        from core.mermaid import extract_mermaid_blocks

        blocks = extract_mermaid_blocks(answer)
        if not blocks:
            return []
        rendered = await asyncio.gather(
            *(self.mermaid.render(code) for code in blocks), return_exceptions=True
        )
        keys: list[str] = []
        for item in rendered:
            if isinstance(item, Exception) or item is None:
                logger.warning("mermaid 渲染失败，降级为代码块")
                keys.append("")
                continue
            try:
                key = await asyncio.to_thread(self.client.upload_image, item)
            except Exception:  # noqa: BLE001
                logger.exception("mermaid 图片上传失败")
                key = None
            keys.append(key or "")
        logger.info("已渲染 mermaid 图 %d 张", len(keys))
        return keys

    def _error_card(self, message: str) -> str:
        return self.renderer.render(answer=f"❌ {message}", question="")


def _text_content(text: str) -> str:
    import json

    return json.dumps({"text": text}, ensure_ascii=False)


def _format_chunks(citations: list[Citation]) -> str:
    """把检索片段整理成可读文本。"""
    if not citations:
        return "🔍 知识库里没有找到相关内容。"
    lines = [f"🔍 知识库检索结果（{len(citations)} 条片段）："]
    for index, citation in enumerate(citations, 1):
        location = citation.doc_name or "未知文档"
        if citation.page_no is not None:
            location += f" p.{citation.page_no}"
        score = (
            f" · 相似度 {citation.similarity:.3f}"
            if citation.similarity is not None
            else ""
        )
        lines.append(
            f"\n**{index}. {location}**{score}\n{(citation.content or '').strip()}"
        )
    lines.append("\n——以上为知识库原文片段，未做归纳。")
    return "\n".join(lines)


# ------------------------------------------------------------------ 运行时


async def run(settings: Settings) -> None:
    """启动长连接并处理消息。"""
    gateway = Gateway(settings)
    queue: asyncio.Queue[IncomingMessage] = asyncio.Queue()

    async def worker() -> None:
        while True:
            item = await queue.get()
            # 单条消息的异常绝不能带崩整个服务——否则机器人会在收到第一条
            # 消息时静默退出，用户只看到「发了消息没反应」
            try:
                await gateway.answer(item)
            except Exception:  # noqa: BLE001
                logger.exception("处理消息时出错（已隔离，服务继续运行）")
                try:
                    await gateway._reply(item, "❌ 处理消息时出错，请稍后重试。")
                except Exception:  # noqa: BLE001
                    logger.exception("回复错误提示失败")

    worker_task = asyncio.create_task(worker())

    source = FeishuEventSource(
        settings.channel.app_id,
        settings.channel.app_secret,
        on_message=queue.put_nowait,
        reply_only_when_mentioned=settings.channel.reply_only_when_mentioned,
        # SDK 回调在 WebSocket 线程，必须把事件投递回事件循环线程
        loop=asyncio.get_running_loop(),
        log_level=os.environ.get("FEISHU_LOG_LEVEL", "INFO"),
    )

    def run_sdk() -> None:
        try:
            source.run()
        except Exception:  # noqa: BLE001
            logger.exception("飞书长连接异常退出")

    await asyncio.to_thread(run_sdk)
    worker_task.cancel()


def main() -> int:
    import argparse

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="飞书渠道的 agent 网关")
    parser.add_argument("--selftest", help="只测后端侧链路（不连飞书）")
    args = parser.parse_args()

    settings = build_settings()
    if args.selftest:
        return asyncio.run(selftest(settings, args.selftest))
    asyncio.run(run(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
