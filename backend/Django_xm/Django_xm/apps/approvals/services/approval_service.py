"""统一审批服务层。

审批状态生命周期：
  (none) → pending        request_approval：创建审批，广播
  pending → processing    resume_approval/timeout_approval：用户审批或超时，设置resume_value，广播
  processing → terminal   complete_approval：approved/rejected/timeout，清理临时字段，广播终态，释放锁

所有状态变更必须经过 persist_and_broadcast 统一持久化，确保 DB 与广播一致。
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from asgiref.sync import sync_to_async

from Django_xm.apps.approvals.models import Approval, ApprovalOutboxEntry
from Django_xm.apps.approvals.services.approval_constants import (
    APPROVAL_LOCK_PREFIX,
    APPROVAL_LOCK_TTL,
)
from Django_xm.common.approval_utils import derive_cross_module_id
from Django_xm.common.event_schema import EventSource, EventType, PayloadValidationError
from Django_xm.common.observability.approval_metrics import approval_metrics
from Django_xm.common.realtime_sync import publish_approval_sync
from Django_xm.common.redis_utils import get_redis_client
from Django_xm.common.risk_levels import RiskLevel
from Django_xm.common.tool_call_aggregation import STATE_TO_STATUS
from Django_xm.common.tool_call_lifecycle import ToolCallContext, service

logger = logging.getLogger(__name__)

APPROVAL_TIMEOUT_SECONDS = 300

_TEMP_EXTRA_KEYS = ("_resume_value", "_approved", "_timeout")

# remaining_pending_count 未计算哨兵：非 APPROVED 或非批次场景下不注入该字段
_UNSET = object()

# Approval.state → EventType 映射
_APPROVAL_STATE_TO_EVENT_TYPE: dict[str, EventType] = {
    Approval.State.PENDING: EventType.APPROVAL_PENDING,
    Approval.State.PROCESSING: EventType.APPROVAL_PROCESSING,
    Approval.State.WAITING: EventType.APPROVAL_WAITING,
    Approval.State.APPROVED: EventType.APPROVAL_APPROVED,
    Approval.State.REJECTED: EventType.APPROVAL_REJECTED,
    Approval.State.TIMEOUT: EventType.APPROVAL_TIMEOUT,
    Approval.State.CANCELLED: EventType.APPROVAL_CANCELLED,
}

# Approval.source 字符串 → EventSource 枚举映射
_SOURCE_TO_EVENT_SOURCE: dict[str, EventSource] = {
    Approval.Source.CHAT: EventSource.CHAT,
    Approval.Source.DEEP_RESEARCH: EventSource.DEEP_RESEARCH,
}


def _now():
    return datetime.now(UTC)


def build_approval_payload(
    approval: Approval,
    state: str | None = None,
    scope: str = "broadcast",
    extra: dict | None = None,
    *,
    remaining_pending_count: Any = _UNSET,
) -> dict[str, Any]:
    """审批 payload 单一构造入口（三个 scope 共享字段映射表）。

    历史上曾分散为多处独立构造器，已全部收敛至此：
    新增字段只需在共享映射表登记一次，三个 scope 按需取子集并应用各自规范化，
    避免多处逻辑漂移。

    共享字段映射表（字段名 → 取值函数）：以 approval / approval.extra / state
    为输入、输出原始值；scope 分支负责各自的字段子集与规范化
    （默认值 / 非空过滤 / 路由字段 / timestamp 等）。

    Args:
        approval: Approval 模型实例
        state: 审批状态（broadcast/sync 使用；tool 传 None）
        scope: 输出 scope，broadcast / sync / tool
        extra: 动态附加字段（broadcast 合并到 extra_fields，可覆盖默认值）
        remaining_pending_count: broadcast scope 的权威剩余 pending 计数。
               默认 _UNSET 不注入；由 sync/async 双路径计算后传入。

    Returns:
        dict: 对应 scope 的 payload
    """
    if scope not in ("broadcast", "sync", "tool"):
        raise ValueError(f"未知 approval payload scope: {scope!r}")

    approval_extra = approval.extra if isinstance(approval.extra, dict) else {}
    tool_config = approval_extra.get("tool_config")
    tool_config = tool_config if isinstance(tool_config, dict) else {}

    # ── 共享字段映射表：字段名 → 取值函数（输出原始值，scope 分支再规范化）──
    field_getters: dict[str, Any] = {
        "interrupt_id": lambda: approval.interrupt_id,
        "tool_call_id": lambda: approval_extra.get("tool_call_id") or approval.interrupt_id,
        "tool_name": lambda: approval.tool_name,
        "title": lambda: approval.title,
        "description": lambda: approval.description,
        "operation": lambda: approval.operation,
        "action": lambda: approval.action,
        "user_input": lambda: approval.user_input,
        "parameters": lambda: approval.parameters,
        "source": lambda: approval.source,
        "source_id": lambda: approval.source_id,
        "chat_session_id": lambda: approval.chat_session_id,
        "created_at": lambda: (
            approval.created_at.isoformat().replace("+00:00", "Z") if approval.created_at else None
        ),
        "expires_at": lambda: (
            approval.expires_at.isoformat().replace("+00:00", "Z") if approval.expires_at else None
        ),
        "message_id": lambda: approval_extra.get("message_id"),
        "graph_interrupt_id": lambda: approval_extra.get("graph_interrupt_id"),
        "cross_module_id": lambda: derive_cross_module_id(approval),
        "risk_level": lambda: approval_extra.get("risk_level"),
        # 子 agent 嵌套层级字段（Phase E3，approval_parser.py 已透传至 Approval.extra）
        "parent_tool_call_id": lambda: approval_extra.get("parent_tool_call_id"),
        "depth": lambda: approval_extra.get("depth"),
        "agent_name": lambda: approval_extra.get("agent_name"),
        "agent_path": lambda: approval_extra.get("agent_path"),
        # tool_config 展开（前端用于显示 selected_tools / tool_tier）
        "selected_tools": lambda: tool_config.get("selected_tools"),
        "tool_tier": lambda: tool_config.get("tool_tier"),
        "state": lambda: state or approval.state,
    }

    def _get(field: str) -> Any:
        return field_getters[field]()

    # ── tool：工具调用事件统一参数 ──
    if scope == "tool":
        parameters = _get("parameters")
        payload = {
            "tool_call_id": _get("tool_call_id"),
            "tool_name": _get("tool_name") or "unknown",
            "module": _SOURCE_TO_EVENT_SOURCE.get(approval.source, EventSource.CHAT),
            "module_id": _get("source_id") or "",
            "message_id": approval_extra.get("message_id") or "",
            "parameters": parameters if isinstance(parameters, dict) else {},
            "cross_module_id": _get("cross_module_id"),
            "graph_interrupt_id": approval_extra.get("graph_interrupt_id"),
            "risk_level": approval_extra.get("risk_level") or "",
        }
        # subagent_thread_id 透传：子代理工具事件路由标识（approval.extra 由
        # create_approvals_for_interrupts 写入），前端据其将工具卡归入子代理面板。
        if approval_extra.get("subagent_thread_id"):
            payload["subagent_thread_id"] = approval_extra["subagent_thread_id"]
        return payload

    # ── sync：ChatMessage.tool_calls[].approval 同步字段（原 _build_approval_sync_fields）──
    if scope == "sync":
        sync_fields: dict[str, Any] = {
            "state": _get("state"),
            "interrupt_id": _get("interrupt_id"),
        }
        tc_id = approval_extra.get("tool_call_id") or ""
        if tc_id:
            sync_fields["tool_call_id"] = tc_id
        if approval_extra.get("graph_interrupt_id"):
            sync_fields["graph_interrupt_id"] = approval_extra["graph_interrupt_id"]
        # UI 展示字段（V1/V2 根因修复）
        if approval.title:
            sync_fields["title"] = approval.title
        if approval.description:
            sync_fields["description"] = approval.description
        if approval.operation:
            sync_fields["operation"] = approval.operation
        if approval.parameters:
            sync_fields["parameters"] = approval.parameters
        if approval.tool_name:
            sync_fields["tool_name"] = approval.tool_name
        if approval.action:
            sync_fields["action"] = approval.action
        if approval.user_input:
            sync_fields["user_input"] = approval.user_input
        # 路由字段
        if approval.source:
            sync_fields["source"] = approval.source
        if approval.source_id:
            sync_fields["source_id"] = approval.source_id
        if approval.chat_session_id:
            sync_fields["chat_session_id"] = approval.chat_session_id
        # 时间字段（ISO 格式，与 persist scope 一致）
        created_at = _get("created_at")
        if created_at:
            sync_fields["created_at"] = created_at
        expires_at = _get("expires_at")
        if expires_at:
            sync_fields["expires_at"] = expires_at
        # 透传 extra 中的 message_id（前端依赖此字段精确定位消息）
        if approval_extra.get("message_id") is not None:
            sync_fields["message_id"] = approval_extra["message_id"]
        # 透传 extra 中的 risk_level（唯一权威风险等级字段）
        if approval_extra.get("risk_level"):
            sync_fields["risk_level"] = approval_extra["risk_level"]
        # 补齐缺失字段（Task 2.2）：子 agent 嵌套层级 + tool_config 展开，
        # 与事件 payload / 快照 approval payload 对齐（approval_parser.py 已透传至 extra）
        if approval_extra.get("parent_tool_call_id"):
            sync_fields["parent_tool_call_id"] = approval_extra["parent_tool_call_id"]
        if isinstance(approval_extra.get("depth"), int) and approval_extra["depth"] > 0:
            sync_fields["depth"] = approval_extra["depth"]
        if approval_extra.get("agent_name"):
            sync_fields["agent_name"] = approval_extra["agent_name"]
        if isinstance(approval_extra.get("agent_path"), list) and approval_extra["agent_path"]:
            sync_fields["agent_path"] = approval_extra["agent_path"]
        if tool_config.get("selected_tools") is not None:
            sync_fields["selected_tools"] = tool_config["selected_tools"]
        if tool_config.get("tool_tier"):
            sync_fields["tool_tier"] = tool_config["tool_tier"]
        return sync_fields

    # ── broadcast：publish_approval 调用参数（原 _build_approval_event_params）──
    event_source = _SOURCE_TO_EVENT_SOURCE.get(approval.source, EventSource.CHAT)
    extra_fields: dict[str, Any] = {
        "title": approval.title or "",
        "description": approval.description or "",
        "operation": approval.operation or "",
        "action": approval.action or Approval.ACTION_CONFIRM,
    }
    if approval.user_input:
        extra_fields["user_input"] = approval.user_input
    # 透传 extra 中的关键字段到顶层
    if approval_extra.get("message_id") is not None:
        extra_fields["message_id"] = approval_extra["message_id"]
    if approval_extra.get("graph_interrupt_id"):
        extra_fields["graph_interrupt_id"] = approval_extra["graph_interrupt_id"]
    # risk_level 透传（唯一权威风险等级，前端 ToolCallCard 显示高危红名）
    if approval_extra.get("risk_level"):
        extra_fields["risk_level"] = approval_extra["risk_level"]
    # seq 透传：从 ToolCallContext 读取（register 唯一分配点），统一经
    # enrich_entry_seq 写入事件 payload。前端审批占位（isSynthetic）据此在 WS
    # 工具事件到达前获得跨浏览器统一排序依据，与 tool_call_* 事件 payload 的
    # seq 保持一致（同一工具调用排序 key 唯一）。
    service.enrich_entry_seq(extra_fields, _get("tool_call_id") or "")
    # position 透传（Agent 图层嵌套规范 D3）：从 ToolCallContext 读取图层内
    # position 写入事件 payload。前端审批占位（isSynthetic）据此在 WS 工具事件
    # 到达前获得图层内联位置，与 tool_call_* 事件 payload 的 position 一致
    # （刷新后审批恢复的工具卡保持内联布局，不排末尾）。
    service.enrich_entry_position(extra_fields, _get("tool_call_id") or "")
    # 子 agent 嵌套层级字段透传（Phase E3，前端展示完整调用链路）
    if approval_extra.get("parent_tool_call_id"):
        extra_fields["parent_tool_call_id"] = approval_extra["parent_tool_call_id"]
    if isinstance(approval_extra.get("depth"), int) and approval_extra["depth"] > 0:
        extra_fields["depth"] = approval_extra["depth"]
    if approval_extra.get("agent_name"):
        extra_fields["agent_name"] = approval_extra["agent_name"]
    if isinstance(approval_extra.get("agent_path"), list) and approval_extra["agent_path"]:
        extra_fields["agent_path"] = approval_extra["agent_path"]
    # tool_config 透传（前端用于显示 selected_tools/tool_tier）
    if tool_config.get("selected_tools") is not None:
        extra_fields["selected_tools"] = tool_config["selected_tools"]
    if tool_config.get("tool_tier"):
        extra_fields["tool_tier"] = tool_config["tool_tier"]
    # 调用方传入的 extra 覆盖默认值（用于 approved_by 等动态字段）
    if extra:
        extra_fields.update(extra)
    # 已决断标记透传：waiting 状态区分"已批准/已拒绝"
    # resume_approval 对批次内已决断审批写入 extra._approved（True=批准 / False=拒绝），
    # 批次其余工具未决断时该审批广播 waiting。前端据此区分"本工具已审批，等待其余"
    # 与"本工具已拒绝，等待其余"，避免拒绝后仍显示"已审批"误导文案。
    if "_approved" in approval_extra:
        extra_fields["approved"] = approval_extra["_approved"]

    parameters = _get("parameters")
    params = {
        "event_type": _APPROVAL_STATE_TO_EVENT_TYPE.get(_get("state"), EventType.APPROVAL_PENDING),
        "interrupt_id": _get("interrupt_id"),
        "tool_call_id": _get("tool_call_id"),
        "module": event_source,
        "module_id": _get("source_id") or "",
        "state": _get("state"),
        "tool_name": _get("tool_name") or "",
        "message_id": approval_extra.get("message_id") or "",
        "parameters": parameters if isinstance(parameters, dict) else {},
        "cross_module_id": _get("cross_module_id"),
        "graph_interrupt_id": approval_extra.get("graph_interrupt_id"),
        "extra_fields": extra_fields,
        # subagent_thread_id：子代理审批事件定向推送路由标识符（spec D10）
        # 子代理审批记录 extra 中携带，主会话审批为空；publish_approval 据此注入事件顶层
        "subagent_thread_id": approval_extra.get("subagent_thread_id") or "",
    }
    # remaining_pending_count 由 sync/async 双路径计算后注入（默认 _UNSET 不注入）
    if remaining_pending_count is not _UNSET:
        params["extra_fields"]["remaining_pending_count"] = remaining_pending_count
    return params


def _bind_approval_position(approval: Approval, tool_call_id: str) -> None:
    """将 Approval.extra 中的 position 绑定到 ToolCallContext（keep_existing，幂等）。

    position 由 ApprovalMiddleware 在审批请求中携带（Agent 图层嵌套规范 D3），
    用于流式 extractor 参数不流式（tool_call_chunks args 为空串）时受控工具的
    position 兜底——保证审批 WAITING/RUNNING/TIMEOUT 事件携带图层内联位置，
    前端工具卡不排末尾。
    """
    try:
        _pos = (approval.extra or {}).get("position")
        if isinstance(_pos, int) and _pos >= 0:
            service.bind_position(tool_call_id, _pos)
    except Exception as e:
        logger.warning(
            f"[ApprovalService] 绑定 position 失败(非致命): tool_call_id={tool_call_id}, err={e}"
        )


def _register_tool_call_lifecycle_context(approval: Approval, kwargs: dict) -> str:
    """注册 tool_call 生命周期上下文并绑定 position，返回 tool_call_id。"""
    tool_call_id = kwargs["tool_call_id"]
    # 注册上下文（幂等：已存在时不覆盖非空字段，仅补全空字段）
    # risk_level 透传：让 ToolCallContext 持有风险等级，transition 发布事件时
    # 注入到 tool_call_* 事件 payload，前端从工具事件直接获取风险等级
    service.register(
        ToolCallContext(
            tool_call_id=tool_call_id,
            tool_name=kwargs["tool_name"],
            module=kwargs["module"],
            module_id=kwargs["module_id"],
            message_id=kwargs["message_id"],
            parameters=kwargs["parameters"],
            cross_module_id=kwargs["cross_module_id"],
            graph_interrupt_id=kwargs["graph_interrupt_id"],
            risk_level=kwargs.get("risk_level", ""),
            subagent_thread_id=kwargs.get("subagent_thread_id") or "",
        )
    )
    _bind_approval_position(approval, tool_call_id)
    return tool_call_id


def _publish_tool_call_lifecycle_event(approval: Approval, event_type: EventType) -> None:
    """tool_call 生命周期事件统一发布实现（G2 合并：waiting/running/timeout/rejected 单源）。

    通过 tool_call_lifecycle.service 状态机入口发布：
    - register：幂等注册上下文（chat 模块可能已注册，不覆盖非空字段）
    - transition：状态机校验 + 去重 + 内部调用 publish_tool_call_sync（底层传输不变）

    Args:
        approval: 审批记录（tool 事件参数经 build_approval_payload scope="tool" 构造）
        event_type: 目标工具事件（TOOL_CALL_WAITING / RUNNING / TIMEOUT / REJECTED）
    """
    kwargs = build_approval_payload(approval, None, "tool")
    tool_call_id = kwargs["tool_call_id"]
    event_name = event_type.name
    try:
        _register_tool_call_lifecycle_context(approval, kwargs)
        # 状态机转换并发布事件（内部调用 publish_tool_call_sync）
        service.transition(
            tool_call_id,
            event_type,
            parameters=kwargs["parameters"] if isinstance(kwargs["parameters"], dict) else None,
        )
    except PayloadValidationError:
        logger.exception(
            f"[ApprovalService] {event_name} payload 校验失败，终止审批流程: "
            f"interrupt_id={approval.interrupt_id}, tool_name={approval.tool_name}",
        )
        raise  # 审批事件丢失是严重问题，让上层感知
    except Exception as e:
        logger.warning(
            f"[ApprovalService] 发布 {event_name} 事件失败: interrupt_id={approval.interrupt_id}, error={e}"
        )


async def _publish_tool_call_lifecycle_event_async(approval: Approval, event_type: EventType) -> None:
    """tool_call 生命周期事件异步发布（await publish_tool_call，避免 fire-and-forget）。

    子代理审批在独立线程事件循环中执行，approval 广播返回后线程循环立即关闭；
    若沿用同步版 publish_tool_call_sync 的 fire-and-forget 任务，连接会在事件
    尚未发出时被关闭，导致 RedisChannelLayer.group_send 报 Connection closed。
    异步审批链路必须 await transition_async，确保事件发送完成后再退出循环。
    """
    kwargs = build_approval_payload(approval, None, "tool")
    tool_call_id = kwargs["tool_call_id"]
    event_name = event_type.name
    try:
        _register_tool_call_lifecycle_context(approval, kwargs)
        await service.transition_async(
            tool_call_id,
            event_type,
            parameters=kwargs["parameters"] if isinstance(kwargs["parameters"], dict) else None,
        )
    except PayloadValidationError:
        logger.exception(
            f"[ApprovalService] {event_name} payload 校验失败，终止审批流程: "
            f"interrupt_id={approval.interrupt_id}, tool_name={approval.tool_name}",
        )
        raise
    except Exception as e:
        logger.warning(
            f"[ApprovalService] 发布 {event_name} 事件失败(async): "
            f"interrupt_id={approval.interrupt_id}, error={e}"
        )


def publish_tool_call_timeout_event(approval: Approval):
    """发布 TOOL_CALL_TIMEOUT 事件（通过 tool_call_lifecycle.service.transition 状态机入口）。

    审批超时时，除了发布 APPROVAL_TIMEOUT 更新审批面板，
    还需发布 TOOL_CALL_TIMEOUT 让前端 ToolCallCard 显示"审批超时"状态。

    通过 service.register + service.transition 入口发布：
    - register：幂等注册上下文（chat 模块可能已注册，不覆盖非空字段）
    - transition：状态机校验 + 去重 + 内部调用 publish_tool_call_sync（底层传输不变）
    """
    _publish_tool_call_lifecycle_event(approval, EventType.TOOL_CALL_TIMEOUT)


def publish_tool_call_rejected_event(approval: Approval):
    """发布 TOOL_CALL_REJECTED 事件（通过 tool_call_lifecycle.service.transition 状态机入口）。

    用户拒绝工具时，除了发布 APPROVAL_REJECTED 更新审批面板，
    还需发布 TOOL_CALL_REJECTED 让前端 ToolCallCard 显示"已拒绝"状态
    （非触发浏览器依赖该工具终态事件，不依赖审批面板事件）。

    与 ``publish_tool_call_timeout_event`` 对称，是该终态事件的唯一发布出口：
    - register：幂等注册上下文（chat 模块可能已注册，不覆盖非空字段）
    - transition：状态机校验 + 去重 + 内部调用 publish_tool_call_sync（底层传输不变）
    """
    _publish_tool_call_lifecycle_event(approval, EventType.TOOL_CALL_REJECTED)


def publish_tool_call_cancelled_event(approval: Approval):
    """发布 TOOL_CALL_CANCELLED 事件（会话/任务取消收尾统一出口）。

    与 timeout/rejected 终态对称：让所有浏览器的 ToolCallCard 从待审批/等待
    状态收敛为"已取消"，不误显示为"已超时"或"已拒绝"。
    """
    _publish_tool_call_lifecycle_event(approval, EventType.TOOL_CALL_CANCELLED)


def _publish_tool_call_waiting_event(approval: Approval):
    """发布 TOOL_CALL_WAITING 事件（通过 tool_call_lifecycle.service.transition 状态机入口）。

    语义统一：
    - 审批创建时（state=PENDING）发布：表示工具进入"等待审批"状态
    - 同批次场景（state=WAITING）发布：表示工具已审批但同批次还有其他 pending

    这两种语义都通过同一事件表达，前端根据 approval.state 区分展示。

    通过 service.register + service.transition 入口发布：
    - register：幂等注册上下文（chat 模块可能已注册，不覆盖非空字段）
    - transition：状态机校验 + 去重 + 内部调用 publish_tool_call_sync（底层传输不变）
    """
    _publish_tool_call_lifecycle_event(approval, EventType.TOOL_CALL_WAITING)


def _publish_tool_call_running_event(approval: Approval):
    """发布 TOOL_CALL_RUNNING 事件（通过 tool_call_lifecycle.service.transition 状态机入口）。

    审批通过时（state=PROCESSING）发布，表示工具开始执行。
    修复问题 P：审批通过前显示"等待中"，通过后显示"执行中"。

    通过 service.register + service.transition 入口发布：
    - register：幂等注册上下文（chat 模块可能已注册，不覆盖非空字段）
    - transition：状态机校验 + 去重 + 内部调用 publish_tool_call_sync（底层传输不变）
    """
    _publish_tool_call_lifecycle_event(approval, EventType.TOOL_CALL_RUNNING)


def _count_remaining_pending(graph_interrupt_id: str, exclude_interrupt_id: str) -> int:
    """统计同批次剩余 pending 审批数量（sync ORM 查询）。

    供 sync 路径（_resolve_remaining_pending_count_sync）与 async 路径
    （_resolve_remaining_pending_count_async 薄壳，经 sync_to_async 包装复用）
    共享，避免双路径各自内联 ORM 查询导致逻辑漂移。
    """
    return (
        Approval.objects.filter(
            extra__graph_interrupt_id=graph_interrupt_id,
            state=Approval.State.PENDING,
        )
        .exclude(interrupt_id=exclude_interrupt_id)
        .count()
    )


def _remaining_pending_condition(approval: Approval, state: str) -> tuple[str, str] | None:
    """判断是否需要计算 remaining_pending_count。

    Returns:
        需要计算时返回 (graph_interrupt_id, interrupt_id)；否则返回 None（不注入字段）。
    """
    if state != Approval.State.APPROVED:
        return None
    approval_extra = approval.extra if isinstance(approval.extra, dict) else {}
    graph_interrupt_id = approval_extra.get("graph_interrupt_id")
    if not graph_interrupt_id:
        return None
    return graph_interrupt_id, approval.interrupt_id


def _log_remaining_pending_success(approval: Approval, graph_interrupt_id: str, count: int) -> None:
    logger.info(
        f"[ApprovalService] approval_approved 携带 remaining_pending_count="
        f"{count}, interrupt_id={approval.interrupt_id}, gid={graph_interrupt_id}"
    )


def _log_remaining_pending_failure(approval: Approval, err: Exception) -> int:
    """remaining_pending_count 计算失败：记录 ERROR 并回退 0（保证字段不缺失，不再静默吞掉）。"""
    logger.error(
        f"[ApprovalService] 计算 remaining_pending_count 失败，回退为 0: "
        f"interrupt_id={approval.interrupt_id}, error={err}"
    )
    return 0


def _resolve_remaining_pending_count_sync(approval: Approval, state: str) -> Any:
    """同步核心：计算 remaining_pending_count（仅 APPROVED + 批次场景，否则返回 _UNSET）。"""
    condition = _remaining_pending_condition(approval, state)
    if condition is None:
        return _UNSET
    graph_interrupt_id, interrupt_id = condition
    try:
        count = _count_remaining_pending(graph_interrupt_id, interrupt_id)
        _log_remaining_pending_success(approval, graph_interrupt_id, count)
        return count
    except Exception as e:
        return _log_remaining_pending_failure(approval, e)


async def _resolve_remaining_pending_count_async(approval: Approval, state: str) -> Any:
    """异步薄壳（B⑪ 收敛）：整体委托同步核心。

    原实现复制了同步核心的 condition 判断/异常回退骨架，仅 ORM count
    一处经 sync_to_async 包装——骨架逐字重复，存在复制漂移风险。
    现改为薄壳：函数体内运行时引用同步核心（便于测试替换），
    经 sync_to_async 在工作线程执行（async context 直接调 sync ORM
    会被 Django 拒绝，与原修复语义一致）；同步核心修改后异步路径自动同步。
    """
    return await sync_to_async(_resolve_remaining_pending_count_sync)(approval, state)


def _build_approval_event_params(approval: Approval, state: str, extra: dict | None = None) -> dict:
    """构建 publish_approval_sync 调用参数（同步核心，供直接发布与 outbox 补偿复用）。

    统一参数构建出口，确保直接发布与 outbox 补偿使用完全相同的参数集。
    字段逻辑收敛到 build_approval_payload（broadcast scope），本函数仅负责
    remaining_pending_count 的同步计算与注入。
    """
    return build_approval_payload(
        approval,
        state,
        "broadcast",
        extra,
        remaining_pending_count=_resolve_remaining_pending_count_sync(approval, state),
    )


async def _build_approval_event_params_async(approval: Approval, state: str, extra: dict | None = None) -> dict:
    """构建 publish_approval 调用参数（异步薄壳，B⑪ 收敛）。

    原实现与同步版仅 remaining_pending_count 的执行方式不同（sync ORM
    count 在 async context 直接调用会被 Django 拒绝），其余构建逻辑逐字
    复制。现改为薄壳：整体经 sync_to_async 委托同步核心
    _build_approval_event_params——payload 构建为纯函数、count 在工作线程
    执行，输出与原实现完全一致，避免双路径逻辑漂移。
    """
    return await sync_to_async(_build_approval_event_params)(approval, state, extra)


def _create_outbox_entry(approval: Approval, params: dict) -> ApprovalOutboxEntry | None:
    """创建审批事件发件箱条目（Phase C 补偿模式）。

    存储完整的事件参数，供 process_approval_outbox Celery 任务在直接发布失败时重试。
    创建失败不阻塞主流程（仅记日志）。
    """
    event_type = params.get("event_type")
    if event_type is None:
        return None
    try:
        return ApprovalOutboxEntry.objects.create(
            approval=approval,
            event_type=event_type.value if hasattr(event_type, "value") else str(event_type),
            payload=params,
            state=ApprovalOutboxEntry.State.PENDING,
        )
    except Exception as e:
        logger.warning(
            f"[ApprovalService] 创建 outbox 条目失败(非致命): interrupt_id={approval.interrupt_id}, error={e}"
        )
        return None


def _mark_outbox_delivered(outbox_entry: ApprovalOutboxEntry | None) -> None:
    """直接发布成功后标记 outbox 条目为已投递。"""
    if outbox_entry is None:
        return
    try:
        outbox_entry.state = ApprovalOutboxEntry.State.DELIVERED
        outbox_entry.delivered_at = _now()
        outbox_entry.save(update_fields=["state", "delivered_at"])
    except Exception as e:
        logger.debug(f"[ApprovalService] 标记 outbox delivered 失败(非致命): {e}")


def _broadcast_approval_changed(approval: Approval, state: str, extra: dict | None = None):
    """统一发布审批事件（同步版，通过 publish_approval_sync 统一入口）。

    Phase C 集成：双写 + 补偿模式
    1. 构建事件参数（_build_approval_event_params）
    2. 创建 outbox 条目（补偿用）
    3. 尝试直接发布（publish_approval_sync，实时性）
    4. 直接发布成功 → 标记 outbox 为 delivered
    5. 直接发布失败 → outbox 保持 pending，由 Celery 任务补偿

    PayloadValidationError 仍向上抛出（数据错误不可补偿）。
    """
    params = _build_approval_event_params(approval, state, extra)

    # Phase C: 创建 outbox 条目（补偿用，创建失败不阻塞）
    outbox_entry = _create_outbox_entry(approval, params)

    try:
        publish_approval_sync(**params)
        # 直接发布成功，标记 outbox 为已投递
        _mark_outbox_delivered(outbox_entry)
    except PayloadValidationError:
        # 数据校验错误不可补偿，标记 outbox 为 failed 并向上抛出
        if outbox_entry is not None:
            try:
                outbox_entry.state = ApprovalOutboxEntry.State.FAILED
                outbox_entry.error_message = "PayloadValidationError"
                outbox_entry.save(update_fields=["state", "error_message"])
            except Exception:
                # 二次失败（更新 outbox 状态）不掩盖原始 PayloadValidationError
                logger.debug("标记 outbox 为 FAILED 失败", exc_info=True)
        logger.exception(
            f"[ApprovalService] 审批事件 payload 校验失败，终止审批流程: "
            f"state={state}, event_type={params['event_type'].value}, "
            f"interrupt_id={approval.interrupt_id}, tool_name={approval.tool_name}",
        )
        raise  # 审批事件丢失是严重问题，让上层感知
    except Exception as publish_err:
        # 非 payload 错误（如 Redis 连接失败）：outbox 保持 pending，由补偿任务重试
        logger.exception(
            f"[ApprovalService] 审批事件直接发布失败，已写入 outbox 等待补偿: "
            f"state={state}, event_type={params['event_type'].value}, "
            f"interrupt_id={approval.interrupt_id}"
        )
        # 标记 outbox 的错误信息（保持 pending 状态供补偿）
        if outbox_entry is not None:
            try:
                outbox_entry.error_message = str(publish_err)[:500]
                outbox_entry.save(update_fields=["error_message"])
            except Exception:
                # 二次失败（更新 outbox 错误信息）不掩盖原始发布错误
                logger.debug("更新 outbox 错误信息失败", exc_info=True)


async def _broadcast_approval_changed_async(approval: Approval, state: str, extra: dict | None = None):
    """统一发布审批事件（异步版，通过 publish_approval 异步入口）。

    Phase C 集成：与同步版对称的双写 + 补偿模式。
    参数构建复用 _build_approval_event_params_async（B⑪ 薄壳，委托同步核心），
    确保同步/异步路径参数一致。
    outbox 创建使用 sync_to_async 包装（Django ORM 是同步的）。

    真差异判定（B⑪，不可薄壳化合并为 sync_to_async(同步版)）：
    本函数必须 ``await publish_approval`` 在当前事件循环内发布——
    publish_event 内部 _ordered_ensure_future 按 channel 串行化依赖主 loop；
    若经线程包装调用同步版，publish_approval_sync 会落入 async_to_sync
    临时 loop，与主 loop 上的 tool_call 事件失去全局 seq 顺序保证
    （前端按 seq 排序会出现 running 覆盖 completed 等错乱）。
    故 sync/async 双实现为有意保留，差异仅在发布通道的执行上下文。
    """
    from Django_xm.common.realtime_sync import publish_approval

    params = await _build_approval_event_params_async(approval, state, extra)

    outbox_entry = await sync_to_async(_create_outbox_entry)(approval, params)

    try:
        await publish_approval(**params)
        await sync_to_async(_mark_outbox_delivered)(outbox_entry)
    except PayloadValidationError:
        if outbox_entry is not None:
            try:
                outbox_entry.state = ApprovalOutboxEntry.State.FAILED
                outbox_entry.error_message = "PayloadValidationError"
                await sync_to_async(outbox_entry.save)(update_fields=["state", "error_message"])
            except Exception:
                # 二次失败（更新 outbox 状态）不掩盖原始 PayloadValidationError
                logger.debug("异步标记 outbox 为 FAILED 失败", exc_info=True)
        logger.exception(
            f"[ApprovalService] 异步审批事件 payload 校验失败，终止审批流程: "
            f"state={state}, event_type={params['event_type'].value}, "
            f"interrupt_id={approval.interrupt_id}, tool_name={approval.tool_name}",
        )
        raise
    except Exception as publish_err:
        logger.exception(
            f"[ApprovalService] 异步审批事件直接发布失败，已写入 outbox 等待补偿: "
            f"state={state}, event_type={params['event_type'].value}, "
            f"interrupt_id={approval.interrupt_id}"
        )
        if outbox_entry is not None:
            try:
                outbox_entry.error_message = str(publish_err)[:500]
                await sync_to_async(outbox_entry.save)(update_fields=["error_message"])
            except Exception:
                # 二次失败（更新 outbox 错误信息）不掩盖原始发布错误
                logger.debug("异步更新 outbox 错误信息失败", exc_info=True)


def _extract_risk_level(approval: Approval) -> RiskLevel:
    """从 Approval.extra 提取风险等级；缺失或非法时按 CONTROLLED（安全第一）。"""
    approval_extra = approval.extra if isinstance(approval.extra, dict) else {}
    risk_level_str = approval_extra.get("risk_level")
    if risk_level_str:
        try:
            return RiskLevel(risk_level_str)
        except ValueError:
            pass
    return RiskLevel.CONTROLLED


def _approval_created_timestamp(approval: Approval) -> float | None:
    """从 Approval.created_at 提取 Unix 时间戳（供延迟计算）。"""
    if not approval.created_at:
        return None
    try:
        return approval.created_at.timestamp()
    except Exception as e:
        # 失败时延迟指标退化为"未知"，不阻断审批流程，但必须留痕
        logger.debug(
            f"[ApprovalService] 解析 created_at 时间戳失败，延迟指标记为未知: "
            f"interrupt_id={getattr(approval, 'interrupt_id', '?')}, err={e}"
        )
        return None


def _record_metrics_for_state(approval: Approval, state: str) -> None:
    """根据审批状态变更累加可观测性指标（F2）。

    集成点：persist_and_broadcast / persist_and_broadcast_async 末尾统一调用。
    故障隔离：approval_metrics 内部已 try/except，此处不额外捕获。

    状态映射：
        PENDING → on_created（累加 pending + 风险分布）
        APPROVED → on_approved（递减 pending + 记录延迟）
        REJECTED → on_rejected（递减 pending + 记录延迟）
        TIMEOUT → on_timeout（递减 pending + 记录延迟）
        其他状态（PROCESSING/WAITING）→ 不累加（中间态，非终态）
    """
    if state == Approval.State.PENDING:
        risk_level = _extract_risk_level(approval)
        approval_metrics.on_created(risk_level)
    elif state == Approval.State.APPROVED:
        approval_metrics.on_approved(_approval_created_timestamp(approval))
    elif state == Approval.State.REJECTED:
        approval_metrics.on_rejected(_approval_created_timestamp(approval))
    elif state == Approval.State.TIMEOUT:
        approval_metrics.on_timeout(_approval_created_timestamp(approval))
    elif state == Approval.State.CANCELLED:
        approval_metrics.on_cancelled(_approval_created_timestamp(approval))


def persist_and_broadcast(
    approval: Approval,
    state: str,
    extra: dict | None = None,
    suppress_tool_event: bool = False,
):
    """统一状态持久化：DB更新 → Redis同步 → 事件广播 + 工具调用事件联动。

    这是所有审批状态变更的唯一出口，确保三层存储始终一致，并联动发布工具调用事件：
    - state=PENDING：发布 TOOL_CALL_WAITING（工具进入"等待审批"）
    - state=PROCESSING：发布 TOOL_CALL_RUNNING（工具开始执行）
    - state=WAITING：发布 TOOL_CALL_WAITING（同批次还有其他 pending）
    - 终态(approved/rejected/timeout)：写入 Redis processed key，构建终态payload

    Args:
        approval: Approval 模型实例
        state: 目标状态
        extra: 附加数据（透传至事件 payload 与终态 payload）
        suppress_tool_event: 为 True 时跳过工具生命周期事件联动（仅 Redis 同步 +
            审批事件广播）。用于 timeout_approval 的 PROCESSING 中间态——发布
            PROCESSING 后不再发布 RUNNING，避免前端短暂显示"执行中"再变为"超时"。

    修复问题 O/P：审批创建即发布 WAITING（不依赖 batch_size），
                  审批通过即发布 RUNNING（不依赖 stream_helpers 补发）。

    统一底层修复（Z1 次根因）：
    对所有状态（包括 waiting/processing/pending 非终态）调用 sync_approval_state_to_chat_message，
    使 ChatMessage.tool_calls[].approval.state 反映中间态。原实现仅在 complete_approval
    中对终态调用，导致前端 loadSessionDetail 兜底时拿到陈旧 pending 状态而非 waiting。
    修复后：replay 未覆盖的时间窗口内，前端通过 snapshot API 也能拿到正确的中间态。
    """
    # 审批事件广播（统一入口）
    _broadcast_approval_changed(approval, state, extra)

    # 工具调用事件联动（让 ToolCallCard 状态与审批面板分离）
    if not suppress_tool_event:
        if state == Approval.State.PENDING:
            # 审批创建：工具进入"等待审批"状态
            _publish_tool_call_waiting_event(approval)
        elif state == Approval.State.PROCESSING:
            # 审批通过：工具开始执行。
            # 拒绝路径（extra._approved is False）不发布 RUNNING：resume_approval 对
            # 批次最后一个决断（无论批准/拒绝）统一广播 PROCESSING 以触发 LangGraph 恢复，
            # 但拒绝的工具并未执行，发布 RUNNING 会导致工具状态卡"执行中"，
            # 随后拒绝终态化时 running→rejected 被 tool_call_lifecycle 状态机拦截
            # （非法转换），前端永远收不到 tool_call_rejected 事件。
            extra_dict = approval.extra if isinstance(approval.extra, dict) else {}
            if extra_dict.get("_approved") is not False:
                _publish_tool_call_running_event(approval)
        elif state == Approval.State.WAITING:
            # 同批次还有其他 pending：工具保持"等待"状态
            _publish_tool_call_waiting_event(approval)

    # 全状态落库分流：深度研究审批仅写 ResearchTask 权威快照，其他来源写 ChatMessage。
    # 确保非终态（waiting/processing/pending）也回写 DB，刷新/快照兜底能拿到正确中间态。
    # 函数内部有幂等检查，重复调用无副作用；失败不影响主流程。
    try:
        sync_approval_state_to_target(approval, state)
    except Exception as sync_err:
        logger.warning(
            f"[ApprovalService] persist_and_broadcast 同步审批状态到快照失败(非致命): "
            f"interrupt_id={approval.interrupt_id}, state={state}, err={sync_err}"
        )

    # 可观测性指标采集（F2）：按终态/创建态累加计数器，故障隔离不影响主流程
    _record_metrics_for_state(approval, state)


def clean_extra_temp_keys(approval: Approval) -> dict:
    """清理extra中的内部临时字段，返回清理后的extra dict。"""
    extra_data = approval.extra or {}
    if not isinstance(extra_data, dict):
        extra_data = {}
    for key in _TEMP_EXTRA_KEYS:
        extra_data.pop(key, None)
    return extra_data


def _match_tool_call_in_list(tool_calls, approval: Approval):
    """在 tool_calls 列表中查找与 approval 关联的 toolCall。

    匹配策略（与前端 findToolCallById 一致）：
      1. tool_call_id 精确匹配（tc.id 或 tc.tool_call_id 或 tc.approval.tool_call_id）
      2. approval.interrupt_id 匹配（tc.id 或 tc.approval.interrupt_id）
    """
    if not tool_calls:
        return None
    approval_extra = approval.extra if isinstance(approval.extra, dict) else {}
    tool_call_id = approval_extra.get("tool_call_id") or ""
    interrupt_id = approval.interrupt_id or ""

    # 1. tool_call_id 匹配
    if tool_call_id:
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            if (
                tc.get("id") == tool_call_id
                or tc.get("tool_call_id") == tool_call_id
                or (isinstance(tc.get("approval"), dict) and tc["approval"].get("tool_call_id") == tool_call_id)
            ):
                return tc

    # 2. interrupt_id 匹配
    if interrupt_id:
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            if tc.get("id") == interrupt_id:
                return tc
            appr = tc.get("approval")
            if isinstance(appr, dict) and (
                appr.get("interrupt_id") == interrupt_id or appr.get("tool_call_id") == interrupt_id
            ):
                return tc

    return None


def _apply_sync_fields_to_approval(tc: dict, sync_fields: dict[str, Any]) -> bool:
    """将 sync_fields 应用到 tool_call.approval，返回是否有字段变更。

    仅写入非 None 值，后端为权威源（覆盖本地值）。调用方依赖返回值判断是否需要 save。

    Args:
        tc: tool_call 字典（含 approval 字段）
        sync_fields: build_approval_payload(..., scope='sync') 返回的同步字段字典

    Returns:
        bool: 是否有字段变更
    """
    if not isinstance(tc.get("approval"), dict):
        tc["approval"] = {}
    approval_dict = tc["approval"]

    changed = False
    for key, value in sync_fields.items():
        if value is None:
            continue
        if approval_dict.get(key) != value:
            approval_dict[key] = value
            changed = True
    return changed


def sync_approval_state_to_chat_message(approval: Approval, state: str) -> bool:
    """同步审批完整字段到关联 ChatMessage.tool_calls 的 approval。

    根本性修复（V1/V2）：除 state 外，同步 title/description/operation/
    parameters/tool_name/action/user_input 等 UI 字段，确保前端刷新后
    loadSessionDetail 能拿到完整数据，UI 元素不再缺失。

    覆盖全状态链：pending → processing → waiting → approved/rejected/timeout，
    确保刷新后 API 返回的 tool_calls 中 approval 字段反映最新状态与完整 UI 数据。

    深度研究审批通过后，前端非触发浏览器依赖全量同步读取审批状态。
    若后端 Message.tool_calls 中 approval.state 未更新，全量同步会用
    陈旧数据覆盖前端正确的本地状态。

    本函数确保所有审批状态（含 pending 等非终态）被持久化到 Message.tool_calls，
    统一深度研究模式与代理模式的行为（代理模式通过 SSE 流的 _debouncedToolSync
    持续 PATCH）。函数内部有全字段比对幂等检查，重复调用无副作用。

    Args:
        approval: Approval 模型实例
        state: 审批状态（pending/processing/waiting/approved/rejected/timeout）

    Returns:
        bool: 是否成功更新了 Message
    """
    if approval.source == Approval.Source.DEEP_RESEARCH:
        # 深度研究审批归属研究任务域：全状态只落 ResearchTask.tool_calls，
        # 不写入 ChatMessage（聊天消息仅保留 research_task_id 引用）。
        return False

    if not approval.chat_session_id:
        return False

    try:
        from django.apps import apps

        ChatMessage = apps.get_model("chat", "ChatMessage")
    except Exception as e:
        logger.warning(f"[ApprovalService] 获取 ChatMessage 模型失败: {e}")
        return False

    # 查找关联的 ChatMessage
    # 优先通过 research_task_id 查找（深度研究场景）
    # 回退到 session 内最新的 assistant 消息
    chat_msg = None
    if approval.source == Approval.Source.DEEP_RESEARCH and approval.source_id:
        chat_msg = (
            ChatMessage.objects.filter(
                research_task_id=approval.source_id,
                role="assistant",
                is_deleted=False,
            )
            .order_by("-created_at")
            .first()
        )

    if chat_msg is None and approval.chat_session_id:
        chat_msg = (
            ChatMessage.objects.filter(
                session__session_id=approval.chat_session_id,
                role="assistant",
                is_deleted=False,
            )
            .order_by("-created_at")
            .first()
        )

    if chat_msg is None:
        logger.info(
            f"[ApprovalService] sync_approval_state_to_chat_message: 未找到关联 ChatMessage, "
            f"interrupt_id={approval.interrupt_id}, chat_session_id={approval.chat_session_id}"
        )
        return False

    tool_calls = list(chat_msg.tool_calls)
    target_tc = _match_tool_call_in_list(tool_calls, approval)
    if target_tc is None:
        # 重建缺失的 tool_call 项并追加到 tool_calls
        # 根本性修复：原实现 tool_calls 为空时静默 return False，
        # 导致 approval_pending 时（ChatMessage.tool_calls 尚未保存，时序竞态：
        # request_approval_async 在 views_chat.py L716 调用，而 tool_calls 在
        # finally 块 L826-L881 才保存）approval 字段未写入数据库，
        # 前端刷新后 approval UI 字段（title/description/operation 等）缺失。
        # 删除静默返回，让 tool_calls 为空时也进入重建逻辑，确保 approval 字段及时落库。
        # 同时覆盖 tool_calls 非空但未找到匹配项的场景（tool_call_id 不匹配）。
        # 重建条目随下方 chat_msg.tool_calls 一并落库，审批状态以 DB 为准。
        approval_extra = approval.extra if isinstance(approval.extra, dict) else {}
        tool_call_id = approval_extra.get("tool_call_id") or approval.interrupt_id
        target_tc = {
            "id": tool_call_id,
            "tool_call_id": tool_call_id,
            "name": approval.tool_name,
            "args": approval.parameters or {},
            "parameters": approval.parameters or {},
            "input": approval.parameters or {},
            "approval": {},
        }
        # 图层字段补齐（子代理工具卡归集依据）：approval.extra 透传了
        # subagent_thread_id / agent_name / depth / parent_tool_call_id /
        # agent_path（create_approvals_for_interrupts 写入），重建条目据此
        # 还原图层信息，前端 buildSubagentsFromMessage 按 subagent_thread_id
        # 归集子代理工具卡，避免刷新后子代理工具卡脱离子代理卡、按主图层
        # position 切段插入主正文中间（问题 5 修复）。
        for _layer_field in (
            "subagent_thread_id",
            "agent_name",
            "depth",
            "parent_tool_call_id",
            "agent_path",
        ):
            _layer_value = approval_extra.get(_layer_field)
            if _layer_value is not None:
                target_tc[_layer_field] = _layer_value
        # seq 补齐（持久化链路完整性）：重建项统一经 enrich_entry_seq 从
        # ToolCallContext 读取 register 分配的全局递增序号（与 tool_call_* 事件
        # 透传同一来源），确保审批恢复后新追加的 tool_call（如 fs_write_file）
        # 在 API 快照中也带 seq，前端跨浏览器统一排序依据一致（防刷新后工具调用乱序）。
        service.enrich_entry_seq(target_tc, tool_call_id)
        # position 补齐（Agent 图层嵌套规范 D3）：审批恢复后新追加的 tool_call
        # 在 API 快照中也带 position，前端刷新后图层内联布局恢复依据一致
        # （防刷新后工具调用排末尾/乱序）。
        service.enrich_entry_position(target_tc, tool_call_id)
        tool_calls.append(target_tc)
        logger.info(
            f"[ApprovalService] sync_approval_state_to_chat_message: 已重建缺失 tool_call 项, "
            f"msg={chat_msg.id}, interrupt_id={approval.interrupt_id}, "
            f"tool_call_id={tool_call_id}, tool_calls_was_empty={len(tool_calls) == 1}"
        )
        # 继续进入后续的 approval.state 更新逻辑（old_state 为 None，会触发更新）

    # 构造完整同步字段（V1/V2 根因修复：同步全 UI 字段，含嵌套层级与 tool_config 展开）
    sync_fields = build_approval_payload(approval, state, "sync")

    # 全字段比对应用（幂等：无字段变更则跳过写库）
    old_state = target_tc.get("approval", {}).get("state") if isinstance(target_tc.get("approval"), dict) else None
    target_changed = _apply_sync_fields_to_approval(target_tc, sync_fields)

    # B3: 同步 tool_call 顶层 status 字段（与 approval.state 一致），
    # 确保非审批单页（如深度研究快照）也能拿到工具执行状态。
    # 映射值源：common.tool_call_aggregation.STATE_TO_STATUS（唯一权威）。
    mapped_status = STATE_TO_STATUS.get(state, "")
    if mapped_status and target_tc.get("status") != mapped_status:
        target_tc["status"] = mapped_status
        target_changed = True

    if not target_changed and old_state == state:
        # 主字段无变更且 state 未变，跳过写库（保留幂等性）
        return False

    # 同步更新 versions 中的对应 toolCall（全字段）
    versions = chat_msg.versions
    version_updated = False
    if isinstance(versions, list) and versions:
        for ver in versions:
            if not isinstance(ver, dict):
                continue
            ver_tcs = ver.get("tool_calls") or []
            if not ver_tcs:
                continue
            ver_tc = _match_tool_call_in_list(ver_tcs, approval)
            if ver_tc is not None:
                if _apply_sync_fields_to_approval(ver_tc, sync_fields):
                    version_updated = True
                # B3: versions 中也同步 tool_call 顶层 status
                if mapped_status and ver_tc.get("status") != mapped_status:
                    ver_tc["status"] = mapped_status
                    version_updated = True

    # 保存
    update_fields = ["tool_calls"]
    if version_updated:
        update_fields.append("versions")
    chat_msg.tool_calls = tool_calls
    if version_updated:
        chat_msg.versions = versions
    chat_msg.save(update_fields=update_fields)

    logger.info(
        f"[ApprovalService] sync_approval_state_to_chat_message: 已同步审批状态(全字段), "
        f"msg={chat_msg.id}, interrupt_id={approval.interrupt_id}, "
        f"old_state={old_state}, new_state={state}, version_updated={version_updated}"
    )
    return True


def sync_approval_state_to_research_task(approval: Approval, state: str) -> bool:
    """同步审批全状态到深度研究任务快照（ResearchTask.tool_calls）。

    深度研究单一真相源：审批中间态与终态（pending/processing/waiting/approved/
    rejected/timeout/cancelled）均写入 ResearchTask 中同一工具条目；条目缺失时
    按 Approval 元数据重建（含图层字段 / seq / position），保证审批结果刷新后可见。
    """
    if approval.source != Approval.Source.DEEP_RESEARCH or not approval.source_id:
        return False
    try:
        from django.apps import apps

        ResearchTask = apps.get_model("research", "ResearchTask")
    except Exception as e:
        logger.warning(f"[ApprovalService] 获取 ResearchTask 模型失败: {e}")
        return False

    task = ResearchTask.objects.filter(task_id=approval.source_id, is_deleted=False).first()
    if task is None:
        return False

    tool_calls = list(task.tool_calls) if isinstance(task.tool_calls, list) else []
    approval_extra = approval.extra if isinstance(approval.extra, dict) else {}
    target_tc = _match_tool_call_in_list(tool_calls, approval)
    rebuilt = False
    if target_tc is None:
        tool_call_id = approval_extra.get("tool_call_id") or approval.interrupt_id
        target_tc = {
            "id": tool_call_id,
            "tool_call_id": tool_call_id,
            "name": approval.tool_name,
            "args": approval.parameters or {},
            "parameters": approval.parameters or {},
            "input": approval.parameters or {},
            "approval": {},
            "status": "pending",
        }
        for _layer_field in (
            "subagent_thread_id",
            "agent_name",
            "depth",
            "parent_tool_call_id",
            "agent_path",
        ):
            _layer_value = approval_extra.get(_layer_field)
            if _layer_value is not None:
                target_tc[_layer_field] = _layer_value
        service.enrich_entry_seq(target_tc, tool_call_id)
        service.enrich_entry_position(target_tc, tool_call_id)
        tool_calls.append(target_tc)
        rebuilt = True

    sync_fields = build_approval_payload(approval, state, "sync")
    changed = _apply_sync_fields_to_approval(target_tc, sync_fields)

    mapped_status = STATE_TO_STATUS.get(state, "")
    # 拒绝路径的 PROCESSING 只是批次恢复中间态（工具未执行），不得映射 running
    if state == Approval.State.PROCESSING and approval_extra.get("_approved") is False:
        mapped_status = ""
    old_status = target_tc.get("status")
    if mapped_status and old_status != mapped_status and old_status not in ("completed", "failed"):
        target_tc["status"] = mapped_status
        changed = True

    if changed or rebuilt:
        task.tool_calls = tool_calls
        task.save(update_fields=["tool_calls", "updated_at"])
    return changed or rebuilt


def sync_approval_state_to_target(approval: Approval, state: str) -> bool:
    """审批状态落库分流：深度研究审批 → ResearchTask；其他来源 → ChatMessage。"""
    if approval.source == Approval.Source.DEEP_RESEARCH:
        return sync_approval_state_to_research_task(approval, state)
    return sync_approval_state_to_chat_message(approval, state)


async def persist_and_broadcast_async(approval: Approval, state: str, extra: dict | None = None):
    """异步版统一状态持久化（与同步版保持一致的联动逻辑）。

    异步路径下也需要联动发布 TOOL_CALL_WAITING / TOOL_CALL_RUNNING 事件，
    避免异步路径下 ToolCallCard 状态不同步。

    统一底层修复（Z1 次根因）：
    与同步版对称，对所有状态（包括非终态）调用 _sync_approval_state_to_chat_message_async，
    使 ChatMessage.tool_calls[].approval.state 反映中间态。

    真差异判定（B⑪，不可整体薄壳化为 sync_to_async(persist_and_broadcast)）：
    内部 _broadcast_approval_changed_async 与工具事件联动（tool_call_lifecycle
    经 transition_async await publish_tool_call）必须留在当前事件循环执行，
    以保持 per-channel seq 顺序保证（见 _broadcast_approval_changed_async
    docstring）；整体线程化会使这些事件落入 async_to_sync 临时 loop，
    与主 loop 事件失去全局顺序。仅 ORM 段（ChatMessage 同步）经
    sync_to_async 局部包装。其余步骤与同步版逐字对齐属有意保留的双实现。
    """
    await _broadcast_approval_changed_async(approval, state, extra)

    # 工具调用事件联动（与同步版一致）。异步路径必须 await，避免子代理线程
    # 事件循环关闭时 fire-and-forget 任务尚未完成导致 Redis group_send 断连。
    if state == Approval.State.PENDING:
        await _publish_tool_call_lifecycle_event_async(approval, EventType.TOOL_CALL_WAITING)
    elif state == Approval.State.PROCESSING:
        # 与同步版一致：拒绝路径（extra._approved is False）不发布 RUNNING，
        # 避免拒绝工具卡"执行中"且 running→rejected 被状态机拦截。
        extra_dict = approval.extra if isinstance(approval.extra, dict) else {}
        if extra_dict.get("_approved") is not False:
            await _publish_tool_call_lifecycle_event_async(approval, EventType.TOOL_CALL_RUNNING)
    elif state == Approval.State.WAITING:
        await _publish_tool_call_lifecycle_event_async(approval, EventType.TOOL_CALL_WAITING)

    # 全状态落库分流（与同步版对称）：深度研究审批仅写 ResearchTask，其他来源写 ChatMessage。
    try:
        await sync_to_async(sync_approval_state_to_target)(approval, state)
    except Exception as sync_err:
        logger.warning(
            f"[ApprovalService] persist_and_broadcast_async 同步审批状态到快照失败(非致命): "
            f"interrupt_id={approval.interrupt_id}, state={state}, err={sync_err}"
        )

    # 可观测性指标采集（F2）：与同步版对称，故障隔离不影响主流程
    _record_metrics_for_state(approval, state)


def _acquire_lock(lock_key: str) -> bool:
    """获取审批锁（Redis SET NX）。

    lock_key 为批次维度（graph_interrupt_id）或单审批维度（interrupt_id）。
    批次级锁是批量审批并发竞态的根因修复：同批次工具确认必须串行，
    最后一个获取锁的请求才能看到兄弟全部落库并触发批次恢复。
    """
    redis_client = get_redis_client()
    full_key = f"{APPROVAL_LOCK_PREFIX}{lock_key}"
    return bool(redis_client.set(full_key, "1", nx=True, ex=APPROVAL_LOCK_TTL))


def _acquire_lock_with_retry(lock_key: str, retries: int = 20, delay: float = 0.1) -> bool:
    """带短重试的锁获取：并发确认（同批次多个工具同时提交）时，
    批次锁被他人持有则短暂等待重试，避免确认请求被幂等丢弃导致批次永不完成。"""
    import time as _time

    for _ in range(retries):
        if _acquire_lock(lock_key):
            return True
        _time.sleep(delay)
    return False


def release_lock(lock_key: str):
    redis_client = get_redis_client()
    full_key = f"{APPROVAL_LOCK_PREFIX}{lock_key}"
    redis_client.delete(full_key)


# ── 公开 API ──────────────────────────────────────────────

# ApprovalMiddleware 创建的审批请求中需要透传到 Approval.extra 的字段。
# 这些字段不在 Approval 模型字段中，但前端 / 事件 payload 需要它们做展示和审计。
# risk_level: 风险等级（safe/controlled/high，唯一权威）
# parent_tool_call_id/depth/agent_name/agent_path: 子 agent 嵌套层级（Phase E3）
_EXTRA_PASSTHROUGH_FIELDS = (
    "risk_level",
    "parent_tool_call_id",
    "depth",
    "agent_name",
    "agent_path",
    "graph_interrupt_id",
    "langgraph_resume_id",
    # subagent_thread_id：子代理 SSE 定向推送路由标识符（spec D10）
    "subagent_thread_id",
    # position：middleware 在审批请求中携带的图层内 position（Agent 图层嵌套规范 D3）。
    # 透传写入 Approval.extra，approval_service 发布工具事件时绑定到 ToolCallContext，
    # 审批 WAITING/RUNNING 事件携带 position（受控工具 extractor 参数不流式时兜底）。
    "position",
)


def build_approval_extra(
    data: dict[str, Any],
    *,
    tool_call_id: str = "",
    graph_interrupt_id: str = "",
    langgraph_resume_id: str = "",
    message_id: str = "",
    base_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建 Approval.extra 的统一出口（chat / deep_research 共用）。

    所有通过 ``request_approval_async`` 创建审批的模块都应调用此函数，
    确保 extra 中携带完整元数据，供后端 resume 端点（ChatApprovalResume /
    deep_research resume）重建 agent 时读取工具/模型配置，以及前端事件
    payload 读取路由 ID。

    参数说明：
        data: 请求配置 dict（含 tool_config / model_config 等字段）
        tool_call_id: 工具调用 ID（= approval.interrupt_id）
        graph_interrupt_id: 批次 UUID（批量审批分组键）
        langgraph_resume_id: LangGraph Interrupt.id（Command(resume=) KEY）
        message_id: 关联的 chat message ID（前端精确定位消息）
        base_extra: 审批中断解析时已携带的额外字段（如 risk_level / depth 等）

    Returns:
        扁平 dict，作为 Approval.extra 持久化。
    """
    extra: dict[str, Any] = dict(base_extra or {})

    # ── 核心路由 ID ──
    if tool_call_id:
        extra.setdefault("tool_call_id", tool_call_id)
    if graph_interrupt_id:
        extra.setdefault("graph_interrupt_id", graph_interrupt_id)
    if langgraph_resume_id:
        extra.setdefault("langgraph_resume_id", langgraph_resume_id)
    if message_id:
        extra.setdefault("message_id", message_id)

    # ── 工具配置（审批恢复时 ChatApprovalResume 重建 agent 的工具集）──
    # 审批由工具调用触发，恢复时必须能重建原工具集：显式 use_tools=False 才关闭，
    # 其余（含 data=None、空 dict）一律保留 True。这里不跑七信号真值表——审批
    # 场景的"工具已启用"是先验事实，七信号判定属于请求入口的职责。
    approval_data = data or {}
    explicit_use_tools = approval_data.get("use_tools")
    use_tools = bool(explicit_use_tools) if explicit_use_tools is not None else True

    extra.setdefault(
        "tool_config",
        {
            "use_tools": use_tools,
            "use_web_search": approval_data.get("use_web_search", False),
            "use_mcp": bool(approval_data.get("use_mcp", False)) or bool(approval_data.get("selected_mcp_servers")),
            "selected_mcp_servers": approval_data.get("selected_mcp_servers"),
            "selected_tools": approval_data.get("selected_tools"),
            "use_knowledge_base": approval_data.get("use_knowledge_base", False),
            "selected_knowledge_bases": approval_data.get("selected_knowledge_bases", []),
            "tool_tier": approval_data.get("tool_tier", "standard"),
        },
    )

    # ── 模型配置（审批恢复时重建相同模型的 LLM 实例）──
    extra.setdefault(
        "model_config",
        {
            "provider_id": approval_data.get("provider_id"),
            "model_name": approval_data.get("model_name"),
            "use_deep_thinking": approval_data.get("use_deep_thinking", False),
            "special_params": approval_data.get("special_params"),
            "temperature": approval_data.get("temperature"),
            "max_tokens": approval_data.get("max_tokens"),
        },
    )

    return extra


