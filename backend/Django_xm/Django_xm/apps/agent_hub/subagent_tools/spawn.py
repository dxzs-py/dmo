"""统一 ``spawn_sub_agent`` 子代理创建工具（SubAgentRuntime 唯一入口）。

替代 DeepAgents 阻塞 ``task`` 工具。``spawn_sub_agent`` 内部调用 ``SubAgentRuntime.spawn``：

- 异步非阻塞：立即返回 ``SubAgentInstance``（thread_id + status）；父 Agent 可继续其他任务
  或结束本轮，需要结果时调用 ``wait_for_subagent``，完成后由统一通知链路自动通知。
- 工具集：继承父 agent 全部工具 + 注册表专用工具（按 tool_name 去重），
  spawn/wait 一并继承——支持嵌套子代理（深度上限 MAX_SUBAGENT_DEPTH=3，
  超限由 _resolve_depth 抛错作为工具错误返回，不会无限递归；
  嵌套 wait 由 langgraph_adapter 业务 wait 分支注册父 awaiter 唤醒恢复）。
- 子 Agent 能力对等：独立 thread_id + 独立 checkpoint；interrupt 归属子 Agent 自身。
- 嵌套超限 / 参数非法等异常作为 Tool 错误结果返回，不终止父 graph。

依赖方向（高层 → 低层）：
- ``agent_hub.subagent_tools`` → ``ai_engine.subagent_runtime``（子代理唯一入口 + 注册表）
- ``agent_hub.subagent_tools`` → ``tools``（获取/解析工具集）
- 工具集与运行配置经 ``configurable`` 显式传递（主 agent 由 chat_service /
  research_runner 写入，子代理由 langgraph_adapter._build_configurable 逐层覆盖），
  无全局旁路。
- ``configurable`` 从每次工具调用的 RunnableConfig 参数读取（BaseTool 官方
  config 注入机制，见 langchain_core.tools.base.arun 对 ``config: RunnableConfig``
  参数的签名检测注入），本工具为模块级单例、完全无实例运行状态——跨会话并发
  派生时各调用读各自 config，不存在实例字段覆写导致的串号。
"""

from __future__ import annotations

import json
import logging
from typing import Annotated

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, InjectedToolCallId
from pydantic import BaseModel, Field

from Django_xm.apps.tools.errors import TOOL_VERSION

logger = logging.getLogger(__name__)

# 子代理创建工具名称。
SPAWN_TOOL_NAME = "spawn_sub_agent"


class SpawnInput(BaseModel):
    agent_name: str = Field(
        description="子代理名称/任务名，简短标识（如 web-researcher / doc-analyst / code-reviewer）"
    )
    task: str = Field(description="子代理任务描述，详细说明需要独立完成的工作")
    tools: list[str] = Field(
        default_factory=list,
        description="可选，显式追加的工具名列表；缺省时继承主 agent 全部工具 + 注册表专用工具",
    )


