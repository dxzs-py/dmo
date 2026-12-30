"""审批状态机单元测试。

覆盖 Django_xm.apps.approvals.services.approval_service 的状态机与查询链路：
- resume_approval：pending 单条（无批次）直达 processing 的批准/拒绝/confirm_with_input
  路径、批次场景非最后确认者落 waiting、终态与 processing 的幂等返回、锁与广播副作用
- complete_approval：从 processing / pending 完成落库（resolved_at、临时字段清理、
  extra 合并）、批次锁释放、同批次终态化委托、记录不存在静默跳过、重复完成幂等
- timeout_approval：dispatch_resume=True / False 双分支（状态落库、恢复路由调用与否）、
  非 pending 幂等、锁占用跳过
- build_approval_extra：路由 ID setdefault、tool_config / model_config 默认值

mock 策略（与 test_approval_batch_resume.py 一致）：
- 模块级 patch _acquire_lock_with_retry / _acquire_lock / release_lock /
  persist_and_broadcast / publish_tool_call_timeout_event /
  publish_tool_call_rejected_event，隔离 Redis 与广播副作用
- timeout 的恢复路由 gateway.route_timeout 与 complete 的批次终态化
  approval_lifecycle.service.complete_batch 均为函数内延迟导入，
  patch 其源模块单例属性即可拦截

运行（backend/Django_xm 目录，conda env langchain_xm）：
    python manage.py test Django_xm.apps.approvals.tests.test_approval_state_machine --settings=Django_xm.settings.test

注：test settings 直接继承 base.py 的 PostgreSQL 配置（docker 容器 postgres_db），
Django 自动创建 test_ 前缀临时库；ai_engine 迁移中的 PG 专属 SQL 可正常执行。
"""

import os
from typing import Any
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from django.test import TestCase

from Django_xm.apps.approvals.models import Approval
from Django_xm.apps.approvals.services import approval_gateway, approval_lifecycle, approval_service
from Django_xm.apps.approvals.services.approval_service import (
    build_approval_extra,
    cancel_approval,
    complete_approval,
    resume_approval,
    timeout_approval,
)
from Django_xm.apps.approvals.views import _build_idempotent_data
from Django_xm.common.constants import TIMEOUT_DECISION