def _merge_passthrough_fields(approval_data: dict[str, Any], extra_data: dict[str, Any]) -> dict[str, Any]:
    """将 risk_level 和子 agent 嵌套字段从 approval_data 透传到 extra_data。

    ApprovalMiddleware 创建的审批请求包含 risk_level 和嵌套层级字段，
    这些字段不在 Approval 模型字段中，需要保存到 extra JSON 字段，
    供 build_approval_payload（broadcast/sync scope）发布到事件 payload 顶层，
    以及 build_approval_index_item 供快照 API 返回。

    已存在 extra_data 中的字段不覆盖（保留先注册的值）。
    """
    for field in _EXTRA_PASSTHROUGH_FIELDS:
        val = approval_data.get(field)
        if val is None or val in ("", []):
            continue
        if not extra_data.get(field):
            extra_data[field] = val
    return extra_data


def prepare_approval_data(
    source: str,
    interrupt_id: str,
    approval_data: dict[str, Any],
) -> tuple[dict[str, Any], Any, Any]:
    """approval_data 标准化（纯 Python，无网络副作用，单条/批量两条路径共用）。

    - chat 模块强制校验 chat_session_id（事件路由依赖，M2）；
    - 顶层 message_id 合并进 extra，供 persist scope 提取到广播 payload 顶层
      （前端依赖 payload.message_id 精确定位消息，深度研究审批场景）；
    - 透传 risk_level 和子 agent 嵌套字段到 extra（Phase F1 + E3）；
    - seq 补齐（持久化链路完整性）：统一经 enrich_entry_seq 从 ToolCallContext
      读取 register 分配的全局递增序号写入 Approval.extra，使深度研究模块
      loadHistory 刷新后重建的 toolCall 带 seq；
    - position 补齐（Agent 图层嵌套规范 D3）：写入 Approval.extra，使深度研究
      模块 loadHistory（Approval 为唯一持久化来源）刷新后重建的 toolCall 带
      position，前端图层内联布局恢复依据一致（防刷新后工具调用排末尾/乱序）；
    - M4：expires_at = now + APPROVAL_TIMEOUT_SECONDS。

    Returns:
        (标准化后的 approval_data 浅拷贝（extra 为合并后的新 dict）, now_ts, expires_at)
    """
    # chat 模块强制要求 chat_session_id（事件路由依赖，M2）
    if source == Approval.Source.CHAT:
        chat_session_id = approval_data.get("session_id")
        if not chat_session_id:
            logger.error(
                f"[ApprovalService] chat 模块审批缺少 chat_session_id，拒绝创建: "
                f"interrupt_id={interrupt_id}"
            )
            raise ValueError(f"chat 模块审批必须显式传入 session_id，interrupt_id={interrupt_id}")
    normalized = dict(approval_data)
    extra_data = dict(approval_data.get("extra", {}) or {})
    top_message_id = approval_data.get("message_id")
    if top_message_id and not extra_data.get("message_id"):
        extra_data["message_id"] = top_message_id
    # 透传 risk_level 和子 agent 嵌套字段到 extra（Phase F1 + E3）
    # 注：position 已含于 _EXTRA_PASSTHROUGH_FIELDS，approval_data 顶层携带
    # （approval_batch 已透传 middleware 计算的图层内 position）时自动写入 extra，
    # 供 _bind_approval_position 绑定 ToolCallContext，审批事件携带 position。
    _merge_passthrough_fields(approval_data, extra_data)
    # seq 补齐（持久化链路完整性）：与同步版 request_approval 一致，统一经
    # enrich_entry_seq 从 ToolCallContext 读取 register 分配的全局递增序号写入
    # Approval.extra，使深度研究模块 loadHistory 刷新后重建的 toolCall 带 seq。
    service.enrich_entry_seq(
        extra_data,
        extra_data.get("tool_call_id") or approval_data.get("tool_call_id") or interrupt_id,
    )
    # position 补齐（Agent 图层嵌套规范 D3）：写入 Approval.extra，使深度研究
    # 模块 loadHistory（Approval 为唯一持久化来源）刷新后重建的 toolCall 带
    # position，前端图层内联布局恢复依据一致（防刷新后工具调用排末尾/乱序）。
    service.enrich_entry_position(
        extra_data,
        extra_data.get("tool_call_id") or approval_data.get("tool_call_id") or interrupt_id,
    )
    normalized["extra"] = extra_data

    # M4: 创建时设置 expires_at = now + APPROVAL_TIMEOUT_SECONDS
    from django.utils import timezone as _tz

    now_ts = _tz.now()
    expires_at = now_ts + timedelta(seconds=APPROVAL_TIMEOUT_SECONDS)
    return normalized, now_ts, expires_at


