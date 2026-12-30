"""异步后台任务与完成通知测试。

覆盖：
- 通知服务：终态创建/去重/等待已消费/取消跳过/子代理向上冒泡/领取投递；
- 生命周期管理器：waiting_for 精确匹配、终态监听器；
- BackgroundNotificationMiddleware：领取注入、重复标记跳过；
- 自动续跑 turn 准备：system 通知消息 + assistant 占位 + start_payload + 失败回滚；
- 后台命令执行器（真实子进程）：完成/取消/超时、消息快照持久化、通知生成；
- 后台任务管理工具：list/get/cancel；
- SessionManager 通知信号：活跃会话跳过、空闲会话触发自动 turn。
"""

from __future__ import annotations

import asyncio
import json
import platform
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from Django_xm.apps.ai_engine.models import SubAgentInstance, SubAgentStatus
from Django_xm.apps.ai_engine.subagent_runtime.lifecycle import SubAgentLifecycleManager
from Django_xm.apps.background_tasks.middleware import BackgroundNotificationMiddleware
from Django_xm.apps.background_tasks.models import (
    AgentNotification,
    BackgroundTaskKind,
    BackgroundTaskStatus,
    BackgroundToolTask,
    NotificationSourceKind,
    NotificationStatus,
)
from Django_xm.apps.background_tasks.services import command_runner, notifications
from Django_xm.apps.chat.models import ChatMessage, ChatSession, MessageRole


def _make_user(username="bg_user"):
    return get_user_model().objects.create_user(username=username, password="pw123456")


def _make_session(user, session_id="sess-bg-1", **kwargs):
    return ChatSession.objects.create(user=user, session_id=session_id, title="后台任务测试", **kwargs)


