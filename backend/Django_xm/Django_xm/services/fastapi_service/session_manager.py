"""会话调度管理器（SessionManager）。

职责：
- 会话注册与生命周期管控（{thread_id: SessionExecutor}）
- Redis Pub/Sub 信令订阅与路由（start / approval / stop）
- 启动/周期扫描恢复未完成任务（running / awaiting_approval 恢复；
  pending 超时全新启动补偿——B5 start 信令自愈）
- 并发限流、优雅停机
"""

import asyncio
import json
import logging

from asgiref.sync import sync_to_async

from Django_xm.common.signal_bus import (
    SESSION_TYPE_CHAT,
    SIGNAL_APPROVAL,
    SIGNAL_NOTIFY,
    SIGNAL_PREFIX,
    SIGNAL_START,
    SIGNAL_STOP,
    get_signal_redis_url,
)
from Django_xm.services.fastapi_service.session_executor import SessionExecutor

logger = logging.getLogger(__name__)

# 信令订阅模式（Redis PSUBSCRIBE）：只订阅已知信令 kind，
# 避免误收 agent:result:* 等非信令频道（研究结果/失败结果频道，供聊天订阅，
# 不属于跨进程信令，收到会导致 "未知信令类型: kind=result" 告警）
SIGNAL_PATTERNS = [
    f"{SIGNAL_PREFIX}:{kind}:*"
    for kind in (SIGNAL_START, SIGNAL_APPROVAL, SIGNAL_STOP, SIGNAL_NOTIFY)
]

# 默认最大并发会话数
DEFAULT_MAX_CONCURRENCY = 20

# 订阅断线重连退避参数（REL-03）：初始 1s 指数翻倍，上限 30s
SUBSCRIPTION_RECONNECT_INITIAL_DELAY = 1.0
SUBSCRIPTION_RECONNECT_MAX_DELAY = 30.0

# PENDING 超时补偿阈值（分钟，B5 start 信令自愈）。
# start 信令为 Redis Pub/Sub fire-and-forget（signal_bus.publish_signal 发布异常
# 仅记日志、订阅窗口丢失、满载丢弃、并发满被拒后无重发），丢失时任务永久 PENDING。
# PENDING 超过该阈值即视为信令丢失，补偿性全新启动。刻意小于 check_stale_tasks
# 的 60min——口径差异：此处动作是"补启动"而非"判失败"，start 信令飞行窗口为
# 毫秒级（任务创建时内联发布），且 start_session 幂等（_sessions 查重）保证
# 补偿与迟到信令不会双启动。
PENDING_START_TIMEOUT_MINUTES = 5

# 周期自愈扫描间隔（秒）：recover_unfinished 原仅服务启动/信令重连时触发，
# 订阅保持期间丢失的 start 信令无补偿入口，需周期性扫描兜底。
RECOVERY_SWEEP_INTERVAL_SECONDS = 60

# 挂起会话最大存活时长（秒，B6 挂起 watchdog）：业务等待挂起（等待子代理
# fan-in）保留会话槽 + checkpointer；子代理挂死/服务重启回调丢失时父会话
# 无限占槽（并发槽耗尽风险）。挂起超过该时长 → 超时终态化（任务失败态 +
# 广播 + 释放 checkpointer + 移除槽位 + 注销 awaiter）。
SUSPENDED_SESSION_MAX_LIFETIME_SECONDS = 7200