def create_approval_record(
    source: str,
    source_id: str,
    interrupt_id: str,
    approval_data: dict[str, Any],
    *,
    now_ts: Any,
    expires_at: Any,
    user_id: int | None = None,
) -> Approval:
    """审批行落库单实现（纯 DB 同步操作，无 Redis/网络副作用）。

    update_or_create（interrupt_id 幂等键）；复用已存在行时重置
    created_at / expires_at（M16）。供 request_approval_async（单条即时广播）
    与 create_approvals_for_interrupts（批量事务，整批同生共死，REL-04）共用；
    PENDING 待办列表与广播由调用方在 DB 提交后执行（事务内禁止网络调用）。
    """
    approval, created = Approval.objects.update_or_create(
        interrupt_id=interrupt_id,
        defaults={
            "source": source,
            "source_id": source_id,
            "chat_session_id": approval_data.get("session_id"),
            "user_id": user_id,
            "tool_name": approval_data.get("tool_name", ""),
            "title": approval_data.get("title", ""),
            "description": approval_data.get("description", ""),
            "action": approval_data.get("action", Approval.ACTION_CONFIRM),
            "operation": approval_data.get("operation", ""),
            "parameters": approval_data.get("parameters", {}),
            "state": Approval.State.PENDING,
            "user_input": None,
            "extra": approval_data.get("extra", {}),
            "resolved_at": None,
            "expires_at": expires_at,
        },
    )
    if not created:
        # M16: 复用 interrupt_id 时同步重置 created_at 和 expires_at
        approval.created_at = now_ts
        approval.expires_at = expires_at
        approval.save(update_fields=["created_at", "expires_at"])
    return approval


