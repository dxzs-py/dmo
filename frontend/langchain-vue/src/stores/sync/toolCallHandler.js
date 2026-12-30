import { logger } from '@/utils/logger'
import { TOOL_CALL_STATUS_MAP, TOOL_CALL_RESULT_STATUSES } from './constants'
import { getSession, ensureSessionLoaded } from './helpers'
import { scheduleSubagentsRefresh } from '@/composables/useSubagents'
import { findMessageById, resolveStreamTargetMessage } from '@/utils/messageOperations'
import { ensureToolBlock } from '@/utils/timeline'

/**
 * @typedef {import('@/composables/useRealtimeSync').RealtimeEvent} RealtimeEvent
 */

/**
 * 创建工具调用事件处理器（三模块共享：chat / deep_research / learning）
 *
 * 后端为每个 EventType 独立 ws_event_name，前端通过 event.type 直接区分
 * 11 个工具调用事件类型（含 rejected），映射到对应的 ToolCallStatus。
 * 工具调用唯一真相源为 sessionStore.toolCallsMap：WebSocket tool_call_* 事件
 * （ToolCallLifecycleService）与 SSE tool / tool_result 事件（请求浏览器恢复流、
 * 实时工具渲染）均写入同一幂等入口 addOrUpdateToolCallInMap / updateOrAddToolResultInMap，
 * 以 id/toolCallId 精确匹配幂等合并——双通道重复推送同一工具时不产生重复条目（Task 5.1）。
 *
 * 状态应用：本模块仅做"事件类型 → 目标状态"映射（TOOL_CALL_STATUS_MAP），
 * 状态推进/校验（合法转换、终态不回退）统一由唯一状态机
 * toolCallStateMachine.applyToolCallState 在写入入口内完成（核心层权威化，Task 2），
 * 本模块不自行推导/覆盖状态。
 *
 * 通过 sessionId / taskId 自动路由到 sessionStore 或 researchStore：
 * - sessionId 存在（chat / learning / 关联 deep_research）→ sessionStore
 * - 仅 taskId 存在（独立 deep_research）→ researchStore
 *
 * @param {Object} ctx - 依赖上下文
 * @param {Object} ctx.sessionStore - session store 实例
 * @param {Object} ctx.approvalStore - approval store 实例
 * @param {Object} ctx.researchStore - research store 实例
 * @returns {{
 *   handleToolCallEvent: (sessionId: string|null, taskId: string|null, payload: Object, eventType: string, source?: string) => Promise<void>,
 * }}
 */
