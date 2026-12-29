"""后台任务终态通知服务。

职责：
- 任务终态（子代理/后台工具）落持久化 AgentNotification（按 source 唯一去重）；
- 等待链路已消费的任务不重复通知；
- owner 为已终态子代理时向上冒泡到父线程直至根会话；
- 子代理终态时把仍挂在它名下未投递的通知冒泡给父线程；
- 深度研究域任务不产生通知、不向 chat 会话冒泡；
- 根会话通知发布 SIGNAL_NOTIFY 信令，由 FastAPI SessionManager 决定注入或自动续跑 turn。

所有 DB 操作走同步函数 + sync_to_async 包装（调用方可能处于 FastAPI 事件循环）。
"""

from __future__ import annotations

import logging
from typing import Any

from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from Django_xm.apps.ai_engine.models import SubAgentInstance
from Django_xm.apps.background_tasks.models import (
    AgentNotification,
    NotificationSourceKind,
    NotificationStatus,
)
from Django_xm.apps.background_tasks.services.tasks import (
    SUBAGENT_TERMINAL_STATUSES,
    resolve_task_sync,
)
from Django_xm.common.signal_bus import SIGNAL_NOTIFY, publish_signal

logger = logging.getLogger(__name__)

_MAX_ESCALATE_DEPTH = 10


def notification_marker(source_kind: str, source_id: str) -> str:
    return f"[后台任务通知:{source_kind}:{source_id}]"


def _subagent_metadata(thread_id: str) -> dict[str, Any]:
    instance = SubAgentInstance.objects.filter(thread_id=thread_id).first()
    return (instance.metadata or {}) if instance is not None else {}


def is_research_owned_thread(thread_id: str) -> bool:
    """判断线程是否归属深度研究域（ResearchTask 自身或其子代理树）。

    深度研究不使用 agent 级后台任务/完成通知，其任务内子代理完成由等待/挂起
    链路消费；该判断用于阻止通知创建与向 chat 会话冒泡。
    """
    from django.apps import apps

    ResearchTask = apps.get_model("research", "ResearchTask")
    current = thread_id or ""
    seen: set[str] = set()
    for _ in range(_MAX_ESCALATE_DEPTH):
        if not current or current in seen:
            return False
        seen.add(current)
        if ResearchTask.objects.filter(task_id=current).exists():
            return True
        instance = SubAgentInstance.objects.filter(thread_id=current).first()
        if instance is None:
            return False
        current = instance.parent_thread_id or ""
    return False


def resolve_recipient(thread_id: str) -> tuple[str, str]:
    """解析通知最终接收线程与根会话 ID。

    - 若 owner 是仍活跃的子代理 → 通知发给子代理自身（由中间件在下次模型调用前注入）；
    - 若 owner 是已终态子代理 → 沿 parent_thread_id 向上冒泡，直至活跃子代理或根会话。
    """
    current = thread_id or ""
    root_session_id = ""
    for _ in range(_MAX_ESCALATE_DEPTH):
        if not current:
            break
        instance = SubAgentInstance.objects.filter(thread_id=current).first()
        if instance is None:
            # 根会话（chat session_id）
            if not root_session_id:
                root_session_id = current
            return current, root_session_id
        metadata = instance.metadata or {}
        root_session_id = metadata.get("chat_session_id") or metadata.get("session_id") or root_session_id
        if instance.status in SUBAGENT_TERMINAL_STATUSES:
            current = instance.parent_thread_id or ""
            continue
        return current, root_session_id or metadata.get("session_id") or ""
    return current, root_session_id


def _build_notification_content(task: dict[str, Any]) -> str:
    kind = task.get("kind")
    status = task.get("status")
    task_id = task.get("task_id")
    title = task.get("title") or task.get("tool_name") or "后台任务"
    marker = notification_marker(kind, task_id)
    if kind == NotificationSourceKind.SUBAGENT:
        body = task.get("result") or task.get("error") or "（无结果预览）"
        return (
            f"{marker} 子代理任务已结束，请根据结果向用户汇报或继续任务。\n"
            f"- 名称: {title}\n"
            f"- thread_id: {task_id}\n"
            f"- 状态: {status}\n"
            f"- 结果:\n{body}"
        )
    output = task.get("result") or ""
    error = task.get("error") or ""
    tool_name = task.get("tool_name") or ""
    is_command = tool_name == "shell_exec"
    kind_label = "后台命令" if is_command else f"后台工具 {tool_name}"
    lines = [
        f"{marker} {kind_label} 已结束，请根据结果向用户汇报或继续任务。",
        f"- 任务: {title}",
        f"- task_id: {task_id}",
        f"- 状态: {status}",
    ]
    if task.get("exit_code") is not None:
        lines.append(f"- 退出码: {task['exit_code']}")
    if task.get("output_path"):
        lines.append(f"- 输出文件: {task['output_path']}")
    if error:
        lines.append(f"- 错误: {error}")
    if output:
        lines.append(f"- 输出预览:\n{output}")
    return "\n".join(lines)


