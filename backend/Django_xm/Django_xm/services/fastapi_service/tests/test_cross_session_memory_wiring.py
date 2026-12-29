"""跨会话记忆写入接线测试（chat finalizer → Celery 后台任务 + 同步兜底）。

实现链路（chat_executor_core）：
_finalize_chat_session 完成后调用 _save_cross_session_memory：
1. 跳过条件：incomplete（重生成半成品）/ 用户消息或最终回答为空 / 缺 user_id；
2. 投递 Celery 任务 chat.save_cross_session_memory（fire-and-forget），
   载荷：user_id / session_id / user_message / assistant_content；
3. 投递失败（Celery 不可用）降级 _save_cross_session_memory_sync 同步写入，
   同步路径异常静默吞掉，不阻塞会话收尾。

Celery 任务体与同步兜底契约一致（round2 1.4 + round3 2.8）：
- prepare_turn_summary（LLM）在 ChatSession 行锁外；
- commit_turn_summary 在 transaction.atomic + select_for_update 行锁内；
- memory_fact_enabled 时 LLM 事实抽取（锁外）→ commit_turn_facts；
  抽取关闭/失败/无事实时回退 process_conversation（规则 KG）；
- 并发锁（1.4）：同会话并发收尾写记忆，后写者基于已提交最新摘要合并。

注：测试不触发 eager 投递（并发线程下 celery denied_join_result 的全局
标志存在竞态，会污染同进程后续测试）；投递行为统一 mock 任务对象验证。

运行（backend/Django_xm 目录，conda env langchain_xm，测试库 DB_NAME=langchain_verify）：
    python manage.py test Django_xm.services.fastapi_service.tests.test_cross_session_memory_wiring

注：位于 services 层测试目录——被测对象 chat_executor_core 属执行编排层，
受"apps 业务层禁止依赖 services 执行编排层" importlinter 契约约束
（与 test_await_wait_for_batch_decision 同理由）。
"""

import asyncio
import threading
import time
import unittest
from contextlib import suppress
from types import SimpleNamespace
from unittest import mock

from django.db import transaction
from django.test import TransactionTestCase

from Django_xm.apps.chat import models as chat_models
from Django_xm.apps.context_manager.services import manager as manager_module
from Django_xm.apps.context_manager.services.compression import ContextCompressionEngine
from Django_xm.apps.context_manager.services.manager import ContextManager
from Django_xm.common import realtime_events
from Django_xm.services.fastapi_service import chat_executor_core as core
from Django_xm.tasks.chat_tasks import save_cross_session_memory

_TASK_TARGET = "Django_xm.tasks.chat_tasks.save_cross_session_memory"
_FAKE_SUMMARY = "用户询问组合式 API 的优势，助手给出了要点总结。"
_USER_MESSAGE = "帮我总结 Vue3 组合式 API 的优势"
_ASSISTANT_CONTENT = "组合式 API 提升逻辑复用与类型推导能力。"
_SESSION_ID = "sess-d2"
_USER_ID = 42

# 写入链测试共用补丁：_write 含 process_conversation（KG 入口），
# 不 mock 会经 get_store_provider 触达真实 Store（测试环境解析为 PostgresStore/
# 开发库），凡走 _write 的测试必须带本补丁。
_KG_ENTRY_TARGET = "Django_xm.apps.context_manager.services.manager.ContextManager.process_conversation"
_PREPARED = {
    "summary": _FAKE_SUMMARY,
    "turn_summary": _FAKE_SUMMARY,
    "snapshot_summary": "",
    "key_entities": ["Vue3"],
    "key_decisions": [],
}


def _make_chat_service(user_id=_USER_ID):
    return SimpleNamespace(user_id=user_id)


def _mock_chat_session_objects():
    """屏蔽 ChatSession 行锁查询（行锁语义由并发测试在真实 DB 上验证）。"""
    return mock.patch.object(chat_models.ChatSession, "objects", mock.MagicMock())


def _mock_manager(prepared=_PREPARED, saved=True):
    manager = mock.MagicMock()
    manager.prepare_turn_summary.return_value = prepared
    manager.commit_turn_summary.return_value = saved
    manager.commit_turn_facts.return_value = 1
    return manager


