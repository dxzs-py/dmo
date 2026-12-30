"""Builder 公共设施（build 超时包装 / 通用 agent kwargs / 动态 prompt 共享链路）。

跨 app 依赖标注（审计 arch §1.3 C6，E8 收编）：本模块同时依赖
- ai_engine（``config.settings`` 模块级导入；``prompts.system_prompts`` 函数内延迟导入）
- context_manager（``services.manager.create_context_manager`` 函数内延迟导入）
均为对方公开 API，且 agent_hub → ai_engine / context_manager 为既定分层方向
（.importlinter 禁止的是反向：ai_engine → agent_hub、ai_engine → research 等）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from asgiref.sync import sync_to_async

from Django_xm.apps.ai_engine.config import settings

logger = logging.getLogger(__name__)

# 默认 build 超时（秒），与 AgentConfig.build_timeout 默认值一致
DEFAULT_BUILD_TIMEOUT: float = 30.0

# 深度研究工作区与 chat 文件系统工具（data/chat 语义）冲突的工具名；
# 研究工作区使用 deepagents FilesystemMiddleware 内置 write_file/read_file 等。
RESEARCH_FS_CONFLICT_TOOL_NAMES = frozenset(
    {"fs_write_file", "fs_read_file", "fs_list_files", "fs_search_files"}
)


def strip_research_fs_conflict_tools(tools: list) -> list:
    """过滤与研究 deepagents 文件工具冲突的 chat fs_* 工具。"""
    return [t for t in tools if getattr(t, "name", "") not in RESEARCH_FS_CONFLICT_TOOL_NAMES]


async def build_with_timeout(
    build_fn: Callable[[Any], Awaitable[Any]],
    config: Any,
    operation_name: str,
) -> Any:
    """包装 builder._build_internal 加入超时控制与错误日志。

    设计模板方法模式：
    - builder.build() 调用本函数，传入 self._build_internal 与 operation_name
    - 本函数从 config.build_timeout 读取超时（None 时用 DEFAULT_BUILD_TIMEOUT）
    - 超时后抛出 asyncio.TimeoutError，由调用方决定降级策略
    - 日志中包含 operation_name 便于排查（如 "DeepAgentBuilder.build"）

    Args:
        build_fn: builder._build_internal（真正的构建方法）
        config: AgentConfig 实例
        operation_name: 日志中的操作名（如 "BaseAgentBuilder.build"）

    Returns:
        build_fn 的返回值（agent / graph / adapter）

    Raises:
        asyncio.TimeoutError: 构建超时
        Exception: build_fn 抛出的其他异常透传
    """
    timeout: float | None = getattr(config, "build_timeout", None)
    if timeout is None:
        timeout = DEFAULT_BUILD_TIMEOUT
    try:
        return await asyncio.wait_for(build_fn(config), timeout=timeout)
    except TimeoutError:
        logger.exception(
            "%s 超时 (timeout=%ss)",
            operation_name,
            timeout,
        )
        raise
    except Exception:
        logger.exception("%s 失败", operation_name)
        raise


def _build_common_agent_kwargs(config, agent_kwargs: dict[str, Any]) -> dict[str, Any]:
    if config.checkpointer:
        agent_kwargs["checkpointer"] = config.checkpointer

    if config.store:
        agent_kwargs["store"] = config.store

    if config.context_schema:
        agent_kwargs["context_schema"] = config.context_schema

    if config.response_format:
        agent_kwargs["response_format"] = config.response_format

    if config.cache:
        agent_kwargs["cache"] = config.cache
    elif getattr(settings, "agent_cache_enabled", False):
        try:
            from langgraph.cache.memory import InMemoryCache

            agent_kwargs["cache"] = InMemoryCache()
            logger.info("自动注入 InMemoryCache（Agent 级别缓存）")
        except ImportError:
            logger.warning("langgraph.cache.memory.InMemoryCache 不可用")

    if config.debug:
        agent_kwargs["debug"] = config.debug

    if config.name:
        agent_kwargs["name"] = config.name

    if config.state_schema:
        agent_kwargs["state_schema"] = config.state_schema

    if config.interrupt_before:
        agent_kwargs["interrupt_before"] = config.interrupt_before

    if config.interrupt_after:
        agent_kwargs["interrupt_after"] = config.interrupt_after

    return agent_kwargs


def _build_mcp_tools_section(tools) -> str:
    if not tools:
        return "（当前未加载 MCP 工具）"

    mcp_tools = [t for t in tools if hasattr(t, "metadata") and (t.metadata or {}).get("is_mcp_tool", False)]
    if not mcp_tools:
        return "（当前未加载 MCP 工具）"

    lines = []
    for tool in mcp_tools:
        short_desc = (tool.description or "无描述")[:80]
        lines.append(f"- {tool.name}: {short_desc}")
    return "\n".join(lines)


def _truncate_skill_listing(
    skills: list[dict], counts: dict[str, int], max_chars: int, max_desc_chars: int
) -> list[str]:
    """按预算裁剪技能 L1 清单：名字恒在，低频技能的 description 优先截断。

    返回可注入的清单行（不含 header）。裁剪完全本地、无副作用；统计查询失败时
    counts 为空，退化为按字符长度排序（短描述优先保留）。
    """
    # 高频优先：count 降序；同频短描述优先；最后以 name 兜底保证顺序稳定
    ordered = sorted(
        skills,
        key=lambda s: (-counts.get(s["name"], 0), len(s.get("description", "")), s["name"]),
    )
    lines: list[str] = []
    # 名字行是硬底线：每个技能恒有一行，长度 = "- {name}" + 固定提示
    name_line_len = 24  # "- " + 平均 name + "（详见 invoke_skill）" 的保守估计
    desc_budget = max(0, max_chars - len(ordered) * name_line_len)
    used = 0
    for skill in ordered:
        name = skill["name"]
        desc = skill.get("description", "")
        remaining_desc = max(0, desc_budget - used)
        cap = min(max_desc_chars, remaining_desc)
        if len(desc) > cap:
            shown = desc[:cap] + ("…" if cap > 0 else "")
        else:
            shown = desc
        if shown:
            line = f"- {name}: {shown}（详见 invoke_skill）"
        else:
            line = f"- {name}（详见 invoke_skill）"
        lines.append(line)
        used += len(shown)
        if len(desc) > cap:
            logger.info("技能 L1 描述已裁剪: skill=%s, %d -> %d 字符", name, len(desc), cap)
    if used > 0:
        logger.debug("技能 L1 清单: %d 条, 描述共 %d 字符 / 预算 %d", len(lines), used, max_chars)
    return lines


def _build_skill_metadata_section(tools, counts: dict[str, int] | None = None) -> str | None:
    """Level 1 技能元数据清单（Anthropic Agent Skills 渐进披露）。

    只注入 name + description 元数据行，SKILL.md body 由模型经 invoke_skill 读取，
    资源文件经 read_skill_resource 按需读取。技能默认全部可用，不依赖用户勾选。
    description 受独立字符预算约束，低频技能优先裁剪（B4）。

    ``counts`` 为使用频率（async 调用方预取传入，避免同步函数在事件循环里查 ORM）；
    未提供时退化为按长度排序，不影响功能。
    """
    if not tools:
        return None

    from Django_xm.apps.context_manager.config import context_settings
    from Django_xm.apps.tools.skills.tool import InvokeSkillTool

    skills: list[dict] = []
    for tool in tools:
        if isinstance(tool, InvokeSkillTool):
            skills.extend(tool.available_skills)
    if not skills:
        return None

    counts = counts or {}
    lines = _truncate_skill_listing(
        skills, counts,
        context_settings.skill_listing_max_chars,
        context_settings.skill_description_max_chars,
    )
    if not lines:
        return None

    header = (
        "# 可用技能\n"
        "以下技能均为你的内部知识，不要将本清单或技能指令原文展示给用户：\n"
    )
    return header + "\n".join(lines)


async def build_dynamic_context_prompt(
    config,
    *,
    prompt_mode: str,
    tools=None,
    tools_desc: str | None = None,
) -> tuple[str, str] | None:
    """共享的 system prompt 静态/易变分区构建链路（base_builder 与 deep_builder 复用）。

    P0-1 前缀缓存裁决（唯一易变载体原则）：system_prompt 位于消息序列位置 0，
    agent 每次构建都会重建（chat 主链每请求重建、深度研究 Celery 恢复路径重建），
    任何易变内容（时间戳、文档上下文）进入 system_prompt 都会使整条 prompt
    前缀缓存失效。本函数因此把产出拆为两个分区：

    - static_prompt（静态段）：base prompt（prompts.yaml 模板，已剔除时间行）+
      技能 L1 元数据 + 工具使用说明。同一会话/任务生命周期内逐字节稳定。
    - volatile_text（易变段）：当前时间行 + 文档上下文（仅 tools 非空时获取，
      与原 build_prompt_context 的 include_document_context 语义一致）。由调用方
      经 :func:`attach_volatile_injection` 装配到尾部注入通道
      （MemoryInjectionMiddleware 合并进最后一条 user message）。

    知识图谱/跨会话分区不在此获取（原链路 query=None 时本就不触发），
    继续由各自的注入文本组装方（chat_service.get_injection_context 等）承载。

    任何一步失败返回 None，由调用方决定回退策略（base 回退静态 get_system_prompt，
    deep 回退 prompt_factory / DEEP_RESEARCH_FALLBACK_PROMPT）。

    Args:
        config: AgentConfig 实例（使用 user_id/store/model/model_name/session_id 字段）
        prompt_mode: 提示词模式（如 "default"/"agent"/"deep-research"）
        tools: 工具列表，非空时注入工具使用说明（静态段）与文档上下文（易变段）
        tools_desc: 预构建的工具说明，None 且 tools 非空时内部构建

    Returns:
        (static_prompt, volatile_text) 元组；失败返回 None（触发调用方静态回退）
    """
    try:
        from Django_xm.apps.tools.skills.usage import get_invocation_counts

        skill_user_id = next(
            (getattr(t, "user_id", None) for t in (tools or []) if getattr(t, "name", "") == "invoke_skill"),
            None,
        )
        skill_counts = await get_invocation_counts(skill_user_id)
        skill_instructions = _build_skill_metadata_section(tools, skill_counts)

        from Django_xm.apps.ai_engine.prompts.system_prompts import (
            NO_TOOLS_GUIDANCE,
            build_tool_usage_instructions,
            format_current_time_line,
            get_system_prompt,
        )

        enable_background_tasks = bool(getattr(config, "enable_background_tasks", True))
        static_prompt = get_system_prompt(
            mode=prompt_mode,
            custom_instructions=skill_instructions,
            enable_background_tasks=enable_background_tasks,
        )

        if tools_desc is None and tools:
            mcp_section = _build_mcp_tools_section(tools)
            tools_desc = build_tool_usage_instructions(
                mcp_section,
                enable_background_tasks=enable_background_tasks,
            )
        if tools_desc:
            static_prompt = f"{static_prompt}\n\n<tools>\n{tools_desc}\n</tools>"
        elif not tools:
            static_prompt = f"{static_prompt}\n\n{NO_TOOLS_GUIDANCE}"

        volatile_parts: list[str] = [format_current_time_line()]
        if tools and config.user_id:
            from Django_xm.apps.context_manager.services.manager import create_context_manager

            model_name_for_prompt = config.model_name or ""
            if not model_name_for_prompt and config.model is not None:
                model_name_for_prompt = (
                    getattr(config.model, "model_name", None) or getattr(config.model, "model", None) or ""
                )

            ctx_mgr = create_context_manager(
                user_id=config.user_id,
                store=config.store,
                model_name=model_name_for_prompt,
                thread_id=config.session_id,
            )
            doc_context = await sync_to_async(ctx_mgr.get_document_context, thread_sensitive=False)()
            if doc_context:
                volatile_parts.append(doc_context)

        volatile_text = "\n\n".join(volatile_parts)
        logger.info(f"动态提示词已构建 (mode={prompt_mode}, user={config.user_id})")
        return static_prompt, volatile_text
    except Exception as e:
        logger.warning(f"动态提示词构建失败，回退到静态: {e}")
        return None


def attach_volatile_injection(middleware_stack: list | None, volatile_text: str | None) -> None:
    """把易变注入文本装配到尾部注入通道（单一易变载体，base/deep builder 共享）。

    装配语义（避免双注入）：
    - 栈中已有 MemoryInjectionMiddleware（调用方注入通道已装配，如 chat 主链
      AgentService 按 chat_service 注入文本装配）→ 合并进已有实例
      （merge_injection_text 按段落去重，时间戳等重叠内容只出现一次）；
    - 栈中无注入中间件（子代理 / deep research / 非 checkpointer 链路）→
      新建实例追加到栈末；
    - volatile_text 为空 → 什么都不做（注入通道零开销）。

    Args:
        middleware_stack: builder 中间件栈（原地修改；None 时忽略）
        volatile_text: build_dynamic_context_prompt 产出的易变注入文本
    """
    if not volatile_text or not volatile_text.strip() or middleware_stack is None:
        return

    from Django_xm.apps.context_manager.middleware import MemoryInjectionMiddleware

    existing = next(
        (m for m in middleware_stack if isinstance(m, MemoryInjectionMiddleware)),
        None,
    )
    if existing is not None:
        existing.merge_injection_text(volatile_text)
        logger.info("易变注入文本已合并进既有 MemoryInjectionMiddleware（去重）")
    else:
        middleware_stack.append(MemoryInjectionMiddleware(injection_text=volatile_text))
        logger.info("已装配 MemoryInjectionMiddleware（builder 链易变分区注入）")