def _consume_notifications_for_sources_sync(source_ids: list[str]) -> int:
    if not source_ids:
        return 0
    return AgentNotification.objects.filter(
        source_id__in=source_ids,
        status__in=[NotificationStatus.PENDING, NotificationStatus.DISPATCHING],
    ).update(status=NotificationStatus.CONSUMED, updated_at=timezone.now())


async def consume_notifications_for_sources(source_ids: list[str]) -> int:
    """等待工具拿到结果时消费对应通知，避免重复自动总结。"""
    return await sync_to_async(_consume_notifications_for_sources_sync, thread_sensitive=False)(source_ids)


def _escalate_pending_for_terminal_subagent_sync(subagent_thread_id: str) -> list[str]:
    """子代理终态：仍挂在它名下的未投递通知冒泡给父线程。"""
    rows = list(
        AgentNotification.objects.filter(
            recipient_thread_id=subagent_thread_id,
            status__in=[NotificationStatus.PENDING, NotificationStatus.DISPATCHING],
        )
    )
    root_sessions: list[str] = []
    for row in rows:
        instance = SubAgentInstance.objects.filter(thread_id=subagent_thread_id).first()
        parent = instance.parent_thread_id if instance is not None else ""
        recipient, root_session_id = resolve_recipient(parent)
        row.recipient_thread_id = recipient
        row.root_session_id = root_session_id
        if recipient == root_session_id and root_session_id:
            row.status = NotificationStatus.PENDING
            root_sessions.append(root_session_id)
        row.save(update_fields=["recipient_thread_id", "root_session_id", "status", "updated_at"])
    return root_sessions


def _handle_task_terminal_sync(
    *,
    task_id: str,
    owner_thread_id: str,
    kind: str,
    status: str,
    awaited: bool,
) -> list[str]:
    """同步核心：写通知/消费/冒泡，返回需要发信令唤醒的根会话 ID 列表。"""
    root_sessions: list[str] = []

    # 深度研究域（ResearchTask 及其子代理树）不使用 agent 级后台通知：
    # 任务内子代理由等待/挂起链路消费，终态后也不向关联 chat 会话冒泡。
    if is_research_owned_thread(owner_thread_id) or is_research_owned_thread(task_id):
        _consume_notifications_for_sources_sync([task_id])
        return root_sessions

    if kind == NotificationSourceKind.SUBAGENT:
        root_sessions.extend(_escalate_pending_for_terminal_subagent_sync(task_id))

    # 取消类终态不自动续跑；等待链路已消费的任务不重复通知
    if awaited or status in ("cancelled",):
        _consume_notifications_for_sources_sync([task_id])
        return root_sessions

    task = resolve_task_sync(task_id)
    if task is None:
        logger.info(f"[BackgroundNotify] 任务不存在，跳过通知: task={task_id}")
        return root_sessions

    recipient, root_session_id = resolve_recipient(owner_thread_id)
    content = _build_notification_content(task)
    payload = {
        "task_id": task_id,
        "kind": kind,
        "status": status,
        "title": task.get("title") or task.get("tool_name") or "",
        "result": task.get("result") or "",
        "error": task.get("error") or "",
        "exit_code": task.get("exit_code"),
        "output_path": task.get("output_path") or "",
    }

    with transaction.atomic():
        existing = (
            AgentNotification.objects.select_for_update()
            .filter(source_kind=kind, source_id=task_id)
            .first()
        )
        if existing is not None:
            if existing.status in (NotificationStatus.CONSUMED, NotificationStatus.SKIPPED):
                return root_sessions
            existing.recipient_thread_id = recipient
            existing.root_session_id = root_session_id
            existing.event_type = status
            existing.title = payload["title"]
            existing.content = content
            existing.payload = payload
            if existing.status == NotificationStatus.DELIVERED:
                existing.save(
                    update_fields=[
                        "recipient_thread_id",
                        "root_session_id",
                        "event_type",
                        "title",
                        "content",
                        "payload",
                        "updated_at",
                    ]
                )
                return root_sessions
            existing.status = NotificationStatus.PENDING
            existing.save()
            notification = existing
        else:
            notification = AgentNotification.objects.create(
                recipient_thread_id=recipient,
                root_session_id=root_session_id,
                source_kind=kind,
                source_id=task_id,
                event_type=status,
                title=payload["title"],
                content=content,
                payload=payload,
                status=NotificationStatus.PENDING,
            )

    if recipient == root_session_id and root_session_id:
        root_sessions.append(root_session_id)
    logger.info(
        f"[BackgroundNotify] 已创建通知: source={kind}:{task_id}, recipient={notification.recipient_thread_id}, "
        f"root={notification.root_session_id}, status={notification.status}"
    )
    return root_sessions


