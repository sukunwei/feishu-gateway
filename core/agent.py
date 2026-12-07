"""Agent 后端抽象。

一个 **Agent 后端** = 能用自然语言回答问题、可流式返回增量的服务。
飞书只是本组件的接入渠道；后端可以换任意实现：

- ``backends.nanzi`` —— nanzi 平台（多智能体 + 知识库 RAG）
- ``backends.openai_compat`` —— 任何兼容 OpenAI Chat Completions 协议的服务
  （大量 agent 框架都自带这个协议，接入成本最低）

核心层不认识飞书，也不认识任何具体后端；它只认下面这几个数据结构。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol, runtime_checkable


@dataclass
class Citation:
    """一条引用证据（对应某个文档切片）。

    字段名沿用 nanzi / RAGFlow 的约定，便于各后端直接透传原始载荷。
    """

    id: str
    content: str = ""
    doc_name: str = ""
    page_no: int | None = None
    similarity: float | None = None
    chunk_id: str = ""
    doc_id: str = ""
    dataset_id: str = ""
    link: str = ""
    source_type: str = ""
    positions: list[Any] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Citation":
        page = data.get("page_no")
        similarity = data.get("similarity")
        return cls(
            id=str(data.get("id", "")).strip(),
            content=str(data.get("content") or ""),
            doc_name=str(data.get("doc_name") or data.get("document_name") or ""),
            page_no=page if isinstance(page, int) and not isinstance(page, bool) else None,
            similarity=(
                float(similarity)
                if isinstance(similarity, (int, float)) and not isinstance(similarity, bool)
                else None
            ),
            chunk_id=str(data.get("chunk_id") or ""),
            doc_id=str(data.get("doc_id") or ""),
            dataset_id=str(data.get("dataset_id") or ""),
            link=str(data.get("link") or ""),
            source_type=str(data.get("source_type") or ""),
            positions=list(data.get("positions") or []),
            raw=dict(data),
        )

    @property
    def source_label(self) -> str:
        """人类可读的来源标注，如「《jd-policy.pdf》第24页」。"""
        if self.doc_name and self.page_no is not None:
            return f"《{self.doc_name}》第{self.page_no}页"
        if self.doc_name:
            return f"《{self.doc_name}》"
        if self.page_no is not None:
            return f"第{self.page_no}页"
        return ""


@dataclass
class AgentEvent:
    """后端流式事件。

    ``kind`` 取值：
    - ``narration`` —— 过程叙述的增量片段（打字机的燃料）
    - ``answer``    —— 最终答案（``final=True``）
    - ``citation`` —— 引用证据（``citations`` 携带）
    - ``reasoning`` —— 模型的思考文本增量（不进入答案正文）
    - ``status``   —— 状态帧（``payload`` 携带，如「模型仍在思考」、轮次标识）
    - ``meta``      —— 用量等元信息（``payload`` 携带）
    - ``error``     —— 出错（``text`` 携带可展示给用户的信息）
    """

    kind: str
    text: str = ""
    citations: list[Citation] = field(default_factory=list)
    payload: Any = None
    final: bool = False


@runtime_checkable
class AgentBackend(Protocol):
    """Agent 后端接口。

    实现方只需提供 :meth:`stream`，把「问题 → 增量事件」翻译出来。
    引用证据通过 ``AgentEvent.citations`` 传出；没有引用能力的后端留空即可
    （调用方会自动跳过证据区）。
    """

    name: str

    def stream(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """产出问题对应的流式事件。"""
        ...

    async def close(self) -> None:
        """释放连接等资源（可选）。"""
        ...
