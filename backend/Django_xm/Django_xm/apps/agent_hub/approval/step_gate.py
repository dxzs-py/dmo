"""审批策略解析：工具名 → 审批策略实例。

ApprovalMiddleware 与系统其余部分共用同一策略表与判定逻辑，保证同源判定。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

_policy_registry: dict[str, dict[str, Any]] = {}
_registry_lock = threading.Lock()


def get_default_policy_registry() -> dict[str, Any]:
    """默认审批策略注册表（单例，与 ApprovalMiddleware._default_policies 同源）。"""
    with _registry_lock:
        if not _policy_registry:
            from .middleware import ApprovalMiddleware

            _policy_registry["policies"] = {
                p.tool_name: p for p in ApprovalMiddleware._default_policies() if p.tool_name
            }
        return _policy_registry["policies"]


def resolve_tool_policy(tool_name: str, policies: dict[str, Any] | None = None) -> Any | None:
    """工具名 → 审批策略。

    - 系统编排工具（SYSTEM_ORCHESTRATION_TOOLS）返回 None：非审批类 interrupt；
    - 未注册工具返回 UnregisteredToolApprovalPolicy 兜底（fail-closed CONTROLLED）；
    - 其余返回注册的策略实例。
    """
    from .middleware import SYSTEM_ORCHESTRATION_TOOLS
    from .policies import UnregisteredToolApprovalPolicy

    if tool_name in SYSTEM_ORCHESTRATION_TOOLS:
        return None
    registry = policies if policies is not None else get_default_policy_registry()
    policy = registry.get(tool_name)
    if policy is None:
        policy = UnregisteredToolApprovalPolicy(tool_name)
    return policy
