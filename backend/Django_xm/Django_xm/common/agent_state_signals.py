"""Agent state 中的治理信号字段（上下文压缩等）。

放在 common：context_manager 中间件（产出方）与 agent_hub 配置（schema 注入方）、
chat stream loop（消费方）都能无依赖地引用，不引入跨层 import。
"""

from typing import TypedDict

from langchain.agents.middleware import AgentState


COMPRESSION_DEGRADED_NOTICE = "上下文过长，已自动压缩早期消息，部分细节可能丢失"


class CompressionSignal(TypedDict):
    """一次压缩事件的信号。"""

    message: str


class GovernanceState(AgentState, total=False):
    """扩展 langchain AgentState，携带治理信号。

    degradation_signals: 压缩等降级动作产生的用户可见提示；由中间件在
        ``before_model`` 写入，chat stream loop 从 updates 事件读取并转给
        data["_stream_degradation_events"] 广播。
    """

    degradation_signals: list[CompressionSignal]
