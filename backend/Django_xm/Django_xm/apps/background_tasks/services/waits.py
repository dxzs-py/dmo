"""统一后台任务等待（wait_for_subagent / wait_for_background_task 共用）。

interrupt 协议（非审批、仅流程暂停）：
- 挂起 payload：``{"_background_wait": True, "task_ids": [...], "deadline": epoch}``
- 恢复 payload：``{"task_results": [{"task_id", "kind", "status", "result"}, ...]}``
- 超时恢复：``{"_background_wait_timeout": True, "deadline": ..., "waited_seconds": ...}``
"""

from __future__ import annotations

import time
from typing import Any

from Django_xm.apps.background_tasks.services.notifications import (
    consume_notifications_for_sources,
)
from Django_xm.apps.background_tasks.services.tasks import is_terminal_status, resolve_task

BACKGROUND_WAIT_FLAG = "_background_wait"
BACKGROUND_WAIT_TIMEOUT_FLAG = "_background_wait_timeout"


def is_background_wait_interrupt(value: Any) -> bool:
    return isinstance(value, dict) and value.get(BACKGROUND_WAIT_FLAG) is True


async def collect_task_snapshots(task_ids: list[str]) -> list[dict[str, Any]]:
    """逐 task_id 读取 DB 真实快照（统一结构；不存在按 failed 返回）。"""
    results: list[dict[str, Any]] = []
    for task_id in task_ids:
        snapshot = await resolve_task(task_id)
        if snapshot is None:
            results.append(
                {
                    "task_id": task_id,
                    "kind": "unknown",
                    "status": "failed",
                    "result": "任务不存在",
                    "error": "任务不存在",
                }
            )
        else:
            results.append(
                {
                    "task_id": snapshot["task_id"],
                    "kind": snapshot["kind"],
                    "status": snapshot["status"],
                    "result": snapshot.get("result") or "",
                    "error": snapshot.get("error") or "",
                    "exit_code": snapshot.get("exit_code"),
                    "output_path": snapshot.get("output_path") or "",
                }
            )
    return results


async def _consume_safely(task_ids: list[str]) -> None:
    try:
        await consume_notifications_for_sources(task_ids)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            f"[BackgroundWait] 消费任务通知失败（非致命，等待结果仍返回）: tasks={task_ids}",
            exc_info=True,
        )


async def await_background_tasks(task_ids: list[str], timeout_seconds: int) -> dict[str, Any]:
    """等待一批后台任务（子代理/后台工具）终态，返回统一结果字典。

    Returns:
        {"results": [...], "timed_out": bool, "invalid_resume": bool, "resume_value": Any}
    """
    from langgraph.types import interrupt

    snapshots = await collect_task_snapshots(task_ids)
    if all(is_terminal_status(item["kind"], item["status"]) for item in snapshots):
        await _consume_safely(task_ids)
        return {"results": snapshots, "timed_out": False, "invalid_resume": False, "resume_value": None}

    resume_value = interrupt(
        {
            BACKGROUND_WAIT_FLAG: True,
            "task_ids": list(task_ids),
            "deadline": time.time() + timeout_seconds,
        }
    )

    if isinstance(resume_value, dict) and resume_value.get(BACKGROUND_WAIT_TIMEOUT_FLAG):
        results = await collect_task_snapshots(task_ids)
        await _consume_safely(task_ids)
        return {"results": results, "timed_out": True, "invalid_resume": False, "resume_value": resume_value}

    if not isinstance(resume_value, dict) or not isinstance(resume_value.get("task_results"), list):
        results = await collect_task_snapshots(task_ids)
        await _consume_safely(task_ids)
        return {"results": results, "timed_out": False, "invalid_resume": True, "resume_value": resume_value}

    await _consume_safely(task_ids)
    return {
        "results": resume_value.get("task_results") or [],
        "timed_out": False,
        "invalid_resume": False,
        "resume_value": resume_value,
    }
