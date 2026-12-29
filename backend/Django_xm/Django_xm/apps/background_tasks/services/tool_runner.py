"""通用后台工具执行器（任意 BaseTool 的 run_in_background 执行路径）。

与 command_runner 分工：
- command_runner：shell_exec 专用（子进程/沙箱容器，可强杀进程树/容器）；
- tool_runner：任意工具（内置/MCP/自定义）后台执行——独立线程 + 独立事件循环
  调用 inner.ainvoke(tool_args, config=...)，结果写输出文件、落库终态、发布事件、
  同步消息快照并走统一终态分发（等待者唤醒 / 持久化通知 / 空闲会话自动续跑）。

取消语义：对异步工具通过 asyncio.Task.cancel 取消；对同步工具尽力取消（线程池
底层调用无法强制中断，任务状态立即标记 cancelled，结果不再回传/通知）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from typing import Any

from django.db import close_old_connections

from Django_xm.apps.background_tasks.models import (
    BackgroundTaskKind,
    BackgroundTaskStatus,
    BackgroundToolTask,
)
from Django_xm.apps.background_tasks.services.task_records import (
    finalize_background_record,
    persist_task_to_message,
    publish_task_event,
    task_output_path,
)

logger = logging.getLogger(__name__)

TOOL_DEFAULT_TIMEOUT = 1800

_active_tool_handles: dict[str, dict[str, Any]] = {}
_handles_lock = threading.Lock()


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return str(value)[:500]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value[:2000] if isinstance(value, str) else value
    if isinstance(value, dict):
        return {str(k): _json_safe(v, depth=depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, depth=depth + 1) for v in list(value)[:50]]
    return str(value)[:500]


def _args_preview(tool_args: dict[str, Any]) -> str:
    if not tool_args:
        return ""
    try:
        text = json.dumps(_json_safe(tool_args), ensure_ascii=False, default=str)
    except Exception:
        text = str(tool_args)
    return text[:160] if len(text) > 160 else text


def _stringify_tool_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    if hasattr(result, "content") and not isinstance(result, (dict, list)):
        content = result.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    parts.append(str(item.get("text", "")))
                else:
                    parts.append(str(item))
            return " ".join(parts)
    if isinstance(result, (dict, list)):
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            return str(result)
    return str(result)


def _build_inner_config(configurable: dict[str, Any] | None) -> dict[str, Any]:
    safe = {
        str(k): v
        for k, v in (configurable or {}).items()
        if not str(k).startswith("_")
    }
    return {"configurable": safe}


def _run_tool_thread(
    task_id: str,
    tool: Any,
    tool_args: dict[str, Any],
    inner_config: dict[str, Any],
    handle: dict[str, Any],
    timeout: int,
) -> None:
    close_old_connections()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    handle["loop"] = loop
    status = BackgroundTaskStatus.FAILED
    error = ""
    result_text = ""
    try:

        async def _invoke():
            task = asyncio.create_task(tool.ainvoke(tool_args, config=inner_config))
            handle["task"] = task
            if handle.get("cancel_requested"):
                task.cancel()
            return await asyncio.wait_for(task, timeout=timeout)

        result = loop.run_until_complete(_invoke())
        if handle.get("cancel_requested"):
            status = BackgroundTaskStatus.CANCELLED
            error = "任务已取消"
        else:
            status = BackgroundTaskStatus.COMPLETED
            result_text = _stringify_tool_result(result)
    except asyncio.CancelledError:
        status = BackgroundTaskStatus.CANCELLED
        error = "任务已取消"
    except TimeoutError:
        status = BackgroundTaskStatus.TIMED_OUT
        error = f"后台工具执行超时（{timeout}秒），已取消"
    except Exception as exc:
        status = BackgroundTaskStatus.FAILED
        error = f"{type(exc).__name__}: {exc}"
        logger.exception(f"[BackgroundTool] 执行异常: task={task_id}, tool={getattr(tool, 'name', '')}")
    finally:
        with _handles_lock:
            _active_tool_handles.pop(task_id, None)
        try:
            finalize_background_record(
                task_id,
                status=status,
                output_text=result_text or None,
                error=error,
            )
        except Exception:
            logger.exception(f"[BackgroundTool] 终态落库失败: task={task_id}")
        try:
            loop.close()
        except Exception:
            logger.debug(f"[BackgroundTool] 关闭事件循环失败（非致命）: task={task_id}", exc_info=True)
        close_old_connections()


def start_tool_task(
    tool: Any,
    tool_args: dict[str, Any],
    *,
    configurable: dict[str, Any] | None = None,
    timeout: int = TOOL_DEFAULT_TIMEOUT,
    tool_call_id: str = "",
) -> dict[str, Any]:
    """启动任意工具的后台执行并立即返回任务信息（同步入口，可在工具线程调用）。"""
    task_id = f"bg_{uuid.uuid4().hex[:16]}"
    configurable = configurable or {}
    owner_thread_id = str(configurable.get("thread_id") or "")
    root_session_id = str(
        configurable.get("chat_session_id")
        or configurable.get("session_id")
        or owner_thread_id
    )
    tool_name = str(getattr(tool, "name", "") or "tool")
    args_copy = dict(tool_args or {})
    output_path = task_output_path(task_id)
    task = BackgroundToolTask.objects.create(
        task_id=task_id,
        kind=BackgroundTaskKind.TOOL,
        tool_name=tool_name,
        owner_thread_id=owner_thread_id,
        root_session_id=root_session_id,
        user_id=configurable.get("user_id"),
        tool_call_id=tool_call_id or "",
        assistant_message_id=str(configurable.get("assistant_message_id") or ""),
        title=_args_preview(args_copy),
        parameters=_json_safe(args_copy),
        status=BackgroundTaskStatus.RUNNING,
        output_path=output_path,
        metadata={"timeout": timeout},
    )
    handle: dict[str, Any] = {"loop": None, "task": None, "cancel_requested": False}
    with _handles_lock:
        _active_tool_handles[task_id] = handle
    thread = threading.Thread(
        target=_run_tool_thread,
        args=(task_id, tool, args_copy, _build_inner_config(configurable), handle, timeout),
        daemon=True,
        name=f"bg-tool-{task_id}",
    )
    thread.start()
    persist_task_to_message(task)
    publish_task_event(task)
    logger.info(
        f"[BackgroundTool] 已启动: task={task_id}, tool={tool_name}, owner={owner_thread_id}, timeout={timeout}s"
    )
    return {
        "task_id": task_id,
        "status": task.status,
        "tool_name": tool_name,
        "output_path": output_path,
        "timeout": timeout,
    }


def cancel_tool_task_sync(task_id: str, reason: str = "任务已取消") -> dict[str, Any] | None:
    """取消后台通用工具任务（异步任务 cancel；同步工具尽力取消）。"""
    close_old_connections()
    try:
        task = BackgroundToolTask.objects.filter(task_id=task_id).first()
        if task is None:
            return None
        if task.status != BackgroundTaskStatus.RUNNING:
            return {
                "task_id": task.task_id,
                "status": task.status,
                "result": task.output_preview or task.error or "",
            }
        with _handles_lock:
            handle = _active_tool_handles.get(task_id)
        if handle is None:
            finalize_background_record(
                task_id, status=BackgroundTaskStatus.CANCELLED, error=reason
            )
        else:
            handle["cancel_requested"] = True
            loop = handle.get("loop")
            async_task = handle.get("task")
            if loop is not None and async_task is not None:
                try:
                    loop.call_soon_threadsafe(async_task.cancel)
                except Exception:
                    logger.warning(f"[BackgroundTool] 取消异步任务失败（非致命）: task={task_id}", exc_info=True)
        return {
            "task_id": task.task_id,
            "status": BackgroundTaskStatus.CANCELLED,
            "result": reason,
        }
    finally:
        close_old_connections()