class NotificationServiceTests(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.session = _make_session(self.user, "sess-root")

    def test_terminal_creates_notification_and_dedupes(self):
        inst = SubAgentInstance.objects.create(
            thread_id="subagent_aaaaaaaaaaaaaaaa",
            parent_thread_id="sess-root",
            status=SubAgentStatus.COMPLETED,
            result_preview="done result",
            metadata={"agent_name": "web-researcher", "chat_session_id": "sess-root", "user_id": self.user.id},
        )
        roots = notifications._handle_task_terminal_sync(
            task_id=inst.thread_id,
            owner_thread_id="sess-root",
            kind=NotificationSourceKind.SUBAGENT,
            status="completed",
            awaited=False,
        )
        self.assertEqual(roots, ["sess-root"])
        note = AgentNotification.objects.get(source_kind=NotificationSourceKind.SUBAGENT, source_id=inst.thread_id)
        self.assertEqual(note.recipient_thread_id, "sess-root")
        self.assertEqual(note.status, NotificationStatus.PENDING)
        self.assertIn("done result", note.content)
        self.assertIn(notifications.notification_marker(NotificationSourceKind.SUBAGENT, inst.thread_id), note.content)

        # 幂等：重复回调不产生第二条通知
        notifications._handle_task_terminal_sync(
            task_id=inst.thread_id,
            owner_thread_id="sess-root",
            kind=NotificationSourceKind.SUBAGENT,
            status="completed",
            awaited=False,
        )
        self.assertEqual(AgentNotification.objects.count(), 1)

    def test_awaited_task_does_not_notify_and_consumes_existing(self):
        task = BackgroundToolTask.objects.create(
            task_id="bg_awaited_1",
            tool_name="shell_exec",
            owner_thread_id="sess-root",
            root_session_id="sess-root",
            title="echo ok",
            status=BackgroundTaskStatus.COMPLETED,
            output_preview="ok",
        )
        existing = AgentNotification.objects.create(
            recipient_thread_id="sess-root",
            root_session_id="sess-root",
            source_kind=NotificationSourceKind.TOOL_TASK,
            source_id=task.task_id,
            content="old",
        )
        roots = notifications._handle_task_terminal_sync(
            task_id=task.task_id,
            owner_thread_id="sess-root",
            kind=NotificationSourceKind.TOOL_TASK,
            status="completed",
            awaited=True,
        )
        self.assertEqual(roots, [])
        existing.refresh_from_db()
        self.assertEqual(existing.status, NotificationStatus.CONSUMED)

    def test_cancelled_task_skips_notification(self):
        task = BackgroundToolTask.objects.create(
            task_id="bg_cancelled_1",
            tool_name="shell_exec",
            owner_thread_id="sess-root",
            root_session_id="sess-root",
            status=BackgroundTaskStatus.CANCELLED,
        )
        roots = notifications._handle_task_terminal_sync(
            task_id=task.task_id,
            owner_thread_id="sess-root",
            kind=NotificationSourceKind.TOOL_TASK,
            status="cancelled",
            awaited=False,
        )
        self.assertEqual(roots, [])
        self.assertFalse(AgentNotification.objects.exists())

    def test_terminal_subagent_owner_escalates_to_root(self):
        parent = SubAgentInstance.objects.create(
            thread_id="subagent_bbbbbbbbbbbbbbbb",
            parent_thread_id="sess-root",
            status=SubAgentStatus.COMPLETED,
            metadata={"agent_name": "parent", "chat_session_id": "sess-root"},
        )
        child = SubAgentInstance.objects.create(
            thread_id="subagent_cccccccccccccccc",
            parent_thread_id=parent.thread_id,
            status=SubAgentStatus.COMPLETED,
            result_preview="child done",
            metadata={"agent_name": "child", "chat_session_id": "sess-root"},
        )
        roots = notifications._handle_task_terminal_sync(
            task_id=child.thread_id,
            owner_thread_id=parent.thread_id,
            kind=NotificationSourceKind.SUBAGENT,
            status="completed",
            awaited=False,
        )
        self.assertEqual(roots, ["sess-root"])
        note = AgentNotification.objects.get(source_id=child.thread_id)
        self.assertEqual(note.recipient_thread_id, "sess-root")
        self.assertEqual(note.root_session_id, "sess-root")

    def test_escalates_pending_notifications_of_terminal_subagent(self):
        sub = SubAgentInstance.objects.create(
            thread_id="subagent_dddddddddddddddd",
            parent_thread_id="sess-root",
            status=SubAgentStatus.COMPLETED,
            metadata={"agent_name": "sub", "chat_session_id": "sess-root"},
        )
        tool_task = BackgroundToolTask.objects.create(
            task_id="bg_child_cmd",
            tool_name="shell_exec",
            owner_thread_id=sub.thread_id,
            root_session_id="sess-root",
            status=BackgroundTaskStatus.COMPLETED,
            output_preview="child cmd ok",
        )
        pending = AgentNotification.objects.create(
            recipient_thread_id=sub.thread_id,
            root_session_id="sess-root",
            source_kind=NotificationSourceKind.TOOL_TASK,
            source_id=tool_task.task_id,
            content="pending",
            status=NotificationStatus.PENDING,
        )
        notifications._handle_task_terminal_sync(
            task_id=sub.thread_id,
            owner_thread_id="sess-root",
            kind=NotificationSourceKind.SUBAGENT,
            status="completed",
            awaited=False,
        )
        pending.refresh_from_db()
        self.assertEqual(pending.recipient_thread_id, "sess-root")
        self.assertEqual(pending.status, NotificationStatus.PENDING)

    def test_claim_marks_delivered(self):
        AgentNotification.objects.create(
            recipient_thread_id="sess-root",
            root_session_id="sess-root",
            source_kind=NotificationSourceKind.SUBAGENT,
            source_id="subagent_eeeeeeeeeeeeeeee",
            content="hello",
        )
        claimed = notifications.claim_notifications_for_thread_sync("sess-root")
        self.assertEqual(len(claimed), 1)
        self.assertIn("hello", claimed[0]["content"])
        note = AgentNotification.objects.get()
        self.assertEqual(note.status, NotificationStatus.DELIVERED)
        self.assertIsNotNone(note.delivered_at)
        self.assertEqual(notifications.claim_notifications_for_thread_sync("sess-root"), [])


class LifecycleManagerTests(SimpleTestCase):
    def test_waiting_for_filters_and_notifies_listeners(self):
        async def _case():
            manager = SubAgentLifecycleManager()
            awaiter = mock.AsyncMock()
            listener = mock.AsyncMock()
            manager.register_terminal_listener(listener)
            manager.register_parent_awaiter("parent", awaiter, waiting_for={"t1"})

            await manager.on_task_finished("t2", "parent", "tool_task", "completed")
            awaiter.assert_not_awaited()
            self.assertEqual(listener.await_args.kwargs["awaited"], False)

            await manager.on_task_finished("t1", "parent", "tool_task", "completed")
            awaiter.assert_awaited_once_with("t1", "completed")
            self.assertEqual(listener.await_args.kwargs["awaited"], True)

            manager.unregister_parent_awaiter("parent")
            self.assertFalse(manager.is_waiting_for("parent", "t1"))

        asyncio.run(_case())


class NotificationMiddlewareTests(SimpleTestCase):
    def test_build_update_injects_and_skips_duplicate_marker(self):
        mw = BackgroundNotificationMiddleware()
        notes = [
            {
                "source_kind": "subagent",
                "source_id": "subagent_aaaaaaaaaaaaaaaa",
                "marker": "[后台任务通知:subagent:subagent_aaaaaaaaaaaaaaaa]",
                "content": "[后台任务通知:subagent:subagent_aaaaaaaaaaaaaaaa] 子代理完成",
            }
        ]
        update = mw._build_update({"messages": []}, notes)
        self.assertIsNotNone(update)
        self.assertIn("子代理完成", update["messages"][0].content)

        existing_state = {"messages": [SimpleNamespace(content=notes[0]["content"])]}
        self.assertIsNone(mw._build_update(existing_state, notes))

    def test_before_model_claims_for_thread(self):
        mw = BackgroundNotificationMiddleware()
        notes = [
            {
                "source_kind": "tool_task",
                "source_id": "bg_1",
                "marker": "[后台任务通知:tool_task:bg_1]",
                "content": "[后台任务通知:tool_task:bg_1] 命令完成",
            }
        ]
        with mock.patch(
            "Django_xm.apps.background_tasks.middleware._current_thread_id", return_value="sess-1"
        ), mock.patch(
            "Django_xm.apps.background_tasks.middleware.claim_notifications_for_thread_sync",
            return_value=notes,
        ) as claim:
            update = mw.before_model({"messages": []}, None)
        claim.assert_called_once_with("sess-1")
        self.assertIn("命令完成", update["messages"][0].content)


class AutomatedTurnTests(TestCase):
    def setUp(self):
        self.user = _make_user("auto_user")
        self.session = _make_session(
            self.user,
            "sess-auto",
            last_run_config={
                "model_name": "m-1",
                "provider_id": 2,
                "selected_tools": ["shell_exec", "spawn_sub_agent"],
                "mode": "deep-research",
            },
        )
        self.note = AgentNotification.objects.create(
            recipient_thread_id="sess-auto",
            root_session_id="sess-auto",
            source_kind=NotificationSourceKind.SUBAGENT,
            source_id="subagent_ffffffffffffffff",
            content="[后台任务通知:subagent:subagent_ffffffffffffffff] 子代理完成",
        )

    def test_prepare_creates_messages_and_payload(self):
        from Django_xm.apps.chat.services.automated_turn import prepare_automated_turn_sync

        prepared = prepare_automated_turn_sync("sess-auto")
        self.assertIsNotNone(prepared)
        payload = prepared["start_payload"]
        self.assertTrue(payload["_automated_turn"])
        self.assertEqual(payload["mode"], "agent")
        self.assertEqual(payload["model_name"], "m-1")
        self.assertEqual(payload["provider_id"], 2)
        self.assertEqual(payload["thread_id"], "sess-auto")
        self.assertEqual(payload["_notification_ids"], [self.note.id])
        self.assertTrue(payload["message_id"])
        messages = list(ChatMessage.objects.filter(session=self.session).order_by("id"))
        self.assertEqual([m.role for m in messages], [MessageRole.ASSISTANT])
        self.assertTrue(messages[0].is_streaming)
        self.assertEqual(messages[0].blocks[0]["type"], "divider")
        self.assertEqual(messages[0].blocks[0]["label"], "后台任务已完成，继续执行")
        self.note.refresh_from_db()
        self.assertEqual(self.note.status, NotificationStatus.DISPATCHING)
        self.assertEqual(len(prepared["messages"]), 1)
        self.assertEqual(prepared["messages"][0]["message"]["role"], MessageRole.ASSISTANT)

    def test_prepare_without_pending_returns_none(self):
        from Django_xm.apps.chat.services.automated_turn import prepare_automated_turn_sync

        self.note.status = NotificationStatus.DELIVERED
        self.note.save()
        self.assertIsNone(prepare_automated_turn_sync("sess-auto"))

    def test_cleanup_restores_pending_and_removes_messages(self):
        from Django_xm.apps.chat.services.automated_turn import (
            cleanup_failed_automated_turn_sync,
            prepare_automated_turn_sync,
        )

        prepared = prepare_automated_turn_sync("sess-auto")
        cleanup_failed_automated_turn_sync(prepared["notification_ids"], prepared["message_ids"])
        self.note.refresh_from_db()
        self.assertEqual(self.note.status, NotificationStatus.PENDING)
        self.assertFalse(ChatMessage.objects.filter(session=self.session).exists())


@override_settings(DATA_DIR=tempfile.gettempdir())
class CommandRunnerTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user = _make_user("cmd_user")
        self.session = _make_session(self.user, "sess-cmd")
        self.assistant = ChatMessage.objects.create(
            session=self.session,
            role=MessageRole.ASSISTANT,
            content="",
            is_streaming=False,
        )
        self.configurable = {
            "thread_id": "sess-cmd",
            "chat_session_id": "sess-cmd",
            "session_id": "sess-cmd",
            "user_id": self.user.id,
            "assistant_message_id": str(self.assistant.id),
            "enable_sandbox": False,
        }

    def _wait_terminal(self, task_id, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = BackgroundToolTask.objects.filter(task_id=task_id).first()
            if task and task.status in (
                BackgroundTaskStatus.COMPLETED,
                BackgroundTaskStatus.FAILED,
                BackgroundTaskStatus.CANCELLED,
                BackgroundTaskStatus.TIMED_OUT,
            ):
                return task
            time.sleep(0.1)
        self.fail(f"后台任务未在 {timeout}s 内终态: {task_id}")

    def test_start_completes_persists_message_and_notification(self):
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ), mock.patch("Django_xm.apps.background_tasks.services.notifications.publish_signal"):
            info = command_runner.start_shell_task(
                "echo bg-hello",
                timeout=10,
                working_dir="",
                configurable=self.configurable,
            )
            task = self._wait_terminal(info["task_id"])
        self.assertEqual(task.status, BackgroundTaskStatus.COMPLETED)
        self.assertEqual(task.exit_code, 0)
        self.assertIn("bg-hello", task.output_preview)
        self.assistant.refresh_from_db()
        self.assertIn(task.task_id, self.assistant.background_tasks)
        self.assertEqual(self.assistant.background_tasks[task.task_id]["status"], "completed")
        note = AgentNotification.objects.filter(source_id=task.task_id).first()
        self.assertIsNotNone(note)
        self.assertEqual(note.recipient_thread_id, "sess-cmd")
        self.assertIn("bg-hello", note.content)

    def test_cancel_running_task(self):
        cmd = "ping -n 20 127.0.0.1" if platform.system() == "Windows" else "sleep 20"
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ), mock.patch("Django_xm.apps.background_tasks.services.notifications.publish_signal"):
            info = command_runner.start_shell_task(
                cmd,
                timeout=30,
                working_dir="",
                configurable=self.configurable,
            )
            time.sleep(0.3)
            command_runner.cancel_task_sync(info["task_id"])
            task = self._wait_terminal(info["task_id"], timeout=10)
        self.assertEqual(task.status, BackgroundTaskStatus.CANCELLED)
        self.assertFalse(AgentNotification.objects.filter(source_id=task.task_id).exists())

    def test_timeout_marks_timed_out(self):
        cmd = "ping -n 10 127.0.0.1" if platform.system() == "Windows" else "sleep 10"
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ), mock.patch("Django_xm.apps.background_tasks.services.notifications.publish_signal"):
            info = command_runner.start_shell_task(
                cmd,
                timeout=1,
                working_dir="",
                configurable=self.configurable,
            )
            task = self._wait_terminal(info["task_id"], timeout=10)
        self.assertEqual(task.status, BackgroundTaskStatus.TIMED_OUT)
        self.assertIn("超时", task.error)


