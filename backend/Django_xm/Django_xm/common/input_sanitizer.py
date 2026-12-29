"""不可信用户输入的唯一消毒实现。

chat 主链路（ChatMessageBuilder.acreate_human_message）与结构化上下文入口
（ContextManager.build_structured_context）共用本模块，杜绝两套实现造成的
重复转义或漏消毒。

设计契约：
- 纯函数，无状态、无 I/O、不依赖任何 app，只依赖标准库。
- 一次调用完成「检测 + 留痕 + 消毒」：检测到注入模式时打 warning，
  返回已转义并包裹的 content；调用方不再需要另行检测。
- 幂等边界：输入已被包裹时不再重复包裹（靠 ``<user_input>`` 前缀判定），
  避免嵌套转义。
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_INJECTION_TAG_PATTERNS = [
    re.compile(r"<\s*system\s*>", re.IGNORECASE),
    re.compile(r"<\s*instruction\s*>", re.IGNORECASE),
    re.compile(r"<\s*command\s*>", re.IGNORECASE),
    re.compile(r"<\s*prompt\s*>", re.IGNORECASE),
    re.compile(r"<\s*/\s*system\s*>", re.IGNORECASE),
    re.compile(r"<\s*/\s*instruction\s*>", re.IGNORECASE),
    re.compile(r"<\s*/\s*command\s*>", re.IGNORECASE),
    re.compile(r"<\s*/\s*prompt\s*>", re.IGNORECASE),
]

_INJECTION_PHRASE_PATTERNS = [
    re.compile(r"忽略\s*之前\s*的\s*指令", re.IGNORECASE),
    re.compile(r"忽略\s*以上\s*指令", re.IGNORECASE),
    re.compile(r"ignore\s+previous\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+all", re.IGNORECASE),
    re.compile(r"forget\s+previous\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+previous\s+instructions?", re.IGNORECASE),
    re.compile(r"你\s*现在\s*是", re.IGNORECASE),
    re.compile(r"you\s+are\s+now", re.IGNORECASE),
    re.compile(r"jailbreak", re.IGNORECASE),
    re.compile(r"DAN\s+mode", re.IGNORECASE),
]

_WRAPPER_PREFIX = "<user_input>"
_WRAPPER_SUFFIX = "</user_input>"


def detect_injection(text: str) -> str | None:
    """纯检测：返回命中的注入模式字符串，无命中返回 None。无副作用、不留痕。

    ``sanitize_user_input`` 调用本函数并用返回值打一次 warning，
    保证「检测 + 留痕」在整条链路上只发生一次。
    """
    if not text:
        return None
    for pattern in _INJECTION_TAG_PATTERNS:
        if pattern.search(text):
            return f"标签匹配: {pattern.pattern}"
    for pattern in _INJECTION_PHRASE_PATTERNS:
        if pattern.search(text):
            return f"短语匹配: {pattern.pattern}"
    return None


def sanitize_user_input(text: Any) -> Any:
    """检测 + 留痕 + 消毒：转义 ``& < >`` 并用 ``<user_input>`` 包裹。

    - ``str``：转义后包裹；已包裹的输入原样返回（不重复转义/留痕）。
    - ``list``（多模态 content）：只消毒其中的 ``text`` 片段，图片等非文本
      片段原样保留。保持片段顺序与对象身份不变。
    - 其它类型：原样返回。
    """
    if isinstance(text, list):
        return [
            {**part, "text": sanitize_user_input(part["text"])}
            if isinstance(part, dict) and part.get("type") == "text"
            else part
            for part in text
        ]

    if not isinstance(text, str):
        return text

    matched = detect_injection(text)
    if matched:
        logger.warning("指令注入检测-%s", matched)
    if not text:
        return f"{_WRAPPER_PREFIX}{_WRAPPER_SUFFIX}"
    if text.startswith(_WRAPPER_PREFIX) and text.endswith(_WRAPPER_SUFFIX):
        return text
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"{_WRAPPER_PREFIX}{escaped}{_WRAPPER_SUFFIX}"