class SaveCrossSessionMemoryDispatchTests(unittest.TestCase):
    """_save_cross_session_memory：Celery 投递 / 跳过条件 / 同步兜底降级。"""

    def _run(self, chat_service, data, content_state, session_id=_SESSION_ID, incomplete=False):
        return asyncio.run(
            core._save_cross_session_memory(chat_service, data, content_state, session_id, incomplete)
        )

    def test_dispatches_celery_task_with_payload(self):
        """终态触发：投递 chat.save_cross_session_memory，载荷含 user/session/双方内容。"""
        with mock.patch(_TASK_TARGET) as task_mock:
            self._run(_make_chat_service(), {"message": _USER_MESSAGE}, {"content": _ASSISTANT_CONTENT})

        task_mock.delay.assert_called_once_with(
            user_id=_USER_ID,
            session_id=_SESSION_ID,
            user_message=_USER_MESSAGE,
            assistant_content=_ASSISTANT_CONTENT,
        )

    def test_incomplete_run_skips_dispatch(self):
        """重生成中断（incomplete 半成品）→ 不投递任务。"""
        with mock.patch(_TASK_TARGET) as task_mock:
            self._run(
                _make_chat_service(),
                {"message": _USER_MESSAGE},
                {"content": _ASSISTANT_CONTENT},
                incomplete=True,
            )
        task_mock.delay.assert_not_called()

    def test_empty_content_or_missing_user_id_skips_dispatch(self):
        """空内容 / 缺 user_id → 不投递任务。"""
        with mock.patch(_TASK_TARGET) as task_mock:
            self._run(_make_chat_service(), {"message": _USER_MESSAGE}, {"content": ""})
            self._run(_make_chat_service(), {"message": ""}, {"content": _ASSISTANT_CONTENT})
            self._run(_make_chat_service(user_id=None), {"message": _USER_MESSAGE}, {"content": _ASSISTANT_CONTENT})
        task_mock.delay.assert_not_called()

    def test_dispatch_failure_falls_back_to_sync_write(self):
        """Celery 不可用（投递抛异常）→ 降级同步兜底路径，不丢记忆写入。"""
        with mock.patch(_TASK_TARGET) as task_mock, mock.patch.object(
            core, "_save_cross_session_memory_sync", new=mock.AsyncMock()
        ) as sync_mock:
            task_mock.delay.side_effect = ConnectionError("broker down")
            self._run(_make_chat_service(), {"message": _USER_MESSAGE}, {"content": _ASSISTANT_CONTENT})

        sync_mock.assert_awaited_once_with(_USER_ID, _SESSION_ID, _USER_MESSAGE, _ASSISTANT_CONTENT)

    def test_sync_fallback_failure_degrades_silently(self):
        """投递失败且同步兜底也失败 → 收尾正常完成不抛出。"""
        with mock.patch(_TASK_TARGET) as task_mock, mock.patch.object(
            core, "_save_cross_session_memory_sync", new=mock.AsyncMock(side_effect=RuntimeError("store down"))
        ) as sync_mock:
            task_mock.delay.side_effect = ConnectionError("broker down")
            self._run(_make_chat_service(), {"message": _USER_MESSAGE}, {"content": _ASSISTANT_CONTENT})

        sync_mock.assert_awaited_once()


