"""后台任务生命周期管理器（事件驱动核心）。

统一承载子代理与后台工具任务的终态分发：
- 等待中的父 Graph（业务等待挂起）注册 awaiter，并声明本次等待的 task_id 集合；
- 任务终态（completed / failed / cancelled / timed_out）时，按 owner_thread_id 定位
  awaiter：正在等待该任务则唤醒父 Graph 断点续跑（不重复通知）；
- 其余情况交给已注册的 terminal listener（由 background_tasks app 注册，负责写持久化
  通知、向上冒泡、唤醒空闲根会话自动续跑）。

父 Graph 等待挂起语义（见 spec D4）：
- 父 Graph 执行业务等待挂起逻辑（持久化 checkpoint、退出协程、释放资源），
  并非面向用户审批的 interrupt，仅为流程暂停，不产出审批 UI。
- 父 Graph 挂起前通过 ``register_parent_awaiter`` 注册唤醒回调。
- 任务终态回调唤醒父 Graph，父 Graph 新建协程续跑（非原协程驻留）。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# 父 Graph 唤醒回调签名：async (task_id, status) -> None
ParentAwaiter = Callable[[str, str], Awaitable[None]]

# 任务终态监听器签名：async (*, task_id, owner_thread_id, kind, status, awaited) -> None
TerminalListener = Callable[..., Awaitable[None]]


class SubAgentLifecycleManager:
    """后台任务终态回调 + 父 Graph 唤醒调度 + 终态通知分发。"""

    def __init__(self):
        # owner_thread_id -> (唤醒回调, 本次等待的 task_id 集合；None 表示任意任务)
        self._parent_awaiters: dict[str, tuple[ParentAwaiter, frozenset[str] | None]] = {}
        # 终态监听器（background_tasks 通知服务注册；保持 ai_engine 不反向依赖业务 app）
        self._terminal_listeners: list[TerminalListener] = []

    def register_terminal_listener(self, listener: TerminalListener) -> None:
        """注册任务终态监听器（幂等，避免重复注册）。"""
        if listener not in self._terminal_listeners:
            self._terminal_listeners.append(listener)

    def register_parent_awaiter(
        self,
        parent_thread_id: str,
        awaiter: ParentAwaiter,
        *,
        waiting_for: set[str] | list[str] | None = None,
    ) -> None:
        """注册父 Graph 唤醒回调。

        Args:
            parent_thread_id: 等待方代理线程 ID（主会话 session_id / 子代理 thread_id）。
            awaiter: 任务终态回调。
            waiting_for: 本次等待的 task_id 集合；None 表示兼容直接调用方的“任意任务”。
        """
        if not parent_thread_id:
            return
        waiting = frozenset(str(t) for t in waiting_for) if waiting_for is not None else None
        self._parent_awaiters[parent_thread_id] = (awaiter, waiting)
        logger.info(f"注册父 Graph 唤醒回调: parent={parent_thread_id}, waiting_for={sorted(waiting or [])}")

    def unregister_parent_awaiter(self, parent_thread_id: str) -> None:
        """注销父 Graph 唤醒回调（父 Graph 恢复完成或不再等待时调用）。"""
        self._parent_awaiters.pop(parent_thread_id, None)

    def is_waiting_for(self, parent_thread_id: str, task_id: str) -> bool:
        """判断 parent_thread_id 当前是否正在等待指定 task_id。"""
        entry = self._parent_awaiters.get(parent_thread_id)
        if entry is None:
            return False
        _awaiter, waiting = entry
        return waiting is None or task_id in waiting

    async def on_task_finished(
        self,
        task_id: str,
        owner_thread_id: str,
        kind: str,
        status: str,
    ) -> None:
        """统一任务终态回调：先唤醒等待者，再通知终态监听器（通知服务）。

        Args:
            task_id: 子代理 thread_id 或后台工具任务 task_id。
            owner_thread_id: 发起/拥有该任务的代理线程 ID。
            kind: subagent / tool。
            status: 终态字符串。
        """
        entry = self._parent_awaiters.get(owner_thread_id)
        awaited = False
        if entry is not None:
            awaiter, waiting = entry
            if waiting is None or task_id in waiting:
                awaited = True
                try:
                    await awaiter(task_id, status)
                except Exception:
                    logger.exception(
                        f"唤醒父 Graph 失败: parent={owner_thread_id}, task={task_id}"
                    )

        if not self._terminal_listeners and not awaited:
            logger.info(f"无父 Graph 等待任务（已收尾或未注册）: {task_id}")
            return

        for listener in list(self._terminal_listeners):
            try:
                await listener(
                    task_id=task_id,
                    owner_thread_id=owner_thread_id,
                    kind=kind,
                    status=status,
                    awaited=awaited,
                )
            except Exception:
                logger.exception(
                    f"任务终态监听器异常: task={task_id}, owner={owner_thread_id}, listener={listener!r}"
                )

    async def on_subagent_finished(self, subagent_thread_id: str, parent_thread_id: str, status: str) -> None:
        """子代理终态回调（兼容既有调用签名，委托统一 on_task_finished）。"""
        await self.on_task_finished(
            task_id=subagent_thread_id,
            owner_thread_id=parent_thread_id,
            kind="subagent",
            status=status,
        )


# 进程级单例
_lifecycle_manager: SubAgentLifecycleManager | None = None


def get_lifecycle_manager() -> SubAgentLifecycleManager:
    """获取进程级 SubAgentLifecycleManager 单例。"""
    global _lifecycle_manager  # noqa: PLW0603 - 模块级单例惰性初始化
    if _lifecycle_manager is None:
        _lifecycle_manager = SubAgentLifecycleManager()
    return _lifecycle_manager
