"""SessionManager 通知信号与自动续跑派发测试。

归属 services/fastapi_service（SessionManager 属执行编排层；
apps 层测试受 importlinter 契约约束，禁止反向依赖 services）。
"""

import asyncio
import os
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TransactionTestCase

from Django_xm.apps.background_tasks.models import AgentNotification, NotificationSourceKind
from Django_xm.apps.chat.models import ChatMessage, ChatSession, MessageRole
from Django_xm.services.fastapi_service.session_manager import SessionManager


def _make_user(username="sm_user"):
    return get_user_model().objects.create_user(username=username, password="pw123456")


def _make_session(user, session_id, **kwargs):
    return ChatSession.objects.create(user=user, session_id=session_id, title="通知测试", **kwargs)


class SessionManagerNotificationSignalTests(SimpleTestCase):
    def _manager(self):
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


class SessionManagerAutomatedDispatchTests(TransactionTestCase):
    def test_start_automated_turn_creates_messages_and_calls_start_session(self):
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
