"""finalize_chat_message_cancelled（研究取消收尾）单元测试。

研究取消收尾（深度研究独立任务域）：
- 关联 ChatMessage 仅做最小桥接：空 content 补「深度研究已取消。」、
  is_streaming=False、versions[0].content 同步；不写任何研究过程字段；
- 仍向 session 频道广播最小 MESSAGE_UPDATED，通知聊天页刷新；
- 无论是否存在 ChatMessage，都向 task 频道广播 stream_completed(stopped=true)
  （独立研究取消同样需要终态事件），user 频道 task_status_changed=cancelled。
"""

import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from Django_xm.apps.research.services.writeback import finalize_chat_message_cancelled

_WB = "Django_xm.apps.research.services.writeback"
_RESEARCH_MODELS = "Django_xm.apps.research.models.ResearchTask"


def _make_research_task(session_id="s1", user_id=7):
    task = mock.Mock()
    task.session_id = session_id
    task.created_by_id = user_id
    return task


def _make_message(content="", is_streaming=True, message_id="m1", versions=None):
    msg = mock.Mock()
    msg.id = message_id
    msg.content = content
    msg.is_streaming = is_streaming
    msg.versions = versions if versions is not None else []
    msg.session = SimpleNamespace(session_id="s1")
    return msg


class FinalizeChatMessageCancelledTests(unittest.TestCase):
    """finalize_chat_message_cancelled 收尾行为。"""

    def _patch_deps(self, research_task, msg):
        msg_cls = mock.Mock()
        msg_cls.objects.filter.return_value.order_by.return_value.first.return_value = msg
        chat_models = mock.Mock()
        chat_models.get_model.return_value = msg_cls

        publish = mock.patch(f"{_WB}.publish_event_sync").start()
        research_objects = mock.patch(f"{_RESEARCH_MODELS}.objects").start()
        research_objects.filter.return_value.first.return_value = research_task
        mock.patch("django.apps.apps", chat_models).start()
        self.addCleanup(mock.patch.stopall)
        return publish

    def test_writes_stop_semantics_and_broadcasts_cancelled(self):
        research_task = _make_research_task(session_id="s1", user_id=7)
        msg = _make_message(content="", is_streaming=True)
        publish = self._patch_deps(research_task, msg)

        result = finalize_chat_message_cancelled("t1")

        self.assertEqual(result, "m1")
        self.assertFalse(msg.is_streaming)
        self.assertEqual(msg.content, "深度研究已取消。")
        msg.save.assert_called_once()
        save_kwargs = msg.save.call_args.kwargs
        self.assertIn("content", save_kwargs["update_fields"])
        self.assertIn("is_streaming", save_kwargs["update_fields"])
        # 最小 MESSAGE_UPDATED（int session 频道）+ STREAM_COMPLETED（task 频道）+ task_status_changed
        broadcast_types = [c.args[0] for c in publish.call_args_list]
        self.assertIn("message_updated", broadcast_types)
        self.assertIn("stream_completed", broadcast_types)
        updated_call = next(c for c in publish.call_args_list if c.args[0] == "message_updated")
        self.assertEqual(updated_call.kwargs.get("session_id"), "s1")
        self.assertIsNone(updated_call.kwargs.get("task_id"))
        self.assertNotIn("tool_calls", updated_call.args[1])
        completed_call = next(c for c in publish.call_args_list if c.args[0] == "stream_completed")
        self.assertTrue(completed_call.args[1]["stopped"])
        self.assertFalse(completed_call.args[1]["success"])
        self.assertEqual(completed_call.kwargs.get("task_id"), "t1")
        self.assertIsNone(completed_call.kwargs.get("session_id"))
        status_call = next(c for c in publish.call_args_list if c.args[0] == "task_status_changed")
        self.assertEqual(status_call.args[1]["status"], "cancelled")

    def test_preserves_rescued_content(self):
        research_task = _make_research_task()
        msg = _make_message(content="已抢救的过程正文", is_streaming=True)
        publish = self._patch_deps(research_task, msg)

        finalize_chat_message_cancelled("t1")

        self.assertEqual(msg.content, "已抢救的过程正文")
        self.assertFalse(msg.is_streaming)
        msg.save.assert_called_once()
        self.assertNotIn("content", msg.save.call_args.kwargs["update_fields"])
        completed_call = next(c for c in publish.call_args_list if c.args[0] == "stream_completed")
        self.assertTrue(completed_call.args[1]["stopped"])

    def test_syncs_versions_when_content_backfilled(self):
        research_task = _make_research_task()
        msg = _make_message(content="", is_streaming=True, versions=[{"content": ""}])
        self._patch_deps(research_task, msg)

        finalize_chat_message_cancelled("t1")

        self.assertEqual(msg.versions[0]["content"], "深度研究已取消。")
        self.assertIn("versions", msg.save.call_args.kwargs["update_fields"])

    def test_skips_save_when_already_final(self):
        research_task = _make_research_task()
        msg = _make_message(content="过程正文", is_streaming=False)
        publish = self._patch_deps(research_task, msg)

        finalize_chat_message_cancelled("t1")

        msg.save.assert_not_called()
        completed_call = next(c for c in publish.call_args_list if c.args[0] == "stream_completed")
        self.assertTrue(completed_call.args[1]["stopped"])

    def test_broadcasts_task_terminal_without_chat_message(self):
        """独立深研（无关联 ChatMessage）：不写消息，但仍广播 task 终态流事件。"""
        research_task = _make_research_task()
        publish = self._patch_deps(research_task, None)

        result = finalize_chat_message_cancelled("t1")

        self.assertIsNone(result)
        broadcast_types = [c.args[0] for c in publish.call_args_list]
        self.assertNotIn("message_updated", broadcast_types)
        self.assertIn("stream_completed", broadcast_types)
        self.assertIn("task_status_changed", broadcast_types)

    def test_broadcasts_task_terminal_without_research_task(self):
        """ResearchTask 不存在：仍广播 stream_completed（user_id 未知不发用户级通知）。"""
        publish = self._patch_deps(None, None)

        result = finalize_chat_message_cancelled("t-missing")

        self.assertIsNone(result)
        broadcast_types = [c.args[0] for c in publish.call_args_list]
        self.assertEqual(broadcast_types, ["stream_completed"])
        completed_call = publish.call_args_list[0]
        self.assertTrue(completed_call.args[1]["stopped"])
        self.assertEqual(completed_call.kwargs.get("task_id"), "t-missing")


if __name__ == "__main__":
    unittest.main()