class BackgroundTaskToolsTests(TransactionTestCase):
    def setUp(self):
        self.user = _make_user("tool_user")
        self.session = _make_session(self.user, "sess-tools")
        self.sub = SubAgentInstance.objects.create(
            thread_id="subagent_1111111111111111",
            parent_thread_id="sess-tools",
            status=SubAgentStatus.COMPLETED,
            result_preview="sub ok",
            metadata={"agent_name": "web-researcher", "chat_session_id": "sess-tools"},
        )
        self.cmd_task = BackgroundToolTask.objects.create(
            task_id="bg_tools_1",
            kind=BackgroundTaskKind.COMMAND,
            tool_name="shell_exec",
            owner_thread_id="sess-tools",
            root_session_id="sess-tools",
            title="echo hi",
            status=BackgroundTaskStatus.RUNNING,
        )
        self.config = {"configurable": {"thread_id": "sess-tools"}}

    def test_list_and_get_results(self):
        from Django_xm.apps.agent_hub.subagent_tools.background import (
            get_background_task_result,
            list_background_tasks,
        )

        listed = json.loads(list_background_tasks._run(config=self.config))
        ids = {t["task_id"] for t in listed["tasks"]}
        self.assertEqual(ids, {self.sub.thread_id, self.cmd_task.task_id})

        result = json.loads(get_background_task_result._run(self.sub.thread_id, config=self.config))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"], "sub ok")

        missing = json.loads(get_background_task_result._run("bg_missing", config=self.config))
        self.assertIn("error", missing)

    def test_cancel_background_command_tool(self):
        from Django_xm.apps.agent_hub.subagent_tools.background import cancel_background_task

        with mock.patch(
            "Django_xm.apps.background_tasks.services.command_runner.cancel_task_sync",
            return_value={"task_id": "bg_tools_1", "status": "cancelled", "result": "任务已取消"},
        ) as cancel_mock:
            out = json.loads(asyncio.run(cancel_background_task._arun("bg_tools_1")))
        cancel_mock.assert_called_once_with("bg_tools_1")
        self.assertEqual(out["status"], "cancelled")

    def test_cancel_subagent_tool(self):
        from Django_xm.apps.agent_hub.subagent_tools.background import cancel_background_task

        runtime = mock.Mock()
        runtime.get_instance = mock.AsyncMock(
            return_value=SimpleNamespace(thread_id=self.sub.thread_id, parent_thread_id="sess-tools")
        )
        runtime.terminate = mock.AsyncMock()
        lifecycle = mock.Mock()
        lifecycle.on_task_finished = mock.AsyncMock()
        with mock.patch(
            "Django_xm.apps.ai_engine.subagent_runtime.get_subagent_runtime", return_value=runtime
        ), mock.patch(
            "Django_xm.apps.ai_engine.subagent_runtime.lifecycle.get_lifecycle_manager",
            return_value=lifecycle,
        ):
            out = json.loads(asyncio.run(cancel_background_task._arun(self.sub.thread_id)))
        runtime.terminate.assert_awaited_once_with(self.sub.thread_id)
        lifecycle.on_task_finished.assert_awaited_once()
        self.assertTrue(out["cancelled"])


