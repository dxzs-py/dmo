from __future__ import annotations

import logging
from typing import Any

from Django_xm.apps.agent_hub.builders._registry import register_builder
from Django_xm.apps.agent_hub.config import AgentType

logger = logging.getLogger(__name__)


@register_builder(AgentType.BASE, AgentType.RAG, AgentType.SAFE_RAG)
class BaseAgentBuilder:
    async def build(self, config) -> Any:
        from Django_xm.apps.agent_hub.builders._common import build_with_timeout

        return await build_with_timeout(
            self._build_internal,
            config,
            "BaseAgentBuilder.build",
        )

    async def _build_internal(self, config) -> Any:
        from asgiref.sync import sync_to_async

        from Django_xm.apps.agent_hub.middleware import build_middleware
        from Django_xm.apps.agent_hub.tool_resolver import resolve_tools

        # 模型已由 AgentFactory 统一解析并写入 config.model
        model = config.model
        tools = await resolve_tools(config)
        enable_background_tasks = bool(getattr(config, "enable_background_tasks", True))
        from Django_xm.apps.agent_hub.subagent_tools.background import (
            ensure_background_task_tools,
            strip_background_task_tools,
        )

        if enable_background_tasks:
            from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

            tools = ensure_background_task_tools(tools)
            tools = wrap_background_capable_tools(tools)
        else:
            tools = strip_background_task_tools(tools)
        research_work_dir = getattr(config, "research_work_dir", None)
        if research_work_dir:
            from Django_xm.apps.agent_hub.builders._common import strip_research_fs_conflict_tools

            tools = strip_research_fs_conflict_tools(tools)
        middleware_stack = build_middleware(config)

        # 深度研究子代理：挂载与主 agent 同根目录的 deepagents 文件工具中间件
        # （write_file/read_file/edit_file/ls/glob/grep，虚拟路径 /notes/、/reports/ 等）。
        if research_work_dir:
            from deepagents.backends import FilesystemBackend
            from deepagents.middleware.filesystem import FilesystemMiddleware

            if not any(isinstance(m, FilesystemMiddleware) for m in middleware_stack):
                middleware_stack.append(
                    FilesystemMiddleware(
                        backend=FilesystemBackend(root_dir=research_work_dir, virtual_mode=True)
                    )
                )

        # Skill paths 条件激活（B4，仅 chat/主 agent；子代理无需重复匹配）
        if not getattr(config, "name", None) and tools:
            try:
                from Django_xm.apps.tools.skills.manifest import get_path_conditional_skills
                from Django_xm.apps.tools.skills.paths_middleware import SkillPathsMiddleware

                conditional = await sync_to_async(get_path_conditional_skills, thread_sensitive=True)(
                    user_id=getattr(config, "user_id", None)
                )
                if conditional:
                    middleware_stack.append(SkillPathsMiddleware(conditional))
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "挂载 SkillPathsMiddleware 失败，降级为无 paths 激活", exc_info=True
                )

        # 显式注入 ApprovalMiddleware（与 deep_builder 共用 ensure_approval_middleware）
        # 审批机制是核心安全能力，应对所有有工具的 agent 强制启用，与 chat/deep_research/learning 三模块统一
        # （build_middleware 收敛点已保底，此处为双保险）。
        # fail-closed（round3 2.3）：注入失败向上抛出使 agent 创建失败——
        # 静默降级会产生无审批的带工具 agent（安全缺口），与 deep_builder
        # 直调不吞异常的既有语义对齐。
        from Django_xm.apps.agent_hub.builders.middleware_utils import ensure_approval_middleware

        ensure_approval_middleware(middleware_stack)

        # 后台任务完成通知注入（仅启用 agent 级后台的执行域）：
        # 深度研究域关闭后台能力，不注入该中间件，避免 chat 通知语义渗入研究子代理。
        if enable_background_tasks:
            from Django_xm.apps.background_tasks.middleware import BackgroundNotificationMiddleware

            if not any(isinstance(m, BackgroundNotificationMiddleware) for m in middleware_stack):
                middleware_stack.append(BackgroundNotificationMiddleware())

        # 子 agent 官方支持中间件（与 deep_builder 子 agent 栈统一，
        # 主/子判定 spec D1：configurable.subagent_thread_id 非空 ⇔ 子代理）：
        # - SubAgentNestingMiddleware：注入嵌套层级字段到 state（depth/agent_path/risk_ceiling）。
        #   主 agent（subagent_thread_id 为空）恒写 subagent_depth=0、不注入子代理语义
        #   字段；真子代理 subagent_depth=configurable.depth（适配器 spawn 时已算好）。
        # - SubAgentToolEventMiddleware：仅子代理（subagent_thread_id 非空）转发工具事件，
        #   主 agent 工具事件由主链路唯一发布与持久化（spec D2 单路径）。
        # - SubAgentContentMiddleware：仅子代理捕获正文/中间思考流（主 agent 走主通道）。
        # 无 tools 时不挂（无工具即无子代理能力），避免多余开销。
        #
        # ⚠️ 顺序约束（langchain factory 倒序连边：注册 [..., ToolEvent, Content] →
        # aafter_model 实际执行流 Content → ToolEvent，见 factory.py _add_middleware_edge
        # 逆序链接）。Content 先转发本轮正文（累计到 subagent_contents）、ToolEvent 后
        # 发 PENDING，position = PENDING 瞬间已累计正文长度 → 含本轮文本，与"文本在
        # 前、工具在后"一致。ToolEvent 若排到 Content 之后注册（执行流反转为 ToolEvent
        # 先），position 将少算本轮文本长度 → 前端内联错位。勿调整此顺序。
        if tools:
            try:
                from Django_xm.apps.agent_hub.builders.subagent_support import (
                    SubAgentContentMiddleware,
                    SubAgentNestingMiddleware,
                    SubAgentToolEventMiddleware,
                )

                if not any(isinstance(m, SubAgentNestingMiddleware) for m in middleware_stack):
                    middleware_stack.append(SubAgentNestingMiddleware())
                if not any(isinstance(m, SubAgentToolEventMiddleware) for m in middleware_stack):
                    middleware_stack.append(SubAgentToolEventMiddleware())
                if not any(isinstance(m, SubAgentContentMiddleware) for m in middleware_stack):
                    middleware_stack.append(SubAgentContentMiddleware())
                logger.info("已注入子代理支持中间件到 chat agent 中间件栈")
            except Exception as e:
                # 非安全类（round3 2.3 分类）：子代理中间件仅承担事件转发/正文
                # 捕获/层级元数据（前端展示层），缺失不构成安全缺口——维持
                # 降级 warning，agent 仍可创建（对比上方 Approval fail-closed）。
                logger.warning(f"子代理中间件注入失败(非致命): {e}")

        # 始终构建默认 system_prompt，再追加自定义内容（如研究上下文）
        system_prompt = await self._build_system_prompt(config, tools=tools, middleware_stack=middleware_stack)
        if config.system_prompt:
            system_prompt = f"{system_prompt}\n\n---\n\n{config.system_prompt}"
        if research_work_dir:
            system_prompt += (
                "\n\n## 研究工作区文件工具\n"
                "当前是深度研究子代理，工作区文件操作必须使用 write_file / read_file / edit_file / "
                "ls / glob / grep（虚拟路径如 /notes/xxx.md、/reports/xxx.md、/plans/xxx.md）；"
                "不要调用 fs_write_file / fs_read_file 等 chat 文件系统工具。"
            )

        from langchain.agents import create_agent

        agent_kwargs: dict[str, Any] = {
            "model": model,
            "tools": tools,
            "system_prompt": system_prompt,
        }
        if middleware_stack:
            agent_kwargs["middleware"] = middleware_stack

        from Django_xm.apps.agent_hub.builders._common import _build_common_agent_kwargs

        _build_common_agent_kwargs(config, agent_kwargs)

        graph = create_agent(**agent_kwargs)
        logger.info(
            f"BaseAgent 创建成功 "
            f"(type={config.agent_type.value}, tools={len(tools)}, "
            f"middleware={len(middleware_stack)})"
        )
        return graph

    async def _build_system_prompt(self, config, tools=None, middleware_stack=None) -> str:
        """构建静态 system_prompt，并把易变分区装配到尾部注入通道。

        P0-1 前缀缓存裁决：build_dynamic_context_prompt 返回
        (static_prompt, volatile_text)——static_prompt 逐字节稳定进 system_prompt，
        volatile_text（时间戳/文档上下文）经 attach_volatile_injection 装配
        （栈中已有 MemoryInjectionMiddleware 时合并去重，否则新建），不在
        system_prompt 保留任何易变内容。

        Args:
            config: AgentConfig 实例
            tools: 工具列表（决定工具说明与文档上下文分区）
            middleware_stack: 已构建的中间件栈（volatile 注入装配目标，可 None）

        Returns:
            静态 system_prompt 字符串
        """
        prompt_mode = getattr(config, "prompt_mode", "default")

        # 动态上下文链路已提取到 _common.build_dynamic_context_prompt（与 deep_builder 共享），
        # 失败返回 None 时走下方静态回退（与原内联实现行为一致）
        from Django_xm.apps.agent_hub.builders._common import (
            attach_volatile_injection,
            build_dynamic_context_prompt,
        )

        result = await build_dynamic_context_prompt(config, prompt_mode=prompt_mode, tools=tools)
        if result is not None:
            static_prompt, volatile_text = result
            attach_volatile_injection(middleware_stack, volatile_text)
            return static_prompt

        try:
            from Django_xm.apps.ai_engine.prompts.system_prompts import get_system_prompt

            return get_system_prompt(
                mode=prompt_mode,
                enable_background_tasks=bool(getattr(config, "enable_background_tasks", True)),
            )
        except Exception:
            logger.exception("系统提示词构建完全失败，使用最小回退提示词")
            return "You are a helpful assistant."
