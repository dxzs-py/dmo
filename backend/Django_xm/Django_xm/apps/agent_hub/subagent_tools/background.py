"""后台任务管理工具（子代理 + 后台命令统一任务视图）。

工具：
- list_background_tasks：列出当前代理线程发起的后台任务（子代理 + 后台命令）；
- get_background_task_result：查询指定任务状态与结果（子代理 thread_id 或 bg_xxx）；
- wait_for_background_task：等待指定任务全部终态并返回结果；
- cancel_background_task：取消指定任务（子代理终止 / 后台命令杀进程）。

所有工具默认 visibility=core，并在工具集含 spawn_sub_agent / shell_exec 时由
ensure_background_task_tools 自动补齐，避免用户漏选导致代理无法管理后台任务。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from asgiref.sync import sync_to_async
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from Django_xm.apps.tools.errors import TOOL_VERSION

logger = logging.getLogger(__name__)

LIST_BACKGROUND_TASKS_NAME = "list_background_tasks"
GET_BACKGROUND_TASK_RESULT_NAME = "get_background_task_result"
WAIT_FOR_BACKGROUND_TASK_NAME = "wait_for_background_task"
CANCEL_BACKGROUND_TASK_NAME = "cancel_background_task"


def _thread_id_from_config(config: RunnableConfig | None) -> str:
    configurable = ((config or {}).get("configurable") or {}) if config else {}
    return str(configurable.get("thread_id") or "")


class ListBackgroundTasksInput(BaseModel):
    include_terminal: bool = Field(
        default=True,
        description="是否包含已完成/失败/取消的任务（默认 true；false 只看运行中任务）",
    )


class ListBackgroundTasksTool(BaseTool):
    name: str = LIST_BACKGROUND_TASKS_NAME
    version: str = TOOL_VERSION
    metadata: dict = Field(
        default_factory=lambda: {"tier": "core", "visibility": "core", "category": "agent"}
    )
    description: str = (
        "列出当前代理发起的全部后台任务（包括 spawn_sub_agent 派发的子代理与 shell_exec 后台命令）。"
        "返回 task_id、类型、名称、状态、结果摘要；用于查看进度或找回 task_id。"
    )
    args_schema: type[BaseModel] = ListBackgroundTasksInput

    def _run(self, include_terminal: bool = True, config: RunnableConfig | None = None) -> str:
        from Django_xm.apps.background_tasks.services.tasks import list_tasks_for_thread_sync

        thread_id = _thread_id_from_config(config)
        if not thread_id:
            return json.dumps({"error": "缺少当前代理线程标识"}, ensure_ascii=False)
        tasks = list_tasks_for_thread_sync(thread_id, include_terminal=include_terminal)
        return json.dumps({"tasks": tasks}, ensure_ascii=False, default=str)

    async def _arun(self, include_terminal: bool = True, config: RunnableConfig | None = None) -> str:
        from Django_xm.apps.background_tasks.services.tasks import list_tasks_for_thread

        thread_id = _thread_id_from_config(config)
        if not thread_id:
            return json.dumps({"error": "缺少当前代理线程标识"}, ensure_ascii=False)
        tasks = await list_tasks_for_thread(thread_id, include_terminal=include_terminal)
        return json.dumps({"tasks": tasks}, ensure_ascii=False, default=str)


class GetBackgroundTaskResultInput(BaseModel):
    task_id: str = Field(description="任务 ID：spawn_sub_agent 返回的子代理 thread_id，或后台命令返回的 bg_xxx")


class GetBackgroundTaskResultTool(BaseTool):
    name: str = GET_BACKGROUND_TASK_RESULT_NAME
    version: str = TOOL_VERSION
    metadata: dict = Field(
        default_factory=lambda: {"tier": "core", "visibility": "core", "category": "agent"}
    )
    description: str = (
        "查询指定后台任务（子代理或后台命令）的当前状态与结果。"
        "任务仍在运行时返回 running 状态；需要等待完成可调用 wait_for_background_task。"
    )
    args_schema: type[BaseModel] = GetBackgroundTaskResultInput

    def _run(self, task_id: str, config: RunnableConfig | None = None) -> str:
        from Django_xm.apps.background_tasks.services.tasks import resolve_task_sync

        snapshot = resolve_task_sync(task_id)
        if snapshot is None:
            return json.dumps({"error": f"任务不存在: {task_id}"}, ensure_ascii=False)
        return json.dumps(snapshot, ensure_ascii=False, default=str)

    async def _arun(self, task_id: str, config: RunnableConfig | None = None) -> str:
        from Django_xm.apps.background_tasks.services.tasks import resolve_task

        snapshot = await resolve_task(task_id)
        if snapshot is None:
            return json.dumps({"error": f"任务不存在: {task_id}"}, ensure_ascii=False)
        return json.dumps(snapshot, ensure_ascii=False, default=str)


class WaitForBackgroundTaskInput(BaseModel):
    task_ids: list[str] = Field(description="要等待的任务 ID 列表（子代理 thread_id 或 bg_xxx），至少 1 个")


def format_task_results_text(results: list[dict[str, Any]]) -> str:
    if not results:
        return "任务结果缺失"
    parts: list[str] = []
    for item in results:
        task_id = item.get("task_id") or ""
        kind = item.get("kind") or "task"
        status = item.get("status") or "unknown"
        body = item.get("result") or item.get("error") or "（无输出）"
        label = "子代理" if kind == "subagent" else "后台命令"
        extra = ""
        if item.get("exit_code") is not None:
            extra = f"（退出码: {item['exit_code']}）"
        parts.append(f"{label} {task_id} 状态={status}{extra}：\n{body}")
    return "\n\n".join(parts)


class WaitForBackgroundTaskTool(BaseTool):
    name: str = WAIT_FOR_BACKGROUND_TASK_NAME
    version: str = TOOL_VERSION
    metadata: dict = Field(
        default_factory=lambda: {"tier": "core", "visibility": "core", "category": "agent"}
    )
    description: str = (
        "等待指定的一个或多个后台任务（子代理或后台命令）全部完成并返回结果。"
        "调用后当前代理会挂起（保存进度），全部任务终态后自动恢复。"
        "仅在下一步确实需要结果时调用；否则可继续/结束本轮，任务完成后会自动通知。"
    )
    args_schema: type[BaseModel] = WaitForBackgroundTaskInput

    def _run(self, task_ids: list[str]) -> str:
        return "wait_for_background_task 需要异步执行，请通过 ainvoke 调用"

    async def _arun(self, task_ids: list[str]) -> str:
        from Django_xm.apps.agent_hub.subagent_tools.wait import get_wait_timeout_seconds
        from Django_xm.apps.background_tasks.services.waits import await_background_tasks

        if not task_ids:
            return json.dumps({"error": "wait_for_background_task 缺少 task_ids"}, ensure_ascii=False)
        outcome = await await_background_tasks(task_ids, get_wait_timeout_seconds())
        results = outcome["results"]
        if outcome["timed_out"]:
            resume_value = outcome["resume_value"]
            deadline = resume_value.get("deadline") if isinstance(resume_value, dict) else None
            return (
                f"等待后台任务超时（deadline={deadline}），以下为当前真实状态：\n\n"
                + format_task_results_text(results)
            )
        if outcome["invalid_resume"]:
            return (
                f"收到非法 resume 值（{outcome['resume_value']!r}），以下为当前真实状态：\n\n"
                + format_task_results_text(results)
            )
        return format_task_results_text(results)


class CancelBackgroundTaskInput(BaseModel):
    task_id: str = Field(description="要取消的任务 ID：子代理 thread_id 或后台命令 bg_xxx")


class CancelBackgroundTaskTool(BaseTool):
    name: str = CANCEL_BACKGROUND_TASK_NAME
    version: str = TOOL_VERSION
    metadata: dict = Field(
        default_factory=lambda: {"tier": "core", "visibility": "core", "category": "agent"}
    )
    description: str = (
        "取消指定的后台任务：子代理任务会终止执行并清理其待审批；"
        "后台命令会终止进程/沙箱容器；后台工具任务会取消异步执行；均标记 cancelled。"
    )
    args_schema: type[BaseModel] = CancelBackgroundTaskInput

    def _run(self, task_id: str) -> str:
        return "cancel_background_task 需要异步执行，请通过 ainvoke 调用"

    async def _arun(self, task_id: str) -> str:
        from Django_xm.apps.background_tasks.services.tasks import resolve_task

        snapshot = await resolve_task(task_id)
        if snapshot is None:
            return json.dumps({"error": f"任务不存在: {task_id}"}, ensure_ascii=False)
        if snapshot["kind"] == "subagent":
            return await self._cancel_subagent(task_id)
        if snapshot.get("background_kind") == "tool":
            from Django_xm.apps.background_tasks.services.tool_runner import cancel_tool_task_sync

            result = await sync_to_async(cancel_tool_task_sync, thread_sensitive=False)(task_id)
        else:
            from Django_xm.apps.background_tasks.services.command_runner import cancel_task_sync

            result = await sync_to_async(cancel_task_sync, thread_sensitive=False)(task_id)
        return json.dumps(result or {"task_id": task_id, "error": "任务不存在"}, ensure_ascii=False)

    @staticmethod
    async def _cancel_subagent(subagent_thread_id: str) -> str:
        from Django_xm.apps.ai_engine.models import SubAgentStatus
        from Django_xm.apps.ai_engine.subagent_runtime import get_subagent_runtime
        from Django_xm.apps.approvals.models import Approval
        from Django_xm.apps.background_tasks.models import BackgroundTaskStatus, BackgroundToolTask
        from Django_xm.apps.background_tasks.services.command_runner import cancel_task_sync

        runtime = get_subagent_runtime()
        instance = await runtime.get_instance(subagent_thread_id)
        if instance is None:
            return json.dumps({"error": f"子代理不存在: {subagent_thread_id}"}, ensure_ascii=False)
        try:
            await runtime.terminate(subagent_thread_id)
        except Exception as exc:
            logger.warning(f"取消子代理失败: {subagent_thread_id}: {exc}")
        try:
            from Django_xm.apps.ai_engine.subagent_runtime.lifecycle import get_lifecycle_manager

            await get_lifecycle_manager().on_task_finished(
                task_id=subagent_thread_id,
                owner_thread_id=instance.parent_thread_id,
                kind="subagent",
                status="cancelled",
            )
        except Exception:
            logger.warning(f"取消子代理终态分发失败（非致命）: {subagent_thread_id}", exc_info=True)
        # 终止该子代理名下的后台命令
        child_tasks = await sync_to_async(
            lambda: list(
                BackgroundToolTask.objects.filter(
                    owner_thread_id=subagent_thread_id, status=BackgroundTaskStatus.RUNNING
                ).values_list("task_id", flat=True)
            ),
            thread_sensitive=False,
        )()
        for child_task_id in child_tasks:
            await sync_to_async(cancel_task_sync, thread_sensitive=False)(child_task_id)
        # 清理该子代理的未决审批（取消语义：PENDING/WAITING → CANCELLED，避免孤儿审批）
        try:
            from Django_xm.apps.approvals.services.approval_service import cancel_approval

            pending_ids = await sync_to_async(
                lambda: list(
                    Approval.objects.filter(
                        extra__subagent_thread_id=subagent_thread_id,
                        state__in=[Approval.State.PENDING, Approval.State.WAITING],
                    ).values_list("interrupt_id", flat=True)
                ),
                thread_sensitive=False,
            )()
            for pending_id in pending_ids:
                await sync_to_async(cancel_approval, thread_sensitive=False)(pending_id)
        except Exception:
            logger.warning(f"取消子代理待审批失败（非致命）: {subagent_thread_id}", exc_info=True)
        return json.dumps(
            {
                "task_id": subagent_thread_id,
                "status": SubAgentStatus.FAILED,
                "cancelled": True,
                "cancelled_child_tasks": child_tasks,
            },
            ensure_ascii=False,
        )


list_background_tasks = ListBackgroundTasksTool()
get_background_task_result = GetBackgroundTaskResultTool()
wait_for_background_task = WaitForBackgroundTaskTool()
cancel_background_task = CancelBackgroundTaskTool()

BACKGROUND_TASK_TOOLS = [
    list_background_tasks,
    get_background_task_result,
    wait_for_background_task,
    cancel_background_task,
]

BACKGROUND_TASK_TOOL_NAMES = frozenset(tool.name for tool in BACKGROUND_TASK_TOOLS)


def strip_background_task_tools(tools: list) -> list:
    """过滤后台任务管理工具（深度研究等禁用 agent 级后台的执行域使用）。"""
    return [tool for tool in tools if getattr(tool, "name", "") not in BACKGROUND_TASK_TOOL_NAMES]


def ensure_background_task_tools(tools: list) -> list:
    """工具集非空时补齐后台任务管理工具（任意工具均可后台执行）。

    - wait_for_subagent 仅在含 spawn_sub_agent 时补齐；
    - 管理工具（list/get/wait/cancel）对任意真实工具集补齐，保证后台工具/命令可管理。
    """
    from langchain_core.tools import BaseTool

    from Django_xm.apps.agent_hub.subagent_tools.wait import wait_for_subagent

    tool_list = list(tools or [])
    if not any(isinstance(t, BaseTool) for t in tool_list):
        return tools
    names = {getattr(t, "name", "") for t in tool_list}
    merged = list(tool_list)
    candidates = list(BACKGROUND_TASK_TOOLS)
    if "spawn_sub_agent" in names:
        candidates.insert(0, wait_for_subagent)
    for tool in candidates:
        if tool.name not in names:
            merged.append(tool)
            names.add(tool.name)
    return merged