class SessionManagerNotificationSignalTests(SimpleTestCase):
    def _manager(self):
        from Django_xm.services.fastapi_service.session_manager import SessionManager

        manager = SessionManager.__new__(SessionManager)
        manager._sessions = {}
        manager._dispatching_sessions = set()
        manager._stopped_sessions = set()
        return manager

    def test_active_session_skips_dispatch(self):
        manager = self._manager()
        manager._sessions = {"sess-active": object()}
        with mock.patch.object(
            manager, "_start_automated_chat_turn", new=mock.AsyncMock()
        ) as start_mock:
            asyncio.run(manager._handle_notification_signal("sess-active"))
        start_mock.assert_not_awaited()

    def test_idle_session_starts_automated_turn(self):
        manager = self._manager()
        with mock.patch.object(
            manager, "_start_automated_chat_turn", new=mock.AsyncMock()
        ) as start_mock:
            asyncio.run(manager._handle_notification_signal("sess-idle"))
        start_mock.assert_awaited_once_with("sess-idle")

    def test_stopped_session_skips_dispatch(self):
        manager = self._manager()
        manager._stopped_sessions.add("sess-stopped")
        with mock.patch.object(
            manager, "_start_automated_chat_turn", new=mock.AsyncMock()
        ) as start_mock, mock.patch(
            "Django_xm.apps.background_tasks.services.notifications.mark_session_notifications_skipped_sync"
        ) as skip_mock:
            asyncio.run(manager._handle_notification_signal("sess-stopped"))
        start_mock.assert_not_awaited()
        skip_mock.assert_called_once_with("sess-stopped")


