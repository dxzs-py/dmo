"""
Agent 管理服务

从 chat_service.py 拆分出的 Agent 创建、配置和生命周期管理逻辑：
- Agent 创建（含 Checkpointer / Store 注入）
- 线程配置构建
"""

import logging
import uuid
from typing import Any

from Django_xm.apps.ai_engine.config import AGENT_RECURSION_LIMIT_CHAT

from .models_context import ChatContext

logger = logging.getLogger(__name__)


class AgentService:
    def __init__(self, user_id: int | None = None):
        self.user_id = user_id
        self._checkpointer = None
        self._store = None

        try:
            from Django_xm.apps.ai_engine.services.checkpointer_factory import get_store

            # 只初始化 Store（同步，全局缓存），不再创建同步 Checkpointer。
            # 流式聊天使用异步 Checkpointer，同步实例浪费连接且从不使用。
            self._store = get_store()
            logger.info("AgentService: Store 已初始化")
        except Exception as e:
            logger.warning(f"AgentService: Store 初始化失败: {e}")

    def build_thread_config(self, session_id: str | None = None, **kwargs) -> dict[str, Any]:
        thread_id = session_id or str(uuid.uuid4())
        config: dict[str, Any] = {
            "configurable": {"thread_id": thread_id, "checkpoint_ns": ""},
            # chat 单轮对话：工具循环步数适中（常量取值依据见 ai_engine/config.py）
            "recursion_limit": kwargs.pop("recursion_limit", AGENT_RECURSION_LIMIT_CHAT),
        }
        config.update(kwargs)
        return config

    async def create_agent_with_memory(
        self,
        data: dict[str, Any],
        prompt_mode: str = "agent",
        tool_config: dict[str, Any] | None = None,
        tools: list | None = None,
    ) -> tuple:
        from Django_xm.apps.agent_hub import AgentConfig, AgentType
        from Django_xm.apps.agent_hub import create as agent_hub_create
        from Django_xm.common.agent_state_signals import GovernanceState

        session_id = data.get("session_id")

        # checkpointer 由 agent_hub.factory 统一获取并注入（失败抛 AgentCreationError）。
        # Store 在本服务构造时初始化，此处注入供长期记忆使用。
        store = self._store
        context_schema = ChatContext if store is not None else None
        if store is not None:
            logger.info(f"Agent 已注入 Store + context_schema (user_id={self.user_id})")

        # 运行时动态注入：把 chat_service 预取的记忆文本装配成中间件，
        # 经 wrap_model_call request.override 合并进最后一条 user message
        # （尾部易变区，保前缀可缓存），不写回 checkpoint state。
        # 文档上下文/当前时间由 builder 链易变分区产出，经 merge_injection_text
        # 并入同一注入块（去重），无重复注入。
        middleware_stack: list = []
        injection_text = str(data.get("_memory_injection_context") or "").strip()
        if injection_text:
            try:
                from Django_xm.apps.context_manager.middleware import MemoryInjectionMiddleware

                middleware_stack.append(MemoryInjectionMiddleware(injection_text=injection_text))
                logger.info("已装配 MemoryInjectionMiddleware（记忆注入）")
            except Exception as e:
                logger.warning(f"MemoryInjectionMiddleware 构建失败，本次不注入记忆: {e}")

        config = AgentConfig(
            agent_type=AgentType.BASE,
            provider_id=data.get("provider_id"),
            model_name=data.get("model_name"),
            temperature=data.get("temperature"),
            max_tokens=data.get("max_tokens"),
            context_window=data.get("effective_context_window"),
            special_params=data.get("special_params"),
            tools=tools,
            tool_config=tool_config,
            system_prompt=data.get("_research_system_prompt"),
            prompt_mode=prompt_mode,
            middleware=middleware_stack or None,
            checkpointer=None,
            store=store,
            context_schema=context_schema,
            state_schema=GovernanceState,
            user_id=self.user_id,
            session_id=session_id,
            enable_guardrails=data.get("enable_guardrails", False),
            guardrails_strict_mode=data.get("guardrails_strict_mode", False),
            enable_pii=data.get("enable_pii", False),
            enable_human_in_loop=data.get("enable_human_in_loop", False),
        )

        agent = await agent_hub_create(config)
        thread_config = self.build_thread_config(session_id)
        # 返回 config：调用方从 config.model 读取 AgentFactory 统一创建的模型包装实例
        return agent, thread_config, config