async def broadcast_approval_pending(approval: Approval) -> None:
    """PENDING 阶段广播收尾（网络调用，必须在 DB 提交后执行）。

    从 request_approval_async 拆出（REL-04：批量创建事务内禁止网络调用，
    发布/广播移到事务提交后逐条执行）：
    统一发布出口（与 persist_and_broadcast_async 其他调用方一致，消除双轨发布）：
    PENDING 广播 + TOOL_CALL_WAITING 联动（问题 O/P）+ ChatMessage.tool_calls
    中间态回写（Z1）+ metrics 采集，全部由统一出口完成。
    覆盖 M16 复用 interrupt_id 重新发起审批场景。
    """
    await persist_and_broadcast_async(approval, Approval.State.PENDING)
    logger.info(
        f"[ApprovalService] 异步发起审批: source={approval.source}, source_id={approval.source_id}, "
        f"interrupt_id={approval.interrupt_id}, tool={approval.tool_name}"
    )


async def request_approval_async(
    source: str,
    source_id: str,
    interrupt_id: str,
    approval_data: dict[str, Any],
    *,
    user_id: int | None = None,
) -> Approval:
    """异步发起审批（单条入口）：标准化 + 落库 + PENDING 待办/广播。

    DB 落库与 Redis 收尾已拆分为 create_approval_record / broadcast_approval_pending
    （approval_batch 批量事务路径复用），本函数保持原单条语义不变。
    """
    approval_data, now_ts, expires_at = prepare_approval_data(source, interrupt_id, approval_data)
    approval = await sync_to_async(create_approval_record)(
        source,
        source_id,
        interrupt_id,
        approval_data,
        now_ts=now_ts,
        expires_at=expires_at,
        user_id=user_id,
    )
    await broadcast_approval_pending(approval)
    return approval