class SessionManager:
    """统一会话调度管理器（FastAPI 执行服务进程内单例，chat/research 共用）。"""

    def __init__(self, max_concurrency: int = DEFAULT_MAX_CONCURRENCY):
        self.max_concurrency = max_concurrency
        self._sessions: dict[str, SessionExecutor] = {}
        self._redis = None
        self._pubsub = None
        self._subscription_task: asyncio.Task | None = None
        # 周期自愈扫描任务（B5：运行期 start 信令丢失的 PENDING 补偿）
        self._recovery_sweep_task: asyncio.Task | None = None
        # 后台任务引用集合（信令触发的恢复协程），防止被 GC 回收
        self._background_tasks: set[asyncio.Task] = set()
        # 正在准备自动续跑 turn 的会话集合（防并发重复创建通知消息）
        self._dispatching_sessions: set[str] = set()
        # 用户已主动停止的会话：期间到达的后台通知不再自动续跑（新用户 turn 启动时清除）
        self._stopped_sessions: set[str] = set()
        # 停机标记（REL-03）：置位后订阅循环不再重连，直接退出
        self._shutting_down: bool = False
        # 重连退避参数（实例属性便于测试注入更小值）
        self._reconnect_initial_delay = SUBSCRIPTION_RECONNECT_INITIAL_DELAY
        self._reconnect_max_delay = SUBSCRIPTION_RECONNECT_MAX_DELAY

    @property
    def active_session_count(self) -> int:
        """当前活跃会话数（只读）。

        供 `/health` 等外部观测端点使用，避免调用方直接访问 `_sessions`
        私有属性（跨模块访问私有成员在重构时会静默破坏）。
        """
        return len(self._sessions)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """启动：连接 Redis + 订阅信令 + 扫描恢复未完成任务。"""
        import redis.asyncio as redis_async

        self._shutting_down = False

        # 注册常驻主事件循环：主 loop 上的异步 checkpointer 连接池多会话共享，
        # 不随单个会话释放（避免一个会话结束关闭其他挂起会话的连接，见问题L）。
        from Django_xm.apps.ai_engine.services.checkpointer_factory import register_main_loop

        register_main_loop()

        self._redis = redis_async.Redis.from_url(get_signal_redis_url())
        self._pubsub = self._redis.pubsub()
        await self._pubsub.psubscribe(*SIGNAL_PATTERNS)
        self._subscription_task = asyncio.create_task(
            self._subscription_loop(), name="signal-subscription"
        )
        logger.info(f"[SessionManager] 信令订阅启动: patterns={SIGNAL_PATTERNS}")
        await self.recover_unfinished()
        try:
            await self._dispatch_pending_notifications()
        except Exception:
            logger.exception("[SessionManager] 启动时派发待投递通知失败（非致命）")
        self._recovery_sweep_task = asyncio.create_task(
            self._recovery_sweep_loop(), name="recovery-sweep"
        )

    async def shutdown(self) -> None:
        """优雅停机：终止订阅 + 停止全部执行协程（checkpoint 已持久化，重启自动恢复）。"""
        # 先置停机标记再取消任务：订阅循环在异常/退避路径检测到标记后退出，
        # 不再发起重连（REL-03）
        self._shutting_down = True
        if self._subscription_task and not self._subscription_task.done():
            self._subscription_task.cancel()
        if self._recovery_sweep_task and not self._recovery_sweep_task.done():
            self._recovery_sweep_task.cancel()
        for thread_id, executor in list(self._sessions.items()):
            # 停机不是用户取消（C1）：research 任务保持可恢复态，重启后由
            # recover_unfinished 恢复续跑，不得终态化为 CANCELLED
            executor.stop(finalize_cancel=False)
            logger.info(f"[SessionManager] 已停止会话: thread_id={thread_id}")
        self._sessions.clear()
        if self._pubsub:
            try:
                await self._pubsub.close()
            except Exception:
                logger.debug("关闭 PubSub 失败（可忽略）")
        if self._redis:
            try:
                await self._redis.aclose()
            except Exception:
                logger.debug("关闭 Redis 连接失败（可忽略）")
        logger.info("[SessionManager] 已优雅停机")

    # ------------------------------------------------------------------
    # 会话管理
    # ------------------------------------------------------------------
    DEFAULT_OUTPUT_CEILING = 32768
    DEFAULT_OUTPUT_FLOOR = 64
    DEFAULT_CONTEXT_CEILING = 128000
    DEFAULT_CONTEXT_FLOOR = 32768

    @staticmethod
    def _get_model_bounds(model_name: str) -> tuple[int, int, int, int]:
        """返回 (out_min, out_max, ctx_min, ctx_max)，均来自 admin 逐模型配置。"""
        try:
            from Django_xm.apps.ai_engine.models import AIModel

            row = (
                AIModel.objects.filter(is_enabled=True, name=model_name)
                .values_list(
                    "max_output_tokens_min", "max_output_tokens_limit",
                    "context_window_min", "context_window_limit",
                )
                .first()
            )
            if row:
                out_min = int(row[0] or 0) or SessionManager.DEFAULT_OUTPUT_FLOOR
                out_max = int(row[1] or 0) or SessionManager.DEFAULT_OUTPUT_CEILING
                ctx_min = int(row[2] or 0) or SessionManager.DEFAULT_CONTEXT_FLOOR
                ctx_max = int(row[3] or 0) or SessionManager.DEFAULT_CONTEXT_CEILING
                out_min = min(out_min, out_max)
                ctx_min = min(ctx_min, ctx_max)
                return out_min, out_max, ctx_min, ctx_max
        except Exception as e:
            # 不再 debug 静默：admin 配置的边界读取失败会导致用户设置失效，
            # 必须 warning 留痕，便于排查 DB/配置异常。
            logger.warning(f"读取模型上下限失败，回退系统默认: {type(e).__name__}: {e}")
        return (
            SessionManager.DEFAULT_OUTPUT_FLOOR,
            SessionManager.DEFAULT_OUTPUT_CEILING,
            SessionManager.DEFAULT_CONTEXT_FLOOR,
            SessionManager.DEFAULT_CONTEXT_CEILING,
        )

    @staticmethod
    def _get_output_ceiling(model_name: str) -> int:
        return SessionManager._get_model_bounds(model_name)[1]

    async def start_session(self, payload: dict) -> None:
        """从 start 信令创建会话执行器并启动（幂等：已存在则忽略）。"""
        thread_id = payload.get("thread_id")
        if not thread_id:
            logger.warning("[SessionManager] start 信令缺少 thread_id")
            return
        if thread_id in self._sessions:
            logger.info(f"[SessionManager] 会话已存在，忽略重复启动: thread_id={thread_id}")
            return
        # 新用户 turn 启动：清除停止抑制标记（允许后续后台任务完成通知正常续跑）
        self._stopped_sessions.discard(thread_id)
        if len(self._sessions) >= self.max_concurrency:
            logger.warning(
                f"[SessionManager] 超过最大并发会话数({self.max_concurrency})，拒绝启动: thread_id={thread_id}"
            )
            return
        # C1（P2-1）取消竞态防护：任务已被取消（取消信令先于迟到 start 信令/
        # 恢复扫描处理，DB 兜底终态化）则拒绝启动，防止已取消任务复活续跑。
        # start_session 是会话创建唯一入口，此处单点拦截覆盖信令启动与恢复扫描。
        if payload.get("session_type") != SESSION_TYPE_CHAT and await self._is_research_task_cancelled(
            thread_id
        ):
            logger.info(f"[SessionManager] 任务已取消，拒绝启动: thread_id={thread_id}")
            return

        # start 信令唯一入口解析一次：会话值 clamp 到 admin 的 [min, max] 区间。
        # 全链路（压缩/预算/middleware/usage）只读解析后的 effective 值。
        if payload.get("session_type") == SESSION_TYPE_CHAT:
            try:
                from Django_xm.apps.ai_engine.models import SystemConfig

                model_name = payload.get("model_name") or ""
                # P0-1/P0-3：本方法运行在 async 上下文，同步 ORM / SystemConfig
                # 会抛 SynchronousOnlyOperation 被 except 吞成硬编码边界。
                # 必须经 sync_to_async 在线程池执行。
                out_min, out_max, ctx_min, ctx_max = await sync_to_async(self._get_model_bounds)(model_name)

                # 上下文窗口
                requested_ctx = payload.get("context_window")
                effective_ctx = (
                    min(max(int(requested_ctx), ctx_min), ctx_max)
                    if requested_ctx not in (None, "")
                    else ctx_max
                )
                payload["effective_context_window"] = effective_ctx

                # 降级模型窗口预算：从设置页全局 fallback_chat_model 读降级模型名，
                # 预先算 min(会话窗口, 降级天花板)，降级时 usage 直接切此值，无需
                # 前端传降级模型（前端请求体本就不带该字段）。
                fb_cfg = await sync_to_async(SystemConfig.get_value)("fallback_chat_model", {})
                fb_model = (fb_cfg or {}).get("model_name", "") or ""
                if fb_model:
                    from Django_xm.common.token_estimator import TokenEstimator

                    payload["fallback_context_window"] = min(
                        effective_ctx, TokenEstimator.get_model_ceiling(fb_model)
                    )
                else:
                    payload["fallback_context_window"] = effective_ctx

                # 输出上限：未传时用设置页的全局默认；再 clamp 到 [out_min, out_max]
                cfg = await sync_to_async(SystemConfig.get_value)("default_max_output_tokens", {})
                global_default = int((cfg or {}).get("value") or 32768)
                req_out = payload.get("max_tokens")
                raw_out = int(req_out) if req_out not in (None, "") else global_default
                effective_out = min(max(raw_out, out_min), out_max)
                payload["max_tokens"] = effective_out

                logger.info(
                    f"[SessionManager] 窗口: ctx={effective_ctx}[{ctx_min},{ctx_max}], "
                    f"output={effective_out}[{out_min},{out_max}] (requested={req_out or 'global'})"
                )
            except Exception as e:
                logger.warning(f"[SessionManager] 模型边界解析失败，回退系统默认: {e}")
                payload["effective_context_window"] = 128000
                payload["max_tokens"] = 32768

        executor = SessionExecutor(
            self,
            thread_id=thread_id,
            query=payload.get("query", ""),
            user_id=payload.get("user_id"),
            session_id=payload.get("session_id"),
            message_id=payload.get("message_id", ""),
            params=payload,
            session_type=payload.get("session_type", "research"),
        )
        self._sessions[thread_id] = executor
        executor.start()
        logger.info(
            f"[SessionManager] 会话已启动: thread_id={thread_id}, "
            f"session_type={payload.get('session_type', 'research')}, "
            f"session_id={payload.get('session_id')}, active={len(self._sessions)}"
        )

    async def stop_session(self, thread_id: str) -> None:
        """终止指定会话（C1/P2-1：信令分发入口，含 research 无执行器 DB 兜底）。"""
        executor = self._sessions.get(thread_id)
        if executor:
            if getattr(executor, "session_type", "") == SESSION_TYPE_CHAT:
                self._stopped_sessions.add(thread_id)
                try:
                    from Django_xm.apps.background_tasks.services.notifications import (
                        mark_session_notifications_skipped_sync,
                    )

                    await sync_to_async(mark_session_notifications_skipped_sync, thread_sensitive=False)(thread_id)
                except Exception:
                    logger.warning(
                        f"[SessionManager] 停止会话时跳过待投递通知失败（非致命）: thread_id={thread_id}"
                    )
            executor.stop()
            logger.info(f"[SessionManager] 已终止会话: thread_id={thread_id}")
            return
        # 无内存执行器：PENDING 未启动（启动信令丢失/未送达）或已结束清理。
        # research 任务 DB 兜底条件终态化（原子，防与完成终态竞争），否则已取消
        # 的 PENDING 任务会被 5min 恢复扫描补偿启动（复活续跑）。chat 无任务表，
        # 无兜底语义（信令丢失时停止按钮可重发，无副作用）。
        if await self._fallback_cancel_research_task(thread_id):
            logger.info(
                f"[SessionManager] 停止信令无活跃会话，DB 兜底取消研究任务: thread_id={thread_id}"
            )

    async def _fallback_cancel_research_task(self, thread_id: str) -> bool:
        """无执行器时兜底取消研究任务（条件终态化 + 状态广播，跨浏览器实时同步）。"""
        from Django_xm.apps.research.models import ResearchTask, ResearchTaskStatus
        from Django_xm.apps.research.services.task_manager import cancel_task_if_active

        try:
            cancelled = await sync_to_async(cancel_task_if_active)(thread_id)
            if not cancelled:
                return False
            session_id = await sync_to_async(
                lambda: (
                    ResearchTask.objects.filter(task_id=thread_id)
                    .values_list("session_id", flat=True)
                    .first()
                )
                or None
            )()
            from Django_xm.common.realtime_sync import publish_task_status

            await publish_task_status(
                task_id=thread_id,
                status=ResearchTaskStatus.CANCELLED,
                current_step="cancelled",
                error="用户已取消该研究任务",
                cross_module_id=session_id,
            )
            # chat 侧收尾（2026-10-06 缺陷修复，与执行器取消级联共用单源）：回写
            # 关联 ChatMessage 终止语义 + 广播 stream_completed(stopped=true)，
            # 兜底路径（执行器重启内存会话丢失）同样实时同步聊天模块
            from Django_xm.apps.research.services.writeback import finalize_chat_message_cancelled

            await sync_to_async(finalize_chat_message_cancelled)(thread_id)
            return True
        except Exception:
            logger.exception(f"[SessionManager] 兜底取消研究任务失败: thread_id={thread_id}")
            return False

    async def _is_research_task_cancelled(self, thread_id: str) -> bool:
        """任务是否已被取消（start_session 取消竞态防护，C1）。

        仅 research 会话调用（chat 无任务表）。查询异常放行启动（失败安全：
        宁可多跑一个任务，不因防护检查故障阻塞正常启动）。
        """
        from Django_xm.apps.research.models import ResearchTask, ResearchTaskStatus

        try:
            status = await sync_to_async(
                lambda: ResearchTask.objects.filter(task_id=thread_id)
                .values_list("status", flat=True)
                .first()
            )()
        except Exception:
            logger.exception(f"[SessionManager] 读取任务取消状态失败: thread_id={thread_id}")
            return False
        return status == ResearchTaskStatus.CANCELLED

    def remove_session(self, thread_id: str) -> None:
        """执行协程结束时移除会话槽位（幂等，成功/失败/取消均调用）。"""
        removed = self._sessions.pop(thread_id, None)
        if removed:
            logger.info(
                f"[SessionManager] 会话已移除: thread_id={thread_id}, active={len(self._sessions)}"
            )

    def on_approval_signal(self, thread_id: str, payload: dict) -> None:
        """审批信令路由：子代理审批 → runtime.resume；主 agent 审批 → 唤醒挂起协程。

        子代理与主代理审批共用统一审批端点（/approvals/{interrupt_id}/resume/），
        仅信令 payload 携带 subagent_thread_id 区分恢复目标（对齐 Trae solo：
        审批是全局机制，与 agent 层级无关，主/子代理仅展示位置不同）。
        """
        subagent_thread_id = payload.get("subagent_thread_id") or ""
        if subagent_thread_id:
            task = asyncio.create_task(
                self._resume_subagent_from_signal(payload, subagent_thread_id),
                name=f"subagent-resume-signal-{subagent_thread_id}",
            )
            # 保存引用防止被 GC 回收；完成后自动从集合移除
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return

        executor = self._sessions.get(thread_id)
        if executor:
            executor.on_approval_signal(payload)
        else:
            # 会话未在内存（可能刚启动/信令先于执行器创建到达）：
            # 决策已落库，执行器挂起时轮询 DB 最终一致，无需补发。
            logger.info(
                f"[SessionManager] 审批信令到达但会话未激活（DB 最终一致兜底）: "
                f"thread_id={thread_id}"
            )

    async def _resume_subagent_from_signal(self, payload: dict, subagent_thread_id: str) -> None:
        """子代理审批信令：终态化批次审批 + 断点恢复子代理独立 thread。

        与主 agent 恢复同构（_wait_for_batch_decision 唤醒后 finalize + resume）：
        1. resume_value 已由 views._check_batch_and_route 聚合为批量决策
           {tool_call_id: bool}（子代理 middleware 批量 interrupt 契约）；
        2. 终态化批次审批（approved/rejected，按 session_type 走 research/chat
           版 finalize，middleware 恢复时据此幂等跳过）；
        3. runtime.resume 重建子代理 graph 并 Command(resume=decisions) 断点续跑，
           子代理完成后经生命周期回调唤醒父 graph（spec D4）。
        """
        from Django_xm.apps.ai_engine.subagent_runtime import get_subagent_runtime
        from Django_xm.common.signal_bus import (
            SESSION_TYPE_CHAT,
            SESSION_TYPE_RESEARCH,
        )

        resume_value = payload.get("resume_value")
        decisions = resume_value if isinstance(resume_value, dict) else {}
        parent_thread_id = payload.get("thread_id", "")
        session_type = payload.get("session_type", "")
        graph_interrupt_id = payload.get("graph_interrupt_id", "") or ""

        from Django_xm.apps.approvals.models import Approval
        from Django_xm.apps.approvals.services.approval_batch import (
            collect_batch_decisions,
            finalize_batch_approvals,
        )

        source = (
            Approval.Source.CHAT
            if session_type == SESSION_TYPE_CHAT
            else Approval.Source.DEEP_RESEARCH
        )

        # 非 dict 信令（审批超时 resume_value=TIMEOUT_DECISION="_timeout" 字符串）：
        # 信令只携带单条审批的超时标记，无法直接作为 Command(resume) 决策。
        # 与主代理审批等待（_wait_for_chat_batch_decision）一致，回退到 DB 批次
        # 决策收集：超时审批 state=TIMEOUT → {tool_call_id: TIMEOUT_DECISION}，
        # 全部决断后恢复子代理（Agent 收到超时 ToolMessage 调整策略继续，而非
        # 永远挂起导致 wait_for_subagent 卡死）。
        if not decisions and graph_interrupt_id:
            # 轮询等待批次全部决断（含并发超时场景）：子代理 interrupt 后协程
            # 退出，没有主 agent 挂起循环的 DB 轮询兜底；多个审批并发超时
            # 时信令可能先于同批次其它审批终态化到达（竞态），若未决断直接
            # 放弃则子代理永不恢复 → wait_for_subagent 卡死。故重试直至全部
            # 决断（与主 agent 挂起循环"轮询 DB 最终一致"语义对齐）。
            decisions = {}
            _collect_attempts = 0
            _max_collect_attempts = 30  # 30s 内等待批次终态化（自愈/超时处理均已触发）
            while _collect_attempts < _max_collect_attempts:
                _collected, _all_resolved = await sync_to_async(collect_batch_decisions)(
                    source, parent_thread_id, graph_interrupt_id
                )
                # collect_batch_decisions 返回嵌套 {langgraph_resume_id: {tool_call_id: decision}}，
                # 子代理 resume 期望扁平 {tool_call_id: decision}（与 _check_batch_and_route
                # 构建的 batch_resume_value 同构，runtime.resume → Command(resume={interrupt_id: decisions})）
                decisions = {}
                for _nested in _collected.values():
                    if isinstance(_nested, dict):
                        decisions.update(_nested)
                if _all_resolved and decisions:
                    break
                _collect_attempts += 1
                if _collect_attempts >= _max_collect_attempts:
                    logger.warning(
                        f"[SessionManager] 子代理审批批次等待超时仍未全部决断，放弃恢复: "
                        f"subagent={subagent_thread_id}, graph_interrupt_id={graph_interrupt_id}, "
                        f"collected={_collected}"
                    )
                    return
                await asyncio.sleep(1.0)

        if not decisions:
            logger.warning(
                f"[SessionManager] 子代理审批信令缺少批量决策，跳过恢复: "
                f"subagent={subagent_thread_id}, resume_value={resume_value!r}"
            )
            return

        try:
            await sync_to_async(finalize_batch_approvals)(decisions, source, parent_thread_id)
            await get_subagent_runtime().resume(subagent_thread_id, decisions)
            logger.info(
                f"[SessionManager] 子代理审批信令已恢复子代理: "
                f"subagent={subagent_thread_id}, parent={parent_thread_id}, "
                f"session_type={session_type or SESSION_TYPE_RESEARCH}, decisions={decisions}"
            )
        except Exception:
            logger.exception(
                f"[SessionManager] 子代理审批恢复失败: "
                f"subagent={subagent_thread_id}, parent={parent_thread_id}"
            )

    # ------------------------------------------------------------------
    # 信令订阅循环
    # ------------------------------------------------------------------
    async def _subscription_loop(self) -> None:
        """Redis 模式订阅循环：解析信令并路由（断线自动重连，REL-03）。

        Redis 抖动/重启导致 pubsub.listen() 抛 ConnectionError 时，循环不再
        退出（原实现 except 后函数返回 → 订阅永久失效，新任务无法启动），而是
        指数退避后重建 PubSub 连接并重新订阅原频道，同时补跑 recover_unfinished
        （重连窗口内丢失的 start 信令经 DB 扫描兜底恢复）。
        停机（shutdown 置位 _shutting_down）后不再重连，循环干净退出。
        """
        if self._pubsub is None:
            logger.error("[SessionManager] 信令订阅循环启动但 pubsub 未初始化（start 未完成）")
            return
        delay = self._reconnect_initial_delay
        while True:
            try:
                async for message in self._pubsub.listen():
                    if message.get("type") != "pmessage":
                        continue
                    channel = message.get("channel", b"")
                    if isinstance(channel, bytes):
                        channel = channel.decode("utf-8")
                    data = message.get("data", b"")
                    if isinstance(data, bytes):
                        data = data.decode("utf-8")
                    await self._dispatch_signal(channel, data)
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._shutting_down:
                    logger.info("[SessionManager] 停机中，信令订阅循环退出（不再重连）")
                    return
                logger.exception("[SessionManager] 信令订阅连接中断")
            if self._shutting_down:
                return
            # 指数退避等待重连（sleep 中被 cancel 属停机路径，直接向上传播）
            await asyncio.sleep(delay)
            if self._shutting_down:
                return
            delay = min(delay * 2, self._reconnect_max_delay)
            try:
                await self._reconnect_subscription()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[SessionManager] 信令订阅重连失败，继续退避重试")
                continue
            # 重连成功，重置退避
            delay = self._reconnect_initial_delay

    async def _reconnect_subscription(self) -> None:
        """重建 PubSub 连接并重新订阅信令频道 + 补跑未完成任务恢复（重连路径）。

        仅在新 PubSub psubscribe 成功后才替换 ``self._pubsub``（失败时保留旧
        对象，由外层循环继续退避重试）；旧 PubSub 关闭失败可忽略。
        """
        pubsub = self._redis.pubsub()
        await pubsub.psubscribe(*SIGNAL_PATTERNS)
        old_pubsub = self._pubsub
        self._pubsub = pubsub
        if old_pubsub is not None:
            try:
                await old_pubsub.close()
            except Exception:
                logger.debug("关闭旧 PubSub 失败（可忽略）")
        logger.info(f"[SessionManager] 信令订阅已重连: patterns={SIGNAL_PATTERNS}")
        # 重连窗口内的 start 信令可能丢失：补跑未完成任务扫描兜底
        # （幂等：已激活会话由 recover/start_session 跳过）
        await self.recover_unfinished()

    async def _dispatch_signal(self, channel: str, data: str) -> None:
        """解析频道（agent:{kind}:{thread_id}）并路由。"""
        prefix = f"{SIGNAL_PREFIX}:"
        if not channel.startswith(prefix):
            return
        rest = channel[len(prefix):]
        if ":" not in rest:
            return
        kind, thread_id = rest.split(":", 1)
        try:
            payload = json.loads(data) if data else {}
        except (json.JSONDecodeError, TypeError):
            logger.warning(f"[SessionManager] 信令解析失败: channel={channel}")
            return

        logger.info(f"[SessionManager] 收到信令: kind={kind}, thread_id={thread_id}")
        if kind == SIGNAL_START:
            await self.start_session(payload)
        elif kind == SIGNAL_APPROVAL:
            self.on_approval_signal(thread_id, payload)
        elif kind == SIGNAL_STOP:
            # C1：await 保证同一订阅循环内 stop（DB 兜底）先于后续 start 处理，
            # 消除「取消信令 → 迟到 start 信令」乱序复活窗口
            await self.stop_session(thread_id)
        elif kind == SIGNAL_NOTIFY:
            await self._handle_notification_signal(thread_id)
        else:
            logger.warning(f"[SessionManager] 未知信令类型: kind={kind}")

    # ------------------------------------------------------------------
    # 后台任务完成通知 → 空闲 chat 会话自动续跑 turn
    # ------------------------------------------------------------------
    def schedule_notification_check(self, session_id: str) -> None:
        """执行器结束后触发：检查该会话是否有待投递通知并启动自动续跑 turn。"""
        if not session_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._handle_notification_signal(session_id),
            name=f"notification-dispatch-{session_id}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _handle_notification_signal(self, session_id: str) -> None:
        if not session_id:
            return
        if session_id in self._sessions:
            # 会话运行中/挂起中：运行中由 BackgroundNotificationMiddleware 在下次
            # 模型调用前注入；挂起中待恢复后注入；本轮结束由 schedule_notification_check 兜底。
            return
        if session_id in self._stopped_sessions:
            try:
                from Django_xm.apps.background_tasks.services.notifications import (
                    mark_session_notifications_skipped_sync,
                )

                await sync_to_async(mark_session_notifications_skipped_sync, thread_sensitive=False)(session_id)
            except Exception:
                logger.warning(
                    f"[SessionManager] 已停止会话跳过通知失败（非致命）: session={session_id}", exc_info=True
                )
            return
        await self._start_automated_chat_turn(session_id)

    async def _start_automated_chat_turn(self, session_id: str) -> None:
        if (
            session_id in self._sessions
            or session_id in self._dispatching_sessions
            or session_id in self._stopped_sessions
        ):
            return
        self._dispatching_sessions.add(session_id)
        prepared: dict | None = None
        try:
            from Django_xm.apps.chat.services.automated_turn import (
                cleanup_failed_automated_turn_sync,
                prepare_automated_turn_sync,
            )

            prepared = await sync_to_async(prepare_automated_turn_sync, thread_sensitive=False)(session_id)
            if prepared is None:
                return
            from Django_xm.common.event_schema import EventType
            from Django_xm.common.realtime_events import publish_event

            for item in prepared["messages"]:
                try:
                    await publish_event(
                        EventType.MESSAGE_ADDED,
                        {
                            "session_id": session_id,
                            "message_id": item["message_id"],
                            "message": item["message"],
                        },
                        session_id=session_id,
                    )
                except Exception:
                    logger.warning(
                        f"[SessionManager] 自动续跑消息广播失败（继续启动）: session={session_id}, "
                        f"msg={item['message_id']}",
                        exc_info=True,
                    )
            await self.start_session(prepared["start_payload"])
            if session_id not in self._sessions:
                logger.warning(f"[SessionManager] 自动续跑会话启动失败（可能并发超限）: session={session_id}")
                await sync_to_async(cleanup_failed_automated_turn_sync, thread_sensitive=False)(
                    prepared["notification_ids"], prepared["message_ids"]
                )
                prepared = None
                return
            logger.info(
                f"[SessionManager] 后台通知自动续跑已启动: session={session_id}, "
                f"notifications={prepared['notification_ids']}"
            )
        except Exception:
            logger.exception(f"[SessionManager] 自动续跑 turn 启动失败: session={session_id}")
            if prepared is not None:
                try:
                    await sync_to_async(cleanup_failed_automated_turn_sync, thread_sensitive=False)(
                        prepared["notification_ids"], prepared["message_ids"]
                    )
                except Exception:
                    logger.warning("[SessionManager] 清理失败自动续跑 turn 异常", exc_info=True)
        finally:
            self._dispatching_sessions.discard(session_id)

    async def _dispatch_pending_notifications(self) -> None:
        """周期扫描兜底：待投递根会话通知（信令丢失/服务重启窗口）触发自动续跑。"""
        try:
            from Django_xm.apps.background_tasks.services.notifications import (
                list_pending_root_session_ids,
            )

            session_ids = await list_pending_root_session_ids()
        except Exception:
            logger.exception("[SessionManager] 扫描待投递通知失败")
            return
        for session_id in session_ids:
            if session_id in self._sessions:
                continue
            await self._handle_notification_signal(session_id)

    # ------------------------------------------------------------------
    # 启动恢复
    # ------------------------------------------------------------------
    async def recover_unfinished(
        self, *, pending_timeout_minutes: int = PENDING_START_TIMEOUT_MINUTES
    ) -> None:
        """启动/周期扫描恢复未完成任务。

        - running / awaiting_approval：信令已成功启动过的会话（有 checkpoint），
          以 resume_mode=True 从 checkpoint 恢复（原语义不变）。
        - pending 超时补偿（B5 start 信令自愈）：start 信令为 fire-and-forget，
          丢失（发布异常被吞/订阅窗口/满载丢弃/并发满被拒）时任务永久 PENDING。
          超过 pending_timeout_minutes 仍为 PENDING 的任务以**全新启动**补偿：
          从未执行的任务无 checkpoint，不能走 resume_mode（executor 的恢复路径
          会等待初始决断批次且不发送 query）。start_session 幂等（_sessions 查重），
          补偿与迟到信令不会双启动。

        Args:
            pending_timeout_minutes: PENDING 视为信令丢失的阈值（分钟）。
        """
        from datetime import timedelta

        from django.utils import timezone

        try:
            from Django_xm.apps.research.models import ResearchTask, ResearchTaskStatus

            def _scan():
                active = list(
                    ResearchTask.objects.filter(
                        status__in=[
                            ResearchTaskStatus.RUNNING,
                            ResearchTaskStatus.AWAITING_APPROVAL,
                        ],
                        is_deleted=False,
                    )
                )
                pending_cutoff = timezone.now() - timedelta(minutes=pending_timeout_minutes)
                stale_pending = list(
                    ResearchTask.objects.filter(
                        status=ResearchTaskStatus.PENDING,
                        is_deleted=False,
                        created_at__lt=pending_cutoff,
                    )
                )
                return active, stale_pending

            active_tasks, stale_pending = await sync_to_async(_scan)()
        except Exception:
            logger.exception("[SessionManager] 扫描未完成任务失败")
            return

        recovered = 0
        seen: set[str] = set()
        for task, is_resume in [
            *((t, True) for t in active_tasks),
            *((t, False) for t in stale_pending),
        ]:
            if task.task_id in self._sessions or task.task_id in seen:
                continue
            seen.add(task.task_id)
            payload = {
                "thread_id": task.task_id,
                "query": task.query,
                "user_id": task.created_by_id,
                "session_id": task.session_id,
                "message_id": "",
                "use_web_search": task.use_web_search,
                "use_doc_analysis": task.use_doc_analysis,
                "enable_sandbox": task.enable_sandbox,
                "knowledge_base_ids": task.knowledge_base_ids,
                "use_mcp": task.use_mcp,
                "selected_mcp_servers": task.selected_mcp_servers,
                "selected_tools": task.selected_tools,
                "model_name": task.model,
            }
            if is_resume:
                payload["resume_mode"] = True
            await self.start_session(payload)
            recovered += 1
        if recovered:
            logger.info(f"[SessionManager] 已恢复 {recovered} 个未完成任务")

        # B4（P2-11）：chat 会话审批挂起恢复扫描（chat 无任务表，以审批行锚定）
        await self._recover_chat_approvals()

    async def _recover_chat_approvals(self) -> None:
        """chat 会话审批挂起恢复扫描（B4/P2-11）。

        chat 无 DB 任务记录，重启后以审批行为锚：存在未收尾批次
        （PENDING/PROCESSING/WAITING，主代理行）的会话以 resume_mode 重建
        executor，``SessionExecutor._wait_for_chat_initial_batch`` 等待批次
        决断后 Command(resume) 重入（与 research 恢复路径同构）。已在内存的
        会话跳过（start_session 幂等，_sessions 查重）；并发满被拒的会话由
        周期扫描（_recovery_sweep_loop）下次重试。扫描异常不阻断 research
        恢复主流程。会话已删除/不存在的孤儿审批在扫描期直接收编（TIMEOUT），
        不重建幽灵执行器；恢复 payload 补 mode=agent / message 空串（B4 勘误：
        缺键曾致恢复会话在 chat_service 硬索引处 KeyError 崩溃循环）。
        """
        from Django_xm.apps.approvals.models import Approval

        def _scan() -> tuple[dict[str, dict], list[str]]:
            rows = Approval.objects.filter(
                source=Approval.Source.CHAT,
                state__in=[
                    Approval.State.PENDING,
                    Approval.State.PROCESSING,
                    Approval.State.WAITING,
                ],
            ).order_by("created_at")
            sessions: dict[str, dict] = {}
            for row in rows:
                extra = row.extra if isinstance(row.extra, dict) else {}
                if extra.get("subagent_thread_id"):
                    # 子代理审批经独立子代理运行时恢复路由
                    # （_resume_subagent_from_signal），不在此重建父会话
                    continue
                if not extra.get("graph_interrupt_id"):
                    continue
                # 每会话只重建一次；恢复 payload 以最新一行的 extra 为准
                # （同会话多批次时 checkpoint 对应最新批次）
                sessions[row.source_id] = {
                    "message_id": str(extra.get("message_id") or ""),
                    "tool_config": extra.get("tool_config") or {},
                    "model_config": extra.get("model_config") or {},
                    "user_id": row.user_id,
                }
            # 孤儿审批：会话已被删除（软删含）/不存在 → 恢复重建后必然失败
            # （persist_stream_result 报"会话不存在"）且审批永远无法再被消费
            # → 扫描期剔除并收编，不重建幽灵执行器
            from Django_xm.apps.chat.models import ChatSession

            # 一次查询取 session_id + mode：既判定孤儿，又拿到恢复所需真实模式。
            session_modes = dict(
                ChatSession.objects.filter(session_id__in=sessions.keys()).values_list(
                    "session_id", "mode"
                )
            )
            existing_ids = set(session_modes)
            orphans = [sid for sid in sessions if sid not in existing_ids]
            for sid in orphans:
                sessions.pop(sid)
            # 恢复真实 mode：审批 extra 未存 mode，但会话记录有。硬编码 agent
            # 会把 deep-research 会话恢复成 agent 编排，导致恢复轮工具集不一致。
            for sid, session in sessions.items():
                session["mode"] = session_modes[sid] or "agent"
            return sessions, orphans

        try:
            sessions, orphans = await sync_to_async(_scan)()
        except Exception:
            logger.exception("[SessionManager] chat 审批挂起扫描失败")
            return

        # 孤儿会话（已删除/不存在）的遗留审批收编为 TIMEOUT：不收编则每次
        # 重启重复进入扫描（此前还会重建幽灵执行器 → 执行失败 + persist
        # "会话不存在" 噪声）
        if orphans:
            from Django_xm.apps.approvals.services.approval_batch import (
                abandon_session_pending_approvals,
            )

            for orphan_id in orphans:
                try:
                    await sync_to_async(abandon_session_pending_approvals)(
                        Approval.Source.CHAT,
                        orphan_id,
                        include_subagent_approvals=True,
                    )
                except Exception:
                    logger.warning(
                        f"[SessionManager] 孤儿会话审批收编失败（非致命）: session={orphan_id}"
                    )

        recovered = 0
        for session_id, meta in sessions.items():
            if session_id in self._sessions:
                continue
            payload = {
                "thread_id": session_id,
                "session_id": session_id,
                "session_type": SESSION_TYPE_CHAT,
                "query": "",
                "resume_mode": True,
                "message_id": meta["message_id"],
                "user_id": meta["user_id"],
                **meta["tool_config"],
                **meta["model_config"],
                # 恢复真实模式：从 ChatSession.mode 读取（审批 extra 未存 mode）。
                # 聊天页 deep-research 模式也产出 source=chat 的审批，硬编码 agent
                # 会让恢复轮走错编排分支。同时保证 mode 键存在（B4 勘误）。
                "mode": meta["mode"],
                # 恢复重入不发送新用户消息（graph_input 用 Command(resume)），
                # 但 chat_message_builder.abuild_user_content 对 data["message"]
                # 亦为硬索引契约，补空串满足同形状（置于展开后，配置键不覆盖）
                "message": "",
            }
            try:
                await self.start_session(payload)
                recovered += 1
            except Exception:
                logger.exception(
                    f"[SessionManager] chat 审批挂起恢复失败: session={session_id}"
                )
        if recovered:
            logger.info(f"[SessionManager] 已恢复 {recovered} 个 chat 审批挂起会话")

    async def _recovery_sweep_loop(self) -> None:
        """周期自愈扫描（B5）：运行期 start 信令丢失的 PENDING 任务补偿。

        recover_unfinished 原仅服务启动/信令重连时触发；订阅保持期间丢失的
        start 信令（发布异常被吞/满载丢弃/并发满被拒后无重发）此前无任何
        补偿入口，任务永久 PENDING。每 RECOVERY_SWEEP_INTERVAL_SECONDS 扫描一次。
        """
        while True:
            await asyncio.sleep(RECOVERY_SWEEP_INTERVAL_SECONDS)
            try:
                await self.recover_unfinished()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[SessionManager] 周期自愈扫描失败")
            try:
                await self._dispatch_pending_notifications()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[SessionManager] 周期通知扫描失败")
            self._enforce_suspended_watchdog()

    def _enforce_suspended_watchdog(self) -> None:
        """挂起会话 watchdog（B6）：业务等待挂起超过最大存活时长 → 超时终态化。

        挂起态（业务等待子代理 fan-in）保留会话槽 + checkpointer；子代理挂死/
        服务重启回调丢失时父会话无限占槽（并发槽耗尽风险）。周期扫描逐会话
        检查，超时终态化由 SessionExecutor 异步执行。
        """
        for executor in list(self._sessions.values()):
            try:
                if executor.enforce_suspended_timeout(SUSPENDED_SESSION_MAX_LIFETIME_SECONDS):
                    logger.warning(
                        f"[SessionManager] 挂起 watchdog 已触发终态化: thread_id={executor.thread_id}"
                    )
            except Exception:
                logger.exception(
                    f"[SessionManager] 挂起 watchdog 检查异常: "
                    f"thread_id={getattr(executor, 'thread_id', '?')}"
                )