class NotificationMiddlewareGraphTests(TransactionTestCase):
    def test_real_agent_graph_injects_pending_notification(self):
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
        from langchain_core.messages import HumanMessage

        note = AgentNotification.objects.create(
            recipient_thread_id="sess-graph",
            root_session_id="sess-graph",
            source_kind=NotificationSourceKind.SUBAGENT,
            source_id="subagent_aaaaaaaaaaaaaaaa",
            content="[后台任务通知:subagent:subagent_aaaaaaaaaaaaaaaa] 子代理已完成，结果：42",
        )

        class _ToolBindableFakeChatModel(GenericFakeChatModel):
            def bind_tools(self, tools, *, tool_choice=None, **kwargs):
                return self

        model = _ToolBindableFakeChatModel(messages=iter(["收到子代理结果。"]))
        agent = create_agent(
            model=model,
            tools=[],
            middleware=[BackgroundNotificationMiddleware()],
        )
        result = asyncio.run(
            agent.ainvoke(
                {"messages": [HumanMessage(content="继续")]},
                config={"configurable": {"thread_id": "sess-graph"}},
            )
        )
        injected = [
            m for m in result["messages"] if isinstance(m, HumanMessage) and "子代理已完成" in (m.content or "")
        ]
        self.assertEqual(len(injected), 1)
        note.refresh_from_db()
        self.assertEqual(note.status, NotificationStatus.DELIVERED)


class SessionManagerAutomatedDispatchTests(TransactionTestCase):
    def test_start_automated_turn_creates_messages_and_calls_start_session(self):
        from Django_xm.services.fastapi_service.session_manager import SessionManager

        user = _make_user("dispatch_user")
        session = _make_session(user, "sess-dispatch", last_run_config={"model_name": "m", "provider_id": 1})
        AgentNotification.objects.create(
            recipient_thread_id="sess-dispatch",
            root_session_id="sess-dispatch",
            source_kind=NotificationSourceKind.SUBAGENT,
            source_id="subagent_bbbbbbbbbbbbbbbb",
            content="[后台任务通知:subagent:subagent_bbbbbbbbbbbbbbbb] 完成",
        )
        manager = SessionManager.__new__(SessionManager)
        manager._sessions = {}
        manager._dispatching_sessions = set()
        manager._stopped_sessions = set()
        captured: list = []

        async def _start_session(payload):
            captured.append(payload)
            manager._sessions["sess-dispatch"] = object()

        manager.start_session = _start_session
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ) as publish_mock:
            asyncio.run(manager._start_automated_chat_turn("sess-dispatch"))
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["_automated_turn"])
        self.assertEqual(publish_mock.await_count, 1)
        roles = list(ChatMessage.objects.filter(session=session).order_by("id").values_list("role", flat=True))
        self.assertEqual(roles, [MessageRole.ASSISTANT])
        self.assertNotIn("sess-dispatch", manager._dispatching_sessions)


class ShellExecBackgroundToolTests(SimpleTestCase):
    def test_input_schema_has_run_in_background(self):
        from Django_xm.apps.tools.langchain.shell import ShellExecInput

        parsed = ShellExecInput(command="echo hi")
        self.assertFalse(parsed.run_in_background)
        self.assertIsNone(parsed.timeout)

    def test_arun_background_returns_task_info(self):
        from Django_xm.apps.tools.langchain.shell import ShellExecTool

        info = {
            "task_id": "bg_tool_1",
            "status": "running",
            "output_path": "/tmp/bg_tool_1.log",
            "sandbox": False,
            "timeout": 1800,
        }
        with mock.patch(
            "Django_xm.apps.background_tasks.services.command_runner.start_shell_task",
            return_value=info,
        ) as start_mock:
            out = asyncio.run(
                ShellExecTool().ainvoke(
                    {"command": "echo hi", "run_in_background": True},
                    config={"configurable": {"thread_id": "sess-1"}},
                )
            )
        self.assertEqual(start_mock.call_args.kwargs["timeout"], 1800)
        self.assertEqual(start_mock.call_args.kwargs["configurable"]["thread_id"], "sess-1")
        self.assertIn("bg_tool_1", out)
        self.assertIn("后台命令已启动", out)