class SyncFallbackWriteTests(TransactionTestCase):
    """_save_cross_session_memory_sync：同步兜底路径写入契约。"""

    def _run_sync(self, manager):
        with mock.patch.object(manager_module, "create_context_manager", return_value=manager):
            asyncio.run(
                core._save_cross_session_memory_sync(
                    _USER_ID, _SESSION_ID, _USER_MESSAGE, _ASSISTANT_CONTENT
                )
            )

    def test_writes_summary_and_kg_when_facts_disabled(self):
        """事实抽取关闭：commit_turn_summary 落摘要 + process_conversation 回退规则 KG。"""
        manager = _mock_manager()
        with _mock_chat_session_objects(), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", False
        ):
            self._run_sync(manager)

        manager.prepare_turn_summary.assert_called_once_with(
            session_id=_SESSION_ID,
            user_message=_USER_MESSAGE,
            assistant_content=_ASSISTANT_CONTENT,
        )
        manager.commit_turn_summary.assert_called_once_with(_SESSION_ID, _PREPARED)
        manager.commit_turn_facts.assert_not_called()
        manager.process_conversation.assert_called_once_with(
            user_id=_USER_ID,
            messages=[
                {"role": "user", "content": _USER_MESSAGE},
                {"role": "assistant", "content": _ASSISTANT_CONTENT},
            ],
        )

    def test_commits_extracted_facts_when_enabled(self):
        """事实抽取开启且命中：写 commit_turn_facts，不再走规则 KG 回退。"""
        manager = _mock_manager()
        facts = [{"kind": "preference", "content": "用户偏好组合式 API", "evidence": "", "tags": [], "confidence": 0.9}]
        with _mock_chat_session_objects(), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", True
        ), mock.patch(
            "Django_xm.apps.context_manager.services.memory_extraction.extract_turn_facts",
            return_value=(facts, "ok"),
        ) as extract_mock:
            self._run_sync(manager)

        extract_mock.assert_called_once_with(_USER_MESSAGE, _ASSISTANT_CONTENT)
        manager.commit_turn_facts.assert_called_once_with(_SESSION_ID, facts)
        manager.process_conversation.assert_not_called()

    def test_prepare_none_skips_commit(self):
        """prepare 返回 None（配置关闭/摘要失败/空内容）→ 不写库、不跑 KG。"""
        manager = _mock_manager(prepared=None)
        with _mock_chat_session_objects(), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", True
        ), mock.patch(
            "Django_xm.apps.context_manager.services.memory_extraction.extract_turn_facts"
        ) as extract_mock:
            self._run_sync(manager)

        manager.commit_turn_summary.assert_not_called()
        manager.process_conversation.assert_not_called()
        extract_mock.assert_not_called()

    def test_llm_prepare_outside_db_lock_and_commit_inside(self):
        """摘要 LLM 准备阶段在 ChatSession 行锁（atomic）之外，写回在锁内。"""
        observed = {"prepare": [], "commit": []}
        manager = mock.MagicMock()

        def spy_prepare(**_kwargs):
            observed["prepare"].append(transaction.get_connection().in_atomic_block)
            return _PREPARED

        def spy_commit(_session_id, _prepared):
            observed["commit"].append(transaction.get_connection().in_atomic_block)
            return True

        manager.prepare_turn_summary.side_effect = spy_prepare
        manager.commit_turn_summary.side_effect = spy_commit
        with _mock_chat_session_objects(), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", False
        ):
            self._run_sync(manager)

        self.assertEqual(observed["prepare"], [False], "摘要 LLM 准备必须在行锁（atomic）之外")
        self.assertEqual(observed["commit"], [True], "摘要写回必须在行锁（atomic）之内")


class FinalizerWiringTests(unittest.TestCase):
    """_finalize_chat_session 终态接线测试：persist 完成后调用记忆写入。"""

    def test_finalize_chat_session_invokes_memory_write(self):
        """终态收尾：persist + 广播完成后调用 _save_cross_session_memory。"""
        chat_models_mock = mock.MagicMock()
        fake_msg = SimpleNamespace(is_streaming=True, save=mock.MagicMock())
        chat_models_mock.filter.return_value.first.return_value = fake_msg

        with mock.patch.object(core, "persist_chat_tool_calls", new=mock.AsyncMock()) as persist_mock, \
                mock.patch.object(core, "_save_cross_session_memory", new=mock.AsyncMock()) as memory_mock, \
                mock.patch.object(chat_models.ChatMessage, "objects", chat_models_mock), \
                mock.patch.object(realtime_events, "publish_event", new=mock.AsyncMock()):
            asyncio.run(
                core._finalize_chat_session(
                    _make_chat_service(),
                    {"message": _USER_MESSAGE},
                    {"content": _ASSISTANT_CONTENT},
                    _SESSION_ID,
                    "123",
                    stopped=False,
                    incomplete=False,
                )
            )

        persist_mock.assert_awaited_once()
        memory_mock.assert_awaited_once()
        args = memory_mock.await_args.args
        self.assertEqual(args[2], {"content": _ASSISTANT_CONTENT})
        self.assertEqual(args[3], _SESSION_ID)
        self.assertFalse(args[4])


