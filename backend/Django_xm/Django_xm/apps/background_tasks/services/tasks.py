"""后台任务统一解析与查询（子代理 + 后台工具任务）。

统一以 task_id 视角提供状态/结果查询，供等待链路、通知服务、管理工具复用：
- 子代理：task_id 为 subagent thread_id，记录在 SubAgentInstance；
- 后台工具/命令：task_id 为 bg_xxx，记录在 BackgroundToolTask。
"""

from __future__ import annotations

from typing import Any

from asgiref.sync import sync_to_async

from Django_xm.apps.ai_engine.models import SubAgentInstance, SubAgentStatus
from Django_xm.apps.background_tasks.models import (
    TERMINAL_BACKGROUND_STATUSES,
    BackgroundToolTask,
    NotificationSourceKind,
)

SUBAGENT_TERMINAL_STATUSES = frozenset({SubAgentStatus.COMPLETED, SubAgentStatus.FAILED})


def is_terminal_status(kind: str, status: str) -> bool:
    if kind == NotificationSourceKind.SUBAGENT:
        return status in SUBAGENT_TERMINAL_STATUSES
    return status in TERMINAL_BACKGROUND_STATUSES


def resolve_task_sync(task_id: str) -> dict[str, Any] | None:
    """同步解析任务快照（统一结构，不存在返回 None）。"""
    if not task_id:
        return None
    if task_id.startswith("subagent_"):
        instance = SubAgentInstance.objects.filter(thread_id=task_id).first()
        if instance is None:
            return None
        metadata = instance.metadata or {}
        return {
            "task_id": instance.thread_id,
            "kind": NotificationSourceKind.SUBAGENT,
            "tool_name": "spawn_sub_agent",
            "title": metadata.get("agent_name") or "子代理",
            "status": instance.status,
            "result": instance.result_preview or "",
            "error": "",
            "exit_code": None,
            "output_path": "",
            "owner_thread_id": instance.parent_thread_id,
            "root_session_id": metadata.get("chat_session_id") or metadata.get("session_id") or "",
            "user_id": metadata.get("user_id"),
            "tool_call_id": metadata.get("spawn_tool_call_id") or "",
            "assistant_message_id": metadata.get("assistant_message_id") or "",
            "created_at": instance.created_at.isoformat() if instance.created_at else None,
            "finished_at": instance.updated_at.isoformat() if instance.updated_at else None,
        }

    task = BackgroundToolTask.objects.filter(task_id=task_id).first()
    if task is None:
        return None
    return {
        "task_id": task.task_id,
        "kind": NotificationSourceKind.TOOL_TASK,
        "background_kind": task.kind,
        "tool_name": task.tool_name,
        "title": task.title,
        "status": task.status,
        "result": task.output_preview or "",
        "error": task.error or "",
        "exit_code": task.exit_code,
        "output_path": task.output_path,
        "owner_thread_id": task.owner_thread_id,
        "root_session_id": task.root_session_id,
        "user_id": task.user_id,
        "tool_call_id": task.tool_call_id,
        "assistant_message_id": task.assistant_message_id,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }


async def resolve_task(task_id: str) -> dict[str, Any] | None:
    return await sync_to_async(resolve_task_sync, thread_sensitive=False)(task_id)


def list_tasks_for_thread_sync(owner_thread_id: str, *, include_terminal: bool = True) -> list[dict[str, Any]]:
    """列出指定代理线程发起的所有后台任务（子代理 + 后台工具）。"""
    items: list[dict[str, Any]] = []
    subagents = SubAgentInstance.objects.filter(parent_thread_id=owner_thread_id).order_by("-created_at")
    for instance in subagents:
        if not include_terminal and instance.status not in (
            SubAgentStatus.RUNNING,
            SubAgentStatus.INTERRUPTED_PENDING_USER_INPUT,
        ):
            continue
        metadata = instance.metadata or {}
        items.append(
            {
                "task_id": instance.thread_id,
                "kind": NotificationSourceKind.SUBAGENT,
                "tool_name": "spawn_sub_agent",
                "title": metadata.get("agent_name") or "子代理",
                "status": instance.status,
                "result": instance.result_preview or "",
                "created_at": instance.created_at.isoformat() if instance.created_at else "",
            }
        )
    tasks = BackgroundToolTask.objects.filter(owner_thread_id=owner_thread_id).order_by("-created_at")
    for task in tasks:
        if not include_terminal and task.status not in TERMINAL_BACKGROUND_STATUSES:
            continue
        items.append(
            {
                "task_id": task.task_id,
                "kind": NotificationSourceKind.TOOL_TASK,
                "tool_name": task.tool_name,
                "title": task.title or task.tool_name,
                "status": task.status,
                "result": task.output_preview or task.error or "",
                "exit_code": task.exit_code,
                "output_path": task.output_path,
                "created_at": task.created_at.isoformat() if task.created_at else "",
            }
        )
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return items


async def list_tasks_for_thread(owner_thread_id: str, *, include_terminal: bool = True) -> list[dict[str, Any]]:
    return await sync_to_async(list_tasks_for_thread_sync, thread_sensitive=False)(
        owner_thread_id, include_terminal=include_terminal
    )
