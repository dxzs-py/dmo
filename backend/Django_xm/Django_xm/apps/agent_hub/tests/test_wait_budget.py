"""wait_for_subagent 结果格式化与等待协议测试。

覆盖：
- 每条结果摘要压缩与单条硬截断（JSON 结构化 + 记录数标注进入汇总）；
- 总量预算收敛顺序（failed 优先保留，completed 均分压缩，无效碎片占位符，尾部截断标注）；
- 非法 resume 值：逐 id 报告真实状态（查无记录报任务不存在）；
- 统一 interrupt payload（_background_wait / task_ids）携带 deadline 时间戳；
- 超时 resume（_background_wait_timeout）：走失败路径返回真实状态。

隔离策略：resolve_task / interrupt 全 mock，不触碰 DB/LangGraph。
"""

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

_WAITS_MODULE = "Django_xm.apps.background_tasks.services.waits"


def _make_resolve(instances: dict):
    async def _resolve(task_id):
        inst = instances.get(task_id)
        if inst is None:
            return None
        return {
            "task_id": task_id,
            "kind": "subagent",
            "tool_name": "spawn_sub_agent",
            "title": "子代理",
            "status": inst.status,
            "result": inst.result_preview or "",
            "error": "",
            "exit_code": None,
            "output_path": "",
            "owner_thread_id": "parent",
            "root_session_id": "s1",
        }

    return mock.AsyncMock(side_effect=_resolve)


