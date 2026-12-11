"""LangChain 消息工具函数。

集中管理 ``BaseMessage.content``（类型为 ``str | list[str | dict]``）的
纯文本提取逻辑，消除全代码库重复的 ``_content_to_str`` 实现。

设计要点：
- LangChain 的 message.content 在多模态场景下为列表结构，
  此处统一拼接为纯文本字符串。
- 元素类型注解使用 ``Any`` 而非 ``str | dict[str, Any]``，
  因为 list 是不变的（invariant），过精确的元素类型会让调用方传入
  ``list[dict[str, str]]`` 等子类型时触发 mypy arg-type 错误。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import BaseMessage

__all__ = [
    "ToolCallGroup",
    "build_message_units",
    "content_to_str",
    "find_tool_call_groups",
    "message_text",
]


def content_to_str(content: str | Sequence[Any], sep: str = " ") -> str:
    """从 LangChain 消息内容中提取纯文本。

    Args:
        content: ``BaseMessage.content``，可为 ``str`` 或多模态列表。
        sep: 列表元素拼接分隔符。完整消息文本提取用空格（默认），
            流式 token 连续拼接用空串 ``""``（避免在 token 片段间插入空格）。是约定 / 工程规范

    Returns:
        拼接后的纯文本字符串。
    """
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            parts.append(str(item.get("text", "")))
    return sep.join(parts)


def message_text(message: BaseMessage | None) -> str:
    """从单条消息中提取纯文本，``None`` 返回空串。

    Args:
        message: LangChain 消息对象，可为 ``None``。

    Returns:
        消息内容的纯文本。
    """
    if message is None:
        return ""
    return content_to_str(message.content)


@dataclass(frozen=True)
class ToolCallGroup:
    """一组配对完整的工具调用链：一条 assistant 声明 + 其后逐条 tool 结果。

    ``call_ids`` 是这些消息共享的调用 id 集合；配对完整性由
    :func:`find_tool_call_groups` 保证，调用方无需再逐条校验。
    """

    indices: tuple[int, ...]
    call_ids: frozenset[str]


def _tool_call_ids(msg: dict[str, Any]) -> frozenset[str]:
    """提取一条 dict 消息里声明的 tool_call_id 集合（兼容 dict/对象两种形态）。"""
    result: set[str] = set()
    for call in msg.get("tool_calls") or []:
        call_id = call.get("id", "") if isinstance(call, dict) else getattr(call, "id", "")
        if call_id:
            result.add(str(call_id))
    return frozenset(result)


def find_tool_call_groups(messages: Sequence[dict[str, Any]]) -> list[ToolCallGroup]:
    """识别配对完整的工具调用链，返回每组消息的下标与调用 id。

    规则：以 `assistant` 且带 tool_calls 的消息开头，其后紧跟连续的 `tool`
    消息；仅当 tool 消息的 tool_call_id 都属于该 assistant 声明、且声明的
    每个 id 都有对应结果时才成组。任何缺口（缺结果、多结果、被其它角色插入）
    都导致该 assistant 的调用不被认定为完整组——这类缺口正是 OpenAI 400
    的来源，交给调用方降级处理，本函数不猜测修复。
    """
    groups: list[ToolCallGroup] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") != "assistant":
            i += 1
            continue
        declared = _tool_call_ids(msg)
        if not declared:
            i += 1
            continue

        indices = [i]
        answered: set[str] = set()
        j = i + 1
        while j < len(messages) and messages[j].get("role") == "tool":
            call_id = str(messages[j].get("tool_call_id") or "")
            if not call_id or call_id not in declared:
                break
            answered.add(call_id)
            indices.append(j)
            j += 1

        if answered == set(declared):
            groups.append(ToolCallGroup(tuple(indices), declared))
            i = j
        else:
            i += 1
    return groups


def build_message_units(
    messages: Sequence[dict[str, Any]],
    groups: Sequence[ToolCallGroup],
) -> list[tuple[int, ...]]:
    """把消息下标切成原子单元：工具调用链整组不可拆，其余消息各自成组。

    供筛选/裁剪使用——只整组保留或整组移除，杜绝"删了 assistant 留下
    ToolMessage"或反过来造成的配对断裂。
    """
    group_of: dict[int, tuple[int, ...]] = {}
    for group in groups:
        for index in group.indices:
            group_of[index] = group.indices

    units: list[tuple[int, ...]] = []
    seen: set[int] = set()
    for i in range(len(messages)):
        if i in seen:
            continue
        unit = group_of.get(i, (i,))
        units.append(unit)
        seen.update(unit)
    return units