def _make_approval(
    interrupt_id: str,
    state: str = Approval.State.PENDING,
    graph_interrupt_id: str | None = None,
    action: str = Approval.ACTION_CONFIRM,
    source_id: str = "session-1",
    chat_session_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Approval:
    """构造一条审批记录（默认 pending / confirm / chat 来源）。"""
    merged_extra: dict[str, Any] = dict(extra or {})
    if graph_interrupt_id is not None:
        merged_extra.setdefault("graph_interrupt_id", graph_interrupt_id)
    return Approval.objects.create(
        interrupt_id=interrupt_id,
        source="chat",
        source_id=source_id,
        chat_session_id=chat_session_id if chat_session_id is not None else f"cs-{source_id}",
        tool_name="shell_exec",
        state=state,
        action=action,
        extra=merged_extra,
    )


class ResumeApprovalStateMachineTests(TestCase):
    """resume_approval 状态机：单条直达 / 拒绝 / 带输入确认 / 批次 waiting / 幂等。"""

    def setUp(self) -> None:
        patchers = [
            mock.patch.object(approval_service, "_acquire_lock_with_retry", return_value=True),
            mock.patch.object(approval_service, "release_lock"),
            mock.patch.object(approval_service, "persist_and_broadcast"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.acquire_retry_mock = approval_service._acquire_lock_with_retry
        self.release_lock_mock = approval_service.release_lock
        self.pab_mock = approval_service.persist_and_broadcast

    def test_resume_not_found_returns_idempotent_not_found(self) -> None:
        """审批不存在：返回 not_found=True 的幂等结构，不触碰锁与广播。"""
        result = resume_approval("missing_call", approved=True)

        self.assertIsNone(result["approval"])
        self.assertIsNone(result["resume_value"])
        self.assertIsNone(result["stream_generator"])
        self.assertTrue(result["idempotent"])
        self.assertTrue(result["not_found"])
        self.acquire_retry_mock.assert_not_called()
        self.pab_mock.assert_not_called()

    def test_resume_pending_single_approval_approved_goes_processing(self) -> None:
        """单条无批次：批准后直达 processing，落库 resume_value 并广播。"""
        approval = _make_approval("call_single_ok")

        result = resume_approval("call_single_ok", approved=True)

        # 返回结构：不含 "state" 键（调用方据此触发恢复流程）
        self.assertNotIn("state", result)
        self.assertNotIn("idempotent", result)
        self.assertEqual(result["approval"].interrupt_id, "call_single_ok")
        self.assertIs(result["resume_value"], True)
        self.assertIsNone(result["stream_generator"])

        # 落库：状态 processing，extra 记录恢复值与决策
        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.PROCESSING)
        self.assertIs(approval.extra["_resume_value"], True)
        self.assertIs(approval.extra["_approved"], True)

        # 副作用：广播 processing；无批次时锁 key 为 interrupt_id 本身
        self.pab_mock.assert_called_once_with(approval, Approval.State.PROCESSING)
        self.release_lock_mock.assert_called_once_with("call_single_ok")

    def test_resume_pending_single_approval_rejected_still_processing(self) -> None:
        """单条拒绝路径：resume_value=False，仍进入 processing（终态 rejected 由执行器 complete）。"""
        approval = _make_approval("call_single_reject")

        result = resume_approval("call_single_reject", approved=False)

        self.assertIs(result["resume_value"], False)
        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.PROCESSING)
        self.assertIs(approval.extra["_resume_value"], False)
        self.assertIs(approval.extra["_approved"], False)
        self.pab_mock.assert_called_once_with(approval, Approval.State.PROCESSING)

    def test_resume_confirm_with_input_uses_user_input_as_resume_value(self) -> None:
        """confirm_with_input 动作：resume_value 取 user_input（缺省为空串）并落库。"""
        approval = _make_approval("call_input", action=Approval.ACTION_CONFIRM_WITH_INPUT)

        result = resume_approval("call_input", approved=True, user_input="目标目录=/data")

        self.assertEqual(result["resume_value"], "目标目录=/data")
        approval.refresh_from_db()
        self.assertEqual(approval.user_input, "目标目录=/data")
        self.assertEqual(approval.extra["_resume_value"], "目标目录=/data")

        # 缺省 user_input → 空串
        _make_approval("call_input_empty", action=Approval.ACTION_CONFIRM_WITH_INPUT)
        result2 = resume_approval("call_input_empty", approved=True)
        self.assertEqual(result2["resume_value"], "")

    def test_resume_batch_rejected_non_last_lands_waiting(self) -> None:
        """批次角度（既有 batch_resume 测试未覆盖）：先拒绝的确认者落 waiting，
        最后确认者（批准）触发恢复；批次锁 key 为 graph_interrupt_id。"""
        gid = "gid-reject-batch"
        _make_approval("call_r0", graph_interrupt_id=gid)
        _make_approval("call_r1", graph_interrupt_id=gid)

        result_reject = resume_approval("call_r0", approved=False)
        self.assertEqual(result_reject["state"], Approval.State.WAITING)
        self.assertIs(result_reject["resume_value"], False)
        self.assertEqual(
            Approval.objects.get(interrupt_id="call_r0").state, Approval.State.WAITING
        )

        result_last = resume_approval("call_r1", approved=True)
        self.assertNotIn("state", result_last)
        self.assertIs(result_last["resume_value"], True)
        self.assertEqual(
            Approval.objects.get(interrupt_id="call_r1").state, Approval.State.PROCESSING
        )
        # 先决断者保持 waiting，等待批次恢复后统一消费
        self.assertEqual(
            Approval.objects.get(interrupt_id="call_r0").state, Approval.State.WAITING
        )

        # 批次级锁：两次确认均以 graph_interrupt_id 为锁 key
        self.assertEqual(
            [c.args[0] for c in self.release_lock_mock.call_args_list], [gid, gid]
        )

    def test_resume_on_terminal_state_returns_idempotent(self) -> None:
        """终态后重复 resume：幂等返回，不改库、不加锁、不广播。"""
        for terminal in (Approval.State.APPROVED, Approval.State.REJECTED, Approval.State.TIMEOUT):
            with self.subTest(terminal=terminal):
                approval = _make_approval(f"call_term_{terminal}", state=terminal)

                result = resume_approval(f"call_term_{terminal}", approved=True)

                self.assertTrue(result["idempotent"])
                self.assertIsNone(result["resume_value"])
                self.assertNotIn("state", result)
                self.assertNotIn("not_found", result)
                self.assertEqual(result["approval"].pk, approval.pk)
                approval.refresh_from_db()
                self.assertEqual(approval.state, terminal)
                self.acquire_retry_mock.assert_not_called()
                self.pab_mock.assert_not_called()

    def test_resume_on_timeout_terminal_logs_confirmation_dropped_warning(self) -> None:
        """超时终态后到达的确认：幂等丢弃并记 warning 明示（N-1 组合项③）。"""
        _make_approval("call_term_timeout_w", state=Approval.State.TIMEOUT)

        with self.assertLogs(
            "Django_xm.apps.approvals.services.approval_service", level="WARNING"
        ) as logs:
            result = resume_approval("call_term_timeout_w", approved=True)

        self.assertTrue(result["idempotent"])
        self.assertIsNone(result["resume_value"])
        self.assertTrue(
            any("此次确认未生效" in msg for msg in logs.output),
            f"超时后确认被丢弃应记 warning，实际日志: {logs.output}",
        )

    def test_resume_on_processing_returns_idempotent_with_state(self) -> None:
        """processing 中重复 resume：幂等返回并携带 state=processing，不进入锁竞争。"""
        approval = _make_approval("call_processing", state=Approval.State.PROCESSING)

        result = resume_approval("call_processing", approved=True)

        self.assertTrue(result["idempotent"])
        self.assertEqual(result["state"], Approval.State.PROCESSING)
        self.assertIsNone(result["resume_value"])
        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.PROCESSING)
        self.acquire_retry_mock.assert_not_called()
        self.pab_mock.assert_not_called()


