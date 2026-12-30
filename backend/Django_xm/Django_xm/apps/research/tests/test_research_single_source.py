"""深度研究单一真相源架构测试。

锁定三条核心契约：
1. 研究执行事件只路由到 task:{task_id} 频道（不再复制到 session 频道）；
2. 研究收尾总是先落 ResearchTask 权威快照（即使无关联 ChatMessage），
   ChatMessage 仅做最终文本最小桥接（不写 tool_calls/blocks/subagent_contents）；
3. 深度研究审批全状态只写 ResearchTask.tool_calls，不写 ChatMessage。
"""

import os
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase

from Django_xm.apps.approvals.models import Approval
from Django_xm.apps.approvals.services import approval_service
from Django_xm.apps.research.models import ResearchTask

# 通过 app registry 取模型，避免 research 测试静态 import chat.models 违反 importlinter 门面契约
ChatMessage = apps.get_model("chat", "ChatMessage")
ChatSession = apps.get_model("chat", "ChatSession")
from Django_xm.apps.research.services import writeback
from Django_xm.common.event_schema import EventSource
from Django_xm.common.realtime_sync import _resolve_channels

_WB = "Django_xm.apps.research.services.writeback"


class ChannelRoutingTests(TestCase):
    def test_deep_research_events_route_to_task_channel_only(self):
        self.assertEqual(
            _resolve_channels(EventSource.DEEP_RESEARCH, "research_abc", "chat-session-1"),
            (None, "research_abc"),
        )

    def test_chat_events_route_to_session_channel(self):
        self.assertEqual(
            _resolve_channels(EventSource.CHAT, "chat-session-1", None),
            ("chat-session-1", None),
        )


class ResearchWritebackSingleSourceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="ss-user", password="pw123456")
        self.task = ResearchTask.objects.create(
            task_id="research_ss1",
            query="单一真相源测试",
            created_by=self.user,
        )

    def test_finalize_writes_research_task_without_chat_message(self):
        with mock.patch(f"{_WB}.publish_event_sync") as publish:
            message_id = writeback.finalize_research_writeback(
                self.task.task_id,
                "主代理过程正文",
                True,
                tool_entries={
                    "tc-1": {
                        "id": "tc-1",
                        "name": "shell_exec",
                        "status": "completed",
                        "parameters": {"command": "echo ok"},
                        "result": {"output": "ok"},
                    }
                },
                subagent_contents={"sa-1": {"content": "子代理正文", "reasoning_content": ""}},
                blocks=[{"id": "b1", "type": "text", "content": "主代理过程正文"}],
                final_report="最终报告",
            )

        self.assertIsNone(message_id)
        publish.assert_not_called()
        self.task.refresh_from_db()
        self.assertEqual(self.task.content, "主代理过程正文")
        self.assertEqual(self.task.final_report, "最终报告")
        self.assertEqual(self.task.tool_calls[0]["id"], "tc-1")
        self.assertEqual(self.task.tool_calls[0]["status"], "completed")
        self.assertEqual(self.task.subagent_contents["sa-1"]["content"], "子代理正文")
        self.assertEqual(self.task.blocks[0]["content"], "主代理过程正文")

    def test_finalize_bridges_chat_message_without_process_fields(self):
        session = ChatSession.objects.create(session_id="chat-ss1", user=self.user)
        msg = ChatMessage.objects.create(
            session=session,
            role="assistant",
            content="",
            research_task_id=self.task.task_id,
            is_streaming=True,
        )

        with mock.patch(f"{_WB}.publish_event_sync") as publish:
            message_id = writeback.finalize_research_writeback(
                self.task.task_id,
                "最终回答文本",
                True,
                chat_session_id=session.session_id,
                tool_entries={
                    "tc-1": {"id": "tc-1", "name": "shell_exec", "status": "completed"}
                },
                subagent_contents={"sa-1": {"content": "子代理正文"}},
                blocks=[{"id": "b1", "type": "text", "content": "最终回答文本"}],
                final_report="最终报告",
            )

        self.assertEqual(message_id, str(msg.id))
        msg.refresh_from_db()
        self.assertEqual(msg.content, "最终回答文本")
        self.assertFalse(msg.is_streaming)
        # ChatMessage 不承载研究过程字段
        self.assertEqual(msg.tool_calls, [])
        self.assertEqual(msg.blocks, [])
        self.assertEqual(msg.subagent_contents, {})

        # 仅最小 message_updated 广播（session 频道、无 tool_calls/blocks）
        publish.assert_called_once()
        event_type, payload = publish.call_args.args[0], publish.call_args.args[1]
        self.assertEqual(str(event_type), "message_updated")
        self.assertEqual(publish.call_args.kwargs.get("session_id"), session.session_id)
        self.assertNotIn("tool_calls", payload)
        self.assertNotIn("blocks", payload)
        self.assertEqual(payload["research_task_id"], self.task.task_id)


class ResearchApprovalSingleSourceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="ss-apv-user", password="pw123456")
        self.task = ResearchTask.objects.create(
            task_id="research_apv1",
            query="审批单一源测试",
            created_by=self.user,
        )
        self.approval = Approval(
            interrupt_id="tc-apv1",
            source=Approval.Source.DEEP_RESEARCH,
            source_id=self.task.task_id,
            chat_session_id="chat-apv1",
            tool_name="write_file",
            title="写入文件",
            description="写入测试文件",
            parameters={"path": "notes/a.md"},
            extra={"tool_call_id": "tc-apv1", "subagent_thread_id": "sa-1", "depth": 1},
        )

    def test_approval_states_write_research_task_only(self):
        # pending → 重建工具条目（含子代理图层字段）
        self.assertTrue(
            approval_service.sync_approval_state_to_target(self.approval, Approval.State.PENDING)
        )
        self.task.refresh_from_db()
        entry = self.task.tool_calls[0]
        self.assertEqual(entry["id"], "tc-apv1")
        self.assertEqual(entry["status"], "waiting")
        self.assertEqual(entry["approval"]["state"], "pending")
        self.assertEqual(entry["subagent_thread_id"], "sa-1")

        # 拒绝路径的 PROCESSING 中间态不得映射 running
        self.approval.extra["_approved"] = False
        approval_service.sync_approval_state_to_target(self.approval, Approval.State.PROCESSING)
        self.task.refresh_from_db()
        self.assertNotEqual(self.task.tool_calls[0]["status"], "running")

        # 终态 rejected 落库到同一工具条目
        self.approval.state = Approval.State.REJECTED
        approval_service.sync_approval_state_to_target(self.approval, Approval.State.REJECTED)
        self.task.refresh_from_db()
        self.assertEqual(self.task.tool_calls[0]["status"], "rejected")
        self.assertEqual(self.task.tool_calls[0]["approval"]["state"], "rejected")

    def test_deep_research_approval_never_writes_chat_message(self):
        session = ChatSession.objects.create(session_id="chat-apv1", user=self.user)
        msg = ChatMessage.objects.create(
            session=session,
            role="assistant",
            content="",
            research_task_id=self.task.task_id,
            tool_calls=[{"id": "other", "name": "x"}],
        )
        self.assertFalse(
            approval_service.sync_approval_state_to_chat_message(
                self.approval, Approval.State.PENDING
            )
        )
        msg.refresh_from_db()
        self.assertEqual(msg.tool_calls, [{"id": "other", "name": "x"}])