class SpawnSubAgentTool(BaseTool):
    name: str = SPAWN_TOOL_NAME
    version: str = TOOL_VERSION
    metadata: dict = Field(
        default_factory=lambda: {"tier": "extended", "visibility": "selectable", "category": "agent"}
    )
    description: str = (
        "派生一个子代理独立执行指定任务。本工具立即返回子代理 thread_id（即后台 task_id）。"
        "普通代理模式可继续其他任务或结束本轮，子代理完成后系统会自动通知你并继续处理；"
        "下一步立即需要结果时调用 wait_for_subagent 挂起等待。"
        "深度研究等同步编排场景必须调用 wait_for_subagent 等待结果后再继续。"
        "适用：并行处理子任务、把独立工作委派给专门代理。"
        "不适用：需要立即拿到结果的单步操作（应由父代理直接完成）。"
        "参数：agent_name-子代理名称（必填，简短标识，"
        "可用 web-researcher/doc-analyst/general-purpose 命中注册表角色），"
        "task-子代理任务描述（必填，详细说明），"
        "tools-可选追加工具名列表（缺省继承主 agent 全部工具 + 注册表专用工具）。"
        "边界：子代理有最大嵌套深度限制（超限返回错误说明，父代理可据此调整策略）。"
    )
    args_schema: type[BaseModel] = SpawnInput

    # ── 执行逻辑 ────────────────────────────────────────────────────────────────

    def _run(self, agent_name: str, task: str, tools: list[str] | None = None) -> str:
        return "spawn_sub_agent 需要异步执行，请通过 ainvoke 调用"

    async def _arun(
        self,
        agent_name: str,
        task: str,
        tools: list[str] | None = None,
        tool_call_id: Annotated[str | None, InjectedToolCallId] = None,
        config: RunnableConfig = None,
    ) -> str:
        """派生子代理（异步非阻塞，立即返回实例元数据）。

        ``config`` 由 BaseTool 执行机制按签名注入（langchain_core.tools.base.arun
        检测 ``config: RunnableConfig`` 参数后传入本次调用的 RunnableConfig，
        经 ensure_config 恒非 None）——按调用局部读取 configurable，禁止缓存到
        实例字段（本工具为进程级单例，实例缓存会导致跨会话并发串号）。

        异常透传：SubAgentError 等作为字符串错误返回（父 graph 不终止）。
        """
        try:
            from Django_xm.apps.agent_hub import AgentConfig, AgentType
            from Django_xm.apps.ai_engine.subagent_runtime import get_subagent_runtime
            from Django_xm.apps.ai_engine.subagent_runtime.registry import (
                get_subagent_spec,
                resolve_dedicated_tools,
                resolve_system_prompt,
            )

            # 注意：annotation 必须为裸 RunnableConfig（_get_runnable_config_param
            # 按 type is RunnableConfig 精确匹配，Optional/Union 不会被注入）。
            configurable = dict((config or {}).get("configurable") or {})
            # 父 thread_id：RunnableConfig 的 thread_id（主 agent = session_id /
            # research task id；子代理 = subagent_xxx）。
            parent_thread_id = configurable.get("thread_id") or ""
            # 父 agent 工具集与运行配置：经 configurable 显式逐层传递
            # （主 agent 由 chat_service / research_runner 写入，子代理由
            # langgraph_adapter._build_configurable 写入自身工具集后覆盖传递），
            # 替代历史 get_parent_tool_context 全局旁路——任意深度嵌套继承
            # 完整工具集，不依赖外部注册时机。
            main_tool_names = configurable.get("tool_names") or []

            # 自身工具调用 ID：LangChain 通过 InjectedToolCallId 在工具执行时注入
            # （ToolNode 场景）；直接 ainvoke 等非工具调用上下文时为 None，防御为空串。
            spawn_tool_call_id = tool_call_id or ""

            # 深度思考继承：读取父 agent 实际生效的深度思考开关
            # （chat_service 在 configurable 写入 enable_deep_thinking，
            # 已含模型能力判定），子代理 AgentConfig 对齐继承。
            enable_deep_thinking = bool(configurable.get("enable_deep_thinking", False))
            # 透传到子代理 configurable：SubAgentContentMiddleware 据此在关闭深度思考
            # 时丢弃模型仍输出的 reasoning（部分模型无法被 thinking=disabled 关闭）。
            configurable["enable_deep_thinking"] = enable_deep_thinking

            user_id = configurable.get("user_id")
            session_id = configurable.get("session_id") or parent_thread_id
            # 模型选择继承（双字段）：缺 provider_id 时子代理 resolve_model 回退
            # SystemConfig 默认模型，用户在 UI 选择的主模型对子代理失效
            provider_id = configurable.get("provider_id")
            model_name = configurable.get("model_name")
            store = configurable.get("store")
            enable_background_tasks = bool(configurable.get("enable_background_tasks", True))
            research_work_dir = configurable.get("research_work_dir") or None

            # 工具集：继承父 agent 全部工具 + 注册表专用工具 + 显式 tools（去重）。
            # spawn/wait 一并继承以支持嵌套子代理（深度上限由 _resolve_depth 兜底，
            # 嵌套 wait 恢复由 langgraph_adapter 业务 wait 分支承担）。
            main_tools = await self._resolve_main_tools(main_tool_names, user_id)

            spec = get_subagent_spec(agent_name)
            dedicated_tools = (
                resolve_dedicated_tools(spec, main_tools, retriever_prefixes=self._get_retriever_tool_prefixes())
                if spec
                else []
            )
            extra_tools = await self._resolve_extra_tools(tools, user_id) if tools else []

            merged = self._merge_tools(main_tools, dedicated_tools, extra_tools)
            if not enable_background_tasks:
                from Django_xm.apps.agent_hub.subagent_tools.background import strip_background_task_tools

                merged = strip_background_task_tools(merged)

            # system_prompt：注册表角色提示（命中注册表时）；否则空，由 task 作为任务输入。
            # 角色词为注册表内置数据（spec 任务 4.3 环 3：原经本层从
            # research.prompts 注入的边已消除，注册表与角色 prompt 同域单源）。
            system_prompt = resolve_system_prompt(agent_name) if spec else ""

            agent_config = AgentConfig(
                agent_type=AgentType.BASE,
                name=agent_name,
                system_prompt=system_prompt,
                tools=merged,
                user_id=user_id,
                session_id=session_id,
                provider_id=provider_id,
                model_name=model_name,
                store=store,
                # 深度思考继承主 agent 实际生效开关（含 provider 禁用注入，见 model_resolver）
                enable_deep_thinking=enable_deep_thinking,
                # 后台能力按执行域继承：chat 开启，深度研究关闭
                enable_background_tasks=enable_background_tasks,
                # 研究工作区根目录：深度研究子代理挂载同目录文件工具
                research_work_dir=research_work_dir,
            )

            runtime = get_subagent_runtime()
            instance = await runtime.spawn(
                parent_thread_id=parent_thread_id,
                agent_config=agent_config,
                task=task,
                configurable=configurable,
                spawn_tool_call_id=spawn_tool_call_id,
            )

            guidance = (
                "子代理独立异步运行；需要结果时调用 wait_for_subagent，"
                "否则完成后系统会自动通知你。"
                if enable_background_tasks
                else "请调用 wait_for_subagent 等待其完成并获取结果后再继续。"
            )
            return (
                "子代理已启动\n"
                f"- 名称: {agent_name}\n"
                f"- thread_id: {instance.thread_id}\n"
                f"- 状态: {instance.status}\n\n"
                f"{guidance}其思考/工具/审批将展示在子代理卡片中。"
            )
        except Exception as e:
            # 嵌套超限 / 参数非法等：作为 Tool 错误结果返回，不终止父 graph
            import traceback

            logger.warning(
                f"spawn_sub_agent 失败: agent_name={agent_name}, err={e}\n{traceback.format_exc()}"
            )
            return json.dumps(
                {"error": f"子代理创建失败: {str(e) or repr(e)}"},
                ensure_ascii=False,
            )

    @staticmethod
    def _get_retriever_tool_prefixes() -> tuple[str, ...]:
        """获取检索类工具名前缀（机制层常量，common 单源）。

        来源 common.constants.RETRIEVER_TOOL_NAME_PREFIXES（spec 任务 4.3 环 3
        自 research.services._constants 下沉），供 ai_engine 注册表识别
        doc-analyst 专用检索工具。
        """
        from Django_xm.common.constants import RETRIEVER_TOOL_NAME_PREFIXES

        return RETRIEVER_TOOL_NAME_PREFIXES

    async def _resolve_main_tools(self, main_tool_names: list[str], user_id: int | None) -> list:
        """继承父 agent 全部工具（按工具名解析）。

        main_tool_names 来自父 configurable["tool_names"]（主 agent 由
        chat_service / research_runner 写入，子代理由 langgraph_adapter
        逐层传递）。为空（如异常场景）时回退基础工具集。
        """
        if not main_tool_names:
            from Django_xm.apps.tools import get_all_basic_tools

            return get_all_basic_tools()
        try:
            from Django_xm.apps.tools import get_tools_for_request_async

            return await get_tools_for_request_async(
                use_tools=True,
                selected_tools=list(main_tool_names),
                user_id=user_id,
            )
        except Exception as e:
            logger.warning(f"继承主 agent 工具失败，回退基础工具集: {e}")
            from Django_xm.apps.tools import get_all_basic_tools

            return get_all_basic_tools()

    async def _resolve_extra_tools(self, tools: list[str], user_id: int | None) -> list:
        """解析显式追加工具名列表。"""
        try:
            from Django_xm.apps.tools import get_tools_for_request_async

            return await get_tools_for_request_async(
                use_tools=True,
                selected_tools=list(tools),
                user_id=user_id,
            )
        except Exception as e:
            logger.warning(f"解析显式追加工具失败: {e}")
            return []

    @staticmethod
    def _merge_tools(*tool_lists) -> list:
        """合并多个工具列表，按工具名去重（保留首次出现的版本）。"""
        seen: set[str] = set()
        merged: list = []
        for tools in tool_lists:
            if not tools:
                continue
            for t in tools:
                name = getattr(t, "name", "") or ""
                if name and name in seen:
                    continue
                seen.add(name)
                merged.append(t)
        return merged


spawn_sub_agent = SpawnSubAgentTool()