class TestFormatBudget(unittest.TestCase):
    """format_subagent_results_text：单条压缩 + 总量预算收敛。"""

    def test_no_truncation_within_budget(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import format_subagent_results_text

        results = [
            {"task_id": "s1", "status": "completed", "result": "结果一"},
            {"task_id": "s2", "status": "failed", "result": "报错了"},
        ]
        out = format_subagent_results_text(results, result_max_chars=5000, total_budget_chars=48000)
        self.assertIn("子代理 s1 已完成。结果：\n结果一", out)
        self.assertIn("子代理 s2 执行失败：\n报错了", out)
        self.assertNotIn("已截断", out)

    def test_per_result_json_summary_with_record_count(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import format_subagent_results_text

        records = [{"title": "t" * 300, "rank": i} for i in range(7)]
        results = [
            {"task_id": "s1", "status": "completed", "result": json.dumps(records, ensure_ascii=False)}
        ]
        out = format_subagent_results_text(results, result_max_chars=5000, total_budget_chars=48000)
        self.assertIn("共 7 条记录，字段: title, rank", out)
        self.assertIn("... 还有 2 条记录", out)

    def test_per_result_hard_truncation(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import format_subagent_results_text

        results = [{"task_id": "s1", "status": "completed", "result": "z" * 8000}]
        out = format_subagent_results_text(results, result_max_chars=1000, total_budget_chars=48000)
        self.assertIn("z" * 1000 + "...", out)
        self.assertNotIn("z" * 1001, out)

    def test_total_budget_failed_kept_completed_compressed(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import format_subagent_results_text

        results = [
            {"task_id": "f1", "status": "failed", "result": "short error"},
            {"task_id": "c1", "status": "completed", "result": "a" * 4000},
            {"task_id": "c2", "status": "completed", "result": "b" * 4000},
        ]
        out = format_subagent_results_text(results, result_max_chars=5000, total_budget_chars=3000)
        self.assertIn("子代理 f1 执行失败：\nshort error", out)
        self.assertNotIn("a" * 4000, out)
        self.assertNotIn("b" * 4000, out)
        self.assertIn("已截断", out)

    def test_total_budget_placeholder_when_fragment(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import (
            MIN_SUMMARY_KEEP_CHARS,
            TRUNCATED_PLACEHOLDER,
            format_subagent_results_text,
        )

        results = [
            {"task_id": "f1", "status": "failed", "result": "e" * (2000 - 500)},
            {"task_id": "c1", "status": "completed", "result": "a" * 900},
            {"task_id": "c2", "status": "completed", "result": "b" * 900},
            {"task_id": "c3", "status": "completed", "result": "c" * 900},
        ]
        out = format_subagent_results_text(
            results, result_max_chars=5000, total_budget_chars=MIN_SUMMARY_KEEP_CHARS * 2
        )
        self.assertIn("子代理 f1 执行失败", out)
        self.assertIn(TRUNCATED_PLACEHOLDER, out)

    def test_total_budget_extreme_fallback_compresses_failed(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import format_subagent_results_text

        results = [
            {"task_id": "f1", "status": "failed", "result": "e" * 5000},
            {"task_id": "f2", "status": "failed", "result": "f" * 5000},
        ]
        out = format_subagent_results_text(results, result_max_chars=5000, total_budget_chars=1000)
        self.assertNotIn("e" * 5000, out)
        self.assertNotIn("f" * 5000, out)
        self.assertIn("已截断", out)

    def test_empty_results_placeholder(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import format_subagent_results_text

        self.assertEqual(
            format_subagent_results_text([], result_max_chars=100, total_budget_chars=1000),
            "子代理结果缺失",
        )


class TestWaitForSubAgentArun(unittest.TestCase):
    """_arun 行为：统一 interrupt payload / 非法 resume / 超时 resume。"""

    def _run_arun(self, instances: dict, interrupt_return=mock.sentinel.NONE, ids=None):
        from Django_xm.apps.agent_hub.subagent_tools.wait import wait_for_subagent

        ids = ids or ["s1", "s2"]
        resolve_mock = _make_resolve(instances)
        with mock.patch(f"{_WAITS_MODULE}.resolve_task", resolve_mock), mock.patch(
            "langgraph.types.interrupt", return_value=interrupt_return
        ) as interrupt_mock:
            out = asyncio.run(wait_for_subagent._arun(list(ids)))
        return out, resolve_mock, interrupt_mock

    def test_all_terminal_short_circuit(self):
        instances = {
            "s1": SimpleNamespace(status="completed", result_preview="done-1"),
            "s2": SimpleNamespace(status="failed", result_preview="boom"),
        }
        out, _resolve, interrupt_mock = self._run_arun(instances)
        interrupt_mock.assert_not_called()
        self.assertIn("done-1", out)
        self.assertIn("boom", out)

    def test_interrupt_payload_carries_deadline(self):
        import time

        from Django_xm.apps.agent_hub.subagent_tools.wait import (
            get_wait_timeout_seconds,
            wait_for_subagent,
        )

        resolve_mock = _make_resolve({"s1": SimpleNamespace(status="running", result_preview="")})
        before = time.time()
        with mock.patch(f"{_WAITS_MODULE}.resolve_task", resolve_mock), mock.patch(
            "langgraph.types.interrupt", return_value={"task_results": []}
        ) as interrupt_mock:
            asyncio.run(wait_for_subagent._arun(["s1"]))
        payload = interrupt_mock.call_args.args[0]
        self.assertTrue(payload["_background_wait"])
        self.assertEqual(payload["task_ids"], ["s1"])
        expected_deadline = before + get_wait_timeout_seconds()
        self.assertGreaterEqual(payload["deadline"], expected_deadline - 5)
        self.assertLessEqual(payload["deadline"], time.time() + get_wait_timeout_seconds() + 5)

    def test_invalid_resume_reports_real_states(self):
        instances = {
            "s1": SimpleNamespace(status="running", result_preview=""),
            "s2": SimpleNamespace(status="completed", result_preview="ok-result"),
            "s3": None,
        }
        out, _resolve, _ = self._run_arun(instances, interrupt_return="junk-resume", ids=["s1", "s2", "s3"])
        self.assertIn("非法 resume 值", out)
        self.assertIn("junk-resume", out)
        self.assertIn("子代理 s1 未完成（状态：running）", out)
        self.assertIn("子代理 s2 已完成", out)
        self.assertIn("ok-result", out)
        self.assertIn("子代理 s3 执行失败", out)
        self.assertIn("任务不存在", out)

    def test_timeout_resume_reports_real_states(self):
        timeout_resume = {"_background_wait_timeout": True, "deadline": 1234.0, "waited_seconds": 7200}
        instances = {
            "s1": SimpleNamespace(status="running", result_preview=""),
            "s2": SimpleNamespace(status="completed", result_preview="late-result"),
        }
        out, _resolve, _ = self._run_arun(instances, interrupt_return=timeout_resume)
        self.assertIn("等待子代理超时", out)
        self.assertIn("deadline=1234.0", out)
        self.assertIn("子代理 s1 未完成（状态：running）", out)
        self.assertIn("late-result", out)

    def test_normal_resume_formats_results(self):
        resume_value = {
            "task_results": [
                {"task_id": "s1", "status": "completed", "result": "r1"},
                {"task_id": "s2", "status": "failed", "result": "e1"},
            ]
        }
        out, _, _ = self._run_arun(
            {"s1": SimpleNamespace(status="running", result_preview="")},
            interrupt_return=resume_value,
        )
        self.assertIn("r1", out)
        self.assertIn("e1", out)

    def test_empty_ids_error(self):
        from Django_xm.apps.agent_hub.subagent_tools.wait import wait_for_subagent

        out = asyncio.run(wait_for_subagent._arun([]))
        self.assertIn("缺少 subagent_thread_ids", out)


if __name__ == "__main__":
    unittest.main()