class SaveCrossSessionMemoryTaskTests(TransactionTestCase):
    """Celery 任务体 save_cross_session_memory：跳过 / 写回 / 降级语义。"""

    def _call_task(self, user_message=_USER_MESSAGE, assistant_content=_ASSISTANT_CONTENT):
        return save_cross_session_memory.run(
            user_id=_USER_ID,
            session_id=_SESSION_ID,
            user_message=user_message,
            assistant_content=assistant_content,
        )

    def _patch_tracked_task(self):
        return mock.patch("Django_xm.tasks.chat_tasks.TrackedTask")

    def test_skips_empty_content(self):
        """空内容 → 直接跳过，不创建 ContextManager。"""
        with self._patch_tracked_task(), mock.patch.object(
            manager_module, "create_context_manager"
        ) as factory_mock:
            result = self._call_task(assistant_content="   ")

        self.assertEqual(result, {"status": "success", "skipped": "empty_content"})
        factory_mock.assert_not_called()

    def test_writes_summary_and_kg_fallback(self):
        """事实抽取关闭：落摘要 + 规则 KG 回退，返回 saved/facts_written 摘要。"""
        manager = _mock_manager()
        with self._patch_tracked_task(), _mock_chat_session_objects(), mock.patch.object(
            manager_module, "create_context_manager", return_value=manager
        ), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", False
        ):
            result = self._call_task()

        manager.prepare_turn_summary.assert_called_once_with(
            session_id=_SESSION_ID,
            user_message=_USER_MESSAGE,
            assistant_content=_ASSISTANT_CONTENT,
        )
        manager.commit_turn_summary.assert_called_once_with(_SESSION_ID, _PREPARED)
        manager.process_conversation.assert_called_once()
        self.assertEqual(
            result,
            {
                "status": "success",
                "session_id": _SESSION_ID,
                "saved": True,
                "facts_written": 0,
                "extraction_status": "skipped",
            },
        )

    def test_commits_extracted_facts(self):
        """事实抽取开启且命中：写 commit_turn_facts，不走规则 KG 回退。"""
        manager = _mock_manager()
        facts = [{"kind": "preference", "content": "用户偏好组合式 API", "evidence": "", "tags": [], "confidence": 0.9}]
        with self._patch_tracked_task(), _mock_chat_session_objects(), mock.patch.object(
            manager_module, "create_context_manager", return_value=manager
        ), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", True
        ), mock.patch(
            "Django_xm.apps.context_manager.services.memory_extraction.extract_turn_facts",
            return_value=(facts, "ok"),
        ):
            result = self._call_task()

        manager.commit_turn_facts.assert_called_once_with(_SESSION_ID, facts)
        manager.process_conversation.assert_not_called()
        self.assertEqual(result["facts_written"], 1)
        self.assertEqual(result["extraction_status"], "ok")

    def test_exception_returns_error_dict(self):
        """任务体异常 → 返回 error 字典（不向外抛出），tracker 记录失败。"""
        manager = mock.MagicMock()
        manager.prepare_turn_summary.side_effect = RuntimeError("store down")
        with self._patch_tracked_task() as tracker_cls, _mock_chat_session_objects(), mock.patch.object(
            manager_module, "create_context_manager", return_value=manager
        ):
            result = self._call_task()

        self.assertEqual(result["status"], "error")
        self.assertIn("store down", result["error"])
        tracker_cls.return_value.mark_failure.assert_called_once()


