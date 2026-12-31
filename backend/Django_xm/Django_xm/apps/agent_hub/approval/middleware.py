"""统一审批中间件

基于 AgentMiddleware 实现，在 after_model 阶段批量拦截
AIMessage.tool_calls 中需要审批的工具调用。

设计目标：
    1. 解决并行工具调用只捕获首个 GraphInterrupt 的问题（Send API 限制）
    2. 收敛散落在各工具内部的审批逻辑到独立策略类
    3. 统一三套审批机制（工具级 interrupt / 项目自定义 HITL / 官方 HITL）

风险分级（RiskLevel）：
    - SAFE: 自动通过，不 interrupt，仅写审计日志（auto_approved=True）
    - CONTROLLED: 进入 interrupt 批次，常规审批 UI
    - HIGH: 进入 interrupt 批次，前端红名高亮 + 强制 Docker 沙箱执行

工作流程：
    1. AIMessage 生成后、tools 节点执行前，触发 aafter_model
    2. 扫描 last_ai_msg.tool_calls，对每个 tool_call 查找对应 Policy
    3. SAFE 级 tool_call：跳过 interrupt，注册 tool_call_lifecycle 上下文 +
       转换为 TOOL_CALL_RUNNING 事件（auto_approved=True），让工具正常执行
    4. CONTROLLED/HIGH 级 tool_call：构建审批请求（携带 risk_level），进入 interrupt 批次
    5. 一次 interrupt() 携带所有审批请求
    6. 处理用户返回的决策列表，修订 AIMessage.tool_calls

审批决策边界：
    - 审批决策完全在 middleware 内完成，工具层不参与审批判断
    - approved 的 tool_call 保留原参数（工具层不参与审批判断）
    - rejected/timeout 的 tool_call 仍保留在 tool_calls 中（让 should_continue
      路由到 ToolNode），同时在 artificial_messages 中注入 error ToolMessage，
      ToolNode 检测到已有 ToolMessage 后跳过执行，流程回到 call_model 让 LLM
      收到拒绝/超时反馈后自行决定下一步
"""

import logging
import uuid
from typing import Any

from asgiref.sync import sync_to_async
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

# 模块级导入 interrupt：测试通过 patch("...middleware.interrupt") 拦截调用，
# 局部导入会导致 patch 失败（AttributeError: module has no attribute 'interrupt'）
from langgraph.types import interrupt

from Django_xm.common.approval_utils import derive_cross_module_id_from_source
from Django_xm.common.observability.approval_metrics import approval_metrics
from Django_xm.common.risk_levels import RiskLevel

from .policies import (
    UnregisteredToolApprovalPolicy,  # noqa: F401  # 测试 patch 锚点；生产解析统一走 step_gate.resolve_tool_policy
)
from .step_gate import resolve_tool_policy

logger = logging.getLogger(__name__)


def _build_rejection_feedback_message(tool_name: str, operation_desc: str) -> str:
    """构造拒绝审批后返回给模型的 error ToolMessage 内容。

    对齐主流 HITL（LangChain reject feedback / OpenAI Agents SDK rejection_message）：
    拒绝结果作为错误反馈交回模型以继续运行，但明确禁止重复调用或绕过拒绝，
    避免模型自行换参数/等价工具重试被拒操作。
    """
    return (
        f"用户已拒绝执行工具 {tool_name}（操作内容: {operation_desc}）。"
        f"该工具未被执行。请勿重复调用该工具，也不要通过调整参数或改用等价工具绕过用户的拒绝。"
        f"请基于已有信息继续回答，或提供不依赖该操作的说明；"
        f"如确需该操作，请向用户说明原因并等待用户明确指示后再重新发起请求。"
    )


def apply_skill_allowed_tools(
    risk_level: RiskLevel, tool_name: str, skill_allowed_tools: list[str] | tuple[str, ...]
) -> RiskLevel:
    """skill allowed-tools 免审批降级（B3）。

    仅 CONTROLLED 可降为 SAFE；HIGH 永不降级（安全底线）。
    """
    if tool_name in skill_allowed_tools and risk_level == RiskLevel.CONTROLLED:
        return RiskLevel.SAFE
    return risk_level


class SyncApprovalNotSupportedError(RuntimeError):
    """同步执行路径不支持审批拦截（fail-closed 拒绝执行）。

    ApprovalMiddleware 的审批主链路为异步（aafter_model），同步 after_model
    无法执行审批流程；抛出本异常终止同步链路的工具执行，防止绕过审批。
    """


# 系统编排工具（非审批类 interrupt，显式封闭清单——非 fail-open 逃生门）：
# wait_for_subagent 的工具设计即"父 Agent 业务等待挂起（非审批 interrupt）"
# （agent_hub/subagent_tools/wait.py），入审批流会打断 fan-out/fan-in 等待
# （spawn_sub_agent 已承担派发侧审批）。该清单内的工具保持原"无策略"分支
# 行为：注册 ToolCallContext（完整参数）+ 发布 TOOL_CALL_PENDING，不审批。
# 清单外的一切未注册工具一律走 UnregisteredToolApprovalPolicy 兜底审批。
SYSTEM_ORCHESTRATION_TOOLS = frozenset({"wait_for_subagent", "wait_for_background_task"})


