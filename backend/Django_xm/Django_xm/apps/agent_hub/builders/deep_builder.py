from __future__ import annotations

import logging
import os
from typing import Any

# 官方 CompositeBackend：_SandboxGuardCompositeBackend 以其为基类（模块级导入，
# 类定义即求值；不能在函数内延迟导入）
from deepagents.backends import CompositeBackend
from langchain_core.tools import BaseTool, StructuredTool

from Django_xm.apps.agent_hub.builders._registry import register_builder
from Django_xm.apps.agent_hub.config import AgentType
from Django_xm.apps.agent_hub.exceptions import AgentCreationError
from Django_xm.async_utils import run_async

# ── 环 3 破除（spec 任务 4.3）────────────────────────────────────────────
# 原本模块级导入 research.prompts（DEEP_RESEARCH_SYSTEM_PROMPT /
# DOC_ANALYSIS_PROMPT_SUFFIX）、research.services._constants（SANDBOX_ALLOWED_DIRS）、
# research.services.adapter（OfficialDeepAgentAdapter）构成 agent_hub → research
# 反向依赖业务层（agent_hub ↔ research 循环的正向边）。处置：
# - 默认 prompt / doc suffix：改为 AgentConfig.prompt_factory /
#   doc_analysis_prompt_suffix 注入（业务组装方 research.services.agent_assembly
#   提供权威值，ARCH-03 依赖倒置）；
# - SANDBOX_ALLOWED_DIRS：下沉 common/sandbox/constants.py（机制层常量单源）；
# - adapter 包装上移 research（deep_builder 返回 AgentWrapper 元数据载体，
#   research.services.agent_assembly 组装 OfficialDeepAgentAdapter，af_16
#   韧性降级元数据 original_tools / original_config / model 保持贯通）。
from Django_xm.common.sandbox.constants import SANDBOX_ALLOWED_DIRS as _SANDBOX_ALLOWED_DIRS

logger = logging.getLogger(__name__)

# prompt_factory 缺失/失败时的通用兜底 prompt（原 _build_system_prompt 尾部
# except 分支同文案；业务默认 prompt 由 research 侧经 AgentConfig.prompt_factory 注入）
_DEEP_RESEARCH_FALLBACK_PROMPT = (
    "You are a deep research assistant. Conduct thorough research on the given topic."
)


def _ensure_sync_tool(tool: BaseTool) -> BaseTool:
    if not isinstance(tool, StructuredTool):
        return tool
    if tool.func is not None:
        return tool
    if tool.coroutine is None:
        return tool

    original_coroutine = tool.coroutine

    def _sync_run(**kwargs):
        return run_async(original_coroutine(**kwargs))

    return StructuredTool(
        name=tool.name,
        description=tool.description or "",
        args_schema=tool.args_schema,
        func=_sync_run,
        coroutine=original_coroutine,
    )


class _SandboxGuardCompositeBackend(CompositeBackend):
    """继承官方 CompositeBackend，覆写写操作施加 /sandbox/ 写入守卫。

    设计说明（deepagents 0.7.5 升级后）：
    - 不再包装 CompositeBackend（旧 _PatchCompositeBackend）：deepagents 0.7.5 内部通过
      ``type(backend).delete is not BackendProtocol.delete`` 做类级能力检测，
      包装对象在类层面没有 delete 方法会抛 AttributeError。
    - 通过继承官方 CompositeBackend，write/edit/awrite/aedit 覆写守卫，
      delete/adelete 等其余方法沿用官方实现，能力检测正常。

    守卫规则：
    /sandbox/ 是 Agent 工具区（研究脚本、第三方依赖等），
    只允许预定义的工具子目录（_SANDBOX_ALLOWED_DIRS）写入，
    其他 /sandbox/ 路径一律拒绝，引导 Agent 将研究产出写入 /notes/、/plans/、/reports/。
    """

    def _check_sandbox_path(self, file_path: str) -> str | None:
        norm = file_path.replace("\\", "/")
        if not norm.startswith("/sandbox/"):
            return None
        for allowed in _SANDBOX_ALLOWED_DIRS:
            if norm.startswith(allowed):
                return None
        allowed_list = ", ".join(_SANDBOX_ALLOWED_DIRS)
        return (
            f"Error: Path {norm} is not allowed in /sandbox/. "
            f"/sandbox/ is for tool execution only. "
            f"Research output must be written to /notes/, /plans/, or /reports/. "
            f"Allowed sandbox paths: {allowed_list}"
        )

    def write(self, file_path, content):
        err = self._check_sandbox_path(file_path)
        if err:
            from deepagents.backends.protocol import WriteResult

            return WriteResult(error=err, path=None)
        return super().write(file_path, content)

    async def awrite(self, file_path, content):
        err = self._check_sandbox_path(file_path)
        if err:
            from deepagents.backends.protocol import WriteResult

            return WriteResult(error=err, path=None)
        return await super().awrite(file_path, content)

    def edit(self, file_path, old_string, new_string, replace_all=False):
        err = self._check_sandbox_path(file_path)
        if err:
            from deepagents.backends.protocol import EditResult

            return EditResult(error=err, path=None, occurrences=None)
        return super().edit(file_path, old_string, new_string, replace_all=replace_all)

    async def aedit(self, file_path, old_string, new_string, replace_all=False):
        err = self._check_sandbox_path(file_path)
        if err:
            from deepagents.backends.protocol import EditResult

            return EditResult(error=err, path=None, occurrences=None)
        return await super().aedit(file_path, old_string, new_string, replace_all=replace_all)