class CompleteApprovalTests(TestCase):
    """complete_approval：终态落库、临时字段清理、批次委托与幂等。"""

    def setUp(self) -> None:
        patchers = [
            mock.patch.object(approval_service, "release_lock"),
            mock.patch.object(approval_service, "persist_and_broadcast"),
            mock.patch.object(approval_service, "publish_tool_call_rejected_event"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.release_lock_mock = approval_service.release_lock
        self.pab_mock = approval_service.persist_and_broadcast
        self.publish_rejected_mock = approval_service.publish_tool_call_rejected_event

    def test_complete_from_processing_lands_terminal_and_cleans_temp_keys(self) -> None:
        """从 processing 完成：状态/resolved_at 落库，临时键清理，extra 合并，批次锁释放。"""
        approval = Approval.objects.create(
            interrupt_id="call_c1",
            source="chat",
            source_id="session-c",
            chat_session_id="cs-session-c",
            tool_name="shell_exec",
            state=Approval.State.PROCESSING,
            action=Approval.ACTION_CONFIRM,
            extra={
                "graph_interrupt_id": "gid-c",
                "_resume_value": True,
                "_approved": True,
                "_timeout": False,
                "message_id": "m-1",
            },
        )

        with mock.patch(
            "Django_xm.apps.approvals.services.approval_lifecycle.service.complete_batch"
        ) as complete_batch_mock:
            complete_approval("call_c1", Approval.State.APPROVED, extra={"result": "ok"})

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.APPROVED)
        self.assertIsNotNone(approval.resolved_at)
        # 临时键清理，业务字段保留，extra 参数合并
        extra = approval.extra
        for temp_key in ("_resume_value", "_approved", "_timeout"):
            self.assertNotIn(temp_key, extra)
        self.assertEqual(extra["graph_interrupt_id"], "gid-c")
        self.assertEqual(extra["message_id"], "m-1")
        self.assertEqual(extra["result"], "ok")

        self.pab_mock.assert_called_once_with(approval, Approval.State.APPROVED, {"result": "ok"})
        # 非拒绝终态不发布 TOOL_CALL_REJECTED
        self.publish_rejected_mock.assert_not_called()
        # 锁 key 与 resume 对称：批次维度优先
        self.release_lock_mock.assert_called_once_with("gid-c")
        # 同批次 waiting 兄弟终态化委托（graph_interrupt_id, interrupt_id, state）
        complete_batch_mock.assert_called_once_with("gid-c", "call_c1", Approval.State.APPROVED)

    def test_complete_from_pending_without_batch(self) -> None:
        """从 pending 直接完成（无批次）：同样落终态，锁 key 回退为 interrupt_id。"""
        approval = _make_approval("call_c2")

        with mock.patch(
            "Django_xm.apps.approvals.services.approval_lifecycle.service.complete_batch"
        ) as complete_batch_mock:
            complete_approval("call_c2", Approval.State.REJECTED)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.REJECTED)
        self.assertIsNotNone(approval.resolved_at)
        self.pab_mock.assert_called_once_with(approval, Approval.State.REJECTED, None)
        # 拒绝终态发布 TOOL_CALL_REJECTED 工具事件（与 timeout 对称）
        self.publish_rejected_mock.assert_called_once_with(approval)
        self.release_lock_mock.assert_called_once_with("call_c2")
        complete_batch_mock.assert_called_once_with("", "call_c2", Approval.State.REJECTED)

    def test_complete_missing_record_is_silent_noop(self) -> None:
        """记录不存在：静默返回，无任何副作用。"""
        self.assertIsNone(complete_approval("ghost_call", Approval.State.APPROVED))
        self.pab_mock.assert_not_called()
        self.release_lock_mock.assert_not_called()

    def test_complete_twice_keeps_terminal_state(self) -> None:
        """重复完成：幂等，状态保持终态不回退。"""
        approval = _make_approval("call_c3", state=Approval.State.PROCESSING)

        with mock.patch("Django_xm.apps.approvals.services.approval_lifecycle.service.complete_batch"):
            complete_approval("call_c3", Approval.State.APPROVED)
            complete_approval("call_c3", Approval.State.APPROVED)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.APPROVED)


