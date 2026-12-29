"""后台任务完成通知触发的自动续跑 chat turn 准备服务。

对齐 Claude Code：后台子代理/命令完成后，若根会话空闲，自动追加一轮主代理回复。
实现契约：
- 持久化一条 role=system 的自动通知消息（供前端展示与刷新恢复）+ 一条 assistant 占位消息；
- 复用 ChatSession.last_run_config 恢复模型/工具/模式配置；
- 发布 MESSAGE_ADDED 广播后由 SessionManager 启动正常 chat 执行链；
- 通知本体由 BackgroundNotificationMiddleware 在模型调用前注入（避免 fallback 重复）。
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction

from Django_xm.apps.background_tasks.services.notifications import (
    claim_pending_for_automated_turn_sync,
)

logger = logging.getLogger(__name__)

_RUN_CONFIG_KEYS = (
    "mode",
    "use_tools",
    "use_web_search",
    "use_knowledge_base",
    "use_deep_thinking",
    "enable_sandbox",
    "use_mcp",
    "selected_mcp_servers",
    "selected_tools",
    "selected_knowledge_base",
    "selected_knowledge_bases",
    "provider_id",
    "model_name",
    "special_params",
    "temperature",
    "max_tokens",
    "context_window",
    "enable_guardrails",
    "guardrails_strict_mode",
    "enable_pii",
    "enable_human_in_loop",
)

_AUTOMATED_TRIGGER = "（系统自动通知）后台任务已完成，请根据系统通知内容向用户汇报结果或继续未完成的任务。"


def extract_run_config(data: dict[str, Any]) -> dict[str, Any]:
    """从聊天请求 payload 提取需持久化的运行配置（供自动续跑 turn 复用）。"""
    return {k: data[k] for k in _RUN_CONFIG_KEYS if k in data and data[k] is not None}


def prepare_automated_turn_sync(session_id: str) -> dict[str, Any] | None:
    """同步准备自动续跑 turn：领取通知、建消息、组装启动 payload。

    Returns:
        dict：含 notification_ids、messages（待广播的序列化消息）、start_payload；
        无待投递通知返回 None。
    """
    from Django_xm.apps.chat.models import ChatMessage, ChatSession, MessageRole
    from Django_xm.apps.chat.serializers import ChatMessageSerializer, build_research_task_map

    with transaction.atomic():
        # 注意：PostgreSQL 不允许 FOR UPDATE 作用于 nullable outer join（select_related user），
        # 仅锁会话行，user 延迟读取
        session = (
            ChatSession.objects.select_for_update()
            .filter(session_id=session_id, is_deleted=False)
            .first()
        )
        if session is None:
            logger.warning(f"[AutomatedTurn] 会话不存在或已删除: {session_id}")
            return None
        notifications = claim_pending_for_automated_turn_sync(session_id)
        if not notifications:
            return None

        combined_content = "\n\n---\n\n".join(n["content"] for n in notifications)
        owner = session.user if session.user_id else None
        system_msg = ChatMessage(
            session=session,
            role=MessageRole.SYSTEM,
            content=combined_content,
            created_by=owner,
            updated_by=owner,
        )
        system_msg.save()
        assistant_msg = ChatMessage(
            session=session,
            role=MessageRole.ASSISTANT,
            content="",
            is_streaming=True,
            created_by=owner,
            updated_by=owner,
        )
        assistant_msg.save()

        run_config = dict(session.last_run_config or {})
        run_config["mode"] = "agent"
        start_payload = {
            **run_config,
            "thread_id": session_id,
            "session_type": "chat",
            "user_id": session.user_id,
            "session_id": session_id,
            "message_id": str(assistant_msg.id),
            "message": _AUTOMATED_TRIGGER,
            "_assistant_message_id": str(assistant_msg.id),
            "_automated_turn": True,
            "_notification_ids": [n["id"] for n in notifications],
        }

        research_task_map = build_research_task_map([system_msg, assistant_msg])
        serialized_messages = [
            {
                "session_id": session_id,
                "message_id": str(msg.id),
                "message": ChatMessageSerializer(msg, context={"research_task_map": research_task_map}).data,
            }
            for msg in (system_msg, assistant_msg)
        ]

        return {
            "notification_ids": [n["id"] for n in notifications],
            "messages": serialized_messages,
            "message_ids": [system_msg.id, assistant_msg.id],
            "start_payload": start_payload,
        }


def cleanup_failed_automated_turn_sync(notification_ids: list[int], message_ids: list[int]) -> None:
    """自动 turn 启动失败：删除占位消息并回退通知为待投递（周期扫描重试）。"""
    from Django_xm.apps.background_tasks.services.notifications import (
        revert_dispatching_to_pending_sync,
    )
    from Django_xm.apps.chat.models import ChatMessage

    try:
        if message_ids:
            ChatMessage.objects.filter(id__in=message_ids).delete()
    except Exception:
        logger.warning("[AutomatedTurn] 清理失败自动 turn 消息异常（非致命）", exc_info=True)
    try:
        revert_dispatching_to_pending_sync(notification_ids)
    except Exception:
        logger.warning("[AutomatedTurn] 回退通知状态异常（非致命）", exc_info=True)