def _get_backend(
    backend_type: str = "state",
    work_dir: str | None = None,
    sandbox_dir: str | None = None,
) -> Any:
    try:
        if backend_type == "state":
            from deepagents.backends import StateBackend

            return StateBackend()
        elif backend_type == "filesystem":
            from deepagents.backends import FilesystemBackend

            fs_backend = FilesystemBackend(root_dir=work_dir or ".", virtual_mode=True)

            if sandbox_dir and os.path.isdir(sandbox_dir):
                sandbox_backend = FilesystemBackend(root_dir=sandbox_dir, virtual_mode=True)
                composite = _SandboxGuardCompositeBackend(
                    default=fs_backend,
                    routes={"/sandbox/": sandbox_backend},
                    artifacts_root="/sandbox/artifacts",
                )
                logger.info(f"CompositeBackend: default={work_dir}, /sandbox/={sandbox_dir}")
                return composite

            return fs_backend
        elif backend_type == "local_shell":
            from deepagents.backends import LocalShellBackend

            # LocalShellBackend 签名：root_dir, virtual_mode, timeout, max_output_bytes, env, inherit_env
            # 使用 root_dir 指定工作目录（原 workdir 参数不存在，是历史误用）
            return LocalShellBackend(root_dir=work_dir or ".")
        else:
            logger.warning(f"未知的 backend 类型: {backend_type}，使用 StateBackend")
            from deepagents.backends import StateBackend

            return StateBackend()
    except ImportError as e:
        logger.warning(f"Backend 导入失败: {e}，将不使用 backend")
        return None