async def handle_task_terminal(
    *,
    task_id: str,
    owner_thread_id: str,
    kind: str,
    status: str,
    awaited: bool,
) -> None:
    """生命周期终态监听器入口：写通知并发布唤醒信令。"""
    try:
        root_sessions = await sync_to_async(_handle_task_terminal_sync, thread_sensitive=False)(
            task_id=task_id,
            owner_thread_id=owner_thread_id,
            kind=kind,
            status=status,
            awaited=awaited,
        )
    except Exception:
        logger.exception(f"[BackgroundNotify] 终态通知处理失败: task={task_id}")
        return
    for session_id in dict.fromkeys(root_sessions):
        try:
            publish_signal(SIGNAL_NOTIFY, session_id, {"session_id": session_id})
        except Exception:
            logger.exception(f"[BackgroundNotify] 发布通知信令失败（周期扫描兜底）: session={session_id}")


def claim_notifications_for_thread_sync(thread_id: str) -> list[dict[str, Any]]:
    """原子领取并标记已投递：当前代理线程所有待投递通知。"""
    if not thread_id:
        return []
    now = timezone.now()
    with transaction.atomic():
        rows = list(
            AgentNotification.objects.select_for_update()
            .filter(
                recipient_thread_id=thread_id,
                status__in=[NotificationStatus.PENDING, NotificationStatus.DISPATCHING],
            )
            .order_by("created_at")
        )
        if not rows:
            return []
        ids = [row.id for row in rows]
        AgentNotification.objects.filter(id__in=ids).update(
            status=NotificationStatus.DELIVERED, delivered_at=now, updated_at=now
        )
        return [
            {
                "id": row.id,
                "source_kind": row.source_kind,
                "source_id": row.source_id,
                "content": row.content,
                "marker": notification_marker(row.source_kind, row.source_id),
                "root_session_id": row.root_session_id,
                "payload": row.payload,
            }
            for row in rows
        ]


async def claim_notifications_for_thread(thread_id: str) -> list[dict[str, Any]]:
    return await sync_to_async(claim_notifications_for_thread_sync, thread_sensitive=False)(thread_id)


def claim_pending_for_automated_turn_sync(session_id: str) -> list[dict[str, Any]]:
    """原子领取根会话待投递通知并置 DISPATCHING（防止并发重复启动自动 turn）。"""
    if not session_id:
        return []
    now = timezone.now()
    with transaction.atomic():
        rows = list(
            AgentNotification.objects.select_for_update()
            .filter(
                recipient_thread_id=session_id,
                root_session_id=session_id,
                status=NotificationStatus.PENDING,
            )
            .order_by("created_at")
        )
        if not rows:
            return []
        AgentNotification.objects.filter(id__in=[r.id for r in rows]).update(
            status=NotificationStatus.DISPATCHING, updated_at=now
        )
        return [
            {
                "id": row.id,
                "source_kind": row.source_kind,
                "source_id": row.source_id,
                "content": row.content,
                "marker": notification_marker(row.source_kind, row.source_id),
                "payload": row.payload,
            }
            for row in rows
        ]


def revert_dispatching_to_pending_sync(notification_ids: list[int]) -> None:
    if not notification_ids:
        return
    AgentNotification.objects.filter(
        id__in=notification_ids, status=NotificationStatus.DISPATCHING
    ).update(status=NotificationStatus.PENDING, updated_at=timezone.now())


def mark_session_notifications_skipped_sync(session_id: str) -> None:
    """用户停止/取消会话：待投递通知不再自动续跑。"""
    AgentNotification.objects.filter(
        root_session_id=session_id,
        status__in=[NotificationStatus.PENDING, NotificationStatus.DISPATCHING],
    ).update(status=NotificationStatus.SKIPPED, updated_at=timezone.now())


def list_pending_root_session_ids_sync() -> list[str]:
    """周期扫描：存在待投递根会话通知的会话 ID 列表（仅 recipient==root 的 chat 会话）。"""
    rows = (
        AgentNotification.objects.filter(
            status=NotificationStatus.PENDING,
            recipient_thread_id=F("root_session_id"),
        )
        .values_list("root_session_id", flat=True)
        .distinct()
    )
    return [sid for sid in rows if sid]


async def list_pending_root_session_ids() -> list[str]:
    return await sync_to_async(list_pending_root_session_ids_sync, thread_sensitive=False)()


def mark_notification_delivered_sync(notification_ids: list[int]) -> None:
    if not notification_ids:
        return
    AgentNotification.objects.filter(
        id__in=notification_ids, status__in=[NotificationStatus.PENDING, NotificationStatus.DISPATCHING]
    ).update(status=NotificationStatus.DELIVERED, delivered_at=timezone.now(), updated_at=timezone.now())
