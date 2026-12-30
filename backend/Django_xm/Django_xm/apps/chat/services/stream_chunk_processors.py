"""流式消息块处理（正文增量与思考增量提取）。

工具调用生命周期事件已收敛为单一管线，本模块不再参与：
- 归一化：``apps.tools.tool_event_extractor.ToolEventExtractor``（有状态唯一提取器）
- 发布编排：``common.tool_event_publisher.publish_tool_lifecycle_event``

本模块输出原始增量事件，由 ``stream.loop`` 写入统一时间线（``Timeline``）：
- ``reasoning_delta``：当前模型步骤的思考增量（仅深度思考启用时产出）
- ``chunk``：正文增量（不论是否伴随工具调用，一律保留为时间线正文段）

思考内容提取统一使用 ai_engine 单源：
``extract_thinking_content`` 导入自 ``apps.ai_engine.services.thinking``。
"""

import logging

from langchain_core.messages import AIMessage

from Django_xm.apps.ai_engine.services.thinking import extract_thinking_content
from Django_xm.common.messages import content_to_str

logger = logging.getLogger(__name__)


def process_stream_chunk(
    chunk,
    accumulated_reasoning: dict | None = None,
    mode: str = "agent",
    enable_deep_thinking: bool = False,
):
    """流式 chunk 分派入口（AIMessage 正文/思考增量；ToolMessage 事件由 extractor 处理）。"""
    assert accumulated_reasoning is not None  # noqa: S101
    if chunk is None:
        return

    if isinstance(chunk, tuple) and len(chunk) == 2:
        message, _ = chunk
    else:
        message = chunk

    if message is None:
        return

    if not isinstance(message, AIMessage):
        return

    # 过滤终止信号消息（ContextManagerMiddleware 注入的终止消息，不应展示给用户）
    additional_kwargs = getattr(message, "additional_kwargs", {}) or {}
    if additional_kwargs.get("_termination_signal"):
        logger.debug(f"过滤终止信号消息: {str(message.content)[:50]}")
        return

    # 思考增量：仅深度思考启用时产出（未开启不展示、不伪造思考段）
    thinking_text = extract_thinking_content(message)
    if thinking_text:
        prev = accumulated_reasoning.get("content", "") or ""
        accumulated_reasoning["content"] = prev + thinking_text
        if mode in ("agent", "chat") and enable_deep_thinking:
            yield {"type": "reasoning_delta", "data": {"content": thinking_text}}

    # 正文增量：始终保留（模型调用工具前的正文属本轮工作流过程，不再丢弃）
    if message.content:
        text = content_to_str(message.content, sep="")
        if text:
            yield {"type": "chunk", "content": text}
