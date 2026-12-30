"""persist_research_progress（挂起落库）单元测试。

深度研究单一真相源：挂起/运行期进度只落 ResearchTask，不同步 ChatMessage、
不广播 MESSAGE_UPDATED。
- ResearchTask.tool_calls 增量合并（字段级演进，重复调用幂等，不覆盖历史）
- ResearchTask.subagent_contents 落库（非空且不同才写）
- persist_research_subagent_contents 单键合并（运行期节流落库）
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from Django_xm.apps.research.services.writeback import (
    persist_research_progress,
    persist_research_subagent_contents,
)

_WB = "Django_xm.apps.research.services.writeback"


def _make_task(tool_calls=None, subagent_contents=None):
    task = mock.Mock()
    task.task_id = "t1"
    task.tool_calls = list(tool_calls or [])
    task.subagent_contents = dict(subagent_contents or {})
    return task


class PersistResearchProgressTests(unittest.TestCase):
    """persist_research_progress 合并落库逻辑。"""

    def _patch_deps(self, task):
        qs = mock.Mock()
        qs.filter.return_value = qs
        qs.first.return_value = task
        new_mocks = mock.patch.multiple(_WB, publish_event_sync=mock.DEFAULT).start()
        mock.patch("Django_xm.apps.research.models.ResearchTask.objects", qs).start()
        self.addCleanup(mock.patch.stopall)
        return new_mocks

    def test_merges_tool_calls_into_research_task(self):
        """子代理工具条目合并进 ResearchTask.tool_calls，既有条目演进而非覆盖。"""
        task = _make_task(
            tool_calls=[
                {
                    "id": "c1",
                    "name": "shell_exec",
                    "status": "pending",
                    "parameters": {"command": "ls"},
                    "approval": {"state": "approved"},
                }
            ]
        )
        entries = {
            "c1": {
                "id": "c1",
                "name": "shell_exec",
                "status": "completed",
                "parameters": {"command": "ls"},
                "result": {"output": "ok"},
                "subagent_thread_id": "sa1",
                "position": 3,
            }
        }
        self._patch_deps(task)
        persist_research_progress("t1", tool_entries=entries)

        self.assertEqual(len(task.tool_calls), 1)
        merged = task.tool_calls[0]
        self.assertEqual(merged["status"], "completed")
        self.assertEqual(merged["result"], {"output": "ok"})
        self.assertEqual(merged["approval"], {"state": "approved"})
        self.assertEqual(merged["subagent_thread_id"], "sa1")
        self.assertEqual(merged["position"], 3)
        task.save.assert_called_once()

    def test_merge_is_idempotent(self):
        """重复调用幂等：二次落库无实际变更（merged == existing → 不触发 save）。"""
        task = _make_task()
        entries = {"c1": {"id": "c1", "name": "shell_exec", "subagent_thread_id": "sa1", "position": 0}}
        self._patch_deps(task)
        persist_research_progress("t1", tool_entries=entries)
        task.save.assert_called_once()

        task.save.reset_mock()
        persist_research_progress("t1", tool_entries=entries)
        task.save.assert_not_called()

    def test_persists_subagent_contents(self):
        """subagent_contents 非空且与已有不同 → 落库。"""
        task = _make_task()
        self._patch_deps(task)
        persist_research_progress("t1", subagent_contents={"sa1": {"content": "a"}})
        self.assertEqual(task.subagent_contents, {"sa1": {"content": "a"}})
        task.save.assert_called_once()

    def test_skips_when_no_data(self):
        """无数据 → 直接返回，不触发任何保存。"""
        task = _make_task()
        self._patch_deps(task)
        persist_research_progress("t1")
        task.save.assert_not_called()

    def test_does_not_touch_chat_message_or_broadcast(self):
        """进度落库只写 ResearchTask：不触碰 ChatMessage、不广播 message_updated。"""
        task = _make_task()
        entries = {"c1": {"id": "c1", "name": "shell_exec", "subagent_thread_id": "sa1", "position": 3}}
        new_mocks = self._patch_deps(task)
        persist_research_progress(
            "t1",
            subagent_contents={"sa1": {"content": "a"}},
            tool_entries=entries,
        )

        self.assertEqual(task.subagent_contents, {"sa1": {"content": "a"}})
        task.save.assert_called_once()
        new_mocks["publish_event_sync"].assert_not_called()


class PersistResearchSubagentContentsTests(unittest.TestCase):
    """persist_research_subagent_contents（运行期落库）。"""

    def setUp(self):
        p = mock.patch.multiple(_WB, publish_event_sync=mock.DEFAULT).start()
        self.publish = p["publish_event_sync"]
        self.addCleanup(mock.patch.stopall)

    def _patch_models(self, task):
        qs = mock.Mock()
        qs.filter.return_value = qs
        qs.first.return_value = task
        mock.patch("Django_xm.apps.research.models.ResearchTask.objects", qs).start()

    def test_merges_single_thread_entry(self):
        """单键合并：其余线程条目保留，同线程快照覆盖（全量语义）。"""
        task = _make_task(subagent_contents={"sa0": {"content": "旧线程", "reasoning_content": ""}})
        self._patch_models(task)
        persist_research_subagent_contents("t1", "sa1", "累积正文", "思考")
        self.assertEqual(
            task.subagent_contents,
            {
                "sa0": {"content": "旧线程", "reasoning_content": ""},
                "sa1": {"content": "累积正文", "reasoning_content": "思考"},
            },
        )
        task.save.assert_called_once()

    def test_idempotent_when_snapshot_unchanged(self):
        """快照未变化 → 不触发 save（同频合流幂等）。"""
        task = _make_task(subagent_contents={"sa1": {"content": "累积正文", "reasoning_content": "思考"}})
        self._patch_models(task)
        persist_research_subagent_contents("t1", "sa1", "累积正文", "思考")
        task.save.assert_not_called()

    def test_no_broadcast(self):
        """运行期落库不广播 MESSAGE_UPDATED（挂起/完成落库点专用）。"""
        task = _make_task()
        self._patch_models(task)
        persist_research_subagent_contents("t1", "sa1", "正文", "")
        self.publish.assert_not_called()

    def test_skips_without_thread_ids(self):
        """缺 task_id / subagent_thread_id → 直接返回。"""
        task = _make_task()
        self._patch_models(task)
        persist_research_subagent_contents("", "sa1", "正文", "")
        persist_research_subagent_contents("t1", "", "正文", "")
        task.save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