def resume_approval(
    interrupt_id: str,
    approved: bool,
    user_input: str | None = None,
    approved_by: Any | None = None,
) -> dict[str, Any]:
    """将审批从 pending 转为 processing，设置resume_value，广播processing事件。

    幂等处理：
    - 审批不存在：返回 not_found=True（调用方决定如何响应）
    - 审批已是终态(approved/rejected/timeout)：返回 idempotent=True
    - 审批已是processing：返回 idempotent=True（正在处理中）
    - 审批锁被其他线程持有：返回 idempotent=True（并发请求）
    - 深度研究场景 SETNX 锁被持有：返回 idempotent=True, state=processing（并发恢复）

    Args:
        approved_by: 审批操作用户（User 实例或 None），用于 approved_by 字段持久化。
    """
    try:
        approval = Approval.objects.get(interrupt_id=interrupt_id)
    except Approval.DoesNotExist:
        logger.info(f"[ApprovalService] 审批记录不存在: interrupt_id={interrupt_id}")
        return {
            "approval": None,
            "resume_value": None,
            "stream_generator": None,
            "idempotent": True,
            "not_found": True,
        }

    if approval.state in (
        Approval.State.APPROVED,
        Approval.State.REJECTED,
        Approval.State.TIMEOUT,
        Approval.State.CANCELLED,
    ):
        if approval.state == Approval.State.TIMEOUT:
            # N-1 组合项③：超时后到达的用户确认被幂等丢弃，记 warning 明示
            # （前端经响应 state=timeout + message 获知，见 views._build_idempotent_data）
            logger.warning(
                f"[ApprovalService] 审批已超时，此次确认未生效(幂等丢弃): "
                f"interrupt_id={interrupt_id}, approved={approved}"
            )
        logger.info(f"[ApprovalService] 审批已终态，幂等返回: interrupt_id={interrupt_id}, state={approval.state}")
        return {
            "approval": approval,
            "resume_value": None,
            "stream_generator": None,
            "idempotent": True,
        }

    if approval.state == Approval.State.PROCESSING:
        logger.info(f"[ApprovalService] 审批处理中(state={approval.state})，幂等返回: interrupt_id={interrupt_id}")
        return {
            "approval": approval,
            "resume_value": None,
            "stream_generator": None,
            "idempotent": True,
            "state": approval.state,
        }

    # 批次级锁（批量审批并发竞态根因修复）：锁粒度从单审批（interrupt_id）提升为
    # 批次（graph_interrupt_id）。原按 interrupt_id 加锁时，同批次多工具并发确认
    # 各持独立锁，事务隔离下彼此读不到对方未提交的 state 更新 → 都判定"还有 pending
    # 兄弟" → 全部置 waiting → 批次永不完成（无最后确认者触发恢复）。
    # 批次锁使同批次确认串行，最后一个获取锁的请求必然看到兄弟全部落库。
    extra_data = approval.extra or {}
    if not isinstance(extra_data, dict):
        extra_data = {}
    graph_interrupt_id = extra_data.get("graph_interrupt_id")
    lock_key = graph_interrupt_id or interrupt_id

    # 锁被持有（并发）时短重试而非直接幂等丢弃，保证并发点击的确认请求都能被处理
    if not _acquire_lock_with_retry(lock_key):
        logger.info(f"[ApprovalService] 审批锁已被持有，幂等返回: lock_key={lock_key}")
        return {
            "approval": approval,
            "resume_value": None,
            "stream_generator": None,
            "idempotent": True,
        }

    try:
        # 获取锁后重读审批（并发下状态可能已变化）
        try:
            approval = Approval.objects.get(interrupt_id=interrupt_id)
        except Approval.DoesNotExist:
            release_lock(lock_key)
            logger.info(f"[ApprovalService] 锁内重读审批不存在: interrupt_id={interrupt_id}")
            return {
                "approval": None,
                "resume_value": None,
                "stream_generator": None,
                "idempotent": True,
                "not_found": True,
            }
        if approval.state in (
            Approval.State.APPROVED,
            Approval.State.REJECTED,
            Approval.State.TIMEOUT,
            Approval.State.CANCELLED,
        ):
            if approval.state == Approval.State.TIMEOUT:
                # 锁内重读到超时终态（等待锁期间被 cleanup/自愈终态化）：同样明示确认被丢弃
                logger.warning(
                    f"[ApprovalService] 审批已超时，此次确认未生效(锁内重读幂等丢弃): "
                    f"interrupt_id={interrupt_id}, approved={approved}"
                )
            release_lock(lock_key)
            return {
                "approval": approval,
                "resume_value": None,
                "stream_generator": None,
                "idempotent": True,
            }

        if not approved:
            resume_value = False
        elif approval.action == Approval.ACTION_CONFIRM_WITH_INPUT:
            resume_value = user_input if user_input is not None else ""
        else:
            resume_value = True

        # 批量审批场景：检查同批次是否还有其他 pending
        # - 有：设 state=waiting，广播相应 approval_* 事件，让所有浏览器看到"等待其他工具"提示
        # - 无：设 state=processing，广播 approval_processing 事件，触发 LangGraph 恢复
        extra_data = approval.extra or {}
        if not isinstance(extra_data, dict):
            extra_data = {}
        graph_interrupt_id = extra_data.get("graph_interrupt_id")

        # waiting 状态锁内复查（状态机完整性补全）：并发确认时可能有请求在
        # 兄弟尚未落库时置 waiting，其后无任何请求再检查批次。此处复查：
        # 批次已完整（无 PENDING 兄弟）→ 升级 processing 并触发恢复，杜绝永久卡 waiting。
        if approval.state == Approval.State.WAITING:
            has_pending = False
            if graph_interrupt_id:
                has_pending = Approval.objects.filter(
                    extra__graph_interrupt_id=graph_interrupt_id,
                    state=Approval.State.PENDING,
                ).exists()
            if has_pending:
                release_lock(lock_key)
                logger.info(
                    f"[ApprovalService] waiting 复查仍有兄弟 pending，保持等待: "
                    f"interrupt_id={interrupt_id}, graph_interrupt_id={graph_interrupt_id}"
                )
                return {
                    "approval": approval,
                    "resume_value": None,
                    "stream_generator": None,
                    "idempotent": True,
                    "state": Approval.State.WAITING,
                }
            approval.state = Approval.State.PROCESSING
            approval.save(update_fields=["state"])
            persist_and_broadcast(approval, Approval.State.PROCESSING)
            release_lock(lock_key)
            logger.info(
                f"[ApprovalService] waiting 复查批次完整，升级 processing 恢复: "
                f"interrupt_id={interrupt_id}, graph_interrupt_id={graph_interrupt_id}"
            )
            return {
                "approval": approval,
                "resume_value": extra_data.get("_resume_value", resume_value),
                "stream_generator": None,
            }

        logger.info(
            f"[ApprovalService] _check_batch: interrupt_id={interrupt_id}, "
            f"graph_interrupt_id={graph_interrupt_id}, "
            f"approval.state={approval.state}, "
            f"approval.source={approval.source}, "
            f"extra_keys={list(extra_data.keys())[:10]}"
        )

        has_pending_siblings = False
        if graph_interrupt_id:
            pending_siblings = Approval.objects.filter(
                extra__graph_interrupt_id=graph_interrupt_id,
                state=Approval.State.PENDING,
            ).exclude(interrupt_id=interrupt_id)
            has_pending_siblings = pending_siblings.exists()
            logger.info(
                f"[ApprovalService] sibling_check: interrupt_id={interrupt_id}, "
                f"graph_interrupt_id={graph_interrupt_id}, "
                f"sibling_count={pending_siblings.count()}, "
                f"has_pending={has_pending_siblings}"
            )

        broadcast_state = Approval.State.WAITING if has_pending_siblings else Approval.State.PROCESSING

        approval.state = broadcast_state
        approval.user_input = user_input
        if approved_by is not None:
            approval.approved_by = approved_by
        extra_data["_resume_value"] = resume_value
        extra_data["_approved"] = approved
        approval.extra = extra_data
        approval.save(update_fields=["state", "user_input", "approved_by", "extra"])

        persist_and_broadcast(approval, broadcast_state)

        # TOOL_CALL_WAITING / TOOL_CALL_RUNNING 已由 persist_and_broadcast 统一联动发布：
        # - broadcast_state=WAITING 时发布 TOOL_CALL_WAITING（同批次还有 pending）
        # - broadcast_state=PROCESSING 时发布 TOOL_CALL_RUNNING（工具开始执行）
        # 此处不再重复调用 _publish_tool_call_waiting_event

        logger.info(
            f"[ApprovalService] 恢复审批: interrupt_id={interrupt_id}, "
            f"approved={approved}, source={approval.source}, "
            f"state={broadcast_state}, has_pending_siblings={has_pending_siblings}"
        )

        # waiting 状态：同批次还有其他 pending，不触发恢复流程，直接返回
        # processing 状态：同批次已全部审批完成（或无批次），继续恢复流程
        # 批次级锁在返回前释放，避免阻塞同批次后续确认请求
        if has_pending_siblings:
            release_lock(lock_key)
            return {
                "approval": approval,
                "resume_value": resume_value,
                "stream_generator": None,
                "state": "waiting",
            }

        release_lock(lock_key)
        return {
            "approval": approval,
            "resume_value": resume_value,
            "stream_generator": None,
        }
    except Exception:
        release_lock(lock_key)
        raise