@register_builder(AgentType.DEEP_RESEARCH)
class DeepAgentBuilder:
    async def build(self, config) -> Any:
        from Django_xm.apps.agent_hub.builders._common import build_with_timeout

        return await build_with_timeout(
            self._build_internal,
            config,
            "DeepAgentBuilder.build",
        )

    async def _build_internal(self, config) -> Any:
        """编排深度研究 agent 的完整构建流程。

        流程：deepagents 可用性检查 → 工具解析（含 fs_* 冲突过滤）→
        middleware 链构建（含子代理工具注入）→ backend 解析 →
        system_prompt 解析（含文档分析引导）→ create_deep_agent 参数组装 →
        agent 创建与 AgentWrapper 元数据包装（adapter 组装上移 research 侧）。
        技能工具（invoke_skill/read_skill_resource）随 tools 统一装配，
        不经过 deepagents 原生 skills 参数。

        Args:
            config: AgentConfig 实例。
        """
        try:
            # 仅做 deepagents 可用性探测（构建期 fail-fast），实际调用在
            # _create_deep_agent_wrapper 内导入
            from deepagents import create_deep_agent  # noqa: F401
        except ImportError:
            from Django_xm.apps.agent_hub.exceptions import FrameworkNotAvailableError

            raise FrameworkNotAvailableError("deepagents 包不可用，深度研究功能无法启动") from None

        model, tools = await self._resolve_deep_tools(config)
        middleware_stack, tools = self._build_deep_middleware(config, tools)
        backend_type, work_dir, backend = self._resolve_deep_runtime(config)
        system_prompt, volatile_text = await self._resolve_deep_system_prompt(config, tools)
        # P0-1 前缀缓存裁决：易变分区（时间戳/文档上下文）装配到尾部注入通道，
        # system_prompt 只保留静态段（同一任务生命周期内逐字节稳定）。
        from Django_xm.apps.agent_hub.builders._common import attach_volatile_injection

        attach_volatile_injection(middleware_stack, volatile_text)
        agent_kwargs = self._build_deep_agent_kwargs(
            config, model, tools, middleware_stack, backend, system_prompt
        )
        return self._create_deep_agent_wrapper(
            config, model, tools, middleware_stack, agent_kwargs, backend_type, work_dir
        )

    async def _resolve_deep_tools(self, config) -> tuple[Any, list[BaseTool]]:
        """解析深度研究 agent 的模型与工具集。

        职责：解析 model/tools、将纯协程 StructuredTool 同步化、
        过滤与 deepagents 内置文件操作冲突的 fs_* 工具。

        Args:
            config: AgentConfig 实例。

        Returns:
            (model, tools) 元组，tools 为过滤冲突工具后的列表。
        """
        from Django_xm.apps.agent_hub.tool_resolver import resolve_tools

        # 模型已由 AgentFactory 统一解析并写入 config.model
        model = config.model
        tools = await resolve_tools(config)
        tools = [_ensure_sync_tool(t) for t in tools]

        # 过滤与 deepagents 内置工具冲突的自定义文件系统工具
        # 原因：deepagents 内置 write_file/read_file 使用 FilesystemBackend(root_dir=work_dir)，
        # 路径为 data/research/{thread_id}/，语义匹配深研任务目录。
        # 而 fs_* 工具（ResearchFileSystem）默认落 data/chat/{user_id}/{session_id}/
        # （按 用户·会话 分组，服务于代理模式），与深研任务目录语义不同。
        # 两套工具功能重复但路径语义不同，agent 可能调用错误的工具导致文件写入错误目录。
        # 解决方案：过滤 fs_* 工具，deepagents 内置工具已完全覆盖深研文件操作需求。
        _CONFLICT_TOOL_NAMES = {
            "fs_write_file",
            "fs_read_file",
            "fs_list_files",
            "fs_search_files",
        }
        original_count = len(tools)
        tools = [t for t in tools if getattr(t, "name", "") not in _CONFLICT_TOOL_NAMES]
        filtered_count = original_count - len(tools)
        if filtered_count > 0:
            logger.info(
                f"已过滤 {filtered_count} 个冗余文件系统工具 "
                f"(fs_write_file/fs_read_file 等)，deepagents 内置工具已覆盖文件操作"
            )
        return model, tools

    def _build_deep_middleware(self, config, tools: list[BaseTool]) -> tuple[list[Any], list[BaseTool]]:
        """构建深度研究 middleware 链并注入子代理派生工具。

        职责：构建 middleware 栈、显式注入 ApprovalMiddleware（双保险）、
        调用 _inject_and_assert_subagent_tools 注入并断言 spawn/wait 工具。

        Args:
            config: AgentConfig 实例。
            tools: 过滤冲突工具后的工具列表。

        Returns:
            (middleware_stack, tools) 元组，tools 为注入子代理工具后的最终列表。
        """
        from Django_xm.apps.agent_hub.middleware import build_middleware

        middleware_stack = build_middleware(config)

        # 显式注入 ApprovalMiddleware（核心安全组件，与 base_builder 共用
        # ensure_approval_middleware，不依赖 CapabilityRegistry 可选启用）
        # （build_middleware 收敛点已保底，此处为双保险）
        from Django_xm.apps.agent_hub.builders.middleware_utils import ensure_approval_middleware

        ensure_approval_middleware(middleware_stack)

        from Django_xm.apps.background_tasks.middleware import BackgroundNotificationMiddleware

        if not any(isinstance(m, BackgroundNotificationMiddleware) for m in middleware_stack):
            middleware_stack.append(BackgroundNotificationMiddleware())

        # 子代理不再内联到 deepagents graph（废弃阻塞 task 工具），
        # 统一通过 spawn_sub_agent 工具经 SubAgentRuntime 派生（独立 thread + checkpoint）。
        # retriever_tool 保留在主 agent 工具集，供 spawn_sub_agent 派生 doc-analyst 时
        # 由注册表从主 agent 工具中识别。
        # 注入后 fail-fast 断言 spawn/wait 必在工具集内（spec D3），缺失即构建失败。
        tools = self._inject_and_assert_subagent_tools(tools)
        from Django_xm.apps.agent_hub.subagent_tools.background import ensure_background_task_tools
        from Django_xm.apps.background_tasks.tool_wrapper import wrap_background_capable_tools

        tools = ensure_background_task_tools(tools)
        tools = wrap_background_capable_tools(tools)
        return middleware_stack, tools

    def _resolve_deep_runtime(self, config) -> tuple[str, str | None, Any]:
        """解析深度研究运行时环境（backend）。

        职责：编排 _ensure_work_dir / _resolve_backend，
        解析 backend_type 与 work_dir，并回写 config.work_dir。
        技能统一走工具装配（invoke_skill/read_skill_resource），不经 backend skills。

        Args:
            config: AgentConfig 实例。

        Returns:
            (backend_type, work_dir, backend) 元组。
        """
        backend_type = getattr(config, "backend_type", "filesystem") or "filesystem"
        work_dir = getattr(config, "work_dir", None)

        # 先确保 work_dir 存在，再创建 backend（backend 依赖 work_dir 作为 root_dir）
        work_dir, sandbox_dir = self._ensure_work_dir(backend_type, work_dir, config)
        config.work_dir = work_dir

        backend = self._resolve_backend(config, backend_type, work_dir, sandbox_dir)
        return backend_type, work_dir, backend

    async def _resolve_deep_system_prompt(self, config, tools: list) -> tuple[str, str]:
        """解析深度研究 system_prompt（静态段）与易变注入文本（volatile 段）。

        职责：config.system_prompt 为 None 时构建默认 prompt（自定义时输出
        续研上下文日志）；启用文档分析（use_doc_analysis）时追加
        doc_analysis_prompt_suffix 注入值（知识库检索引导，业务文案由
        research 组装方提供）；末尾无条件追加技能 L1 元数据清单
        （与 chat 同源，确保研究 agent 也能识别并调用技能）。

        P0-1 前缀缓存裁决：动态上下文 opt-in（deep_dynamic_context_enabled）
        开启时经 _common.build_dynamic_context_prompt 取得
        (static_prompt, volatile_text)——static_prompt 只含静态段（同一任务
        生命周期内逐字节稳定，Celery 恢复路径重建 agent 也不会使前缀缓存
        失效），volatile_text（时间戳等）由调用方经 attach_volatile_injection
        装配进尾部注入通道；构建失败或开关关闭时 volatile_text 为空串
        （回退 prompt 均为静态内容，无易变分区需要注入）。

        Args:
            config: AgentConfig 实例。

        Returns:
            (system_prompt, volatile_text) 元组。
        """
        volatile_text = ""
        system_prompt = config.system_prompt
        if system_prompt is None:
            # C5（审计 arch §1.3）：跨 app 读取 context_manager 公开配置单例
            # （context_manager/config.py 模块级 context_settings）的动态上下文 opt-in
            # 开关；agent_hub → context_manager 为既定分层方向（非 .importlinter 禁止边，
            # 禁止的是 ai_engine → agent_hub / research 等反向），开关语义与回退策略见 docstring。
            from Django_xm.apps.context_manager.config import context_settings

            if context_settings.deep_dynamic_context_enabled:
                from Django_xm.apps.agent_hub.builders._common import build_dynamic_context_prompt

                dynamic_result = await build_dynamic_context_prompt(config, prompt_mode="deep-research")
                if dynamic_result is not None:
                    system_prompt, volatile_text = dynamic_result
                    logger.info(f"DeepAgent 使用动态 system_prompt ({len(system_prompt)} 字符)")
                else:
                    logger.warning("DeepAgent 动态提示词构建失败，回退静态 deep-research prompt")
                    system_prompt = self._build_fallback_static_prompt(config)
            else:
                system_prompt = self._build_fallback_static_prompt(config)
        else:
            has_research_context = "先前研究" in system_prompt
            logger.info(
                f"DeepAgent 使用自定义 system_prompt "
                f"({len(system_prompt)} 字符, 含续研上下文: {has_research_context})"
            )

        # 当启用文档分析时，追加知识库检索引导到 system_prompt
        # （环 3 破除：suffix 业务文案经 AgentConfig.doc_analysis_prompt_suffix 注入，
        # 未注入时行为与"未启用文档分析"一致——不追加）
        tool_config = config.tool_config or {}
        use_doc_analysis = bool(tool_config.get("use_doc_analysis", False))
        doc_suffix = getattr(config, "doc_analysis_prompt_suffix", None)
        has_doc_suffix = bool(doc_suffix) and doc_suffix[:30] in system_prompt
        logger.info(
            f"DeepBuilder tool_config check: "
            f"use_doc_analysis={use_doc_analysis}, has_suffix={has_doc_suffix}"
        )
        if use_doc_analysis and doc_suffix and doc_suffix not in system_prompt:
            system_prompt += doc_suffix
            logger.info(f"DeepAgent system_prompt 已追加知识库文档分析引导 ({len(system_prompt)} 字符)")

        # 技能 L1 清单：与 chat 同源。动态上下文分支已由 build_dynamic_context_prompt
        # 注入过（含 "# 可用技能" 标记），此处仅在未注入时补齐。
        if "# 可用技能" not in system_prompt:
            from Django_xm.apps.agent_hub.builders._common import _build_skill_metadata_section
            from Django_xm.apps.tools.skills.usage import get_invocation_counts

            skill_user_id = next(
                (getattr(t, "user_id", None) for t in (tools or []) if getattr(t, "name", "") == "invoke_skill"),
                None,
            )
            skill_counts = await get_invocation_counts(skill_user_id)
            skill_section = _build_skill_metadata_section(tools, skill_counts)
            if skill_section:
                system_prompt = f"{system_prompt}\n\n{skill_section}"
                logger.info("DeepAgent system_prompt 已追加技能 L1 清单")
        return system_prompt, volatile_text

    def _build_fallback_static_prompt(self, config) -> str:
        """业务默认静态 prompt（deep_dynamic_context_enabled 关闭/动态构建失败时回退）。

        业务默认 prompt 经 AgentConfig.prompt_factory 注入（环 3 破除：
        业务组装方 research.services.agent_assembly 提供权威值，builder 不再
        import research.prompts）。未注入时仅剩通用兜底（组装方漏注入的显性信号）。
        """
        prompt_factory = getattr(config, "prompt_factory", None)
        if prompt_factory is not None:
            try:
                return prompt_factory()
            except Exception:
                logger.exception("注入的 deep_research 默认 prompt 提供失败，使用兜底 prompt")
                return _DEEP_RESEARCH_FALLBACK_PROMPT
        logger.warning("AgentConfig 未注入 prompt_factory，deep_research 使用通用兜底 prompt")
        return _DEEP_RESEARCH_FALLBACK_PROMPT

    def _build_deep_agent_kwargs(
        self,
        config,
        model: Any,
        tools: list[BaseTool],
        middleware_stack: list[Any],
        backend: Any,
        system_prompt: str,
    ) -> dict[str, Any]:
        """组装 create_deep_agent 的关键字参数。

        职责：拼接 model/tools/system_prompt 必选参数，按存在性条件注入
        middleware/memory/permissions/backend，叠加通用参数
        （_build_common_agent_kwargs）与 interrupt_on。
        技能统一经 tools 注入（invoke_skill/read_skill_resource），
        不再传 deepagents 原生 skills 参数。

        Args:
            config: AgentConfig 实例。
            model: 已解析的模型实例。
            tools: 注入子代理工具后的最终工具列表。
            middleware_stack: middleware 栈（非空时注入）。
            backend: 文件系统 backend（None 时不注入）。
            system_prompt: 最终 system_prompt。

        Returns:
            create_deep_agent 的关键字参数字典（同时作为 adapter 的
            original_config 韧性降级元数据）。
        """
        agent_kwargs: dict[str, Any] = {
            "model": model,
            "tools": tools,
            "system_prompt": system_prompt,
        }
        if middleware_stack:
            agent_kwargs["middleware"] = middleware_stack
        if config.memory:
            agent_kwargs["memory"] = config.memory
        if config.permissions:
            agent_kwargs["permissions"] = config.permissions
        if backend is not None:
            agent_kwargs["backend"] = backend

        from Django_xm.apps.agent_hub.builders._common import _build_common_agent_kwargs

        _build_common_agent_kwargs(config, agent_kwargs)

        interrupt_on = getattr(config, "interrupt_on", None)
        if interrupt_on:
            agent_kwargs["interrupt_on"] = interrupt_on
        return agent_kwargs

    def _create_deep_agent_wrapper(
        self,
        config,
        model: Any,
        tools: list[BaseTool],
        middleware_stack: list[Any],
        agent_kwargs: dict[str, Any],
        backend_type: str,
        work_dir: str | None,
    ) -> Any:
        """创建 deep agent 并包装为携带构建元数据的 AgentWrapper。

        职责：禁用 deepagents 自动 general-purpose subagent、调用
        create_deep_agent 创建 graph、注入完整构建元数据返回 AgentWrapper
        （韧性降级 _rebuild_with_degraded_tools 所需）。

        环 3 破除（spec 任务 4.3）：本方法原直接返回 research 侧
        ``OfficialDeepAgentAdapter``（构成 agent_hub → research 类型依赖边）；
        现改为返回 AgentWrapper 元数据载体（graph + thread_id / model /
        original_tools / original_config），OfficialDeepAgentAdapter 包装上移
        research.services.agent_assembly（research 消费 wrapper 组装 adapter），
        元数据逐字段原样贯通，af_16 韧性降级行为不变。

        Args:
            config: AgentConfig 实例（取 session_id 作为 thread_id）。
            model: 已解析的模型实例（adapter 降级直接 LLM 回答用）。
            tools: 最终工具列表（adapter 的 original_tools）。
            middleware_stack: middleware 栈（创建成功日志用）。
            agent_kwargs: create_deep_agent 的关键字参数（adapter 的 original_config）。
            backend_type: backend 类型名（创建成功日志用）。
            work_dir: 工作目录（adapter 文件系统根目录）。

        Returns:
            AgentWrapper 实例（携带完整构建元数据）。
        """
        from deepagents import create_deep_agent

        from Django_xm.apps.agent_hub.factory import AgentWrapper

        # 禁用 deepagents 自动 general-purpose subagent（阻塞 task 工具），
        # 深度研究子代理统一走 SubAgentRuntime.spawn + spawn_sub_agent 工具。
        self._disable_general_purpose_subagent(model)

        # 创建 deep agent（deepagents 0.7.5 官方机制）。
        graph = create_deep_agent(**agent_kwargs)
        logger.info(
            f"DeepAgent 创建成功 "
            f"(tools={len(tools)}, middleware={len(middleware_stack)}, backend={backend_type})"
        )
        # 返回 AgentWrapper 元数据载体（不返回 raw graph，也不再包装 research 侧
        # adapter），注入韧性降级所需的完整构建元数据：
        # - original_tools / original_config：_rebuild_with_degraded_tools 用降级工具集重建 graph
        # - model：_fallback_direct_answer 用原 model 直接 LLM 回答
        # - thread_id / work_dir：研究任务标识与文件系统根目录
        # chat_session_id 语义由 research 侧 adapter 组装点保持（默认 None，
        # astream_research_with_interrupts 内部从 ResearchTask.session_id 反查）。
        return AgentWrapper(
            graph=graph,
            work_dir=work_dir,
            thread_id=config.session_id or "",
            model=model,
            original_tools=tools,
            original_config=agent_kwargs,
        )

    @staticmethod
    def _inject_and_assert_subagent_tools(tools: list[BaseTool]) -> list[BaseTool]:
        """显式注入并断言研究主 agent 工具集包含子代理派生工具（fail-fast）。

        注入来源（唯一）：``agent_hub.subagent_tools``。CapabilityRegistry
        不注册 spawn/wait（``resolve_tools`` 不保证注入），因此研究主 agent 的
        ``spawn_sub_agent`` / ``wait_for_subagent`` 在此显式注入（按名称去重）。

        fail-fast 断言（spec fix-deep-research-subagent-activation D3）：
        注入后最终工具集必须同时包含两个子代理工具，缺失即抛
        :class:`AgentCreationError` 并携带完整工具集名单——静默缺失会导致主
        agent 无法派生子代理、研究链路退化为单 agent 直查，必须在构建期暴露。
        同时打印工具集完整名单，便于日志实证。

        Args:
            tools: ``resolve_tools`` 解析出的初始工具列表。

        Returns:
            注入子代理派生工具后的最终工具列表。

        Raises:
            AgentCreationError: 最终工具集缺失任一必需的子代理派生工具。
        """
        from Django_xm.apps.agent_hub.subagent_tools import spawn_sub_agent, wait_for_subagent

        required_names = ("spawn_sub_agent", "wait_for_subagent")
        existing_names = {getattr(t, "name", "") for t in tools}
        missing_tools = [
            t for t in (spawn_sub_agent, wait_for_subagent) if t.name not in existing_names
        ]
        tools = list(tools) + missing_tools

        tool_names = [getattr(t, "name", "") for t in tools]
        logger.info(f"研究主 agent 工具集 ({len(tool_names)} 个): {tool_names}")

        missing_names = [name for name in required_names if name not in set(tool_names)]
        if missing_names:
            raise AgentCreationError(
                f"深度研究主 agent 工具集缺失必需的子代理派生工具 {missing_names}，"
                f"研究链路强制子代理化（spec D3），构建失败；"
                f"当前工具集 ({len(tool_names)} 个): {tool_names}"
            )
        return tools

    @staticmethod
    def _disable_general_purpose_subagent(model: Any) -> None:
        """禁用 deepagents 自动 general-purpose subagent（阻塞 task 工具）。

        深度研究子代理统一走 SubAgentRuntime.spawn + spawn_sub_agent，
        deepagents 内置 task 工具（阻塞等待）不再暴露给深度研究主 agent。
        """
        try:
            # ⚠️ 三方库私有 API 依赖（审计 arch §1.3 C7，升级 deepagents 前必读）：
            # `deepagents._models` 是 deepagents 内部模块（下划线前缀，未列入包根
            # __init__.__all__），`get_model_provider` 属私有 API；同行另三个符号
            # （GeneralPurposeSubagentProfile / HarnessProfile / register_harness_profile）
            # 为根包公开导出。
            # 依赖版本：deepagents 0.7.5（requirements.txt `deepagents>=0.7.5`，实测安装 0.7.5）。
            # 升级风险：deepagents 升级可能移动/改名 _models.get_model_provider 或变更其
            # 返回值契约——下方 except Exception 会把 ImportError/AttributeError 等一并吞为
            # warning，「禁用 general-purpose subagent」静默失效（deepagents 内置阻塞
            # task 工具重新对主 agent 可见，破坏"业务执行必须经子代理"的调度约束），
            # 仅日志可见、无显式失败信号。升级后必须人工验证主 agent 工具集中不含 task 工具。
            # 不可修改三方库源码；收敛方向：跟进 deepagents 官方公开等价 API 后替换。
            from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, register_harness_profile
            from deepagents._models import get_model_provider

            provider = get_model_provider(model)
            if not provider:
                logger.warning("无法解析深度研究模型 provider，跳过禁用 general-purpose subagent")
                return
            register_harness_profile(
                provider,
                HarnessProfile(general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)),
            )
            logger.info(f"已禁用 deepagents general-purpose subagent（task 工具）: provider={provider}")
        except Exception as e:
            logger.warning(f"禁用 deepagents general-purpose subagent 失败（非致命）: {e}")

    def _resolve_backend(self, config, backend_type: str, work_dir: str | None, sandbox_dir: str | None = None) -> Any:
        if config.backend is not None:
            return config.backend

        return _get_backend(backend_type=backend_type, work_dir=work_dir, sandbox_dir=sandbox_dir)

    def _ensure_work_dir(self, backend_type: str, work_dir: str | None, config) -> tuple:
        """返回 (work_dir, sandbox_dir) 元组"""
        if backend_type != "filesystem":
            return (work_dir, None)
        if work_dir is not None:
            sandbox_dir = os.path.join(work_dir, "sandbox")
            return (work_dir, sandbox_dir)

        from django.conf import settings as django_settings

        data_dir = str(
            getattr(django_settings, "DATA_DIR", None)
            or os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "..",
                "..",
                "..",
                "..",
                "data",
            )
        )
        session_id = getattr(config, "session_id", None)
        if not session_id:
            raise ValueError("深度研究任务缺少 session_id，无法创建工作目录")
        work_dir = os.path.join(data_dir, "research", session_id)
        os.makedirs(work_dir, exist_ok=True)
        sandbox_dir = os.path.join(work_dir, "sandbox")
        os.makedirs(sandbox_dir, exist_ok=True)
        logger.info(f"自动创建工作目录: {work_dir}, sandbox: {sandbox_dir}")
        return (work_dir, sandbox_dir)
