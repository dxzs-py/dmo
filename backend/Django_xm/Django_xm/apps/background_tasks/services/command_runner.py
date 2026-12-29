"""后台命令执行器（shell_exec run_in_background）。

生命周期：
- 启动：创建 BackgroundToolTask 记录 + 启动本地子进程或一次性沙箱容器，
  输出重定向到 DATA_DIR/background_tasks/<task_id>.log，立即返回 task_id；
- 监视线程：等待进程退出/超时，落库终态、发布前端事件、调用统一任务终态分发
  （等待者唤醒或持久化通知）；
- 取消：杀本地进程树 / docker rm -f 容器，落库 cancelled（不自动通知）；
- 启动清理：服务重启后遗留 running 任务统一标记 failed 并通知。
"""

from __future__ import annotations

import logging
import platform
import shutil
import subprocess
import threading
import uuid
from typing import Any

from django.conf import settings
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

_active_handles: dict[str, dict[str, Any]] = {}
_handles_lock = threading.Lock()


def _docker_rm_force(container: str) -> None:
    if not container:
        return
    try:
        docker_bin = shutil.which("docker") or "docker"
        subprocess.run(  # noqa: S603
            [docker_bin, "rm", "-f", container],
            capture_output=True,
            timeout=15,
            check=False,
            shell=(platform.system() == "Windows"),
        )
    except Exception:
        logger.debug(f"[BackgroundCommand] 清理沙箱容器失败（非致命）: {container}", exc_info=True)


def _kill_handle(task_id: str) -> None:
    from Django_xm.apps.tools.langchain.shell import _kill_process_tree

    with _handles_lock:
        handle = _active_handles.get(task_id)
    if handle is None:
        return
    handle["cancel_requested"] = True
    if handle.get("is_sandbox"):
        _docker_rm_force(handle.get("container_name") or "")
    process = handle.get("process")
    if process is not None:
        try:
            _kill_process_tree(process, handle.get("is_windows", False))
        except Exception:
            logger.warning(f"[BackgroundCommand] 终止后台进程失败: task={task_id}", exc_info=True)


def _watch_task(task_id: str, timeout: int) -> None:
    with _handles_lock:
        handle = _active_handles.get(task_id)
    if handle is None:
        return
    process: subprocess.Popen = handle["process"]
    status = BackgroundTaskStatus.FAILED
    exit_code: int | None = None
    error = ""
    try:
        try:
            exit_code = process.wait(timeout=timeout)
            status = BackgroundTaskStatus.COMPLETED if exit_code == 0 else BackgroundTaskStatus.FAILED
            if exit_code != 0:
                error = f"命令退出码: {exit_code}"
        except subprocess.TimeoutExpired:
            _kill_handle(task_id)
            try:
                process.wait(timeout=5)
            except Exception:
                logger.debug(f"[BackgroundCommand] 超时后等待进程退出异常（非致命）: task={task_id}", exc_info=True)
            status = BackgroundTaskStatus.TIMED_OUT
            error = f"后台命令执行超时（{timeout}秒），已终止"
        if handle.get("cancel_requested") and status != BackgroundTaskStatus.TIMED_OUT:
            status = BackgroundTaskStatus.CANCELLED
            error = "任务已取消"
    except Exception as exc:
        logger.exception(f"[BackgroundCommand] 监视进程异常: task={task_id}")
        status = BackgroundTaskStatus.FAILED
        error = f"后台命令执行异常: {type(exc).__name__}: {exc}"
    finally:
        try:
            file_handle = handle.get("output_file")
            if file_handle is not None:
                file_handle.close()
        except Exception:
            logger.debug(f"[BackgroundCommand] 关闭输出文件失败（非致命）: task={task_id}", exc_info=True)
        if handle.get("is_sandbox"):
            _docker_rm_force(handle.get("container_name") or "")
        with _handles_lock:
            _active_handles.pop(task_id, None)
        finalize_background_record(task_id, status=status, exit_code=exit_code, error=error)