def complete_approval(
    interrupt_id: str,
    state: str,
    extra: dict | None = None,
):
    """将审批从 processing 转为终态(approved/rejected/timeout)。

    清理extra中的内部临时字段，持久化终态到Redis，广播终态事件，释放审批锁。
    若审批记录不存在则静默跳过（幂等）。

    同步清理同批次 graph_interrupt_id 下所有 waiting 状态的 sibling，
    避免 sibling 永久卡在 waiting 状态（Bug 1&6 根因修复）。
    """
    try:
        approval = Approval.objects.get(interrupt_id=interrupt_id)
    except Approval.DoesNotExist:
        logger.warning(f"[ApprovalService] 完成审批失败: 记录不存在, interrupt_id={interrupt_id}")
        return

    approval.state = state
    approval.resolved_at = _now()
    approval.extra = clean_extra_temp_keys(approval)
    if extra:
        approval.extra.update(extra)
    approval.save(update_fields=["state", "resolved_at", "extra"])

    persist_and_broadcast(approval, state, extra)
    # 工具卡片显示"已拒绝"状态（与审批面板分离）：拒绝终态需额外发布
    # TOOL_CALL_REJECTED，供非触发浏览器经工具终态事件同步（与 timeout 对称）。
    if state == Approval.State.REJECTED:
        publish_tool_call_rejected_event(approval)
    # 锁 key 与 resume_approval 对称：批次维度（graph_interrupt_id）或单审批维度
    graph_interrupt_id = ""
    if isinstance(approval.extra, dict):
        graph_interrupt_id = approval.extra.get("graph_interrupt_id", "")
    release_lock(graph_interrupt_id or interrupt_id)

    # 统一底层修复（Z1）：sync_approval_state_to_chat_message 已由 persist_and_broadcast
    # 统一调用（对所有状态包括终态），此处不再重复调用。原实现的显式调用已合并到
    # persist_and_broadcast 中，避免双重调用与代码冗余，符合"单一数据源"原则。

    # 委托 ApprovalLifecycleService 统一终态化同批次 siblings（根因 C 修复）
    # 三模块共享同一份代码，删除散落的 _finalize_waiting_siblings_* 实现
    try:
        from Django_xm.apps.approvals.services.approval_lifecycle import service as approval_lifecycle_service

        approval_lifecycle_service.complete_batch(
            graph_interrupt_id,
            interrupt_id,
            state,
        )
    except Exception as sib_err:
        logger.warning(
            f"[ApprovalService] 批量终态化失败(非致命): "
            f"interrupt_id={interrupt_id}, graph_interrupt_id={graph_interrupt_id}, "
            f"err={sib_err}"
        )

    logger.info(f"[ApprovalService] 完成审批: interrupt_id={interrupt_id}, state={state}")


