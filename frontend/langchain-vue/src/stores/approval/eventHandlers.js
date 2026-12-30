import { useSessionStore } from '@/stores/session'
import { getInterruptId } from '@/utils/messageOperations'
import { logger } from '@/utils/logger'
import { ElMessage } from 'element-plus'
import { formatApprovalTimeoutHint, APPROVAL_SYNC_DEBOUNCE_MS, resolveApprovalExpiryMs } from './constants'

/**
 * 审批事件消费入口（审批状态权威）
 *
 * 路由规则（深度研究独立任务域）：
 * - deep_research 来源：状态只写入 researchStore（按 taskId），不触碰 sessionStore；
 * - chat / learning 来源：状态写入 sessionStore（按 sessionId）。
 *
 * @param {Object} ctx - 依赖上下文
 * @param {Object} ctx.pendingApprovals - 统一待审批 Map（ref）
 * @param {Set<string>} ctx._timeoutResumeKeys - 已触发超时恢复的去重键集合
 * @param {Object} ctx._approvalSyncTimers - debounced 同步定时器表
 * @param {() => Promise<Object>} ctx.getResearchStore - 惰性解析 research store
 * @param {Function} ctx.executeApproval - 统一审批执行（chat 超时恢复复用）
 * @returns {{ handleApprovalEvent: (data: Object, options?: Object) => void }}
 */
