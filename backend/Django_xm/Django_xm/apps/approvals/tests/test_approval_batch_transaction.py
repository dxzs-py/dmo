"""create_approvals_for_interrupts 批量创建事务测试（REL-04）。

覆盖：
- 全部成功 → 批量落库，且 PENDING 广播在事务提交后发出
  （经 transaction.on_commit 哨兵证明 commit 先于 broadcast）；
- 批内第 N 条 DB 失败 → 整批回滚：任何审批行不落库，异常向上抛出
  （走调用方既有终止/错误路径），广播不发出；
- 幂等保护保留：已有已决断（非 PENDING）审批的 interrupt 跳过，
  不重置 state 且不广播。

mock 策略：Redis 侧（broadcast_approval_pending）打桩；DB 使用真实测试库
（test_ 前缀临时库，与 test_approval_state_machine 一致）。

运行（backend/Django_xm 目录，conda env langchain_xm）：
    python manage.py test Django_xm.apps.approvals.tests.test_approval_batch_transaction

注：被测函数为 async 且经 sync_to_async 在执行线程连接上落库提交，
TestCase 的事务回滚无法覆盖，故使用 TransactionTestCase（每用例后 flush）。
"""

import asyncio
import os
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from asgiref.sync import sync_to_async
from django.db import connections, transaction
from django.test import TransactionTestCase

from Django_xm.apps.approvals.models import Approval
from Django_xm.apps.approvals.services import approval_service
from Django_xm.apps.approvals.services.approval_batch import (
    abandon_session_pending_approvals,
    cancel_session_pending_approvals,
    create_approvals_for_interrupts,
)

_AS_MODULE = "Django_xm.apps.approvals.services.approval_service"

_SOURCE = Approval.Source.DEEP_RESEARCH
_SOURCE_ID = "task-w2d-batch"
_BATCH = "batch-w2d-1"
_LR = "lr-batch-1"


async def _close_executor_thread_connections():
    """关闭 sync_to_async 执行线程的残留 DB 连接（用例收尾必须调用）。

    被测函数经 sync_to_async 在执行线程的 thread-local 连接上提交事务；该
    连接不随 asyncio.run 结束关闭，残留会导致测试库 teardown DROP 报
    ObjectInUse。与被测写入同处一个事件循环 → 同一执行线程，可正确关闭。
    """
    await sync_to_async(connections.close_all)()


def _interrupt(i: int) -> dict:
    # 批次契约：同批各行共享批次级 graph_interrupt_id / langgraph_resume_id
    # （首行 Interrupt.id，collect_batch_decisions 按其分组收集决策）
    return {
        "interrupt_id": f"int-{i}",
        "tool_name": "shell_exec",
        "tool_call_id": f"tc-{i}",
        "graph_interrupt_id": _BATCH,
        "langgraph_resume_id": _LR,
        "title": f"确认操作 {i}",
        "parameters": {"cmd": f"echo {i}"},
    }