def start_shell_task(
    command: str,
    *,
    timeout: int,
    working_dir: str,
    configurable: dict[str, Any],
    tool_call_id: str = "",
) -> dict[str, Any]:
    """启动后台 shell 任务并立即返回任务信息（失败抛异常由调用方转工具错误）。"""
    from Django_xm.apps.tools.langchain.shell import (
        _get_safe_working_dir,
        assess_command_risk_level,
    )
    from Django_xm.common.sandbox.executor import (
        DEFAULT_CPU_LIMIT,
        DEFAULT_DOCKER_IMAGE,
        DEFAULT_MEMORY_LIMIT,
        DEFAULT_NETWORK_MODE,
        _get_sandbox_config,
        map_to_container_path,
        sandbox_executor,
    )

    task_id = f"bg_{uuid.uuid4().hex[:16]}"
    owner_thread_id = str(configurable.get("thread_id") or "")
    root_session_id = str(
        configurable.get("chat_session_id")
        or configurable.get("session_id")
        or owner_thread_id
    )
    user_id = configurable.get("user_id")
    assistant_message_id = str(configurable.get("assistant_message_id") or "")
    enable_sandbox = bool(configurable.get("enable_sandbox", False))
    risk_level = assess_command_risk_level(command, working_dir)
    use_sandbox = sandbox_executor.should_sandbox(
        command, risk_level=risk_level, enable_sandbox=enable_sandbox
    )
    if use_sandbox:
        sandbox_executor._ensure_docker_checked()
        if not sandbox_executor._docker_available:
            raise RuntimeError("Docker 不可用，无法在沙箱中执行后台命令。请检查 Docker 服务，或关闭沙箱后重试。")

    output_path = task_output_path(task_id)
    output_file = open(output_path, "wb")  # noqa: SIM115 - 文件句柄由监视线程关闭
    is_windows = platform.system() == "Windows"
    container_name = ""
    try:
        if use_sandbox:
            config = _get_sandbox_config()
            image = config.get("DOCKER_IMAGE", DEFAULT_DOCKER_IMAGE)
            memory_limit = config.get("MEMORY_LIMIT", DEFAULT_MEMORY_LIMIT)
            cpu_limit = config.get("CPU_LIMIT", DEFAULT_CPU_LIMIT)
            network_mode = config.get("NETWORK_MODE", DEFAULT_NETWORK_MODE)
            container_workdir = map_to_container_path(_get_safe_working_dir(working_dir)) or "/workspace"
            container_name = f"langchain-bg-{task_id}"
            docker_cmd = [
                "docker",
                "run",
                "--rm",
                "--name",
                container_name,
                "--memory",
                memory_limit,
                "--cpus",
                str(cpu_limit),
                "--network",
                network_mode,
                "--add-host",
                "host.docker.internal:host-gateway",
                "-v",
                f"{settings.DATA_DIR}:/workspace",
                "-w",
                container_workdir,
                image,
                "bash",
                "-c",
                command,
            ]
            process = subprocess.Popen(  # noqa: S603
                docker_cmd,
                stdout=output_file,
                stderr=subprocess.STDOUT,
            )
        else:
            cwd = _get_safe_working_dir(working_dir)
            if is_windows:
                process = subprocess.Popen(  # noqa: S602
                    command,
                    shell=True,
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    cwd=cwd,
                )
            else:
                process = subprocess.Popen(  # noqa: S603
                    ["bash", "-c", command],  # noqa: S607
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    cwd=cwd,
                    start_new_session=True,
                )
    except Exception:
        output_file.close()
        raise

    task = BackgroundToolTask.objects.create(
        task_id=task_id,
        kind=BackgroundTaskKind.COMMAND,
        tool_name="shell_exec",
        owner_thread_id=owner_thread_id,
        root_session_id=root_session_id,
        user_id=user_id,
        tool_call_id=tool_call_id or "",
        assistant_message_id=assistant_message_id,
        title=command[:200],
        parameters={"command": command, "timeout": timeout, "working_dir": working_dir, "run_in_background": True},
        status=BackgroundTaskStatus.RUNNING,
        output_path=output_path,
        metadata={"sandbox": use_sandbox, "container_name": container_name},
    )
    with _handles_lock:
        _active_handles[task_id] = {
            "process": process,
            "output_file": output_file,
            "is_windows": is_windows,
            "is_sandbox": use_sandbox,
            "container_name": container_name,
            "cancel_requested": False,
        }
    watcher = threading.Thread(target=_watch_task, args=(task_id, timeout), daemon=True, name=f"bg-task-{task_id}")
    watcher.start()
    persist_task_to_message(task)
    publish_task_event(task)
    logger.info(
        f"[BackgroundCommand] 已启动: task={task_id}, owner={owner_thread_id}, "
        f"sandbox={use_sandbox}, timeout={timeout}s, output={output_path}"
    )
    return {
        "task_id": task_id,
        "status": task.status,
        "output_path": output_path,
        "sandbox": use_sandbox,
        "timeout": timeout,
    }


def cancel_task_sync(task_id: str, reason: str = "任务已取消") -> dict[str, Any] | None:
    """取消后台命令任务（子进程/容器）。返回任务快照或 None。"""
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
        _kill_handle(task_id)
        with _handles_lock:
            has_handle = task_id in _active_handles
        if not has_handle:
            finalize_background_record(
                task_id, status=BackgroundTaskStatus.CANCELLED, error=reason
            )
        return {
            "task_id": task.task_id,
            "status": BackgroundTaskStatus.CANCELLED,
            "result": reason,
        }
    finally:
        close_old_connections()


def cancel_owned_tasks_sync(owner_thread_id: str, reason: str = "所属会话或代理已停止") -> int:
    """取消指定代理线程发起的全部运行中后台任务（命令 + 通用工具）。"""
    if not owner_thread_id:
        return 0
    close_old_connections()
    try:
        rows = list(
            BackgroundToolTask.objects.filter(
                owner_thread_id=owner_thread_id, status=BackgroundTaskStatus.RUNNING
            ).values_list("task_id", "kind")
        )
        for task_id, kind in rows:
            if kind == BackgroundTaskKind.TOOL:
                from Django_xm.apps.background_tasks.services.tool_runner import cancel_tool_task_sync

                cancel_tool_task_sync(task_id, reason=reason)
            else:
                cancel_task_sync(task_id, reason=reason)
        return len(rows)
    finally:
        close_old_connections()


def reconcile_orphaned_tasks_sync() -> int:
    """服务启动清理：遗留 running 后台任务标记 failed 并通知。"""
    close_old_connections()
    count = 0
    try:
        for task in BackgroundToolTask.objects.filter(status=BackgroundTaskStatus.RUNNING).iterator():
            finalize_background_record(
                task.task_id,
                status=BackgroundTaskStatus.FAILED,
                error="服务重启，后台任务已中断",
            )
            count += 1
    finally:
        close_old_connections()
    return count