def timeout_approval(interrupt_id: str, dispatch_resume: bool = True):
    """审批超时处理：pending→processing(resume_value=TIMEOUT_DECISION)→终态 TIMEOUT。

    超时后设置 resume_value=TIMEOUT_DECISION（而非 False），让 ApprovalMiddleware
    能区分"用户拒绝"和"审批超时"，注入"工具运行失败：审批超时"的 ToolMessage，
    agent 收到后可调整策略继续执行。

    事件驱动化：审批落库终态 TIMEOUT + 发布 approval_timeout 实时事件后，
    发布 Redis 信令唤醒执行服务挂起协程（chat / deep_research 同构）；
    执行器收到信令后重新 collect 校验批次完整性，未全部决断则继续挂起。

    Args:
        interrupt_id: 审批中断 ID（tool_call_id）
        dispatch_resume: 是否触发恢复。自愈/批次判定的内部调用传 False
            （仅终态化，不进入恢复分支），避免递归触发；事件已统一发布。
    """
    from Django_xm.common.constants import TIMEOUT_DECISION

    try:
        approval = Approval.objects.get(interrupt_id=interrupt_id)
    except Approval.DoesNotExist:
        logger.warning(f"[ApprovalService] 超时处理失败: 记录不存在, interrupt_id={interrupt_id}")
        return

    if approval.state != Approval.State.PENDING:
        return

    # 锁 key 与 resume_approval 对称：批次维度（graph_interrupt_id）或单审批维度
    extra_data = approval.extra or {}
    if not isinstance(extra_data, dict):
        extra_data = {}
    graph_interrupt_id = extra_data.get("graph_interrupt_id")
    lock_key = graph_interrupt_id or interrupt_id

    if not _acquire_lock(lock_key):
        logger.info(f"[ApprovalService] 超时处理跳过: 锁已被持有, lock_key={lock_key}")
        return

    try:
        # D-5 竞态修复：拿锁后重读 state（对齐 resume_approval 锁内重读模式）。
        # 锁外读到 PENDING 后、拿锁前，用户可能已 resume_approval 置 APPROVED；
        # 若不重读，后续无条件写 PROCESSING→TIMEOUT 会覆盖用户决断。
        # 非 PENDING 一律幂等放弃（含 APPROVED/REJECTED/WAITING/PROCESSING/TIMEOUT）。
        try:
            approval = Approval.objects.get(interrupt_id=interrupt_id)
        except Approval.DoesNotExist:
            logger.info(f"[ApprovalService] 锁内重读审批不存在: interrupt_id={interrupt_id}")
            return
        if approval.state != Approval.State.PENDING:
            logger.info(
                f"[ApprovalService] 超时处理幂等放弃(锁内重读非 PENDING): "
                f"interrupt_id={interrupt_id}, state={approval.state}"
            )
            return

        approval.state = Approval.State.PROCESSING
        extra_data = approval.extra or {}
        if not isinstance(extra_data, dict):
            extra_data = {}
        # 使用 TIMEOUT_DECISION 而非 False，让 middleware 能识别超时并注入超时 ToolMessage
        extra_data["_resume_value"] = TIMEOUT_DECISION
        extra_data["_approved"] = False
        extra_data["_timeout"] = True
        approval.extra = extra_data
        approval.save(update_fields=["state", "extra"])

        # 统一发布出口（与 persist_and_broadcast 其他调用方一致，消除"绕过统一出口"的
        # PROCESSING 联动语义不一致）：
        # 1. 先持久化 PROCESSING（suppress_tool_event=True：仅 Redis 同步 + APPROVAL_PROCESSING
        #    广播，不联动发布 TOOL_CALL_RUNNING，避免前端短暂显示"执行中"再变为"超时"）
        persist_and_broadcast(approval, Approval.State.PROCESSING, suppress_tool_event=True)

        # 2. 终态：APPROVAL_TIMEOUT（审批面板显示"审批已超时"）。
        #    Redis 终态持久化、ChatMessage.tool_calls 同步（Z1）与 metrics 均由统一出口完成。
        persist_and_broadcast(approval, Approval.State.TIMEOUT, extra={"timeout": True})
        # DB 终态化：persist_and_broadcast 只写 Redis+广播、不更新 DB，
        # 显式将 DB 状态更新为 TIMEOUT，保证 DB 与 Redis/前端语义一致。
        # 执行器 collect_batch_decisions 以 DB 状态为准，
        # DB 停留在 PROCESSING 会把"超时"误判为"已批准"（resolved=True），
        # 且下一次 cleanup 不再扫描（非 pending），造成终态不可达。
        approval.state = Approval.State.TIMEOUT
        approval.save(update_fields=["state"])

        # 工具卡片显示"审批超时"状态（与审批面板分离）
        publish_tool_call_timeout_event(approval)

        logger.info(
            f"[ApprovalService] 审批超时处理(超时): interrupt_id={interrupt_id}, "
            f"source={approval.source}, source_id={approval.source_id}"
        )

        if not dispatch_resume:
            # 自愈/批次判定内部调用：仅终态化，不触发恢复；执行器轮询 DB 最终一致。
            return

        try:
            from Django_xm.apps.approvals.services.approval_gateway import gateway

            gateway.route_timeout(approval, resume_value=TIMEOUT_DECISION)
            logger.info(
                f"[ApprovalService] 超时恢复已路由: source={approval.source}, "
                f"source_id={approval.source_id}, interrupt_id={interrupt_id}"
            )
        except Exception:
            # 信令发布失败不阻断：审批已落库 TIMEOUT 终态，执行器轮询 DB 最终一致
            logger.exception(
                f"[ApprovalService] 超时恢复路由失败: interrupt_id={interrupt_id}"
            )
    except Exception:
        # 异常吞掉不向上传播（既有语义：cleanup beat / 执行器自愈调用方各自兜底），
        # 锁释放收敛到 finally：成功、dispatch_resume=False 早退、异常三条退出路径
        # 统一释放，杜绝批次锁泄漏 300s TTL（N-1：同批次兄弟超时/确认被残留锁阻塞）。
        logger.exception("[ApprovalService] 超时处理异常")
    finally:
        release_lock(lock_key)