class CreateApprovalsTransactionTests(TransactionTestCase):
    """批量创建事务边界（REL-04）：整批同生共死 + 广播在 commit 后。"""

    def setUp(self):
        self.broadcast_mock = mock.AsyncMock()
        patcher = mock.patch(f"{_AS_MODULE}.broadcast_approval_pending", self.broadcast_mock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _batch_ids(self) -> list[str]:
        return list(
            Approval.objects.filter(source=_SOURCE, source_id=_SOURCE_ID).values_list(
                "interrupt_id", flat=True
            )
        )

    def test_all_success_persists_batch_and_broadcasts_after_commit(self):
        """全成功：批量落库 + 每行一次广播，且 commit 先于 broadcast。"""
        commit_order: list[str] = []

        real_create = approval_service.create_approval_record

        def _spy_create(source, source_id, interrupt_id, approval_data, **kwargs):
            approval = real_create(source, source_id, interrupt_id, approval_data, **kwargs)
            # 注册在执行线程连接的当前事务上：仅在该事务真实 COMMIT 后触发
            transaction.on_commit(lambda: commit_order.append(f"commit:{interrupt_id}"))
            return approval

        async def _broadcast_probe(approval):
            commit_order.append(f"broadcast:{approval.interrupt_id}")

        self.broadcast_mock.side_effect = _broadcast_probe

        async def _case():
            try:
                with mock.patch(f"{_AS_MODULE}.create_approval_record", _spy_create):
                    batch_id = await create_approvals_for_interrupts(
                        [_interrupt(1), _interrupt(2), _interrupt(3)],
                        source=_SOURCE,
                        source_id=_SOURCE_ID,
                    )
                self.assertEqual(batch_id, _BATCH)
            finally:
                await _close_executor_thread_connections()

        asyncio.run(_case())

        # 批量落库：3 行全部存在，字段/extra 完整
        rows = Approval.objects.filter(source=_SOURCE, source_id=_SOURCE_ID)
        by_id = {r.interrupt_id: r for r in rows}
        self.assertEqual(set(by_id), {"int-1", "int-2", "int-3"})
        for i in (1, 2, 3):
            row = by_id[f"int-{i}"]
            self.assertEqual(row.state, Approval.State.PENDING)
            self.assertEqual(row.tool_name, "shell_exec")
            self.assertEqual(row.extra.get("tool_call_id"), f"tc-{i}")
            self.assertEqual(row.extra.get("graph_interrupt_id"), _BATCH)
            self.assertEqual(row.extra.get("langgraph_resume_id"), _LR)

        # 每行广播一次
        self.assertEqual(self.broadcast_mock.await_count, 3)

        # 事件在 commit 后发出：每行的 commit 哨兵先于对应 broadcast
        self.assertEqual(len(commit_order), 6)
        position = {event: idx for idx, event in enumerate(commit_order)}
        for i in (1, 2, 3):
            self.assertLess(
                position[f"commit:int-{i}"],
                position[f"broadcast:int-{i}"],
                f"int-{i} 的广播先于事务提交（违反事务内禁网络调用约束）",
            )

    def test_nth_item_failure_rolls_back_whole_batch(self):
        """批内第 2 条失败：整批回滚（第 1 条不残留），异常向上抛出，无广播。"""
        real_create = approval_service.create_approval_record
        create_calls = {"n": 0}

        def _boom_on_second(source, source_id, interrupt_id, approval_data, **kwargs):
            create_calls["n"] += 1
            if create_calls["n"] == 2:
                raise RuntimeError("模拟第 2 条审批创建失败（DB 抖动）")
            return real_create(source, source_id, interrupt_id, approval_data, **kwargs)

        async def _case():
            try:
                with mock.patch(f"{_AS_MODULE}.create_approval_record", _boom_on_second):
                    await create_approvals_for_interrupts(
                        [_interrupt(1), _interrupt(2), _interrupt(3)],
                        source=_SOURCE,
                        source_id=_SOURCE_ID,
                    )
            finally:
                await _close_executor_thread_connections()

        with self.assertRaises(RuntimeError):
            asyncio.run(_case())

        # 整批不落库：第 1 条已随事务回滚（无事务包裹时此处会残留 1 行）
        self.assertEqual(self._batch_ids(), [])
        self.assertEqual(
            Approval.objects.filter(extra__graph_interrupt_id=_BATCH).count(), 0
        )
        # 无任何广播发出
        self.broadcast_mock.assert_not_awaited()

    def test_idempotent_skip_keeps_existing_decided_approval(self):
        """幂等保护：已决断审批跳过（state 不被重置），仅新行落库并广播。"""
        Approval.objects.create(
            interrupt_id="int-1",
            source=_SOURCE,
            source_id=_SOURCE_ID,
            chat_session_id=None,
            tool_name="shell_exec",
            state=Approval.State.APPROVED,
            extra={"tool_call_id": "tc-1", "graph_interrupt_id": _BATCH, "langgraph_resume_id": _LR},
        )

        async def _case():
            try:
                await create_approvals_for_interrupts(
                    [_interrupt(1), _interrupt(2)],
                    source=_SOURCE,
                    source_id=_SOURCE_ID,
                )
            finally:
                await _close_executor_thread_connections()

        asyncio.run(_case())

        rows = Approval.objects.filter(source=_SOURCE, source_id=_SOURCE_ID)
        by_id = {r.interrupt_id: r for r in rows}
        self.assertEqual(set(by_id), {"int-1", "int-2"})
        # 已决断行不被重置
        self.assertEqual(by_id["int-1"].state, Approval.State.APPROVED)
        # 仅新行落库
        self.assertEqual(by_id["int-2"].state, Approval.State.PENDING)
        # 仅新行广播
        self.assertEqual(self.broadcast_mock.await_count, 1)
        self.assertEqual(self.broadcast_mock.await_args[0][0].interrupt_id, "int-2")

    def test_batch_persists_owner_user_id(self):
        """批量创建落库 Approval.user（审批归属外键，供 resume 越权校验）。"""
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(username="approval-owner-batch", password="pw123456")

        async def _case():
            try:
                await create_approvals_for_interrupts(
                    [_interrupt(1)],
                    source=_SOURCE,
                    source_id=_SOURCE_ID,
                    user_id=user.id,
                )
            finally:
                await _close_executor_thread_connections()

        asyncio.run(_case())
        row = Approval.objects.get(interrupt_id="int-1")
        self.assertEqual(row.user_id, user.id)

    def test_request_approval_async_persists_owner_user_id(self):
        """单条创建（chat loop 链路）落库 Approval.user。"""
        from django.contrib.auth import get_user_model

        from Django_xm.apps.approvals.services.approval_service import request_approval_async

        user = get_user_model().objects.create_user(username="approval-owner-single", password="pw123456")
        approval_data = {
            "session_id": "sess-owner-single",
            "tool_name": "shell_exec",
            "tool_call_id": "int-single",
            "graph_interrupt_id": "batch-single",
            "langgraph_resume_id": "lr-single",
            "parameters": {"command": "ollama list"},
        }

        async def _case():
            try:
                await request_approval_async(
                    "chat",
                    "sess-owner-single",
                    "int-single",
                    approval_data,
                    user_id=user.id,
                )
            finally:
                await _close_executor_thread_connections()

        asyncio.run(_case())
        row = Approval.objects.get(interrupt_id="int-single")
        self.assertEqual(row.user_id, user.id)

    def test_abandon_excludes_subagent_approvals_by_default(self):
        """父会话正常收尾不终态化子代理审批；显式 include 才一并收编。"""
        Approval.objects.create(
            interrupt_id="int-main-pending",
            source=Approval.Source.CHAT,
            source_id="sess-abandon",
            tool_name="shell_exec",
            extra={"graph_interrupt_id": "g-main"},
        )
        Approval.objects.create(
            interrupt_id="int-sub-pending",
            source=Approval.Source.CHAT,
            source_id="sess-abandon",
            tool_name="shell_exec",
            extra={"graph_interrupt_id": "g-sub", "subagent_thread_id": "subagent_x"},
        )
        with mock.patch(f"{_AS_MODULE}.timeout_approval") as timeout_mock:
            count = abandon_session_pending_approvals(Approval.Source.CHAT, "sess-abandon")
            self.assertEqual(count, 1)
            timeout_mock.assert_called_once_with("int-main-pending", dispatch_resume=False)

            timeout_mock.reset_mock()
            count_all = abandon_session_pending_approvals(
                Approval.Source.CHAT,
                "sess-abandon",
                include_subagent_approvals=True,
            )
            self.assertEqual(count_all, 2)
            self.assertEqual(
                {c.args[0] for c in timeout_mock.call_args_list},
                {"int-main-pending", "int-sub-pending"},
            )

    def test_cancel_session_collects_pending_and_waiting_with_subagent_filter(self):
        """取消收尾：PENDING + WAITING 均纳入，默认排除子代理审批。"""
        Approval.objects.create(
            interrupt_id="int-cancel-pending",
            source=Approval.Source.CHAT,
            source_id="sess-cancel",
            tool_name="shell_exec",
            state=Approval.State.PENDING,
            extra={"graph_interrupt_id": "g-c1"},
        )
        Approval.objects.create(
            interrupt_id="int-cancel-waiting",
            source=Approval.Source.CHAT,
            source_id="sess-cancel",
            tool_name="shell_exec",
            state=Approval.State.WAITING,
            extra={"graph_interrupt_id": "g-c2"},
        )
        Approval.objects.create(
            interrupt_id="int-cancel-sub",
            source=Approval.Source.CHAT,
            source_id="sess-cancel",
            tool_name="shell_exec",
            state=Approval.State.PENDING,
            extra={"graph_interrupt_id": "g-c3", "subagent_thread_id": "subagent_x"},
        )
        with mock.patch(f"{_AS_MODULE}.cancel_approval", return_value=True) as cancel_mock:
            count = cancel_session_pending_approvals(Approval.Source.CHAT, "sess-cancel")
            self.assertEqual(count, 2)
            self.assertEqual(
                {c.args[0] for c in cancel_mock.call_args_list},
                {"int-cancel-pending", "int-cancel-waiting"},
            )

            cancel_mock.reset_mock()
            count_all = cancel_session_pending_approvals(
                Approval.Source.CHAT,
                "sess-cancel",
                include_subagent_approvals=True,
            )
            self.assertEqual(count_all, 3)
            self.assertEqual(
                {c.args[0] for c in cancel_mock.call_args_list},
                {"int-cancel-pending", "int-cancel-waiting", "int-cancel-sub"},
            )