class WaitForBackgroundTaskToolTests(SimpleTestCase):
    def test_wait_formats_generic_results(self):
        from Django_xm.apps.agent_hub.subagent_tools.background import wait_for_background_task

        snapshot = {
            "task_id": "bg_1",
            "kind": "tool_task",
            "status": "running",
            "result": "",
        }
        with mock.patch(
            "Django_xm.apps.background_tasks.services.waits.resolve_task",
            new=mock.AsyncMock(return_value=snapshot),
        ), mock.patch(
            "langgraph.types.interrupt",
            return_value={
                "task_results": [
                    {"task_id": "bg_1", "kind": "tool_task", "status": "completed", "result": "out", "exit_code": 0}
                ]
            },
        ):
            out = asyncio.run(wait_for_background_task._arun(["bg_1"]))
        self.assertIn("后台命令 bg_1", out)
        self.assertIn("out", out)


class GenericToolBackgroundWrapperTests(SimpleTestCase):
    def test_wrap_adds_background_field_and_preserves_name(self):
        from langchain_core.tools import tool

        from Django_xm.apps.background_tasks.tool_wrapper import (
            BackgroundCapableTool,
            wrap_background_capable_tools,
        )

        @tool
        def echo_tool(text: str) -> str:
            """回显文本"""
            return f"echo:{text}"

        wrapped = wrap_background_capable_tools([echo_tool])
        self.assertEqual(len(wrapped), 1)
        self.assertIsInstance(wrapped[0], BackgroundCapableTool)
        self.assertEqual(wrapped[0].name, "echo_tool")
        self.assertIn("run_in_background", wrapped[0].args_schema.model_fields)
        self.assertTrue(wrapped[0].metadata.get("background_capable"))

        # 幂等：再次包装不重复
        twice = wrap_background_capable_tools(wrapped)
        self.assertIs(twice[0], wrapped[0])

    def test_exempt_and_orchestration_tools_not_wrapped(self):
        from Django_xm.apps.agent_hub.subagent_tools.background import (
            cancel_background_task,
            list_background_tasks,
        )
        from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

        wrapped = wrap_background_capable_tools([cancel_background_task, list_background_tasks])
        self.assertIs(wrapped[0], cancel_background_task)
        self.assertIs(wrapped[1], list_background_tasks)

    def test_sync_call_delegates_when_background_false(self):
        from langchain_core.tools import tool

        from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

        @tool
        def add_tool(a: int, b: int) -> str:
            """求和"""
            return str(a + b)

        wrapped = wrap_background_capable_tools([add_tool])[0]
        self.assertEqual(wrapped.invoke({"a": 2, "b": 3, "run_in_background": False}), "5")

    def test_ensure_management_tools_added_for_any_tool(self):
        from langchain_core.tools import tool

        from Django_xm.apps.agent_hub.subagent_tools.background import ensure_background_task_tools

        @tool
        def any_tool(x: str) -> str:
            """任意工具"""
            return x

        merged = ensure_background_task_tools([any_tool])
        names = {t.name for t in merged}
        self.assertIn("list_background_tasks", names)
        self.assertIn("get_background_task_result", names)
        self.assertIn("wait_for_background_task", names)
        self.assertIn("cancel_background_task", names)
        self.assertNotIn("wait_for_subagent", names)