class TimeoutApprovalTests(TestCase):
    """timeout_approval：dispatch_resume 双分支与幂等语义。

    注意：timeout_approval 使用 _acquire_lock（单次 SETNX）而非
    _acquire_lock_with_retry，mock 点与 resume 不同。
    """

    def setUp(self) -> None:
        patchers = [
            mock.patch.object(approval_service, "_acquire_lock", return_value=True),
            mock.patch.object(approval_service, "release_lock"),
            mock.patch.object(approval_service, "persist_and_broadcast"),
            mock.patch.object(approval_service, "publish_tool_call_timeout_event"),
            mock.patch(
                "Django_xm.apps.approvals.services.approval_gateway.gateway.route_timeout"
            ),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.acquire_lock_mock = approval_service._acquire_lock
        self.release_lock_mock = approval_service.release_lock
        self.pab_mock = approval_service.persist_and_broadcast
        self.publish_timeout_mock = approval_service.publish_tool_call_timeout_event
        self.route_timeout_mock = approval_gateway.gateway.route_timeout

    def test_timeout_dispatch_true_persists_and_routes_resume(self) -> None:
        """dispatch_resume=True：落库 TIMEOUT，两次广播，发布超时工具事件并路由恢复。"""
        approval = _make_approval("call_t1", graph_interrupt_id="gid-t")

        timeout_approval("call_t1", dispatch_resume=True)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.TIMEOUT)
        self.assertEqual(approval.extra["_resume_value"], TIMEOUT_DECISION)
        self.assertIs(approval.extra["_approved"], False)
        self.assertIs(approval.extra["_timeout"], True)

        # 中间态 PROCESSING（suppress_tool_event）→ 终态 TIMEOUT（extra={"timeout": True}）
        calls = self.pab_mock.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], mock.call(approval, Approval.State.PROCESSING, suppress_tool_event=True))
        self.assertEqual(calls[1], mock.call(approval, Approval.State.TIMEOUT, extra={"timeout": True}))

        self.publish_timeout_mock.assert_called_once_with(approval)
        self.route_timeout_mock.assert_called_once_with(approval, resume_value=TIMEOUT_DECISION)

    def test_timeout_dispatch_false_skips_resume_routing(self) -> None:
        """dispatch_resume=False：仅终态化，不触发恢复分发（供自愈/批次判定内部调用）。"""
        approval = _make_approval("call_t2", graph_interrupt_id="gid-t2")

        timeout_approval("call_t2", dispatch_resume=False)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.TIMEOUT)
        self.assertEqual(approval.extra["_resume_value"], TIMEOUT_DECISION)
        self.publish_timeout_mock.assert_called_once_with(approval)
        self.route_timeout_mock.assert_not_called()

    def test_timeout_non_pending_state_is_noop(self) -> None:
        """非 pending 状态：直接返回，不改库、不加锁、不广播、不路由。"""
        approval = _make_approval("call_t3", state=Approval.State.PROCESSING)

        timeout_approval("call_t3", dispatch_resume=True)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.PROCESSING)
        self.acquire_lock_mock.assert_not_called()
        self.pab_mock.assert_not_called()
        self.route_timeout_mock.assert_not_called()

    def test_timeout_missing_record_is_noop(self) -> None:
        """记录不存在：静默返回。"""
        timeout_approval("ghost_timeout", dispatch_resume=True)
        self.pab_mock.assert_not_called()
        self.route_timeout_mock.assert_not_called()

    def test_timeout_lock_unavailable_skips_processing(self) -> None:
        """锁被占用（并发）：跳过超时处理，状态保持 pending。"""
        approval = _make_approval("call_t4")

        with mock.patch.object(approval_service, "_acquire_lock", return_value=False):
            timeout_approval("call_t4", dispatch_resume=True)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.PENDING)
        self.pab_mock.assert_not_called()
        self.route_timeout_mock.assert_not_called()

    def test_timeout_success_releases_batch_lock(self) -> None:
        """超时成功路径必须释放批次锁（N-1：与 resume/complete 对称，防 300s TTL 泄漏）。"""
        approval = _make_approval("call_t5", graph_interrupt_id="gid-t5")

        timeout_approval("call_t5", dispatch_resume=True)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.TIMEOUT)
        self.release_lock_mock.assert_called_once_with("gid-t5")

    def test_timeout_dispatch_false_releases_batch_lock(self) -> None:
        """自愈早退路径（dispatch_resume=False）同样必须释放批次锁。"""
        approval = _make_approval("call_t6", graph_interrupt_id="gid-t6")

        timeout_approval("call_t6", dispatch_resume=False)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.TIMEOUT)
        self.release_lock_mock.assert_called_once_with("gid-t6")
        self.route_timeout_mock.assert_not_called()


