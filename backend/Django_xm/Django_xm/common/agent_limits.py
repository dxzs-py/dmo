"""Agent 嵌套深度上限单源（C14 收敛）。

常量与判定函数唯一实现在本模块（common 包，业务 app 均可依赖），
读取 settings.AGENT_MAX_DEPTH，默认 3。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# 默认最大子代理嵌套深度（0=主代理, 1=子代理, 2=孙代理, 3=曾孙代理）
DEFAULT_MAX_AGENT_DEPTH: int = 3

# 子代理结果等待显式超时默认值（对齐 SessionExecutor 挂起 watchdog 7200s）。
# 与 settings.AGENT_SUBAGENT_WAIT_TIMEOUT 双层兜底；置于 common 供 skills 工具与
# agent_hub 共用，避免 tools.skills 反向依赖 agent_hub。
DEFAULT_WAIT_TIMEOUT_SECONDS: int = 7200


def get_max_agent_depth() -> int:
    """读取最大子代理嵌套深度（lazy 读 settings.AGENT_MAX_DEPTH，兼容非 Django 上下文）。

    Django settings 未配置/读取异常（如独立 unittest 上下文）时回退默认值，
    保证本模块可在无 Django 环境下被引用；回退留 debug 日志便于排查
    （配置读取失败会让过深嵌套通过，需要时可按日志追查）。
    """
    try:
        from django.conf import settings

        return int(getattr(settings, "AGENT_MAX_DEPTH", DEFAULT_MAX_AGENT_DEPTH))
    except Exception as e:
        logger.debug(f"读取 settings.AGENT_MAX_DEPTH 失败，回退默认值 {DEFAULT_MAX_AGENT_DEPTH}: {e}")
        return DEFAULT_MAX_AGENT_DEPTH


def get_wait_timeout_seconds() -> int:
    """读取 wait_for_subagent 显式超时（settings.AGENT_SUBAGENT_WAIT_TIMEOUT）。"""
    try:
        from django.conf import settings

        raw_value = getattr(settings, "AGENT_SUBAGENT_WAIT_TIMEOUT", DEFAULT_WAIT_TIMEOUT_SECONDS)
    except Exception as e:
        logger.debug(f"读取 settings.AGENT_SUBAGENT_WAIT_TIMEOUT 失败，回退默认值: {e}")
        return DEFAULT_WAIT_TIMEOUT_SECONDS
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        logger.warning(
            f"[wait_for_subagent] settings.AGENT_SUBAGENT_WAIT_TIMEOUT={raw_value!r} 非法（非数值），"
            f"回退默认值 {DEFAULT_WAIT_TIMEOUT_SECONDS}"
        )
        return DEFAULT_WAIT_TIMEOUT_SECONDS
    if value < 1:
        logger.warning(
            f"[wait_for_subagent] settings.AGENT_SUBAGENT_WAIT_TIMEOUT={value} 非法（<1），"
            f"回退默认值 {DEFAULT_WAIT_TIMEOUT_SECONDS}"
        )
        return DEFAULT_WAIT_TIMEOUT_SECONDS
    return value