@override_settings(DATA_DIR=tempfile.gettempdir())
class GenericToolBackgroundRunnerTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user = _make_user("generic_bg_user")
        self.session = _make_session(self.user, "sess-generic")
        self.assistant = ChatMessage.objects.create(
            session=self.session,
            role=MessageRole.ASSISTANT,
            content="",
            is_streaming=False,
        )
        self.config = {
            "configurable": {
                "thread_id": "sess-generic",
                "chat_session_id": "sess-generic",
                "session_id": "sess-generic",
                "user_id": self.user.id,
                "assistant_message_id": str(self.assistant.id),
            }
        }

    def _wait_task(self, task_id, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = BackgroundToolTask.objects.filter(task_id=task_id).first()
            if task and task.status in (
                BackgroundTaskStatus.COMPLETED,
                BackgroundTaskStatus.FAILED,
                BackgroundTaskStatus.CANCELLED,
                BackgroundTaskStatus.TIMED_OUT,
            ):
                return task
            time.sleep(0.1)
        self.fail(f"通用后台工具任务未终态: {task_id}")

    def _wait_notification(self, source_id, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            note = AgentNotification.objects.filter(source_id=source_id).first()
            if note is not None:
                return note
            time.sleep(0.05)
        return None

    @staticmethod
    def _extract_task_id(text: str) -> str:
        for line in text.splitlines():
            if line.startswith("- task_id:"):
                return line.split(":", 1)[1].strip()
        raise AssertionError(f"未找到 task_id: {text}")

    def test_async_tool_runs_in_background_and_notifies(self):
        from langchain_core.tools import tool

        from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

        @tool
        async def slow_echo(text: str) -> str:
            """后台回显"""
            await asyncio.sleep(0.05)
            return f"echo:{text}"

        wrapped = wrap_background_capable_tools([slow_echo])[0]
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ), mock.patch("Django_xm.apps.background_tasks.services.notifications.publish_signal"):
            out = asyncio.run(
                wrapped.ainvoke({"text": "hi", "run_in_background": True}, config=self.config)
            )
            task_id = self._extract_task_id(out)
            task = self._wait_task(task_id)
        self.assertEqual(task.kind, BackgroundTaskKind.TOOL)
        self.assertEqual(task.tool_name, "slow_echo")
        self.assertEqual(task.status, BackgroundTaskStatus.COMPLETED)
        self.assertIn("echo:hi", task.output_preview)
        self.assistant.refresh_from_db()
        self.assertEqual(self.assistant.background_tasks[task_id]["status"], "completed")
        note = self._wait_notification(task_id)
        self.assertIsNotNone(note)
        self.assertIn("后台工具 slow_echo", note.content)
        self.assertIn("echo:hi", note.content)

    def test_cancel_slow_tool(self):
        from langchain_core.tools import tool

        from Django_xm.apps.background_tasks.services.tool_runner import cancel_tool_task_sync
        from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

        @tool
        async def slow_wait(seconds: float = 30) -> str:
            """慢任务"""
            await asyncio.sleep(seconds)
            return "done"

        wrapped = wrap_background_capable_tools([slow_wait])[0]
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ), mock.patch("Django_xm.apps.background_tasks.services.notifications.publish_signal"):
            out = asyncio.run(
                wrapped.ainvoke({"seconds": 30, "run_in_background": True}, config=self.config)
            )
            task_id = self._extract_task_id(out)
            time.sleep(0.2)
            cancel_tool_task_sync(task_id)
            task = self._wait_task(task_id, timeout=10)
        self.assertEqual(task.status, BackgroundTaskStatus.CANCELLED)
        self.assertFalse(AgentNotification.objects.filter(source_id=task_id).exists())

    def test_failed_tool_records_error_and_notifies(self):
        from langchain_core.tools import tool

        from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

        @tool
        async def boom_tool() -> str:
            """失败工具"""
            raise RuntimeError("boom-error")

        wrapped = wrap_background_capable_tools([boom_tool])[0]
        with mock.patch(
            "Django_xm.common.realtime_events.publish_event", new=mock.AsyncMock()
        ), mock.patch("Django_xm.apps.background_tasks.services.notifications.publish_signal"):
            out = asyncio.run(wrapped.ainvoke({"run_in_background": True}, config=self.config))
            task_id = self._extract_task_id(out)
            task = self._wait_task(task_id)
        self.assertEqual(task.status, BackgroundTaskStatus.FAILED)
        self.assertIn("boom-error", task.error)
        note = AgentNotification.objects.filter(source_id=task_id).first()
        self.assertIsNotNone(note)
        self.assertIn("boom-error", note.content)


class ResearchNotificationDecouplingTests(TestCase):
    """深度研究域不产生 agent 级后台通知，也不向 chat 会话冒泡。"""

    def setUp(self):
        from Django_xm.apps.research.models import ResearchTask

        self.user = _make_user("research_bg_user")
        self.session = _make_session(self.user, "sess-research-root")
        self.research_task = ResearchTask.objects.create(
            task_id="research-task-1",
            query="研究主题",
            session_id=self.session.session_id,
            created_by=self.user,
        )

    def test_research_task_owner_skips_notification(self):
        inst = SubAgentInstance.objects.create(
            thread_id="subagent_research_1",
            parent_thread_id=self.research_task.task_id,
            status=SubAgentStatus.COMPLETED,
            result_preview="research subagent done",
            metadata={
                "agent_name": "web-researcher",
                "chat_session_id": self.session.session_id,
                "user_id": self.user.id,
            },
        )
        roots = notifications._handle_task_terminal_sync(
            task_id=inst.thread_id,
            owner_thread_id=self.research_task.task_id,
            kind=NotificationSourceKind.SUBAGENT,
            status="completed",
            awaited=False,
        )
        self.assertEqual(roots, [])
        self.assertFalse(AgentNotification.objects.exists())

    def test_research_nested_subagent_skips_notification(self):
        parent = SubAgentInstance.objects.create(
            thread_id="subagent_research_parent",
            parent_thread_id=self.research_task.task_id,
            status=SubAgentStatus.COMPLETED,
            metadata={"agent_name": "parent", "chat_session_id": self.session.session_id},
        )
        child = SubAgentInstance.objects.create(
            thread_id="subagent_research_child",
            parent_thread_id=parent.thread_id,
            status=SubAgentStatus.COMPLETED,
            result_preview="child done",
            metadata={"agent_name": "child", "chat_session_id": self.session.session_id},
        )
        roots = notifications._handle_task_terminal_sync(
            task_id=child.thread_id,
            owner_thread_id=parent.thread_id,
            kind=NotificationSourceKind.SUBAGENT,
            status="completed",
            awaited=False,
        )
        self.assertEqual(roots, [])
        self.assertFalse(AgentNotification.objects.exists())