class _FakeRedis:
    """进程内最小 Redis 模拟：仅实现审批锁依赖的 SET NX EX / DEL 语义。

    用于锁生命周期测试：不 mock _acquire_lock/release_lock 本身，
    保留真实加锁/释放路径，验证"超时处理完成后锁确实可被再次获取"。
    """

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


class TimeoutApprovalLockLifecycleTests(TestCase):
    """timeout_approval 锁生命周期（N-1 回归保护）：真实 acquire/release 语义。

    与 TimeoutApprovalTests 的差异：此处不 mock _acquire_lock / release_lock，
    仅将 get_redis_client 替换为进程内 _FakeRedis，断言"锁获取 → 超时处理 →
    锁可再次获取"全链路；广播/路由副作用仍 mock 隔离。
    """

    def setUp(self) -> None:
        self.fake_redis = _FakeRedis()
        patchers = [
            mock.patch.object(approval_service, "get_redis_client", return_value=self.fake_redis),
            mock.patch.object(approval_service, "persist_and_broadcast"),
            mock.patch.object(approval_service, "publish_tool_call_timeout_event"),
            mock.patch(
                "Django_xm.apps.approvals.services.approval_gateway.gateway.route_timeout"
            ),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def test_timeout_success_releases_lock_for_subsequent_acquisition(self) -> None:
        """超时成功处理后批次锁必须可被再次获取（修复前：锁残留 300s TTL）。

        N-1 证据：同批次多审批超时时，cleanup beat / 执行器自愈 / 用户对
        兄弟审批的确认均被残留锁阻塞至 TTL 到期。本测试在修复前失败
        （第二次 _acquire_lock 返回 False），修复后通过。
        """
        approval = _make_approval("call_tl1", graph_interrupt_id="gid-tl1")

        timeout_approval("call_tl1", dispatch_resume=True)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.TIMEOUT)
        self.assertTrue(
            approval_service._acquire_lock("gid-tl1"),
            "超时成功路径未释放批次锁，后续获取被阻塞（N-1 锁泄漏）",
        )

    def test_timeout_dispatch_false_releases_lock_for_subsequent_acquisition(self) -> None:
        """自愈早退路径（dispatch_resume=False）处理后锁同样可再次获取。"""
        approval = _make_approval("call_tl2", graph_interrupt_id="gid-tl2")

        timeout_approval("call_tl2", dispatch_resume=False)

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.TIMEOUT)
        self.assertTrue(
            approval_service._acquire_lock("gid-tl2"),
            "dispatch_resume=False 早退路径未释放批次锁（N-1 锁泄漏）",
        )

    def test_timeout_internal_error_still_releases_lock(self) -> None:
        """处理中途异常：锁必须仍被释放（try/finally 保护，不残留至 TTL）。"""
        _ = _make_approval("call_tl3", graph_interrupt_id="gid-tl3")

        with mock.patch.object(
            approval_service, "persist_and_broadcast", side_effect=RuntimeError("boom")
        ):
            timeout_approval("call_tl3", dispatch_resume=True)  # 异常被内部吞掉（既有语义）

        self.assertTrue(
            approval_service._acquire_lock("gid-tl3"),
            "异常路径未释放批次锁",
        )