"""
SessionManager（FastAPI 进程内单例）

  ┌── lifecycle ──────────────────────────────────┐
  │  start()                                      │
  │    ├─ register_main_loop()                    │
  │    ├─ Redis 连接 + psubscribe                 │
  │    ├─ 启动 _subscription_loop ──────────────┐ │
  │    ├─ recover_unfinished()                  │ │
  │    │    ├─ scan ResearchTask(RUNNING/AWAIT) │ │
  │    │    ├─ scan ResearchTask(PENDING 超时)   │ │
  │    │    ├─ start_session() × N              │ │
  │    │    └─ _recover_chat_approvals()        │ │
  │    │         └─ start_session() × N         │ │
  │    └─ 启动 _recovery_sweep_loop ─────────────┐│
  │                                              ││
  │  shutdown()                                  ││
  │    ├─ 取消 _subscription_task ───────────────┘│
  │    ├─ 取消 _recovery_sweep_task ─────────────┘│
  │    ├─ executor.stop() × N ───→ remove_session │
  │    └─ 关闭 PubSub / Redis                     │
  └───────────────────────────────────────────────┘

  ┌── signal subscription ─────────────────────┐
  │  _subscription_loop (无限循环)              │
  │    ├─ async for message in pubsub.listen()  │
  │    └─ _dispatch_signal(channel, data)       │
  │         ├─ start   → start_session()        │
  │         ├─ stop    → stop_session()         │
  │         │    └─ _fallback_cancel_research_task()
  │         └─ approve → on_approval_signal()   │
  │              ├─ 子代理 → _resume_subagent_from_signal()
  │              └─ 主代理 → executor.on_approval_signal()
  │
  │  _reconnect_subscription
  │    ├─ 重建 PubSub → psubscribe
  │    └─ recover_unfinished()
  └────────────────────────────────────────────┘

  ┌── recovery sweep ──────────────────────────┐
  │  _recovery_sweep_loop (每 60s)              │
  │    ├─ recover_unfinished()                 │
  │    └─ _enforce_suspended_watchdog()         │
  │         └─ executor.enforce_suspended_timeout()
  └─────────────────────────────────────────────┘
"""
