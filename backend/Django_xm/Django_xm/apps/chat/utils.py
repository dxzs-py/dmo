"""
聊天视图的工具函数
包含消息处理、文本处理等辅助函数
"""

import json
import logging
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from Django_xm.common.messages import content_to_str, find_tool_call_groups

logger = logging.getLogger(__name__)


def _needs_completion(text: str) -> bool:
    """
    判断文本是否需要补充完整

    Args:
        text: 需要检查的文本

    Returns:
        bool: 是否需要补充
    """
    if not text:
        return True
    t = text.strip()
    if len(t) < 30:
        return True
    # 检查是否以句子结尾标点结束（包括 emoji、中文标点、英文标点）
    sentence_endings = [
        "。",
        "！",
        "？",
        ".",
        "!",
        "?",
        "」",
        "』",
        "）",
        ")",
        "】",
        "]",
        "😊",
        "👍",
        "🎉",
        "✨",
        "💡",
        "📝",
        "🔍",
        "🧮",  # 常见结尾 emoji
    ]
    # 也接受以 emoji 结尾（Unicode emoji 范围）
    import unicodedata

    last_char = t[-1]
    if any(t.endswith(p) for p in sentence_endings):
        return False
    # 检查最后一个字符是否是 emoji
    try:
        if unicodedata.category(last_char).startswith("So"):  # Symbol, Other (emoji)
            return False
    except (ValueError, TypeError):
        pass
    return True


def _lcp_len(a: str, b: str) -> int:
    """
    计算两个字符串的最长公共前缀长度

    Args:
        a: 第一个字符串
        b: 第二个字符串

    Returns:
        int: 最长公共前缀长度
    """
    i = 0
    for ca, cb in zip(a, b, strict=False):
        if ca != cb:
            break
        i += 1
    return i


def convert_chat_history(messages: list[dict]) -> list:
    """
    将 API 的消息格式转换为 LangChain 的消息格式

    Args:
        messages: API 消息列表（字典列表）

    Returns:
        List: LangChain 消息列表
    """
    if not messages:
        return []

    # 先全量识别配对完整的工具调用链：只有同一条 assistant 声明的 tool_calls
    # 与紧随其后、id 全部对齐的 tool 结果才算完整组。组的判定必须在循环前做完，
    # 否则逐条转换时看不到"前面的 assistant 声明了哪些 id"。
    groups = find_tool_call_groups(messages)
    complete_assistant_indices = {group.indices[0] for group in groups}
    complete_tool_indices = {
        index for group in groups for index in group.indices[1:]
    }

    langchain_messages = []
    for index, msg in enumerate(messages):
        role = msg.get("role", "")
        content = msg.get("content", "")
        attachment_ids = msg.get("attachment_ids") or []

        if role == "user" and attachment_ids:
            content = _inject_attachment_content(content, attachment_ids)

        if role == "user":
            langchain_messages.append(HumanMessage(content=content))
        elif role == "assistant":
            ai_kwargs = {}
            reasoning_content = msg.get("reasoning_content")
            if reasoning_content and isinstance(reasoning_content, str) and reasoning_content.strip():
                ai_kwargs["additional_kwargs"] = {"reasoning_content": reasoning_content}
            # 完整组恢复 tool_calls，让 tool 结果重新成为合法配对；组不完整的
            # assistant 一律丢弃 tool_calls，避免孤立声明被 middleware 剥离后
            # 留下语义空缺（400 的另一种触发方式）。
            if index in complete_assistant_indices and msg.get("tool_calls"):
                ai_kwargs["tool_calls"] = msg["tool_calls"]
            elif msg.get("tool_calls"):
                logger.warning(
                    "convert_chat_history: 第 %d 条 assistant 的 tool_calls 未配对完整，已剥离", index
                )
            langchain_messages.append(AIMessage(content=content, **ai_kwargs))
        elif role == "system":
            langchain_messages.append(SystemMessage(content=content))
        elif role == "tool":
            tool_name = str(msg.get("name") or "").strip()
            label = f"[工具 {tool_name} 结果]" if tool_name else "[工具结果]"
            tool_text = content_to_str(content) if isinstance(content, list) else str(content or "")

            if index in complete_tool_indices and msg.get("tool_call_id"):
                # 配对完整：恢复原生 ToolMessage（tool_call_id 来自历史，name 为可读名）
                langchain_messages.append(
                    ToolMessage(content=tool_text, tool_call_id=str(msg["tool_call_id"]), name=tool_name or None)
                )
            else:
                # 配对不完整/缺 id：降级为带标签的可读文本，不触发 OpenAI 400；
                # 显式告警，避免静默丢失工具语义。
                logger.warning(
                    "convert_chat_history: 第 %d 条 tool 消息缺少有效 tool_call_id 或未配对，降级为文本", index
                )
                langchain_messages.append(HumanMessage(content=f"{label} {tool_text}".strip()))

    return langchain_messages


def _inject_attachment_content(user_message: str, attachment_ids: list[int]) -> str:
    try:
        from Django_xm.apps.attachments.services.cross_app import get_attachment_service

        att_svc = get_attachment_service()
        result = att_svc.build_user_content(user_message, attachment_ids)
        if result["type"] == "text":
            return result["content"]
        if result["type"] == "multimodal":
            parts = []
            for part in result["content"]:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif isinstance(part, str):
                    parts.append(part)
            return "\n".join(parts) if parts else user_message
        return user_message
    except Exception:
        return user_message


def extract_suggestions(raw: str) -> list[str]:
    """
    从原始文本中提取建议问题列表

    Args:
        raw: 原始文本（可能包含JSON数组）

    Returns:
        List[str]: 提取的建议问题列表
    """
    suggestions: list[str] = []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            suggestions = [str(x) for x in parsed if isinstance(x, (str, int, float))]
            suggestions = [s for s in suggestions if s.strip()][:4]
    except Exception:
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        if m:
            try:
                parsed2 = json.loads(m.group(0))
                if isinstance(parsed2, list):
                    suggestions = [str(x) for x in parsed2 if isinstance(x, (str, int, float))]
                    suggestions = [s for s in suggestions if s.strip()][:4]
            except Exception:
                suggestions = []
    return suggestions