class TimeoutIdempotentDataTests(TestCase):
    """超时终态的幂等响应携带明示 message（N-1 组合项③：告知前端确认未生效）。"""

    def test_build_idempotent_data_for_timeout_carries_notice_message(self) -> None:
        _make_approval("call_t_idem1", state=Approval.State.TIMEOUT)

        data = _build_idempotent_data("call_t_idem1")

        self.assertEqual(data["state"], "timeout")
        self.assertIn("审批已超时", data["message"])
        self.assertIn("此次确认未生效", data["message"])

    def test_build_idempotent_data_other_states_have_no_timeout_message(self) -> None:
        """非超时终态不携带该 message（不影响既有 waiting/其他幂等响应契约）。"""
        _make_approval("call_t_idem2", state=Approval.State.APPROVED)

        data = _build_idempotent_data("call_t_idem2")

        self.assertEqual(data["state"], "approved")
        self.assertNotIn("message", data)


class BuildApprovalExtraTests(TestCase):
    """build_approval_extra：路由 ID 与配置默认值构造。"""

    def test_builds_routing_ids_and_config_defaults(self) -> None:
        """路由 ID 写入 extra；tool_config / model_config 取 data 值并带默认。"""
        data = {
            "use_tools": False,
            "provider_id": "prov-1",
            "model_name": "model-x",
            "tool_tier": "pro",
        }

        extra = build_approval_extra(
            data,
            tool_call_id="tc-1",
            graph_interrupt_id="gid-1",
            langgraph_resume_id="lr-1",
            message_id="msg-1",
        )

        self.assertEqual(extra["tool_call_id"], "tc-1")
        self.assertEqual(extra["graph_interrupt_id"], "gid-1")
        self.assertEqual(extra["langgraph_resume_id"], "lr-1")
        self.assertEqual(extra["message_id"], "msg-1")

        tool_config = extra["tool_config"]
        self.assertIs(tool_config["use_tools"], False)
        self.assertIs(tool_config["use_web_search"], False)
        self.assertIs(tool_config["use_mcp"], False)
        self.assertEqual(tool_config["tool_tier"], "pro")
        self.assertEqual(tool_config["selected_knowledge_bases"], [])

        model_config = extra["model_config"]
        self.assertEqual(model_config["provider_id"], "prov-1")
        self.assertEqual(model_config["model_name"], "model-x")
        self.assertIs(model_config["use_deep_thinking"], False)

    def test_base_extra_values_are_preserved_not_overwritten(self) -> None:
        """base_extra 已有的路由 ID / tool_config 不被覆盖（setdefault 语义）。"""
        base = {
            "message_id": "existing-msg",
            "risk_level": "high",
            "tool_config": {"custom": True},
        }

        extra = build_approval_extra(
            {"message_id": "new-msg"},
            tool_call_id="tc-2",
            message_id="new-msg",
            base_extra=base,
        )

        self.assertEqual(extra["message_id"], "existing-msg")
        self.assertEqual(extra["tool_config"], {"custom": True})
        self.assertEqual(extra["risk_level"], "high")
        self.assertEqual(extra["tool_call_id"], "tc-2")
        # 浅拷贝：修改返回值不影响调用方传入的 base_extra
        self.assertIsNot(extra, base)

    def test_empty_inputs_produce_only_config_defaults(self) -> None:
        """全部可选参数为空：extra 仅含 tool_config / model_config 默认值。

        审批恢复需重建原工具集：data 为空（如 research 链传 None）时
        use_tools 保持 True，只有显式 False 才关闭。
        """
        extra = build_approval_extra({})

        self.assertEqual(set(extra.keys()), {"tool_config", "model_config"})
        self.assertIs(extra["tool_config"]["use_tools"], True)
        self.assertEqual(extra["tool_config"]["tool_tier"], "standard")
        self.assertIsNone(extra["model_config"]["provider_id"])

        # 显式关闭仍生效（与空 data 的默认行为区分）
        explicit_off = build_approval_extra({"use_tools": False})
        self.assertIs(explicit_off["tool_config"]["use_tools"], False)

        # research 链真实调用传 data=None：不得崩溃，且保持启用（恢复需重建工具集）
        from_none = build_approval_extra(None)
        self.assertIs(from_none["tool_config"]["use_tools"], True)
        self.assertIsNone(extra["model_config"]["temperature"])


