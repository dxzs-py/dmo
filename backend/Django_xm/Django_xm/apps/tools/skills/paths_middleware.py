"""Skill paths 条件激活 middleware（B4，仅 chat 路径）。

监听模型请求中的 fs_* 工具调用路径，用 gitignore 风格 glob 匹配带 paths 声明的
技能，把命中技能作为"文件相关技能"注入 system message（渐进披露：未命中不出现）。

设计约束：
- 只在 chat 路径挂载（deep_builder 不挂——研究 agent 所有技能常驻 L1）。
- 尾部注入（追加 HumanMessage），不改 system message、不改 state、不写库、不触发副作用，
  遵守项目 P0-1 前缀缓存裁决（system + 历史消息前缀逐字节稳定）。
- 匹配失败一律降级为"不激活"，不阻断模型调用。
"""

from __future__ import annotations

import fnmatch
import logging
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware

logger = logging.getLogger(__name__)

# 会携带文件路径的工具名与其参数键
_INJECTION_PREFIX = "<skill_paths_context>（根据当前文件操作匹配到的技能，属系统提示，不是用户消息）"

_PATH_TOOL_ARGS = {
    "fs_write_file": "relative_path",
    "fs_read_file": "relative_path",
    "fs_list_files": "subdirectory",
    "fs_search_files": "subdirectory",
}


def path_matches(pattern: str, file_path: str) -> bool:
    """gitignore 风格 glob 的轻量子集：* 不跨 /，** 跨目录；无取反语法。

    逐段匹配避免 fnmatch 的 `*` 跨目录语义，并处理 `dir/**` 必须匹配
    `dir/` 下的路径而非 `dir2/`。
    """
    p = pattern.strip().lstrip("/").replace("\\", "/")
    f = file_path.strip().lstrip("/").replace("\\", "/")
    if not p or not f:
        return False
    pseg = p.split("/")
    fseg = f.split("/")
    for i, seg in enumerate(pseg):
        if seg == "**":
            rest = pseg[i + 1 :]
            if not rest:
                return i <= len(fseg) - 1  # dir/** 匹配 dir 下任意深度
            for start in range(i, len(fseg)):
                if _match_segments(rest, fseg[start:]):
                    return True
            return False
        if i >= len(fseg) or not fnmatch.fnmatchcase(fseg[i], seg):
            return False
    if len(pseg) == len(fseg):
        return True
    # 末段为普通目录名（无通配符）时，允许匹配其下任意深度（gitignore 的目录语义）
    last = pseg[-1]
    if not any(c in last for c in "*?[") and len(pseg) < len(fseg):
        return _match_segments(pseg, fseg[: len(pseg)])
    return False


def _match_segments(pattern_segments: list[str], path_segments: list[str]) -> bool:
    """逐段 fnmatch（* 不跨 /）。"""
    if len(pattern_segments) != len(path_segments):
        return False
    return all(fnmatch.fnmatchcase(p, s) for p, s in zip(pattern_segments, path_segments))


def _extract_recent_paths(messages: list[Any]) -> list[str]:
    """从最近的 ToolMessage 对应 tool_calls 中提取文件路径（只看最后 8 条消息）。"""
    paths: list[str] = []
    for msg in reversed(list(messages)[-8:]):
        tool_calls = getattr(msg, "tool_calls", None) or []
        for tc in tool_calls:
            name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", "")
            key = _PATH_TOOL_ARGS.get(name or "")
            if not key:
                continue
            args = tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", {})
            value = (args or {}).get(key) if isinstance(args, dict) else None
            if isinstance(value, str) and value.strip():
                paths.append(value.strip())
    return paths


class SkillPathsMiddleware(AgentMiddleware):
    """把匹配当前文件操作的条件技能注入 system message。"""

    def __init__(self, path_conditional_skills: list[dict[str, Any]]):
        self.path_conditional_skills = path_conditional_skills

    def _matched_section(self, paths: list[str]) -> str:
        if not paths or not self.path_conditional_skills:
            return ""
        matched: list[str] = []
        for skill in self.path_conditional_skills:
            name = skill.get("name", "")
            patterns = skill.get("paths") or ()
            if any(path_matches(p, f) for p in patterns for f in paths):
                matched.append(f"- {name}: {skill.get('description', '')}（调用 invoke_skill 获取指令）")
        if not matched:
            return ""
        return "\n\n# 文件相关技能（根据当前操作的文件匹配）\n" + "\n".join(matched)

    def _inject_section(self, request: Any):
        try:
            section = self._matched_section(_extract_recent_paths(list(request.messages)))
        except Exception:
            logger.warning("Skill paths 匹配失败，降级为不激活", exc_info=True)
            return None
        if not section:
            return None
        from langchain_core.messages import HumanMessage

        return [*list(request.messages), HumanMessage(content=f"{_INJECTION_PREFIX}\n{section}")]

    def wrap_model_call(self, request: Any, handler: Any):
        injected = self._inject_section(request)
        return handler(request) if injected is None else handler(request.override(messages=injected))

    async def awrap_model_call(self, request: Any, handler: Any):
        injected = self._inject_section(request)
        return await handler(request) if injected is None else await handler(request.override(messages=injected))
