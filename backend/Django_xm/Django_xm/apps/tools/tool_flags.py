"""工具启用标志的唯一真源。

调用方显式传 ``use_tools=False`` 时恒为关闭（覆盖一切信号）；否则七个信号
任一为真/非空即启用。skill 不是信号——它是系统工具，在启用时由统一工具
服务自动装配，关闭时随工具集一起消失。
"""

from collections.abc import Mapping
from typing import Any

# 真值表所用信号：用户可见开关 + 请求携带的工具来源。
_SIGNAL_KEYS: tuple[str, ...] = (
    "use_web_search",
    "use_mcp",
    "selected_mcp_servers",
    "selected_tools",
    "use_knowledge_base",
    "_attachment_ids",
    "attachment_ids",
    "_extra_tools",
)


def resolve_tool_flags(data: Mapping[str, Any]) -> bool:
    """返回本次请求是否启用工具。

    Args:
        data: 请求数据。按优先级读取：
            - ``use_tools``：显式指定时直接返回（False 绝对关闭）
            - 否则按 _SIGNAL_KEYS 任一为真/非空判定
    """
    explicit = data.get("use_tools")
    if explicit is not None:
        return bool(explicit)

    for key in _SIGNAL_KEYS:
        value = data.get(key)
        if value:
            return True
    return False