export const createHandleToolCallEvent = (ctx) => {
  const { sessionStore, approvalStore, researchStore } = ctx

  /**
   * 处理工具调用事件
   *
   * @param {string|null} sessionId - 会话 ID（chat/learning/关联 deep_research）
   * @param {string|null} taskId - 深度研究任务 ID（独立 deep_research）
   * @param {Object} payload - 事件载荷
   * @param {string} eventType - 事件类型（tool_call_pending / tool_call_completed 等）
   * @param {string} source - 事件来源模块（'chat' / 'deep_research' / 'learning'）
   */
  const handleToolCallEvent = async (sessionId, taskId, payload, eventType, source) => {
    // toolCallId 为唯一主键（= LLM tool_call.id → toolCallId after toCamelCase）
    const toolCallId = payload.toolCallId

    if (!toolCallId) {
      logger.warn(`[Sync] handleToolCallEvent 缺少 toolCallId: ${eventType}`, payload)
      return
    }

    // 通过 event.type 映射到 ToolCallStatus
    const mappedStatus = TOOL_CALL_STATUS_MAP[eventType]
    if (!mappedStatus) {
      logger.warn(`[Sync] handleToolCallEvent 未知工具事件类型: ${eventType}`)
      return
    }

    // 参数非空判断：{} 和空数组 [] 视为空，非空 dict/array 视为有效。
    // 接受非空数组（如 write_todos 的 todos 数组），之前 !Array.isArray 排除所有数组导致数组参数丢失。
    const hasNonEmptyParams = !!payload.parameters
      && typeof payload.parameters === 'object'
      && (
        (!Array.isArray(payload.parameters) && Object.keys(payload.parameters).length > 0)
        || (Array.isArray(payload.parameters) && payload.parameters.length > 0)
      )

    /** @type {import('@/types').ToolCallData} */
    const toolData = {
      id: toolCallId,
      toolCallId: toolCallId,
      name: payload.toolName,
      toolName: payload.toolName,
      parameters: hasNonEmptyParams ? payload.parameters : undefined,
      state: payload.state,
      status: mappedStatus || payload.status,
      result: payload.result,
      error: payload.error,
      // 检索工具结构化来源（source/score/scope）：ToolCallCard 优先展示
      ...(Array.isArray(payload.sources) ? { sources: payload.sources } : {}),
      isInternal: payload.isInternal || false,
      // SAFE 级自动通过标记（Phase F1）：后端 publish_tool_call payload 携带，
      // ToolCallCard 读取 toolCall.isAutoApproved 显示"自动通过"徽章
      isAutoApproved: payload.autoApproved === true,
      // 子 agent 嵌套层级字段（Phase E3）：后端 publish_tool_call payload 携带，
      // ToolCallCard 读取 toolCall.* 展示嵌套层级（非审批路径也可见）。
      // agentPath 不再归集——后端事件 payload 已删除该字段（spec REMOVED，
      // 路由唯一依据 subagentThreadId；层级展示回退审批数据 approvalData.agentPath）
      parentToolCallId: payload.parentToolCallId || '',
      depth: typeof payload.depth === 'number' && payload.depth > 0 ? payload.depth : 0,
      agentName: payload.agentName || '',
      riskCeiling: payload.riskCeiling || '',
      // 工具调用实际风险等级（safe/controlled/high）
      // 根因修复：后端 publish_tool_call payload 携带 risk_level（toCamelCase 后为 riskLevel），
      // 让前端从工具事件直接获取风险等级，不再单一依赖 approval_pending 事件路径。
      // ToolCallCard 优先读 toolCall.riskLevel，回退 approvalData.riskLevel，
      // 避免 approval_pending 事件丢失时跨浏览器风险等级显示不一致
      riskLevel: payload.riskLevel || '',
      // 跨浏览器统一排序序号：后端 (module, module_id) 内跨 LLM 轮次全局递增序号
      // （register 分配，事件透传）。仅 number 类型注入，配合 messageOperations
      // _mergeExistingToolCall 的 seq 保护，防止无 seq 事件覆盖已分配序号
      ...(typeof payload.seq === 'number' ? { seq: payload.seq } : {}),
      // 起始/终态时间戳（Task 4.1）：后端工具事件 payload 透传 created_at / completed_at
      // （协议键，sessionTransformers toCamelCase 后为 createdAt/completedAt）。
      // 仅 PENDING 起始事件携带 createdAt；仅终态事件（COMPLETED/FAILED/TIMEOUT/REJECTED）
      // 携带 completedAt。条件展开保证未携带字段不覆盖已有值
      // （merge 语义：createdAt 只在 PENDING 写入，终态事件不覆盖起始时间）。
      ...(payload.createdAt ? { createdAt: payload.createdAt } : {}),
      ...(payload.completedAt ? { completedAt: payload.completedAt } : {}),
      // 子代理任务目标描述（Task 4.1）：仅子代理工具事件携带（如"网络搜索和信息整理专家…"），
      // 组级共享。不覆盖语义由 messageOperations 合并层保护（已有值不覆盖）。
      ...(payload.description ? { description: payload.description } : {}),
      // position（Agent 图层嵌套规范 D3，按图层局部化）：
      // 工具调用在该图层自身正文中的字符偏移，后端 tool 事件统一出口注入
      // （触发该工具调用瞬间该图层已输出 content 长度），首次 PENDING 写入后永久不变。
      // 条件展开：仅 number 类型注入，undefined 不覆盖已有值（合并层保护）。
      ...(typeof payload.position === 'number' ? { position: payload.position } : {}),
      // subagentThreadId（spec D10）：子代理 SSE 定向推送路由标识符。
      // 主 agent 工具事件为空；子代理工具事件携带（handleSessionEvent/handleTaskEvent
      // 从事件顶层 subagent_thread_id 注入为 camelCase）。前端据此将工具调用归集到
      // 对应子代理卡片。
      ...(payload.subagentThreadId ? { subagentThreadId: payload.subagentThreadId } : {}),
    }

    // 子代理工具事件驱动元数据刷新（spec D10）：事件增量之外重新拉取 GET
    // /subagents 元数据（agentName/status/resultPreview/pendingInterruptInfo），
    // 使非触发浏览器（未刷新页面）随事件推进同步更新子代理卡片（双浏览器一致）。
    //
    // 父线程 id 统一取 payload.sourceId（= 模块实例 id：chat=session_id、
    // deep_research=task_id、learning=thread_id），与 SubAgentInstance.parent_thread_id
    // 权威一致。chat 关联深研模式的事件走 session 频道（sessionId=chat_session_id），
    // 仅用 sessionId 会查空（深研子代理挂在 research task 下）。
    if (payload.subagentThreadId) {
      const parentThreadId = payload.sourceId || sessionId || taskId
      if (parentThreadId) {
        scheduleSubagentsRefresh(parentThreadId)
      }
    }

    const hasMessageId = !!payload.messageId
    const isResultEvent = TOOL_CALL_RESULT_STATUSES.has(mappedStatus)
    const storeId = sessionId || taskId
    const storeName = sessionId ? 'sessionStore' : 'researchStore'

    logger.info(
      `[Sync] 收到 ${eventType} 事件: ${storeName}=${storeId}, ` +
      `tool=${payload.toolName}, toolCallId=${toolCallId}, ` +
      `mappedStatus=${mappedStatus}, isResult=${isResultEvent}, ` +
      `messageId=${payload.messageId || '(none)'}, source=${source || '(none)'}`
    )

    if (sessionId) {
      // chat / learning / 关联 deep_research：路由到 sessionStore
      // 防御性加载：WebSocket 事件可能在 session 加载之前到达
      // 会话不存在或消息为空时必须 await loadSessionDetail 完成，
      // 否则后续 addOrUpdateToolCall / updateOrAddToolResult 内部的 _getLastAssistantMessage
      // 会返回 null 导致事件被静默丢弃（非触发浏览器典型场景：会话在列表中但消息未加载）。
      // 与 handleApprovalEvent 的空消息检查保持一致。
      const existingSession = getSession(sessionStore, sessionId)
      if (!existingSession || !existingSession.messages || existingSession.messages.length === 0) {
        logger.info(`[Sync] handleToolCallEvent 会话不存在或消息为空，兜底拉取详情: ${sessionId}`)
        await ensureSessionLoaded(sessionStore, sessionId, 'handleToolCallEvent')
      }

      if (isResultEvent) {
        // 工具结果事件（completed / failed / timeout）：更新工具结果
        // updateOrAddToolResultInMap 已有参数保护：仅在非空时更新，空时保留已有参数
        if (hasMessageId) {
          sessionStore.updateOrAddToolResult(sessionId, { ...toolData, messageBackendId: payload.messageId?.toString() })
        } else {
          sessionStore.updateOrAddToolResult(sessionId, toolData)
        }
        logger.info(`[Sync] 工具调用结果: session=${sessionId}, message=${payload.messageId || '(兜底)'}, tool=${payload.toolName}, id=${toolCallId}, eventType=${eventType}`)
      } else {
        // 工具开始/运行中事件（pending / waiting / running）：新增或更新工具调用
        if (hasMessageId) {
          sessionStore.addOrUpdateToolCall(sessionId, { ...toolData, messageBackendId: payload.messageId?.toString() })
        } else {
          sessionStore.addOrUpdateToolCall(sessionId, toolData)
        }
        // 每次 toolCall 创建后，检查是否有待绑定的审批（时序保护）
        approvalStore.flushPendingBindQueue(sessionId)
        logger.info(`[Sync] 工具调用更新: session=${sessionId}, message=${payload.messageId || '(兜底)'}, tool=${payload.toolName}, id=${toolCallId}, eventType=${eventType}`)
      }
      // 统一有序工作流：工具调用落地时在目标层时间线插入工具块（按 toolCallId 幂等）
      const session = getSession(sessionStore, sessionId)
      const targetMsg = payload.messageId
        ? findMessageById(session, payload.messageId)
        : resolveStreamTargetMessage(session, null)
      if (targetMsg) {
        if (payload.subagentThreadId) {
          const entry = targetMsg.subagentContents?.[payload.subagentThreadId]
          if (entry) ensureToolBlock(entry, toolCallId)
        } else {
          ensureToolBlock(targetMsg, toolCallId)
        }
      }
    } else if (taskId) {
      // 独立 deep_research：路由到 researchStore
      // researchStore.addOrUpdateToolCall 内部已调用 flushPendingApprovals，
      // 不需要额外调用 approvalStore.flushPendingBindQueue
      if (isResultEvent) {
        researchStore.updateOrAddToolResult(taskId, toolData)
      } else {
        researchStore.addOrUpdateToolCall(taskId, toolData)
      }
      // 统一有序工作流：任务主层/子代理时间线插入工具块
      if (payload.subagentThreadId) {
        const subagentContents = researchStore.getTaskSubagentContents(taskId)
        const entry = subagentContents?.[payload.subagentThreadId]
        if (entry) ensureToolBlock(entry, toolCallId)
      } else {
        const taskInfo = researchStore.getTaskStatus(taskId)
        if (taskInfo) ensureToolBlock(taskInfo, toolCallId)
      }
      logger.info(`[Sync] task ${eventType}: taskId=${taskId}, tool=${payload.toolName}, toolCallId=${toolCallId}, mappedStatus=${mappedStatus}`)
    }
  }

  return {
    handleToolCallEvent,
  }
}