export const createEventHandlers = (ctx) => {
  const {
    pendingApprovals,
    _timeoutResumeKeys,
    _approvalSyncTimers,
    getResearchStore,
    executeApproval,
  } = ctx

  /** debounced 同步到后端 — chat 审批事件到达后同步，确保跨浏览器/刷新可恢复 */
  const _debouncedApprovalSync = (sessionStore, sessionId, messageBackendId) => {
    if (_approvalSyncTimers[sessionId]) clearTimeout(_approvalSyncTimers[sessionId])
    _approvalSyncTimers[sessionId] = setTimeout(() => {
      if (messageBackendId) {
        sessionStore.syncMessageByBackendIdToBackend(sessionId, messageBackendId).catch(() => {})
      } else {
        sessionStore.syncLastMessageToBackend(sessionId).catch(() => {})
      }
      delete _approvalSyncTimers[sessionId]
    }, APPROVAL_SYNC_DEBOUNCE_MS)
  }

  const _isResearchSource = (source, data, existingEntry) =>
    source === 'deep_research'
    || data?.source === 'deep_research'
    || existingEntry?.source === 'deep_research'

  const _resolveResearchTaskId = (data, taskId, existingEntry) =>
    taskId || data?.taskId || existingEntry?.taskId || data?.sourceId || null

  const _updateResearchApprovalState = (taskId, toolCallId, state) => {
    if (!taskId || !toolCallId) return
    getResearchStore()
      .then((rs) => rs.updateToolCallApprovalState(taskId, toolCallId, state))
      .catch((e) => logger.warn(`[ApprovalStore] 同步 researchStore ${state} 失败:`, e))
  }

  const _resolveSessionId = (sessionId, existingEntry, sessionStore) =>
    sessionId || existingEntry?.sessionId || sessionStore.currentSessionId

  /**
   * 统一处理审批相关事件（入站已由事件入口 toCamelCase 转换）
   *
   * @param {Object} data - 审批事件数据（camelCase）
   * @param {Object} options - 上下文信息
   * @param {string} options.source - 事件来源 'chat' | 'deep_research' | 'learning'
   * @param {string} [options.sessionId] - 聊天会话 ID（chat 来源）
   * @param {string} [options.taskId] - 深度研究任务 ID（deep_research 来源）
   * @param {boolean} [options.isReplay] - 历史回放标记
   */
  const handleApprovalEvent = (data, options = {}) => {
    const { source = 'chat', sessionId, taskId, isReplay = false } = options
    const eventType = data.type || data.state

    if (eventType === 'approval_cancelled' || data.state === 'cancelled') {
      _handleCancelled(data, source, sessionId, taskId)
      return
    }
    if (eventType === 'approval_timeout' || data.state === 'timeout') {
      _handleTimeout(data, source, sessionId, taskId, isReplay)
      return
    }
    if (eventType === 'approval_processing') {
      _handleProcessing(data, source, sessionId, taskId)
      return
    }
    if (eventType === 'approval_waiting') {
      _handleWaiting(data, source, sessionId, taskId)
      return
    }
    if (eventType === 'approval_processed'
        || eventType === 'approval_approved'
        || eventType === 'approval_rejected') {
      _handleProcessed(data, source, sessionId, taskId)
      return
    }
    _handleNewApproval(data, source, sessionId, taskId)
  }

  /**
   * 新审批请求
   */
  const _handleNewApproval = (data, source, sessionId, taskId) => {
    const sessionStore = useSessionStore()
    const toolCallId = getInterruptId(data)
    if (!toolCallId) return

    // 去重：已存在相同 toolCallId 的 pending 审批，跳过
    const existing = pendingApprovals.value.get(toolCallId)
    if (existing && existing.approvalData?.state === 'pending') {
      return
    }

    const approvalData = { ...data, state: 'pending' }
    const now = Date.now()
    const expiresAt = resolveApprovalExpiryMs(data.expiresAt, now)

    if (_isResearchSource(source, data, existing)) {
      const effectiveTaskId = _resolveResearchTaskId(data, taskId, existing)
      if (!effectiveTaskId) {
        logger.warn('[ApprovalStore] 深度研究审批缺少 taskId，忽略:', data)
        return
      }
      pendingApprovals.value.set(toolCallId, {
        source: 'deep_research',
        taskId: effectiveTaskId,
        sessionId: null,
        approvalData,
        createdAt: now,
        expiresAt,
      })
      // 审批数据写入 researchStore 的 toolCall.approval（时序保护：内部含占位合并）
      getResearchStore()
        .then((rs) => rs.setApprovalToToolCall(effectiveTaskId, toolCallId, approvalData))
        .catch((e) => logger.warn('[ApprovalStore] 同步 researchStore 审批数据失败:', e))
      return
    }

    const entrySessionId = sessionId || sessionStore.currentSessionId
    pendingApprovals.value.set(toolCallId, {
      source: 'chat',
      taskId: null,
      sessionId: entrySessionId,
      approvalData,
      createdAt: now,
      expiresAt,
    })
    if (entrySessionId) {
      sessionStore.setApprovalToToolCall(entrySessionId, toolCallId, approvalData)
      sessionStore.setApprovalToLastMessage(entrySessionId, { ...data, state: 'pending' })
      _debouncedApprovalSync(sessionStore, entrySessionId)
    }
  }

  /**
   * 审批取消处理（会话/任务被取消或停止）
   */
  const _handleCancelled = (data, source, sessionId, taskId) => {
    const sessionStore = useSessionStore()
    const toolCallId = getInterruptId(data)
    if (!toolCallId) return

    const existingEntry = pendingApprovals.value.get(toolCallId)
    if (existingEntry) pendingApprovals.value.delete(toolCallId)

    if (_isResearchSource(source, data, existingEntry)) {
      _updateResearchApprovalState(
        _resolveResearchTaskId(data, taskId, existingEntry),
        toolCallId,
        'cancelled'
      )
      return
    }

    const effectiveSessionId = _resolveSessionId(sessionId, existingEntry, sessionStore)
    if (effectiveSessionId) {
      sessionStore.updateToolCallApprovalState(effectiveSessionId, toolCallId, 'cancelled')
      sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...data, state: 'cancelled' })
      sessionStore.syncLastMessageToBackend(effectiveSessionId).catch(() => {})
    }
  }

  /**
   * 审批超时处理
   */
  const _handleTimeout = (data, source, sessionId, taskId, isReplay = false) => {
    const sessionStore = useSessionStore()
    const toolCallId = getInterruptId(data)
    const existingEntry = toolCallId ? pendingApprovals.value.get(toolCallId) : null

    // 幂等保护：pendingApprovals 中已无该审批条目时直接返回
    if (toolCallId && !existingEntry) return

    const approvalData = existingEntry?.approvalData || data
    if (toolCallId) pendingApprovals.value.delete(toolCallId)

    if (_isResearchSource(source, data, existingEntry)) {
      _updateResearchApprovalState(
        _resolveResearchTaskId(data, taskId, existingEntry),
        toolCallId,
        'timeout'
      )
      if (!isReplay) ElMessage.warning(formatApprovalTimeoutHint(data.toolName))
      return
    }

    const effectiveSessionId = _resolveSessionId(sessionId, existingEntry, sessionStore)
    if (effectiveSessionId) {
      if (!isReplay) {
        sessionStore.appendToLastMessage(
          effectiveSessionId,
          `\n\n> ⏰ ${formatApprovalTimeoutHint(data.toolName)}\n`
        )
      }
      if (toolCallId) {
        sessionStore.updateToolCallApprovalState(effectiveSessionId, toolCallId, 'timeout')
        sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...data, state: 'timeout' })
      }
      sessionStore.syncLastMessageToBackend(effectiveSessionId).catch(() => {})
    }

    if (isReplay) return
    if (effectiveSessionId) {
      _triggerTimeoutResume(approvalData, effectiveSessionId)
    }
  }

  /**
   * 触发 chat 审批超时恢复（事件驱动）
   */
  const _triggerTimeoutResume = async (approvalData, sessionId) => {
    const graphInterruptId = approvalData.graphInterruptId || approvalData.extra?.graphInterruptId || ''
    const interruptId = getInterruptId(approvalData)
    const dedupKey = `${sessionId}:${graphInterruptId || interruptId || ''}`
    if (_timeoutResumeKeys.has(dedupKey)) return

    try {
      await executeApproval(approvalData, false, null, { sessionId, timeoutResume: true })
      _timeoutResumeKeys.add(dedupKey)
    } catch (err) {
      if (err?.__approvalWaiting) return
      if (err?.__approvalIdempotent) {
        _timeoutResumeKeys.add(dedupKey)
        return
      }
      logger.warn(
        `[ApprovalStore] 超时恢复触发失败，允许重试: session=${sessionId}, interruptId=${interruptId}`, err
      )
      _timeoutResumeKeys.delete(dedupKey)
    }
  }

  /**
   * 审批正在处理（另一端已点击确认/拒绝）
   */
  const _handleProcessing = (data, source, sessionId, taskId) => {
    const sessionStore = useSessionStore()
    const toolCallId = getInterruptId(data)
    if (!toolCallId) return

    const existingEntry = pendingApprovals.value.get(toolCallId)
    if (!existingEntry) return
    existingEntry.approvalData = { ...existingEntry.approvalData, ...data, state: 'processing' }

    if (_isResearchSource(source, data, existingEntry)) {
      _updateResearchApprovalState(
        _resolveResearchTaskId(data, taskId, existingEntry),
        toolCallId,
        'processing'
      )
      return
    }

    const effectiveSessionId = _resolveSessionId(sessionId, existingEntry, sessionStore)
    if (effectiveSessionId) {
      sessionStore.updateToolCallApprovalState(effectiveSessionId, toolCallId, 'processing')
      sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...data, state: 'processing' })
      sessionStore.syncLastMessageToBackend(effectiveSessionId).catch(() => {})
    }
  }

  /**
   * 批量审批等待：同批次本工具已审批，等待其他工具
   */
  const _handleWaiting = (data, source, sessionId, taskId) => {
    const sessionStore = useSessionStore()
    const toolCallId = getInterruptId(data)
    if (!toolCallId) return

    const existingEntry = pendingApprovals.value.get(toolCallId)
    if (existingEntry) {
      existingEntry.approvalData = { ...existingEntry.approvalData, ...data, state: 'waiting' }
    }

    if (_isResearchSource(source, data, existingEntry)) {
      _updateResearchApprovalState(
        _resolveResearchTaskId(data, taskId, existingEntry),
        toolCallId,
        'waiting'
      )
      return
    }

    const effectiveSessionId = _resolveSessionId(sessionId, existingEntry, sessionStore)
    if (effectiveSessionId) {
      sessionStore.updateToolCallApprovalState(effectiveSessionId, toolCallId, 'waiting')
      sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...data, state: 'waiting' })
      sessionStore.syncLastMessageToBackend(effectiveSessionId).catch(() => {})
    }
  }

  /**
   * 审批已处理通知（另一端已操作完成）
   */
  const _handleProcessed = (data, source, sessionId, taskId) => {
    const sessionStore = useSessionStore()
    const toolCallId = getInterruptId(data)
    if (!toolCallId) return

    const existingEntry = pendingApprovals.value.get(toolCallId)
    const finalState = data.state === 'approved' ? 'approved'
      : data.state === 'rejected' ? 'rejected'
      : data.approved ? 'approved' : 'rejected'

    if (_isResearchSource(source, data, existingEntry)) {
      if (existingEntry) pendingApprovals.value.delete(toolCallId)
      _updateResearchApprovalState(
        _resolveResearchTaskId(data, taskId, existingEntry),
        toolCallId,
        finalState
      )
      return
    }

    if (!existingEntry) {
      const fallbackSessionId = data.sessionId || data.chatSessionId || sessionId || sessionStore.currentSessionId
      if (fallbackSessionId) {
        sessionStore.updateToolCallApprovalState(fallbackSessionId, toolCallId, finalState)
      }
      return
    }

    pendingApprovals.value.delete(toolCallId)
    const effectiveSessionId = _resolveSessionId(sessionId, existingEntry, sessionStore)
    if (effectiveSessionId) {
      sessionStore.updateToolCallApprovalState(effectiveSessionId, toolCallId, finalState)
      sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...data, state: finalState })
      sessionStore.syncLastMessageToBackend(effectiveSessionId).catch(() => {})
    }
  }

  return {
    handleApprovalEvent,
  }
}