def cancel_approval(interrupt_id: str) -> bool:
    """会话/任务取消收尾：将未决审批（PENDING/WAITING）终态化为 CANCELLED。

    与 timeout_approval 的语义边界：
    - TIMEOUT 仅用于审批真正到期（5 分钟倒计时结束）；
    - 用户取消深度研究任务或停止会话时，未决审批从未到期，必须落 CANCELLED
      并发布 APPROVAL_CANCELLED / TOOL_CALL_CANCELLED，前端显示"已取消"，
      同时避免触发审批超时恢复链路。

    不派发恢复信令（取消后会话已终止）。返回是否实际完成终态化。
    """
    try:
        approval = Approval.objects.get(interrupt_id=interrupt_id)
    except Approval.DoesNotExist:
        logger.warning(f"[ApprovalService] 取消审批失败: 记录不存在, interrupt_id={interrupt_id}")
        return False

    if approval.state not in (Approval.State.PENDING, Approval.State.WAITING):
        logger.info(
            f"[ApprovalService] 取消审批跳过(非未决状态): "
            f"interrupt_id={interrupt_id}, state={approval.state}"
        )
        return False

    extra_data = approval.extra if isinstance(approval.extra, dict) else {}
    graph_interrupt_id = extra_data.get("graph_interrupt_id")
    lock_key = graph_interrupt_id or interrupt_id
    if not _acquire_lock(lock_key):
        logger.info(f"[ApprovalService] 取消审批跳过: 锁已被持有, lock_key={lock_key}")
        return False

    try:
        # 拿锁后重读，避免与用户并发确认竞争覆盖已终态审批
        try:
            approval = Approval.objects.get(interrupt_id=interrupt_id)
        except Approval.DoesNotExist:
            logger.info(f"[ApprovalService] 锁内重读审批不存在: interrupt_id={interrupt_id}")
            return False
        if approval.state not in (Approval.State.PENDING, Approval.State.WAITING):
            logger.info(
                f"[ApprovalService] 取消审批幂等放弃(锁内重读非未决): "
                f"interrupt_id={interrupt_id}, state={approval.state}"
            )
            return False

        approval.state = Approval.State.CANCELLED
        approval.resolved_at = _now()
        approval.extra = clean_extra_temp_keys(approval)
        approval.save(update_fields=["state", "resolved_at", "extra"])

        persist_and_broadcast(approval, Approval.State.CANCELLED, extra={"cancelled": True})
        publish_tool_call_cancelled_event(approval)
        logger.info(
            f"[ApprovalService] 审批取消终态化: interrupt_id={interrupt_id}, "
            f"source={approval.source}, source_id={approval.source_id}"
        )
        return True
    except Exception:
        logger.exception(f"[ApprovalService] 取消审批异常: interrupt_id={interrupt_id}")
        return False
    finally:
        release_lock(lock_key)
