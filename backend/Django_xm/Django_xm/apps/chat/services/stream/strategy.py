"""StreamStrategy — 流式模式策略

封装普通 agent 模式与深度思考模式的差异点（仅模式标识与思考源）：
- ``enable_deep_thinking``：是否产出思考段（未开启不生成思考段）
- ``reasoning_source``：思考事件来源标识

思考段的分段/完成/折叠由 ``stream.loop`` 的统一时间线（``Timeline``）按
模型步骤驱动，策略不再发送占位文案或重复完成事件。
"""

import logging
from collections.abc import AsyncGenerator

from .context import StreamContext

logger = logging.getLogger(__name__)


class BaseStreamStrategy:
    """策略基类：共享 handle_special_event 逻辑"""

    enable_deep_thinking: bool = False
    reasoning_source: str = "model_intrinsic"

    async def on_loop_start(self, ctx: StreamContext, data: dict) -> AsyncGenerator[dict, None]:
        """循环开始前的事件流（思考段由统一时间线在真实模型输出时创建，无占位事件）。"""
        return
        yield  # 使函数成为 async generator

    def handle_special_event(self, event: dict, ctx: StreamContext) -> list[dict] | None:
        """处理 tool_usage_dedup / tool_usage_blocked / reasoning 等特殊事件

        Returns:
            None → 透传原始事件
            List[dict] → 替换为这些事件（不透传原始事件）
            [] → 消费原始事件（不 yield 任何事件）
        """
        event_type = event.get("type")

        # tool_usage_dedup：记录日志，不推送前端
        if event_type == "tool_usage_dedup":
            tool_info = event.get("data", {})
            short_msg = tool_info.get("short_circuit_response", "")
            logger.info(f"[Stream] 工具 {tool_info.get('tool_name')} 被去重: {short_msg}")
            return []

        # tool_usage_blocked：渐进式阻断，记录警告，以 chunk 形式通知前端
        if event_type == "tool_usage_blocked":
            tool_info = event.get("data", {})
            short_msg = tool_info.get("short_circuit_response", "")
            logger.warning(f"[Stream] 工具 {tool_info.get('tool_name')} 被阻断: {short_msg}")
            chunk_content = f"\n\n[系统提示] {short_msg}\n"
            ctx.current_message_content += chunk_content
            block, _ = ctx.timeline.append_text(chunk_content)
            return [
                {
                    "type": "chunk",
                    "content": chunk_content,
                    **({"block_id": block["id"]} if block else {}),
                }
            ]

        # reasoning 事件：跟踪模型是否产生推理内容
        if event_type == "reasoning":
            if not ctx.has_sent_reasoning:
                ctx.has_sent_reasoning = True
            ctx.has_model_reasoning = True
            return None  # 透传

        return None  # 其他事件透传


class NormalStreamStrategy(BaseStreamStrategy):
    """普通 agent 模式策略"""

    enable_deep_thinking = False
    reasoning_source = "model_intrinsic"


class DeepThinkingStreamStrategy(BaseStreamStrategy):
    """深度思考模式策略"""

    enable_deep_thinking = True
    reasoning_source = "deep_thinking"