class ResearchBackgroundGateTests(SimpleTestCase):
    """深度研究域关闭 agent 级后台能力；chat 域保持开启。"""

    def _capture_base_build(self, config, tools) -> dict:
        captured: dict = {}

        def fake_create_agent(**kwargs):
            captured.update(kwargs)
            return mock.MagicMock(name="agent-graph")

        with (
            mock.patch(
                "Django_xm.apps.agent_hub.tool_resolver.resolve_tools",
                new=mock.AsyncMock(return_value=tools),
            ),
            mock.patch(
                "Django_xm.apps.agent_hub.builders._common.build_dynamic_context_prompt",
                new=mock.AsyncMock(return_value=None),
            ),
            mock.patch(
                "Django_xm.apps.ai_engine.prompts.system_prompts.get_system_prompt",
                return_value="PROMPT",
            ),
            mock.patch("langchain.agents.create_agent", side_effect=fake_create_agent),
        ):
            from Django_xm.apps.agent_hub.builders.base_builder import BaseAgentBuilder

            asyncio.run(BaseAgentBuilder()._build_internal(config))
        return captured

    @staticmethod
    def _echo_tool():
        from langchain_core.tools import tool

        @tool
        def echo_tool(text: str) -> str:
            """回显工具"""
            return text

        return echo_tool

    def test_base_builder_disables_background_tools_and_middleware(self):
        from Django_xm.apps.agent_hub.config import AgentConfig, AgentType
        from Django_xm.apps.agent_hub.subagent_tools.background import list_background_tasks

        echo_tool = self._echo_tool()
        captured = self._capture_base_build(
            AgentConfig(
                agent_type=AgentType.BASE,
                model_name="gpt-4o",
                user_id=1,
                session_id="research-sub",
                enable_background_tasks=False,
            ),
            [echo_tool, list_background_tasks],
        )
        names = {t.name for t in captured["tools"]}
        self.assertIn("echo_tool", names)
        self.assertNotIn("list_background_tasks", names)
        self.assertNotIn("wait_for_background_task", names)
        self.assertFalse(
            any(isinstance(m, BackgroundNotificationMiddleware) for m in captured["middleware"])
        )

    def test_base_builder_keeps_background_for_chat_domain(self):
        from Django_xm.apps.agent_hub.config import AgentConfig, AgentType
        from Django_xm.apps.agent_hub.subagent_tools.background import list_background_tasks

        echo_tool = self._echo_tool()
        captured = self._capture_base_build(
            AgentConfig(
                agent_type=AgentType.BASE,
                model_name="gpt-4o",
                user_id=1,
                session_id="chat-sess",
            ),
            [echo_tool, list_background_tasks],
        )
        names = {t.name for t in captured["tools"]}
        self.assertIn("echo_tool", names)
        self.assertIn("list_background_tasks", names)
        self.assertIn("wait_for_background_task", names)
        self.assertTrue(
            any(isinstance(m, BackgroundNotificationMiddleware) for m in captured["middleware"])
        )

    def test_shell_exec_rejects_background_when_disabled(self):
        from Django_xm.apps.tools.langchain.shell import shell_exec

        with mock.patch(
            "Django_xm.apps.background_tasks.services.command_runner.start_shell_task"
        ) as start_mock:
            out = shell_exec._run(
                "echo hi",
                run_in_background=True,
                config={"configurable": {"enable_background_tasks": False}},
            )
        self.assertIn("不支持后台任务", out)
        start_mock.assert_not_called()

    def test_prompts_omit_background_guidance_when_disabled(self):
        from Django_xm.apps.ai_engine.prompts.system_prompts import (
            build_tool_usage_instructions,
            get_system_prompt,
        )

        sync_prompt = get_system_prompt("default", enable_background_tasks=False)
        self.assertIn("不提供 agent 级后台任务", sync_prompt)
        self.assertNotIn("run_in_background", sync_prompt)
        enabled_prompt = get_system_prompt("default")
        self.assertIn("run_in_background", enabled_prompt)

        sync_tools = build_tool_usage_instructions("", enable_background_tasks=False)
        self.assertNotIn("list_background_tasks", sync_tools)
        self.assertNotIn("run_in_background", sync_tools)
        enabled_tools = build_tool_usage_instructions("")
        self.assertIn("list_background_tasks", enabled_tools)
        self.assertIn("run_in_background", enabled_tools)


if __name__ == "__main__":
    unittest.main()
