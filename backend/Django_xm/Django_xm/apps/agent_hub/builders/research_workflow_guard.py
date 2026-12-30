"""深度研究主 agent 工作流守卫中间件。

主 agent 是调度者，必须遵守「spawn_sub_agent → wait_for_subagent → 汇总报告」
编排契约。提示词约束在简单问题下可能被模型忽略（0 次工具调用直接结束），
本中间件在模型尝试输出最终回答时做结构校验：

- 尚未派发任何子代理：注入约束提醒并 jump_to=model，要求先派发子代理；
- 已派发但尚未等待（或仍有直接子代理运行/待审批）：注入提醒并要求调用
  wait_for_subagent；
- 连续多次提醒后仍不遵守：记录 WARNING 后放行，避免无限循环。

仅挂载于深度研究主图（DeepAgentBuilder），不影响 chat 代理模式。
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.config import get_config

logger = logging.getLogger(__name__)

GUARD_MARKER = "[深度研究工作流约束]"
MAX_GUARD_NUDGES = 2

SPAWN_TOOL_NAME = "spawn_sub_agent"
WAIT_TOOL_NAME = "wait_for_subagent"


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item) for item in content
        )
    return str(content or "")


def _current_thread_id() -> str:
    try:
        config = get_config()
    except Exception:
        return ""
    if not isinstance(config, dict):
        return ""
    configurable = config.get("configurable")
    if not isinstance(configurable, dict):
        return ""
    return str(configurable.get("thread_id") or "")


def _has_pending_direct_children_sync(thread_id: str) -> bool:
    if not thread_id:
        return False
    from Django_xm.apps.ai_engine.models import SubAgentInstance, SubAgentStatus

    return SubAgentInstance.objects.filter(
        parent_thread_id=thread_id,
        status__in=[
            SubAgentStatus.RUNNING,
            SubAgentStatus.INTERRUPTED_PENDING_USER_INPUT,
        ],
    ).exists()


class ResearchWorkflowGuardMiddleware(AgentMiddleware):
    """深度研究主 agent 编排契约守卫（见模块 docstring）。"""

    name = "research_workflow_guard"

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: dict[str, Any], runtime) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
        if last_ai is None:
            return None
        # 仍有工具调用 → 正常进入工具节点，不做守卫
        if getattr(last_ai, "tool_calls", None):
            return None

        spawn_indices: list[int] = []
        wait_indices: list[int] = []
        for idx, msg in enumerate(messages):
            if not isinstance(msg, AIMessage):
                continue
            for tc in getattr(msg, "tool_calls", None) or []:
                name = tc.get("name", "") if isinstance(tc, dict) else ""
                if name == SPAWN_TOOL_NAME:
                    spawn_indices.append(idx)
                elif name == WAIT_TOOL_NAME:
                    wait_indices.append(idx)

        spawn_called = bool(spawn_indices)
        last_spawn_idx = spawn_indices[-1] if spawn_indices else -1
        wait_after_spawn = any(idx > last_spawn_idx for idx in wait_indices)

        pending_children = False
        if spawn_called:
            from asgiref.sync import sync_to_async

            try:
                pending_children = await sync_to_async(
                    _has_pending_direct_children_sync, thread_sensitive=False
                )(_current_thread_id())
            except Exception:
                pending_children = False

        if spawn_called and wait_after_spawn and not pending_children:
            return None

        nudge_count = sum(
            1
            for msg in messages
            if isinstance(msg, HumanMessage) and GUARD_MARKER in _message_text(msg.content)
        )
        if nudge_count >= MAX_GUARD_NUDGES:
            logger.warning(
                f"[ResearchWorkflowGuard] 连续 {nudge_count} 次提醒后主 agent 仍未遵守编排契约，放行结束"
            )
            return None

        if not spawn_called:
            instruction = (
                "你还没有派发任何子代理就准备结束。深度研究主 agent 是调度者，"
                "必须先调用 spawn_sub_agent 派发至少 1 个子代理执行研究任务，"
                "再用 wait_for_subagent 等待结果后汇总报告。请立即调用 spawn_sub_agent。"
            )
        elif not wait_after_spawn or pending_children:
            instruction = (
                "你已派发子代理但尚未等待其完成（或仍有子代理在运行/等待审批）。"
                "必须调用 wait_for_subagent 等待全部子代理结果后再继续，不能直接结束。"
            )
        else:
            instruction = (
                "你尚未完成深度研究工作流：必须调用 spawn_sub_agent 派发子代理并"
                "调用 wait_for_subagent 等待结果后再汇总报告。"
            )

        logger.info(
            f"[ResearchWorkflowGuard] 拦截提前结束: spawn_called={spawn_called}, "
            f"wait_after_spawn={wait_after_spawn}, pending_children={pending_children}, "
            f"nudge={nudge_count + 1}"
        )
        return {
            "messages": [HumanMessage(content=f"{GUARD_MARKER} {instruction}")],
            "jump_to": "model",
        }