class SaveTurnSummaryConcurrencyTests(TransactionTestCase):
    """1.4 并发锁测试：同会话并发收尾写记忆，后写者基于已提交最新摘要合并。

    用 TransactionTestCase 的理由：并发写在两个独立线程的独立事件循环中真实
    交叠（模拟多进程 worker），行锁（select_for_update）与事务提交语义必须
    在真实数据库上验证；TestCase 的测试事务会令并行线程看不到已写数据。

    判定逻辑：锁生效 ⇔ 两个线程的最终落库摘要同时包含两轮对话内容
    （后写者读到了先写者已提交的摘要并合并）。若去掉行锁，两线程在竞态窗口内
    都读到空旧摘要 → 末写覆盖 → 先写者内容丢失，断言失败。
    """

    databases = "__all__"
    _LOCK_SESSION_ID = "sess-turn-summary-lock"
    _LOCK_USER_ID = 424242

    @classmethod
    def tearDownClass(cls):
        # 本测试类（TransactionTestCase）在整个运行序中最后执行：兜底清扫
        # asgiref 共享单线程执行器线程上的残留连接（前序任何测试经
        # sync_to_async(thread_sensitive=True) 触库的连接都落在该常驻线程），
        # 避免测试库销毁时报 "being accessed by other users"。
        with suppress(Exception):
            from asgiref.sync import SyncToAsync
            from django.db import connections as _connections

            SyncToAsync.single_thread_executor.submit(_connections.close_all).result(timeout=10)
        super().tearDownClass()

    def test_concurrent_turn_summary_merges_not_overwrites(self):
        from concurrent.futures import ThreadPoolExecutor

        from asgiref.sync import AsyncToSync
        from langgraph.store.memory import InMemoryStore

        shared_store = InMemoryStore()

        # 会话行（锁目标）：生产链路收尾时该行必已存在
        chat_models.ChatSession.objects.create(session_id=self._LOCK_SESSION_ID)

        def fake_summarize(text, instruction, **_kwargs):
            # 模拟摘要 LLM 延迟，拉大「读旧 → 写入」竞态窗口
            time.sleep(0.05)
            if "【历史累积摘要】" in text:
                return f"合并<{text}>"
            return f"单轮<{text}>"

        barrier = threading.Barrier(2, timeout=10)
        errors: list[BaseException] = []

        # 补丁必须在主线程一次性施加并覆盖两个 worker 全生命周期：
        # 各 worker 各自 patch 同一批类属性会在 barrier 交叠期互相
        # restore 覆盖（patch 退出恢复原值，令另一 worker 的 mock 失效），
        # 第二个 worker 会打出真实 LLM 调用 → 异常被兜底吞没 → 假失败。
        real_load = ContextManager._load_session_context_data

        def slow_load(self, session_id):
            """读旧后延迟 200ms 再写：无锁时两 worker 读旧必然都早于对方写入
            （读→写间隔被拉大），末写覆盖确定发生；有锁时后写者阻塞在行锁上，
            进入读旧前先写者已提交 → 读到对方摘要并合并。"""
            result = real_load(self, session_id)
            time.sleep(0.2)
            return result

        with mock.patch.object(
            ContextCompressionEngine, "summarize_long_text", side_effect=fake_summarize
        ), mock.patch.object(
            ContextManager, "_load_session_context_data", slow_load
        ), mock.patch(
            # Store 收敛到共享 InMemoryStore（避免触达真实 PostgresStore）
            "Django_xm.apps.context_manager.services.runtime_providers.get_store_provider",
            return_value=lambda: shared_store,
        ), mock.patch(
            "Django_xm.apps.context_manager.config.context_settings.memory_fact_enabled", False
        ), mock.patch(
            _KG_ENTRY_TARGET, return_value=True
        ):

            def _worker(user_message: str, assistant_content: str) -> None:
                from django.db import connections

                loop = asyncio.new_event_loop()
                # 关键：为每个 worker 的 loop 注册独立单线程执行器。否则
                # sync_to_async(thread_sensitive=True) 落入 asgiref 类级共享单线程
                # 执行器，两个 _write 被执行器本身串行化——锁测试沦为假通过。
                executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lock-probe")
                AsyncToSync.loop_thread_executors[loop] = executor
                try:
                    barrier.wait()
                    loop.run_until_complete(
                        core._save_cross_session_memory_sync(
                            self._LOCK_USER_ID,
                            self._LOCK_SESSION_ID,
                            user_message,
                            assistant_content,
                        )
                    )
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    AsyncToSync.loop_thread_executors.pop(loop, None)
                    with suppress(Exception):
                        # 在 worker 执行器线程内关闭其 Django 连接（确定性强于依赖 GC）
                        executor.submit(connections.close_all).result(timeout=10)
                    executor.shutdown(wait=True)
                    loop.close()
                    connections.close_all()

            threads = [
                threading.Thread(target=_worker, args=("问题A 关于路由守卫", "回答A 使用 beforeEach")),
                threading.Thread(target=_worker, args=("问题B 关于 Pinia 状态管理", "回答B 建议组合式 API")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertFalse(errors)

        # 最终累积摘要：后写者必须基于先写者已提交的摘要合并（两轮内容都保留）
        item = shared_store.get((str(self._LOCK_USER_ID), "session_contexts"), self._LOCK_SESSION_ID)
        self.assertIsNotNone(item)
        summary = str(item.value.get("summary", ""))
        self.assertIn("问题A", summary)
        self.assertIn("问题B", summary)