class ApprovalMiddleware(AgentMiddleware):
    """统一审批中间件

    在 after_model 阶段扫描 AIMessage.tool_calls，
    对所有需要审批的工具调用批量发起一次 interrupt()，
    确保 __interrupt__ 事件包含所有审批请求。
    """

    def __init__(self, policies: list[Any] | None = None):
        super().__init__()
        if policies is None:
            policies = self._default_policies()
        self.policies = {p.tool_name: p for p in policies}
        logger.info(f"ApprovalMiddleware 初始化: 注册策略 {list(self.policies.keys())}")

    @staticmethod
    def _default_policies() -> list[Any]:
        from .policies import (
            READ_ONLY_TOOL_WHITELIST,
            AttachmentRagSearchApprovalPolicy,
            AttachmentReaderApprovalPolicy,
            BackgroundTaskControlApprovalPolicy,
            EditFileApprovalPolicy,
            # deepagents 框架工具审批策略
            # deepagents FilesystemMiddleware 提供的工具名称与项目自定义工具不同，
            # 需要独立注册策略，否则 write_file/edit_file/execute 等工具会绕过审批
            ExecuteApprovalPolicy,
            FileReaderApprovalPolicy,
            FsReadFileApprovalPolicy,
            FsWriteFileApprovalPolicy,
            GlobApprovalPolicy,
            GrepApprovalPolicy,
            LsApprovalPolicy,
            ReadFileApprovalPolicy,
            ReadOnlyApprovalPolicy,
            ShellExecApprovalPolicy,
            SpawnApprovalPolicy,
            TodoWriteApprovalPolicy,
            TodoWriteFileApprovalPolicy,
            WebFetchApprovalPolicy,
            WebSearchApprovalPolicy,
            WriteFileApprovalPolicy,
        )

        return [
            # 项目自定义工具策略
            ShellExecApprovalPolicy(),
            FileReaderApprovalPolicy(),
            AttachmentRagSearchApprovalPolicy(),
            FsWriteFileApprovalPolicy(),
            FsReadFileApprovalPolicy(),
            AttachmentReaderApprovalPolicy(),
            # 子代理派生工具策略（spawn_sub_agent）
            SpawnApprovalPolicy(),
            # 后台任务管理工具（list/get/cancel）：SAFE 自动通过（仅审计）
            BackgroundTaskControlApprovalPolicy("list_background_tasks"),
            BackgroundTaskControlApprovalPolicy("get_background_task_result"),
            BackgroundTaskControlApprovalPolicy("cancel_background_task"),
            # 其他副作用工具策略（deepagents write_todos + 项目自定义 todo_write）
            TodoWriteApprovalPolicy(),
            TodoWriteFileApprovalPolicy(),
            # deepagents 框架工具策略
            # execute → 继承 ShellExecApprovalPolicy 黑白名单逻辑
            ExecuteApprovalPolicy(),
            # write_file/edit_file → 写副作用，固定 high，始终需要审批
            WriteFileApprovalPolicy(),
            EditFileApprovalPolicy(),
            # read_file → 继承 FileReaderApprovalPolicy 绝对路径审批逻辑
            ReadFileApprovalPolicy(),
            # deepagents 内置只读工具 → SAFE 自动通过（注册 ctx 保证参数完整）
            LsApprovalPolicy(),
            GlobApprovalPolicy(),
            GrepApprovalPolicy(),
            WebSearchApprovalPolicy(),
            WebFetchApprovalPolicy(),
            # 只读工具白名单（2.1 fail-closed 配套）：对照 tools/__init__.py
            # 装配全集逐个核定，SAFE 自动通过 + 审计；白名单外未注册工具
            # 一律走 UnregisteredToolApprovalPolicy 兜底（CONTROLLED 需审批）
            *(ReadOnlyApprovalPolicy(tool_name=name) for name in READ_ONLY_TOOL_WHITELIST),
        ]

    def after_model(self, state, runtime):
        """同步 after_model 钩子：fail-closed，拒绝执行（2.2）。

        审批主链路为异步（aafter_model：批量 interrupt + async 事件发布 +
        sync_to_async 包裹的 DB/cache 访问），同步 invoke 路径不具备审批
        执行条件。若同步钩子静默放行（原实现 return None），同步链路的
        工具调用将完全绕过审批（fail-open）。

        处置（fail-closed 优先）：
        - 本轮 AIMessage 携带 tool_calls → logger.error 并抛出
          SyncApprovalNotSupportedError，终止本轮工具执行（宁可不执行，
          不可不审批）；
        - 无 tool_calls（纯文本回复轮）→ 无需审批，返回 None 正常放行。

        修复同步链路的正确方式是改用异步执行（astream/ainvoke），而非
        在同步钩子中补审批。
        """
        messages = state.get("messages", []) if isinstance(state, dict) else []
        has_tool_calls = False
        for msg in reversed(messages):
            if isinstance(msg, AIMessage):
                has_tool_calls = bool(getattr(msg, "tool_calls", None))
                break

        if not has_tool_calls:
            # 纯文本回复轮：无工具执行，无需审批，放行
            return None

        logger.error(
            "[ApprovalMiddleware] 同步 after_model 路径不支持审批（fail-closed）："
            "同步 invoke 会绕过审批拦截，已拒绝本轮工具执行；"
            "请改用异步链路（astream/ainvoke）运行带工具的 agent。"
        )
        raise SyncApprovalNotSupportedError(
            "ApprovalMiddleware 同步 after_model 路径不支持审批（fail-closed）："
            "本轮检测到待执行 tool_calls，为避免绕过审批已拒绝执行。"
            "请使用异步链路（astream/ainvoke）运行 agent。"
        )

    @staticmethod
    def _extract_subagent_context(state: dict | None = None) -> dict | None:
        """提取子 agent 上下文（主/子判定 spec D1）。

        以 ``configurable.subagent_thread_id`` 非空作为子代理唯一判定：
        - 主 agent（thread_id 为空）：返回 None（assess_risk 不做加权）。
        - 真子代理（thread_id 非空）：嵌套层级字段从 state 读取
          （SubAgentNestingMiddleware.before_model 写入，仅作展示元数据）：
          - subagent_depth: int，嵌套层级（子代理 ≥1）
          - subagent_path: list[str]，完整调用链路（如 ["main", "web-researcher"]）
          - subagent_risk_ceiling: str，子 agent 角色风险上限

        其余上下文来源：
        1. get_config().metadata.lc_agent_name：子 agent 名称（create_agent 官方设置）
        2. subagent_thread_id：子代理 SSE 定向推送路由标识符（SubAgentRuntime 适配器写入）

        Args:
            state: 当前 agent state（aafter_model 参数）

        Returns:
            dict | None: 子代理上下文字典；主 agent 返回 None
        """
        try:
            from langgraph.config import get_config

            agent_name = ""
            subagent_thread_id = ""
            try:
                config = get_config()
                metadata = config.get("metadata") if isinstance(config, dict) else None
                agent_name = (metadata or {}).get("lc_agent_name") or ""
                # subagent_thread_id（spec D1 主/子判定 + D10 定向推送）：
                # 由 SubAgentRuntime 适配器写入 configurable，主 agent 无此字段
                subagent_thread_id = (config.get("configurable") or {}).get("subagent_thread_id") or ""
            except Exception as e:
                logger.debug(f"[ApprovalMiddleware] 读取 lc_agent_name/subagent_thread_id 失败(非致命): {e}")

            # 主 agent（spec D1）：subagent_thread_id 为空，不做风险加权
            if not subagent_thread_id:
                return None

            state = state or {}
            depth = state.get("subagent_depth", 0)
            agent_path = state.get("subagent_path")
            risk_ceiling = state.get("subagent_risk_ceiling")

            if not isinstance(depth, int) or depth < 0:
                depth = 0
            if not isinstance(agent_path, list):
                agent_path = []

            # risk_ceiling 可能是 RiskLevel 枚举或字符串，统一为 RiskLevel
            if risk_ceiling is not None and not isinstance(risk_ceiling, RiskLevel):
                try:
                    risk_ceiling = RiskLevel(risk_ceiling)
                except (ValueError, TypeError):
                    risk_ceiling = None

            return {
                "risk_ceiling": risk_ceiling,
                "depth": depth,
                "agent_name": agent_name or "",
                "agent_path": agent_path,
                # 0.7.5 官方机制不提供父 task 工具的 tool_call_id，留空（前端不展示父链路）
                "parent_tool_call_id": "",
                # 子代理 SSE 定向推送路由标识符（spec D10）
                "subagent_thread_id": subagent_thread_id,
            }
        except Exception as e:
            logger.debug(f"[ApprovalMiddleware] 提取 subagent_context 失败(非致命): {e}")
            return None

    @staticmethod
    def _compute_layer_position(state: dict | None) -> int | None:
        """计算当前 agent 图层已输出正文长度（Agent 图层嵌套规范 D3，按图层局部化）。

        position 语义：触发工具调用瞬间该图层自身已输出 content 长度。aafter_model
        执行时 ``state["messages"]`` 已含本轮完整 AIMessage，对所有 assistant 消息的
        str content 求和即得该图层累计正文长度，与执行层 content_state 权威值一致
        （聊天跨 LLM 轮次累计；middleware 运行在哪个图的 aafter_model，state 就是
        哪个图层——子代理天然按自身图层累计，无需额外区分）。

        Returns:
            累计正文长度；无法计算（state 缺失 / 无消息）时返回 None（调用方跳过绑定）
        """
        msgs = (state or {}).get("messages") if isinstance(state, dict) else None
        if not msgs:
            return None
        total = 0
        for m in msgs:
            # 仅累计 assistant 消息的字符串正文（tool_call 轮 content 为空串，不影响求和）
            if isinstance(m, AIMessage) and isinstance(getattr(m, "content", None), str):
                total += len(m.content)
        return total

    @staticmethod
    def _resolve_execution_context(state, runtime) -> dict:
        """解析工具执行上下文（module/module_id/cross_module_id/嵌套层级字段）。

        受控分支（aafter_model）与 SAFE/无策略分支（_audit_auto_approved_tools）
        共用同一套解析逻辑（root cause 修复：此前受控分支直接引用
        ``_audit_auto_approved_tools`` 作用域内的 ``module`` 等变量，
        触发 ``name 'module' is not defined``，register+bind_position 静默失败，
        受控工具 position 缺失）。提取为单一权威解析点，两条分支结果一致。

        Returns:
            dict: module/module_id/cross_module_id/assistant_message_id/
                subagent_thread_id/sub_depth/sub_agent_path/sub_risk_ceiling/
                sub_parent_tool_call_id/sub_agent_name/thread_id/configurable
        """
        from Django_xm.common.event_schema import EventSource
        # derive_cross_module_id_from_source 已在模块顶部从 approval_utils 导入，
        # 此处不得从 realtime_events 重复导入（该模块无此函数，会抛 ImportError
        # 导致 register+bind_position 静默失败、工具 position 缺失、流式正文乱序）。

        # 提取 configurable（deepagents 0.7.5 升级后 runtime 无 config 属性，
        # 优先用 get_config()，回退 runtime）
        configurable: dict = {}
        try:
            from langgraph.config import get_config as _get_config

            _cfg = _get_config()
            if isinstance(_cfg, dict):
                configurable = _cfg.get("configurable") or {}
        except Exception as e:
            logger.debug(f"[ApprovalMiddleware] get_config 读取 configurable 失败(非致命): {e}")
        if not configurable:
            try:
                if hasattr(runtime, "config"):
                    _config = runtime.config
                    if isinstance(_config, dict):
                        configurable = _config.get("configurable") or {}
                elif isinstance(runtime, dict):
                    configurable = runtime.get("configurable") or {}
            except Exception:
                # runtime 结构不可识别时回退到空 configurable，后续以默认值处理
                logger.debug("提取 runtime configurable 失败，使用空字典")

        # 判断来源：深度研究 agent 的 configurable 含 thread_id（=task_id）
        # approval_thread_id（langgraph 工具链子代理注入）：子代理 checkpoint 用独立
        # thread_id（避免与主 agent 共享 checkpoint），审批归集需挂回父任务/会话，
        # 故优先读 approval_thread_id（父 thread_id），回退当前 thread_id。
        thread_id = configurable.get("approval_thread_id") or configurable.get("thread_id", "")
        # assistant_message_id：chat 关联深度研究场景由 research_runner 注入 config，
        # 工具事件注册携带归属消息 ID（前端 toolCallsMap → message.toolCalls 归属依赖）
        assistant_message_id = configurable.get("assistant_message_id") or ""
        # chat_session_id：chat 模块必填，deep_research 关联 chat 时填，learning 为 thread_id
        chat_session_id = (
            configurable.get("chat_session_id")
            or configurable.get("session_id")
            or configurable.get("thread_id")
            or ""
        )

        # 主/子判定（spec D1）：subagent_thread_id 非空 ⇔ 子代理
        # （SubAgentRuntime 适配器写入 configurable；主 agent 无此字段）
        subagent_thread_id = configurable.get("subagent_thread_id") or ""

        # 嵌套层级字段（仅展示元数据，不参与主/子判定）：
        # SubAgentNestingMiddleware 写入 state（subagent_depth/path/risk_ceiling），
        # 优先从 state 读取，回退 configurable（兼容旧调用方）
        sub_depth = state.get("subagent_depth", 0) if isinstance(state, dict) else 0
        if not isinstance(sub_depth, int) or sub_depth < 0:
            sub_depth = 0
        sub_agent_path = state.get("subagent_path") if isinstance(state, dict) else None
        if not isinstance(sub_agent_path, list):
            sub_agent_path = []
        sub_risk_ceiling_raw = state.get("subagent_risk_ceiling") if isinstance(state, dict) else None
        if sub_risk_ceiling_raw is None:
            sub_risk_ceiling_raw = configurable.get("risk_ceiling")
        # risk_ceiling 可能是 RiskLevel 枚举或字符串，统一转字符串存入 context
        if sub_risk_ceiling_raw is not None and not isinstance(sub_risk_ceiling_raw, str):
            sub_risk_ceiling = (
                sub_risk_ceiling_raw.value if hasattr(sub_risk_ceiling_raw, "value") else str(sub_risk_ceiling_raw)
            )
        else:
            sub_risk_ceiling = sub_risk_ceiling_raw or ""
        # parent_tool_call_id：0.7.5 官方机制不提供，兼容旧 configurable 值
        sub_parent_tool_call_id = configurable.get("parent_tool_call_id", "") or ""
        # agent_name：优先 metadata.lc_agent_name（create_agent 官方设置）
        sub_agent_name = ""
        try:
            _metadata = _get_config().get("metadata") if isinstance(_get_config(), dict) else None
            sub_agent_name = (_metadata or {}).get("lc_agent_name") or ""
        except Exception as e:
            logger.debug(f"[ApprovalMiddleware] 读取子 agent lc_agent_name 失败(非致命): {e}")
        if not sub_agent_name:
            sub_agent_name = configurable.get("agent_name", "") or ""

        if thread_id and subagent_thread_id:
            # 子 agent（spec D1：subagent_thread_id 非空）：沿用父 agent 的来源（通常为 DEEP_RESEARCH）
            module = EventSource.DEEP_RESEARCH
            module_id = thread_id
        elif thread_id:
            # 主 agent 来源判定（root cause 修复：独立深研任务 configurable 无
            # chat_session_id，此前 chat_session_id 回退到 thread_id(task_id) 导致
            # thread_id == chat_session_id → module 误判为 CHAT → wait 事件发到
            # session 频道而详情页订阅 task 频道，wait 卡挂起期间不出现）：
            # 1. thread_id 以 "research_" 前缀 → 深度研究任务（独立/关联均覆盖），
            #    确定性判 DEEP_RESEARCH，不依赖 chat_session_id；
            # 2. thread_id == chat_session_id → CHAT（纯聊天场景）；
            # 3. 其余（含 chat_session_id 为空）→ DEEP_RESEARCH。
            if thread_id.startswith("research_") or thread_id != chat_session_id:
                module = EventSource.DEEP_RESEARCH
            else:
                module = EventSource.CHAT
            module_id = thread_id
        else:
            module = EventSource.CHAT
            module_id = chat_session_id

        # cross_module_id：深度研究关联 chat 场景
        cross_module_id = derive_cross_module_id_from_source(
            "deep_research" if module == EventSource.DEEP_RESEARCH else module.value, chat_session_id
        )

        return {
            "module": module,
            "module_id": module_id,
            "cross_module_id": cross_module_id,
            "assistant_message_id": assistant_message_id,
            "subagent_thread_id": subagent_thread_id,
            "sub_depth": sub_depth,
            "sub_agent_path": sub_agent_path,
            "sub_risk_ceiling": sub_risk_ceiling,
            "sub_parent_tool_call_id": sub_parent_tool_call_id,
            "sub_agent_name": sub_agent_name,
            "thread_id": thread_id,
            "configurable": configurable,
        }

    @staticmethod
    async def _audit_auto_approved_tools(
        tool_calls: list[dict],
        chat_session_id: str,
        state,
        runtime,
        *,
        publish_running: bool = True,
        publish_pending: bool = False,
    ) -> None:
        """SAFE 级自动通过的审计：注册 tool_call_lifecycle + 转换为 TOOL_CALL_RUNNING。

        SAFE 级工具调用不进入 interrupt 批次，但仍需注册 tool_call_lifecycle 上下文，
        让前端 ToolCallCard 显示"执行中"状态，并在工具完成后显示结果。

        通过统一入口 ``service.register`` + ``service.transition_async`` 发布事件，
        与审批通过后的行为完全一致（仅 auto_approved 标记不同）。

        Args:
            tool_calls: SAFE 级 tool_call 列表，每项含 tool_call_id/tool_name/args
            chat_session_id: 会话 ID（事件路由依赖）
            state: LangGraph state（用于提取 source_id）
            runtime: 运行时对象（用于提取 configurable）
            publish_running: 是否发布 TOOL_CALL_RUNNING 事件（SAFE 级工具默认 True）。
            publish_pending: 无策略工具（3.3）传 True：注册 ctx 参数后发布
                TOOL_CALL_PENDING。extractor（tool_event_extractor）对流式
                AIMessageChunk 提取 PENDING，但业务等待挂起（wait_for_subagent）
                走 updates 模式（interrupt），AIMessageChunk 未产出 → PENDING
                永远缺失 → wait 卡要等子代理完成、ToolMessage 阶段补发才出现
                （"等待中"状态失效）。middleware 是所有工具审批的唯一入口，
                在此统一发布 PENDING 对后续自定义/系统工具一律生效；幂等去重
                （同 tool_call_id + 同事件类型仅发布一次）保证 extractor 已发布
                时不重复。
        """
        from Django_xm.common.event_schema import EventType
        from Django_xm.common.tool_call_lifecycle import ToolCallContext, service

        # 统一上下文解析（_resolve_execution_context 单一权威点）：
        # 与受控分支（aafter_model）共用 module/module_id/cross_module_id/嵌套层级字段，
        # 保证两条分支事件路由与 position 绑定结果一致。
        _ctx = ApprovalMiddleware._resolve_execution_context(state, runtime)
        module = _ctx["module"]
        module_id = _ctx["module_id"]
        cross_module_id = _ctx["cross_module_id"]
        _assistant_message_id = _ctx["assistant_message_id"]
        sub_depth = _ctx["sub_depth"]
        sub_agent_path = _ctx["sub_agent_path"]
        sub_risk_ceiling = _ctx["sub_risk_ceiling"]
        sub_parent_tool_call_id = _ctx["sub_parent_tool_call_id"]
        sub_agent_name = _ctx["sub_agent_name"]

        for tc_info in tool_calls:
            tool_call_id = tc_info["tool_call_id"]
            tool_name = tc_info["tool_name"]
            parameters = tc_info.get("args") or {}

            try:
                # 注册上下文（幂等：已存在时不覆盖非空字段）
                # auto_approved=True 标记 SAFE 级自动通过（审计用，前端可显示"自动通过"徽章）
                # 子 agent 嵌套层级字段：注册到 context，transition_async 透传到 payload
                service.register(
                    ToolCallContext(
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        module=module,
                        module_id=module_id,
                        message_id=_assistant_message_id,
                        parameters=parameters,
                        cross_module_id=cross_module_id,
                        auto_approved=True,
                        parent_tool_call_id=sub_parent_tool_call_id,
                        depth=sub_depth,
                        agent_name=sub_agent_name,
                        agent_path=sub_agent_path,
                        risk_ceiling=sub_risk_ceiling,
                        # SAFE 级工具显式传入 risk_level='safe'，确保 tool_call_running
                        # 事件 payload 携带 risk_level，前端 toolCall.riskLevel='safe'
                        # 根因修复：原注册遗漏 risk_level，导致 SAFE 级工具事件缺风险等级
                        risk_level=str(RiskLevel.SAFE.value),
                    )
                )
                # position 统一绑定（Agent 图层嵌套规范 D3，root cause 修复）：
                # 必须优先于事件发布：transition_async 从 ctx 读取 position 透传到
                # payload，若在发布 PENDING/RUNNING 之后再 bind_position，事件
                # payload.position 为 None → 前端 toolCall.position 缺失 → 工具卡
                # 追加末尾（wait_for_subagent 流式乱序实证，刷新后由 DB 重建恢复）。
                # 与受控分支（register → bind_position → 审批通过后透传）顺序一致。
                # bind_position keep_existing：extractor 已绑定的 position 不被覆盖。
                _position = ApprovalMiddleware._compute_layer_position(state)
                if _position is not None:
                    try:
                        service.bind_position(tool_call_id, _position)
                    except Exception as _pos_err:
                        logger.debug(
                            f"[ApprovalMiddleware] 绑定 position 失败(非致命): "
                            f"tool={tool_name}, tc_id={tool_call_id}, err={_pos_err}"
                        )
                # 转换为 TOOL_CALL_RUNNING（auto_approved=True 已写入 context，
                # transition_async 会从 context 透传到事件 payload）
                # 前端 ToolCallCard 显示"执行中"状态
                # publish_running=False（无策略工具）：仅注册 ctx 参数，不发布事件
                if publish_running:
                    params_value = (
                        parameters
                        if (isinstance(parameters, dict) and parameters)
                        else ({} if isinstance(parameters, dict) else None)
                    )
                    await service.transition_async(
                        tool_call_id,
                        EventType.TOOL_CALL_RUNNING,
                        parameters=params_value,
                    )
                elif publish_pending:
                    # 无策略工具（如 wait_for_subagent）：注册 ctx 后立即发布
                    # TOOL_CALL_PENDING，确保挂起类工具（走 updates 模式 interrupt，
                    # extractor 无 AIMessageChunk 可提取）的卡片在调用瞬间出现
                    # （wait 卡"等待中"）。幂等去重保证 extractor 已发布 PENDING 时不重复。
                    _pending_params = (
                        parameters
                        if (isinstance(parameters, dict) and parameters)
                        else ({} if isinstance(parameters, dict) else None)
                    )
                    try:
                        await service.transition_async(
                            tool_call_id,
                            EventType.TOOL_CALL_PENDING,
                            parameters=_pending_params,
                        )
                    except Exception as _pend_err:
                        logger.debug(
                            f"[ApprovalMiddleware] 无策略工具发布 PENDING 失败(非致命): "
                            f"tool={tool_name}, tc_id={tool_call_id}, err={_pend_err}"
                        )
                # 可观测性指标（F2）：SAFE 级自动通过计数
                approval_metrics.on_created(RiskLevel.SAFE, auto_approved=True)
                logger.info(
                    f"[ApprovalMiddleware] SAFE 审计已注册: tool={tool_name}, "
                    f"tc_id={tool_call_id}, auto_approved=True, module={module.value}, "
                    f"depth={sub_depth}, agent_name={sub_agent_name or '(main)'}"
                )
            except Exception as audit_err:
                logger.warning(
                    f"[ApprovalMiddleware] SAFE 审计注册失败(非致命): "
                    f"tool={tool_name}, tc_id={tool_call_id}, err={audit_err}"
                )

    @staticmethod
    async def _build_idempotent_tc_ids(last_ai_msg) -> tuple[set[str], dict[str, str]]:
        """构建审批幂等集合 + 已决断映射（3.5）。

        恢复场景下，checkpoint 旧 AIMessage.tool_calls 中的 tool_call 可能在
        上一轮已审批/已完成（DB Approval 为 approved、ctx last_event_type 为
        completed/failed），这些 tool_call 不再重复拦截。

        返回 (approved_tc_ids, decided_map)：
        - approved_tc_ids：已批准执行（approved）或已完成（completed/failed）
          的 tool_call_id 集合 —— 幂等跳过，保留 tool_call 由 ToolNode 执行
          （completed/failed 已有 ToolMessage/生命周期，跳过执行）。
        - decided_map：{tool_call_id: "rejected" | "timeout"} —— 已决断但未执行，
          恢复时直接注入对应决策 ToolMessage（error 反馈），不再发起新审批，
          ToolNode 检测到已有 ToolMessage 跳过执行，LLM 收到反馈后调整策略。

        关键（P-TIMEOUT 根因）：rejected/timeout 必须返回"注入 ToolMessage"语义，
        而不能重新发起审批。LangGraph 审批恢复后 model 节点重放，aafter_model
        会重新扫描同一 AIMessage.tool_calls；若此时对已决断 tc 再次 interrupt，
        审批已存在且已决断无法重建 → 批次为空 → on_interrupt 返回空决策 →
        任务被错误终止。approved 场景靠幂等跳过规避；rejected/timeout 场景
        必须靠 decided_map 注入决策 ToolMessage 规避（等价幂等 + 反馈注入）。

        本方法在 async 上下文（aafter_model）中执行，DB 查询与 cache 读取
        均为同步调用，必须经 sync_to_async 包装，否则 Django 抛
        SynchronousOnlyOperation（日志实证"构建幂等集合失败(非致命): You
        cannot call this from an async context"），幂等集合恒为空。
        """
        try:
            from Django_xm.apps.approvals.models import Approval as _Approval
            from Django_xm.common.event_schema import EventType as _EventType
            from Django_xm.common.tool_call_lifecycle import service as _lifecycle_service

            _all_tc_ids = [t.get("id", "") for t in last_ai_msg.tool_calls]

            # 一次查询所有已决断（approved/rejected/timeout）审批，
            # 区分幂等跳过（approved）与决策注入（rejected/timeout）。
            # pending/processing/waiting 未决：不在此列，正常进入审批流程。
            _resolved_rows: list[tuple[str, str]] = await sync_to_async(
                lambda: list(
                    _Approval.objects.filter(interrupt_id__in=_all_tc_ids)
                    .filter(
                        state__in=[
                            _Approval.State.APPROVED,
                            _Approval.State.REJECTED,
                            _Approval.State.TIMEOUT,
                            _Approval.State.CANCELLED,
                        ]
                    )
                    .values_list("interrupt_id", "state")
                )
            )()
            _state_map: dict[str, str] = dict(_resolved_rows)

            _approved_tc_ids: set[str] = set()
            _decided_map: dict[str, str] = {}
            for _tid in _all_tc_ids:
                if _tid not in _state_map:
                    continue
                _state = _state_map[_tid]
                if _state == _Approval.State.APPROVED:
                    _approved_tc_ids.add(_tid)
                elif _state == _Approval.State.REJECTED:
                    _decided_map[_tid] = "rejected"
                elif _state == _Approval.State.TIMEOUT:
                    _decided_map[_tid] = "timeout"
                elif _state == _Approval.State.CANCELLED:
                    _decided_map[_tid] = "cancelled"

            # 生命周期已完成/失败（非审批路径，如 SAFE 工具、已执行工具）：
            # 幂等跳过，不重复拦截。
            for _t in last_ai_msg.tool_calls:
                _tid = _t.get("id", "")
                _ctx = await sync_to_async(_lifecycle_service.get_context)(_tid)
                _last_evt = _ctx.get("last_event_type") if _ctx else None
                if _tid in _approved_tc_ids:
                    continue
                if _last_evt in (
                    _EventType.TOOL_CALL_COMPLETED.value,
                    _EventType.TOOL_CALL_FAILED.value,
                ):
                    _approved_tc_ids.add(_tid)
            if _approved_tc_ids or _decided_map:
                logger.info(
                    f"[ApprovalMiddleware] 幂等集合: approved={len(_approved_tc_ids)} 个 "
                    f"tc_id={sorted(_approved_tc_ids)}, "
                    f"decided={len(_decided_map)} 个 map={_decided_map}"
                )
            return _approved_tc_ids, _decided_map
        except Exception as _idem_err:
            # 2.5 fail-closed：幂等集合构建失败不得按"空集"降级（空集会被当作
            # "全部未决断"处理，SAFE 级工具仍自动直通）。返回 None 哨兵，
            # 由 aafter_model 将本轮全部 tool_calls 强制送入审批。
            logger.warning(f"[ApprovalMiddleware] 构建幂等集合失败(fail-closed): {_idem_err}")
            return None, None

    async def aafter_model(self, state, runtime):
        """异步 after_model 钩子：批量拦截工具调用审批

        在 AIMessage 生成后、tools 节点执行前调用。
        扫描所有 tool_calls：
        - SAFE 级（白名单/只读相对路径等）：跳过 interrupt，注册 auto_approved 审计
        - CONTROLLED/HIGH 级：进入 interrupt 批次，等待用户审批
        """
        messages = state.get("messages", [])
        if not messages:
            return None

        # 提取 chat_session_id（chat 模块事件路由依赖，M1）
        # 三模块统一：chat 模块必填，deep_research 关联 chat 时填，learning 模块为 thread_id
        # P14 根因修复：深度研究 agent 的 chat_session_id 存在于 config.configurable
        # （research_runner.py 注入），经 langgraph get_config() 读取。
        # deepagents 0.7.5 升级后 middleware 钩子 runtime 为标准 Runtime（无 config），
        # 优先用 get_config()，回退 runtime.context / state。
        chat_session_id = ""
        try:
            # 优先从 get_config() 的 configurable 读取
            configurable: dict = {}
            try:
                from langgraph.config import get_config as _get_config

                _cfg = _get_config()
                if isinstance(_cfg, dict):
                    configurable = _cfg.get("configurable") or {}
            except Exception as e:
                logger.debug(f"[ApprovalMiddleware] get_config 读取 configurable 失败(非致命): {e}")
            if not configurable:
                try:
                    if hasattr(runtime, "config"):
                        config = runtime.config
                        if isinstance(config, dict):
                            configurable = config.get("configurable") or {}
                except Exception as e:
                    logger.debug(f"[ApprovalMiddleware] runtime.config 读取 configurable 失败(非致命): {e}")
            if configurable:
                # chat 模块：thread_id == session_id（agent_service.py 注入）
                # deep_research 模块：chat_session_id 显式注入
                chat_session_id = (
                    configurable.get("chat_session_id")
                    or configurable.get("session_id")
                    or configurable.get("thread_id")
                    or ""
                )
            # 回退：runtime.context
            if not chat_session_id:
                runtime_context = getattr(runtime, "context", None) or {}
                if isinstance(runtime_context, dict):
                    chat_session_id = runtime_context.get("chat_session_id") or runtime_context.get("session_id") or ""
            # 回退：state
            if not chat_session_id and isinstance(state, dict):
                chat_session_id = state.get("chat_session_id") or state.get("session_id") or ""
        except Exception as extract_err:
            logger.warning(f"[ApprovalMiddleware] 提取 chat_session_id 失败: {extract_err}")

        # 查找最新的 AIMessage
        last_ai_msg = None
        for msg in reversed(messages):
            if isinstance(msg, AIMessage):
                last_ai_msg = msg
                break

        if not last_ai_msg or not getattr(last_ai_msg, "tool_calls", None):
            return None

        # 收集需要审批的 tool_calls
        approval_requests: list[dict] = []

        # 收集 SAFE 级自动通过的 tool_call（仅审计，不 interrupt）
        auto_approved_tool_calls: list[dict] = []

        # 生成批次 ID（graph_interrupt_id）：同批次审批共享，下游统一从 _meta 读取
        # 用于前端 grouping 和 DB 查询（Approval.objects.filter(extra__graph_interrupt_id=...)）
        # 不影响 Command(resume=...) 恢复逻辑（恢复使用 interrupt_id=tool_call_id）
        graph_interrupt_id = uuid.uuid4().hex

        # 提取 subagent_context（从 state + get_config 读取）
        # 用于子 agent 风险加权（assess_risk 的 subagent_context 参数）
        subagent_context = self._extract_subagent_context(state)

        # 3.5 审批幂等 + 已决断映射：恢复场景下，checkpoint 旧 AIMessage.tool_calls
        # 中的 tool_call 可能已在上一轮决断：
        # - approved / 已完成：幂等跳过（保留 tool_call 由 ToolNode 正常执行）；
        # - rejected / timeout：注入决策 ToolMessage（error 反馈）并保留 tool_call
        #   （ToolNode 检测到已有 ToolMessage 跳过执行），不再发起新审批——
        #   避免恢复重放时对已决断 tc 二次 interrupt 导致"批次为空 → 任务终止"。
        # 注意：aafter_model 是 async 上下文，DB 查询与 cache 读取必须经 sync_to_async
        # 包装，否则 Django 抛 SynchronousOnlyOperation（日志实证"构建幂等集合失败
        # (非致命): You cannot call this from an async context"），幂等集合恒为空。
        _approved_tc_ids, _decided_map = await self._build_idempotent_tc_ids(last_ai_msg)
        # 2.5 fail-closed：幂等集合构建失败（None 哨兵）时不可按"空集"降级——
        # 空集会让 SAFE 级工具继续自动直通。处置：本轮全部 tool_calls 一律
        # 进入审批（SAFE 级评估结果在扫描循环中升级为 CONTROLLED），
        # 幂等跳过与已决断注入均不生效（宁可重复审批，不可未审批执行）。
        _idempotency_failed = _approved_tc_ids is None
        if _idempotency_failed:
            _approved_tc_ids, _decided_map = set(), {}
            logger.warning(
                "[ApprovalMiddleware] 幂等集合构建失败，fail-closed 生效："
                "本轮全部 tool_calls 强制进入审批（含 SAFE 级）"
            )

        # 已决断（rejected/timeout）的 tool_call 与对应决策 ToolMessage：
        # 扫描循环内收集，最终合并到 last_ai_msg.tool_calls / result messages。
        pre_decided_tool_calls: list[dict] = []
        pre_decided_messages: list[ToolMessage] = []

        for tc in last_ai_msg.tool_calls:
            tool_name = tc.get("name", "")
            # 统一参数提取：extract_tool_params 内置 _normalize_tool_call 处理非 dict 输入
            from Django_xm.apps.tools.param_extractor import extract_tool_params

            args = extract_tool_params(tc)
            tc_id = tc.get("id", "")

            if tc_id in _approved_tc_ids:
                # 幂等跳过：恢复场景已审批/已完成的 tool_call 不再拦截，
                # 保留在 tool_calls 中由 ToolNode 正常执行
                logger.info(
                    f"[ApprovalMiddleware] 幂等跳过已审批/已完成 tool_call: "
                    f"tool={tool_name}, tc_id={tc_id}"
                )
                continue

            if tc_id in _decided_map:
                # 已决断未执行（rejected/timeout）：直接注入对应决策 ToolMessage，
                # 保留 tool_call（ToolNode 检测到已有 ToolMessage 跳过执行），
                # 不再发起新审批（恢复重放二次 interrupt → 批次为空 → 任务终止）。
                # LLM 收到 error 反馈后自行调整策略继续任务。
                _decision = _decided_map[tc_id]
                if _decision == "timeout":
                    from .timeout_handler import build_timeout_tool_message

                    pre_decided_messages.append(
                        build_timeout_tool_message(
                            tool_call_id=tc_id,
                            tool_name=tool_name,
                        )
                    )
                elif _decision == "cancelled":
                    pre_decided_messages.append(
                        ToolMessage(
                            content=f"工具 {tool_name} 的审批已随会话取消而终止，该工具未被执行。",
                            tool_call_id=tc_id,
                            name=tool_name,
                            status="error",
                        )
                    )
                else:
                    _policy = self.policies.get(tool_name)
                    _operation_desc = _policy.build_operation_desc(args) if _policy else str(args)
                    pre_decided_messages.append(
                        ToolMessage(
                            content=_build_rejection_feedback_message(tool_name, _operation_desc),
                            tool_call_id=tc_id,
                            name=tool_name,
                            status="error",
                        )
                    )
                pre_decided_tool_calls.append(tc)
                logger.info(
                    f"[ApprovalMiddleware] 恢复已决断(拒绝/超时)注入 ToolMessage: "
                    f"tool={tool_name}, tc_id={tc_id}, decision={_decision}"
                )
                continue

            # R3 1.2：策略解析统一走 step_gate.resolve_tool_policy（与 Skill
            # 步骤门禁共用同一"工具名 → 策略"判定，同源保证）：系统编排工具
            # 返回 None（非审批类），未注册工具返回 UnregisteredToolApprovalPolicy
            # 兜底（fail-closed CONTROLLED）。
            policy = resolve_tool_policy(tool_name, self.policies)
            if policy is None:
                # 系统编排工具（wait_for_subagent）：不审批，但注册 ctx（完整参数），
                # 为 extractor 参数聚合失败的场景提供权威参数源。
                # 不发布 RUNNING（避免与 extractor 的 PENDING 冲突），改为发布
                # PENDING（publish_pending=True）：挂起类工具（wait_for_subagent）
                # 走 updates 模式 interrupt，extractor 无 chunk 可提取，PENDING
                # 缺失导致卡片延迟到完成才出现；统一在 middleware 补发，
                # 幂等去重保证 extractor 已发布时不重复。
                if args and isinstance(args, dict):
                    try:
                        await self._audit_auto_approved_tools(
                            [
                                {
                                    "tool_call_id": tc_id,
                                    "tool_name": tool_name,
                                    "args": args,
                                }
                            ],
                            chat_session_id,
                            state,
                            runtime,
                            publish_running=False,
                            publish_pending=True,
                        )
                        logger.info(
                            f"[ApprovalMiddleware] 系统编排工具已注册 ctx + 发布 PENDING: "
                            f"tool={tool_name}, tc_id={tc_id}"
                        )
                    except Exception as register_err:
                        logger.warning(
                            f"[ApprovalMiddleware] 系统编排工具注册 ctx 失败: "
                            f"tool={tool_name}, tc_id={tc_id}, err={register_err}"
                        )
                continue  # 系统编排工具：非审批 interrupt，放行

            if tool_name not in self.policies:
                # 2.1 fail-closed：未注册工具（MCP 动态工具 / skill_{name} 管道工具 /
                # 扩展注册表工具 / 用户自定义工具 / 未来新增工具）不再放行，
                # 默认 CONTROLLED 进入审批（resolve_tool_policy 已兜底构造）。
                logger.info(
                    f"[ApprovalMiddleware] 未注册工具 fail-closed 兜底: "
                    f"tool={tool_name}, tc_id={tc_id}, 默认 CONTROLLED 需审批"
                )

            # 评估风险等级（携带 subagent_context 用于子 agent 加权）
            risk_level = policy.assess_risk(args, subagent_context=subagent_context)

            # skill allowed-tools 免审批预授权（B3）：仅 CONTROLLED 可降级，HIGH 永不绕过
            skill_allowed = configurable.get("_skill_allowed_tools") or ()
            new_risk = apply_skill_allowed_tools(risk_level, tool_name, skill_allowed)
            if new_risk != risk_level:
                logger.info(
                    f"[ApprovalMiddleware] skill allowed-tools 免审批: "
                    f"tool={tool_name}, tc_id={tc_id}, {risk_level.value} -> {new_risk.value}"
                )
            risk_level = new_risk

            if _idempotency_failed and risk_level == RiskLevel.SAFE:
                # 2.5 fail-closed：幂等机制失效时不可信任自动直通，
                # SAFE 级也升级为 CONTROLLED 送入审批批次。
                risk_level = RiskLevel.CONTROLLED
                logger.warning(
                    f"[ApprovalMiddleware] 幂等失败 fail-closed 升级: "
                    f"tool={tool_name}, tc_id={tc_id}, SAFE -> CONTROLLED"
                )

            if risk_level == RiskLevel.SAFE:
                # SAFE 级：自动通过，仅审计
                auto_approved_tool_calls.append(
                    {
                        "tool_call_id": tc_id,
                        "tool_name": tool_name,
                        "args": args,
                    }
                )
                logger.info(f"[ApprovalMiddleware] SAFE 自动通过: tool={tool_name}, tc_id={tc_id}, auto_approved=True")
                continue

            # CONTROLLED / HIGH 级：构建审批请求
            # （_approval 标识只在外层 interrupt 值上，单个 request 无需内嵌）
            request = {
                "tool_name": tool_name,
                "tool_call_id": tc_id,
                # graph_interrupt_id 只写入外层 _meta（批次 id 单一来源，parser 只读
                # _meta，全链路无 per-request 消费方），request 内不再冗余携带。
                "session_id": chat_session_id,
                "title": policy.build_title(args),
                "description": policy.build_description(args),
                "operation": policy.build_operation_desc(args),
                "risk_level": risk_level.value,  # 透传 RiskLevel 到前端/DB
                "args": args,
            }
            # 嵌套层级字段透传（Phase E3）：
            # 子 agent 的审批请求携带 parent_tool_call_id / depth / agent_path，
            # 供下游（research_runner / chat views_chat）写入 Approval.extra，
            # 前端 ToolCallCard 可展示完整调用链路与嵌套层级。
            if subagent_context is not None:
                request["parent_tool_call_id"] = subagent_context.get("parent_tool_call_id", "")
                request["depth"] = subagent_context.get("depth", 0)
                request["agent_name"] = subagent_context.get("agent_name", "")
                request["agent_path"] = subagent_context.get("agent_path", [])
                request["subagent_thread_id"] = subagent_context.get("subagent_thread_id", "")
            # position 统一绑定（Agent 图层嵌套规范 D3，root cause 修复）：
            # 受控工具与 SAFE/无策略工具统一在 middleware（所有工具审批的唯一入口）
            # 直接注册 ToolCallContext 并 bind_position 到权威源，对后续自定义工具、
            # 系统工具扩建一律生效，无需按工具逐个透传。
            # 下游链路自动受益：
            #   - approval_service.enrich_entry_position 从 ctx 读取写入 Approval.extra
            #     （loadHistory 刷新后重建 toolCall 带 position，防排末尾/乱序）；
            #   - _bind_approval_position 幂等（extra 已有值时不受影响）；
            #   - tool_call_waiting/running 事件经 transition 从 ctx 透传 position，
            #     前端图层内联布局正确（不追加末尾）。
            # register 幂等（fill_empty），extractor 已注册的 ctx 不被覆盖。
            try:
                from Django_xm.common.tool_call_lifecycle import ToolCallContext, service
                # 统一上下文解析（_resolve_execution_context 单一权威点）：
                # module/module_id/cross_module_id 与嵌套层级字段在此解析，
                # 与 SAFE/无策略分支（_audit_auto_approved_tools）结果一致，
                # 保证两条分支事件路由与 position 绑定一致。
                _rctx = ApprovalMiddleware._resolve_execution_context(state, runtime)
                module = _rctx["module"]
                module_id = _rctx["module_id"]
                cross_module_id = _rctx["cross_module_id"]
                _assistant_message_id = _rctx["assistant_message_id"]
                sub_parent_tool_call_id = _rctx["sub_parent_tool_call_id"]
                sub_depth = _rctx["sub_depth"]
                sub_agent_name = _rctx["sub_agent_name"]
                sub_agent_path = _rctx["sub_agent_path"]
                sub_risk_ceiling = _rctx["sub_risk_ceiling"]
                subagent_thread_id = _rctx["subagent_thread_id"]
                service.register(
                    ToolCallContext(
                        tool_call_id=tc_id,
                        tool_name=tool_name,
                        module=module,
                        module_id=module_id,
                        message_id=_assistant_message_id,
                        parameters=args if isinstance(args, dict) else {},
                        cross_module_id=cross_module_id,
                        graph_interrupt_id=graph_interrupt_id,
                        parent_tool_call_id=sub_parent_tool_call_id,
                        depth=sub_depth,
                        agent_name=sub_agent_name,
                        agent_path=sub_agent_path,
                        risk_ceiling=sub_risk_ceiling,
                        subagent_thread_id=subagent_thread_id,
                        risk_level=risk_level.value,
                    )
                )
                _position = self._compute_layer_position(state)
                if _position is not None:
                    service.bind_position(tc_id, _position)
            except Exception as register_err:
                logger.warning(
                    f"[ApprovalMiddleware] 受控工具注册 ctx 失败(非致命): "
                    f"tool={tool_name}, tc_id={tc_id}, err={register_err}"
                )
            approval_requests.append(request)
            logger.info(
                f"[ApprovalMiddleware] 需要审批: tool={tool_name}, "
                f"operation={request['operation'][:80]}, "
                f"risk_level={risk_level.value}, tc_id={tc_id}, "
                f"graph_interrupt_id={graph_interrupt_id}"
            )

        # SAFE 级审计：注册 tool_call_lifecycle 上下文 + 转换为 TOOL_CALL_RUNNING
        # 让前端 ToolCallCard 显示"执行中"状态（与审批通过后的行为一致）
        if auto_approved_tool_calls:
            await self._audit_auto_approved_tools(
                auto_approved_tool_calls,
                chat_session_id,
                state,
                runtime,
            )

        if not approval_requests:
            # 无新增审批请求（如恢复重放时整批 tool_call 均已决断）：
            # 仍需返回已决断（rejected/timeout）的决策 ToolMessage，
            # 否则 agent 收不到拒绝/超时反馈（P-TIMEOUT）
            if pre_decided_messages:
                logger.info(
                    f"[ApprovalMiddleware] 无新增审批，返回已决断注入: "
                    f"{len(pre_decided_messages)} 个 ToolMessage"
                )
                return {"messages": [last_ai_msg, *pre_decided_messages]}
            return None  # 无需审批，正常执行

        logger.info(
            f"[ApprovalMiddleware] 批量发起审批: {len(approval_requests)} 个请求, "
            f"tools={[r['tool_name'] for r in approval_requests]}, "
            f"graph_interrupt_id={graph_interrupt_id}"
        )

        # 一次 interrupt 携带所有审批请求
        # _meta.graph_interrupt_id 为批次 ID 单一来源，下游统一从 _meta 读取
        decisions = interrupt(
            {
                "_approval": True,
                "requests": approval_requests,
                "_meta": {
                    "graph_interrupt_id": graph_interrupt_id,
                },
            }
        )

        # 处理可能的包装格式
        # 如果 decisions 是 {graph_interrupt_id: {tool_call_id: bool}} 格式，解包为 {tool_call_id: bool}
        if isinstance(decisions, dict):
            # 检查是否是包装格式：value 是 dict 且 key 不在 approval_requests 的 tool_call_id 列表中
            tc_ids = {r["tool_call_id"] for r in approval_requests}
            if len(decisions) == 1:
                only_key = next(iter(decisions.keys()))
                only_value = decisions[only_key]
                if isinstance(only_value, dict) and only_key not in tc_ids:
                    # 包装格式，解包
                    decisions = only_value
                    logger.info(f"[ApprovalMiddleware] 检测到包装格式，已解包: {decisions}")

        # 处理决策
        # decisions 格式灵活，统一转为 {tool_call_id: bool} 格式
        decision_map = self._normalize_decisions(decisions, approval_requests)

        # 修订 tool_calls：
        # - approved 的保留原参数，正常执行（工具层不参与审批判断）
        # - rejected 的也保留在 tool_calls 中（让 should_continue 路由到 ToolNode），
        #   但在 artificial_messages 中添加 error ToolMessage，
        #   ToolNode 会检测到已有 ToolMessage 跳过执行，
        #   流程回到 call_model 让 LLM 收到拒绝反馈后自行决定下一步
        revised_tool_calls: list[dict] = []
        artificial_messages: list[ToolMessage] = []
        rejected_count = 0

        from .timeout_handler import TIMEOUT_DECISION, build_timeout_tool_message

        timeout_count = 0

        # 已决断（rejected/timeout）的 tool_call_id：本循环跳过（已在扫描循环注入
        # ToolMessage 并收集到 pre_decided_tool_calls），避免重复追加到 revised_tool_calls
        pre_decided_tc_ids = {tc.get("id", "") for tc in pre_decided_tool_calls}

        for tc in last_ai_msg.tool_calls:
            tc_id = tc.get("id", "")
            tool_name = tc.get("name", "")
            args = tc.get("args", {})

            if tc_id in pre_decided_tc_ids:
                continue

            # 检查是否有审批决策
            if tc_id in decision_map:
                decision = decision_map[tc_id]
                if decision is True:
                    # 用户确认：保留原始 tool_call，工具层不参与审批判断
                    # 工具层不参与审批判断，所有审批决策在 middleware 内完成
                    revised_tool_calls.append(tc)
                    logger.info(f"[ApprovalMiddleware] 用户已确认: {tool_name} (tc_id={tc_id})")
                elif decision == TIMEOUT_DECISION:
                    # 审批超时：保留 tool_call（让 ToolNode 跳过执行），
                    # 注入"审批超时"ToolMessage 告知 Agent，Agent 可调整策略继续执行
                    revised_tool_calls.append(tc)
                    timeout_count += 1
                    artificial_messages.append(
                        build_timeout_tool_message(
                            tool_call_id=tc_id,
                            tool_name=tool_name,
                        )
                    )
                    logger.info(f"[ApprovalMiddleware] 审批超时: {tool_name} (tc_id={tc_id}), 已注入超时 ToolMessage")
                else:
                    # 用户拒绝：保留 tool_call（让 ToolNode 跳过执行），添加 error ToolMessage 告知 Agent
                    revised_tool_calls.append(tc)
                    rejected_count += 1
                    # 构建操作描述（用于 Agent 理解被拒绝的具体操作）
                    policy = self.policies.get(tool_name)
                    operation_desc = policy.build_operation_desc(args) if policy else str(args)
                    artificial_messages.append(
                        ToolMessage(
                            content=_build_rejection_feedback_message(tool_name, operation_desc),
                            tool_call_id=tc_id,
                            name=tool_name,
                            status="error",
                        )
                    )
                    logger.info(
                        f"[ApprovalMiddleware] 用户已拒绝: {tool_name} (tc_id={tc_id}, operation={operation_desc[:80]})"
                    )
            else:
                # 无需审批的 tool_call，保留
                revised_tool_calls.append(tc)

        # 保留所有 tool_calls（包括被拒绝/超时/已决断的），让 should_continue 路由到 ToolNode
        # ToolNode 会跳过已有 error ToolMessage 的 tool_call
        last_ai_msg.tool_calls = [*pre_decided_tool_calls, *revised_tool_calls]

        result: dict = {}
        if artificial_messages or pre_decided_messages:
            # 已决断（rejected/timeout）的决策 ToolMessage 排在审批决策之前，
            # 两者均紧跟 AIMessage，供 ToolNode 按 tool_call_id 匹配跳过执行
            result["messages"] = [last_ai_msg, *pre_decided_messages, *artificial_messages]
        else:
            result["messages"] = [last_ai_msg]

        logger.info(
            f"[ApprovalMiddleware] 审批完成: 保留 {len(revised_tool_calls) - rejected_count - timeout_count} 个, "
            f"拒绝 {rejected_count} 个, 超时 {timeout_count} 个, "
            f"已决断注入 {len(pre_decided_messages)} 个（保留 tool_call 让 ToolNode 跳过）"
        )

        return result

    @staticmethod
    def _normalize_decisions(decisions, approval_requests):
        """将各种格式的决策统一为 {tool_call_id: decision} 字典

        decision 取值：
            - True：用户确认
            - False：用户拒绝
            - TIMEOUT_DECISION（"_timeout"）：审批超时

        支持的输入格式：
            1. {tool_call_id: True/False/"_timeout"}
            2. {"approved": [tc_id, ...], "rejected": [tc_id, ...], "timeout": [tc_id, ...]}
            3. [True, False, "_timeout", ...]（按顺序对应 approval_requests）
            4. True/False/"_timeout"（全部统一批准/拒绝/超时）

        未知格式默认全部拒绝（安全第一）。
        """
        from .timeout_handler import TIMEOUT_DECISION

        def _normalize_value(v):
            """将单个决策值标准化：保留 TIMEOUT_DECISION，其余转 bool"""
            if v == TIMEOUT_DECISION:
                return TIMEOUT_DECISION
            return bool(v)

        if isinstance(decisions, dict):
            # 格式2：approved/rejected/timeout 列表
            if "approved" in decisions or "rejected" in decisions:
                result = {}
                approved_set = set(decisions.get("approved", []))
                rejected_set = set(decisions.get("rejected", []))
                timeout_set = set(decisions.get("timeout", []))
                for req in approval_requests:
                    tc_id = req["tool_call_id"]
                    if tc_id in approved_set:
                        result[tc_id] = True
                    elif tc_id in rejected_set:
                        result[tc_id] = False
                    elif tc_id in timeout_set:
                        result[tc_id] = TIMEOUT_DECISION
                    else:
                        result[tc_id] = False  # 默认拒绝
                return result
            # 格式1：{tool_call_id: bool/"_timeout"}
            return {k: _normalize_value(v) for k, v in decisions.items()}

        if isinstance(decisions, list):
            # 格式3：按顺序对应
            result = {}
            for i, req in enumerate(approval_requests):
                tc_id = req["tool_call_id"]
                result[tc_id] = _normalize_value(decisions[i]) if i < len(decisions) else False
            return result

        # 格式4：全部统一（True/False/"_timeout"）
        if decisions == TIMEOUT_DECISION:
            return {req["tool_call_id"]: TIMEOUT_DECISION for req in approval_requests}
        if isinstance(decisions, bool):
            return {req["tool_call_id"]: decisions for req in approval_requests}

        # 未知格式，默认全部拒绝（安全第一）
        logger.warning(f"[ApprovalMiddleware] 未知决策格式: {type(decisions)}, 默认全部拒绝")
        return {req["tool_call_id"]: False for req in approval_requests}
