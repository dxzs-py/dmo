"""后台任务记录公共操作（命令任务与通用工具任务共用）。

职责：
- 任务快照序列化（前端事件/消息持久化统一结构）；
- 输出文件目录与预览截断；
- 任务状态同步写入关联 ChatMessage.background_tasks（刷新恢复）；
- 前端 background_task_updated 事件发布；
- 统一终态分发（生命周期管理器 → 等待者唤醒 / 持久化通知）。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from django.conf import settings
from django.utils import timezone

from Django_xm.apps.background_tasks.models import BackgroundToolTask

logger = logging.getLogger(__name__)

PREVIEW_LIMIT = 4000


def task_output_dir() -> Path:
    path = Path(settings.DATA_DIR) / "background_tasks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def task_output_path(task_id: str) -> str:
    return str(task_output_dir() / f"{task_id}.log")


def truncate_preview(text: str, limit: int = PREVIEW_LIMIT) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n... [输出已截断]\n{text[-half:]}"


def read_output_preview(output_path: str) -> str:
    try:
        path = Path(output_path)
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    if len(text) <= PREVIEW_LIMIT:
        return text
    half = PREVIEW_LIMIT // 2
    return f"{text[:half]}\n... [输出已截断，完整输出见 {output_path}]\n{text[-half:]}"


def task_snapshot(task: BackgroundToolTask) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "kind": task.kind,
        "tool_name": task.tool_name,
        "title": task.title,
        "status": task.status,
        "exit_code": task.exit_code,
        "output_path": task.output_path,
        "output_preview": task.output_preview,
        "error": task.error,
        "owner_thread_id": task.owner_thread_id,
        "tool_call_id": task.tool_call_id,
        "assistant_message_id": task.assistant_message_id,
    }


def persist_task_to_message(task: BackgroundToolTask) -> None:
    """把后台任务状态快照写入关联 ChatMessage.background_tasks（刷新恢复依据）。"""
    if not task.assistant_message_id:
        return
    try:
        msg_id = int(task.assistant_message_id)
    except (TypeError, ValueError):
        return
    try:
        from django.apps import apps
        from django.db import transaction

        # 经 app registry 取模型，避免 background_tasks 静态依赖 chat.models
        # （importlinter：research → tools.shell → background_tasks → chat 间接越层）。
        ChatMessage = apps.get_model("chat", "ChatMessage")

        with transaction.atomic():
            msg = ChatMessage.objects.select_for_update().filter(id=msg_id).first()
            if msg is None:
                return
            data = dict(msg.background_tasks or {})
            data[task.task_id] = task_snapshot(task)
            msg.background_tasks = data
            msg.save(update_fields=["background_tasks", "updated_at"])
    except Exception:
        logger.warning(f"[BackgroundTask] 同步任务状态到消息失败（非致命）: task={task.task_id}", exc_info=True)


def publish_task_event(task: BackgroundToolTask) -> None:
    if not task.root_session_id:
        return
    try:
        from Django_xm.common.event_schema import EventSource, EventType
        from Django_xm.common.realtime_events import publish_event

        payload = {
            "source": EventSource.CHAT,
            "source_id": task.root_session_id,
            "session_id": task.root_session_id,
            "data": task_snapshot(task),
        }
        asyncio.run(publish_event(EventType.BACKGROUND_TASK_UPDATED, payload, session_id=task.root_session_id))
    except Exception:
        logger.warning(f"[BackgroundTask] 发布任务事件失败（非致命）: task={task.task_id}", exc_info=True)


def dispatch_task_terminal(task_id: str, owner_thread_id: str, status: str, *, kind: str = "tool_task") -> None:
    try:
        from Django_xm.apps.ai_engine.subagent_runtime.lifecycle import get_lifecycle_manager

        asyncio.run(
            get_lifecycle_manager().on_task_finished(
                task_id=task_id,
                owner_thread_id=owner_thread_id,
                kind=kind,
                status=status,
            )
        )
    except Exception:
        logger.exception(f"[BackgroundTask] 任务终态分发失败: task={task_id}")


def finalize_background_record(
    task_id: str,
    *,
    status: str,
    output_text: str | None = None,
    exit_code: int | None = None,
    error: str = "",
) -> BackgroundToolTask | None:
    """统一任务终态落库 + 输出文件写入 + 消息快照 + 事件 + 终态分发。

    若任务已被取消/终态化则跳过（幂等）。
    """
    from django.db import close_old_connections

    close_old_connections()
    try:
        task = BackgroundToolTask.objects.filter(task_id=task_id).first()
        if task is None:
            return None
        if task.status != "running":
            return task
        if output_text is not None:
            try:
                output_path = task.output_path or task_output_path(task_id)
                Path(output_path).write_text(output_text, encoding="utf-8")
                task.output_path = output_path
            except Exception:
                logger.warning(f"[BackgroundTask] 写入输出文件失败（非致命）: task={task_id}", exc_info=True)
        if task.output_path:
            task.output_preview = read_output_preview(task.output_path)
        elif output_text:
            task.output_preview = truncate_preview(output_text)
        task.status = status
        task.exit_code = exit_code
        task.error = error
        task.finished_at = timezone.now()
        task.save(
            update_fields=[
                "status",
                "exit_code",
                "error",
                "output_path",
                "output_preview",
                "finished_at",
                "updated_at",
            ]
        )
        logger.info(
            f"[BackgroundTask] 任务终态: task={task_id}, kind={task.kind}, tool={task.tool_name}, "
            f"status={status}, owner={task.owner_thread_id}"
        )
        persist_task_to_message(task)
        publish_task_event(task)
        dispatch_task_terminal(task_id, task.owner_thread_id, status)
        return task
    finally:
        close_old_connections()
