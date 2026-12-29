"""后台任务通知注入中间件（chat 代理模式使用）。

在每次模型调用前（before_model）领取当前代理线程的待投递通知并注入 state，
使运行中的 agent 无需等待本轮结束即可感知后台任务/子代理完成结果。
空闲根会话的通知自动续跑由 SessionManager + chat automated turn 负责。
深度研究域不启用 agent 级后台任务，不注入本中间件。
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage
from langgraph.config import get_config

from Django_xm.apps.background_tasks.services.notifications import (
    claim_notifications_for_thread,
    claim_notifications_for_thread_sync,
)

logger = logging.getLogger(__name__)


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


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item) for item in content
        )
    return str(content or "")


class BackgroundNotificationMiddleware(AgentMiddleware):
    """后台任务完成通知注入中间件。"""

    name = "background_notifications"

    @staticmethod
    def _build_update(state: dict[str, Any], notifications: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not notifications:
            return None
        messages = state.get("messages") or []
        existing_text = "\n".join(_message_text(getattr(m, "content", "")) for m in messages)
        pending = [n for n in notifications if n.get("marker") and n["marker"] not in existing_text]
        if not pending:
            return None
        content = "\n\n".join(n["content"] for n in pending)
        sources = [f"{n['source_kind']}:{n['source_id']}" for n in pending]
        logger.info(
            f"[BackgroundNotifyMiddleware] 注入后台通知: count={len(pending)}, sources={sources}"
        )
        return {"messages": [HumanMessage(content=content)]}

    def before_model(self, state: dict[str, Any], runtime) -> dict[str, Any] | None:
        thread_id = _current_thread_id()
        if not thread_id:
            return None
        notifications = claim_notifications_for_thread_sync(thread_id)
        return self._build_update(state, notifications)

    async def abefore_model(self, state: dict[str, Any], runtime) -> dict[str, Any] | None:
        thread_id = _current_thread_id()
        if not thread_id:
            return None
        notifications = await claim_notifications_for_thread(thread_id)
        return self._build_update(state, notifications)
