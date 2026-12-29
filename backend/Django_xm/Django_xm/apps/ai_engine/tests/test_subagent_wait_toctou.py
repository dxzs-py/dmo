"""子代理嵌套业务等待 TOCTOU 竞态修复测试（统一 _background_wait 协议）。

修复语义：
- 注册先行：awaiter 注册后 lifecycle 回调必然送达；
- 注册后复核：已终态任务经同一 awaiter 补投；
- resume-once 守卫：复核补投与 lifecycle 回调对同一/不同 task_id 的重复并发
  投递（不同线程）只触发一次 runtime.resume。
"""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from Django_xm.apps.ai_engine.models import SubAgentStatus
from Django_xm.apps.ai_engine.subagent_runtime.adapters.langgraph_adapter import LangGraphAdapter

_LIFECYCLE_MODULE = "Django_xm.apps.ai_engine.subagent_runtime.lifecycle"
_TASKS_MODULE = "Django_xm.apps.background_tasks.services.tasks"


def _make_runtime():
    runtime = mock.Mock()
    runtime._update_status = mock.AsyncMock()
    runtime.get_instance = mock.AsyncMock()
    runtime.resume = mock.AsyncMock()
    return runtime


def _make_instance(thread_id="sub_parent"):
    return SimpleNamespace(thread_id=thread_id, parent_thread_id="root-1", metadata={})


def _snapshot(task_id, status, result=""):
    return {"task_id": task_id, "kind": "subagent", "status": status, "result": result}


class SubagentWaitToctouTests(SimpleTestCase):
    """注册后复核补投 + resume-once 守卫。"""

    def _run_suspend(self, runtime, instance, task_ids, snapshots_by_id):
        adapter = LangGraphAdapter(runtime, graph_factory=mock.AsyncMock())

        async def _resolve(task_id):
            return snapshots_by_id.get(task_id)

        with mock.patch(f"{_LIFECYCLE_MODULE}.get_lifecycle_manager") as glm, mock.patch(
            f"{_TASKS_MODULE}.resolve_task", new=mock.AsyncMock(side_effect=_resolve)
        ):
            lm = mock.Mock()
            glm.return_value = lm
            asyncio.run(
                adapter._handle_background_wait_suspend(
                    instance,
                    {"task_ids": task_ids, "interrupt_id": "wait-t"},
                )
            )
        return lm, lm.register_parent_awaiter.call_args.args[1], adapter

    def test_terminal_grandchild_delivered_via_registered_awaiter(self):
        runtime = _make_runtime()
        instance = _make_instance()
        snapshots = {"g1": _snapshot("g1", SubAgentStatus.COMPLETED, "done")}

        lm, _awaiter, _adapter = self._run_suspend(runtime, instance, ["g1"], snapshots)

        lm.register_parent_awaiter.assert_called_once()
        runtime.resume.assert_awaited_once_with(
            "sub_parent",
            {"task_results": [{"task_id": "g1", "kind": "subagent", "status": "completed", "result": "done"}]},
        )
        lm.unregister_parent_awaiter.assert_called_once_with("sub_parent")

    def test_duplicate_delivery_triggers_resume_once(self):
        runtime = _make_runtime()
        instance = _make_instance()
        snapshots = {"g1": _snapshot("g1", SubAgentStatus.FAILED, "boom")}

        _lm, awaiter, _adapter = self._run_suspend(runtime, instance, ["g1"], snapshots)
        asyncio.run(awaiter("g1", SubAgentStatus.FAILED))
        asyncio.run(awaiter("g1", SubAgentStatus.FAILED))
        runtime.resume.assert_awaited_once()

    def test_concurrent_delivery_from_threads_resumes_once(self):
        runtime = _make_runtime()
        instance = _make_instance()
        snapshots = {
            "g1": _snapshot("g1", SubAgentStatus.COMPLETED, "r-g1"),
            "g2": _snapshot("g2", SubAgentStatus.COMPLETED, "r-g2"),
        }

        _lm, awaiter, _adapter = self._run_suspend(runtime, instance, ["g1", "g2"], snapshots)

        errors: list[BaseException] = []
        barrier = threading.Barrier(2, timeout=10)

        def _deliver(sid: str) -> None:
            try:
                barrier.wait()
                asyncio.run(awaiter(sid, SubAgentStatus.COMPLETED))
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=_deliver, args=("g1",)),
            threading.Thread(target=_deliver, args=("g2",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertFalse(errors)
        runtime.resume.assert_awaited_once()
        payload = runtime.resume.await_args.args[1]
        results = {r["task_id"]: r for r in payload["task_results"]}
        self.assertEqual(set(results), {"g1", "g2"})
        self.assertEqual(results["g1"]["result"], "r-g1")
        self.assertEqual(results["g2"]["result"], "r-g2")

    def test_partial_terminal_does_not_resume_early(self):
        runtime = _make_runtime()
        instance = _make_instance()
        snapshots = {
            "g1": _snapshot("g1", SubAgentStatus.FAILED, "x"),
            "g2": _snapshot("g2", SubAgentStatus.RUNNING, ""),
        }

        lm, awaiter, _adapter = self._run_suspend(runtime, instance, ["g1", "g2"], snapshots)
        runtime.resume.assert_not_awaited()

        snapshots["g2"] = _snapshot("g2", SubAgentStatus.COMPLETED, "ok")
        with mock.patch(f"{_LIFECYCLE_MODULE}.get_lifecycle_manager") as glm, mock.patch(
            f"{_TASKS_MODULE}.resolve_task",
            new=mock.AsyncMock(side_effect=snapshots.get),
        ):
            glm.return_value = lm
            asyncio.run(awaiter("g2", SubAgentStatus.COMPLETED))
        runtime.resume.assert_awaited_once()
        payload = runtime.resume.await_args.args[1]
        self.assertEqual(len(payload["task_results"]), 2)
        lm.unregister_parent_awaiter.assert_called_once_with("sub_parent")


if __name__ == "__main__":
    unittest.main()