class FinalizeOneTerminalToolEventTests(TestCase):
    """_finalize_one：拒绝/超时终态额外发布对应工具终态事件（与审批事件分离）。

    友好回归：统一重构后 chat 不再由 ToolMessage 路径判定拒绝/超时终态，
    终态工具事件的唯一出口回到审批链路，故落地本测试锁定该契约。
    """

    def setUp(self) -> None:
        patchers = [
            mock.patch.object(approval_lifecycle, "persist_and_broadcast"),
            mock.patch.object(approval_lifecycle, "publish_tool_call_timeout_event"),
            mock.patch.object(approval_lifecycle, "publish_tool_call_rejected_event"),
            mock.patch.object(approval_lifecycle, "release_lock"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.publish_timeout_mock = approval_lifecycle.publish_tool_call_timeout_event
        self.publish_rejected_mock = approval_lifecycle.publish_tool_call_rejected_event

    def test_rejected_finalize_publishes_rejected_event(self) -> None:
        approval = _make_approval("call_f1", graph_interrupt_id="gid-f")
        approval_lifecycle.service._finalize_one(approval, Approval.State.REJECTED)
        self.publish_rejected_mock.assert_called_once_with(approval)
        self.publish_timeout_mock.assert_not_called()

    def test_timeout_finalize_publishes_timeout_event(self) -> None:
        approval = _make_approval("call_f2", graph_interrupt_id="gid-f2")
        approval_lifecycle.service._finalize_one(approval, Approval.State.TIMEOUT)
        self.publish_timeout_mock.assert_called_once_with(approval)
        self.publish_rejected_mock.assert_not_called()

    def test_cancelled_finalize_publishes_cancelled_event(self) -> None:
        approval = _make_approval("call_f4", graph_interrupt_id="gid-f4")
        with mock.patch.object(approval_lifecycle, "publish_tool_call_cancelled_event") as cancel_mock:
            approval_lifecycle.service._finalize_one(approval, Approval.State.CANCELLED)
        cancel_mock.assert_called_once_with(approval)
        self.publish_timeout_mock.assert_not_called()
        self.publish_rejected_mock.assert_not_called()

    def test_approved_finalize_publishes_no_tool_event(self) -> None:
        approval = _make_approval("call_f3", graph_interrupt_id="gid-f3")
        approval_lifecycle.service._finalize_one(approval, Approval.State.APPROVED)
        self.publish_timeout_mock.assert_not_called()
        self.publish_rejected_mock.assert_not_called()


class CancelApprovalTests(TestCase):
    """cancel_approval：用户取消会话/任务时未决审批落 CANCELLED（非 TIMEOUT）。"""

    def setUp(self) -> None:
        patchers = [
            mock.patch.object(approval_service, "_acquire_lock", return_value=True),
            mock.patch.object(approval_service, "release_lock"),
            mock.patch.object(approval_service, "persist_and_broadcast"),
            mock.patch.object(approval_service, "publish_tool_call_cancelled_event"),
            mock.patch.object(approval_service, "publish_tool_call_timeout_event"),
            mock.patch.object(approval_service, "sync_approval_state_to_research_task"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.persist_mock = approval_service.persist_and_broadcast
        self.publish_cancel_mock = approval_service.publish_tool_call_cancelled_event
        self.publish_timeout_mock = approval_service.publish_tool_call_timeout_event
        self.release_lock_mock = approval_service.release_lock

    def test_pending_cancelled_with_cancel_events_and_no_timeout(self) -> None:
        approval = _make_approval("call_c1", graph_interrupt_id="gid-c1")
        self.assertTrue(cancel_approval("call_c1"))

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.CANCELLED)
        self.assertIsNotNone(approval.resolved_at)
        self.persist_mock.assert_called_once_with(
            approval, Approval.State.CANCELLED, extra={"cancelled": True}
        )
        self.publish_cancel_mock.assert_called_once_with(approval)
        self.publish_timeout_mock.assert_not_called()
        self.release_lock_mock.assert_called_once_with("gid-c1")

    def test_waiting_cancelled_and_temp_keys_cleaned(self) -> None:
        approval = _make_approval(
            "call_c2",
            state=Approval.State.WAITING,
            extra={"graph_interrupt_id": "gid-c2", "_approved": True, "_resume_value": True},
        )
        self.assertTrue(cancel_approval("call_c2"))

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.CANCELLED)
        self.assertNotIn("_approved", approval.extra)
        self.assertNotIn("_resume_value", approval.extra)

    def test_non_pending_is_idempotent_skipped(self) -> None:
        approval = _make_approval("call_c3", state=Approval.State.APPROVED)
        self.assertFalse(cancel_approval("call_c3"))

        approval.refresh_from_db()
        self.assertEqual(approval.state, Approval.State.APPROVED)
        self.persist_mock.assert_not_called()
        self.publish_cancel_mock.assert_not_called()
