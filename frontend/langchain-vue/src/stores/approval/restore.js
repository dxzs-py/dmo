import { useSessionStore } from '@/stores/session'
import { getInterruptId } from '@/utils/messageOperations'
import { logger } from '@/utils/logger'
import { resolveApprovalExpiryMs } from './constants'
import { getResearchStore } from './state'

/**
 * 审批快照/历史恢复（ARCH-13 拆分）
 *
 * 职责：页面刷新/重连后从会话消息或 SSE 历史审批数据重建 pendingApprovals。
 *
 * @param {Object} ctx - 依赖上下文
 * @param {Object} ctx.pendingApprovals - 统一待审批 Map（ref）
 * @returns {{
 *   restoreFromSession: (sessionId: string) => void,
 *   restoreFromSSEHistory: (approvalData: Object, taskId: string, sessionId?: string|null) => void,
 * }}
 */
export const createRestoreActions = (ctx) => {
  const { pendingApprovals } = ctx

  /**
   * 从聊天会话消息中恢复 pendingApprovals
   * 页面刷新后 toolCalls 已从后端恢复，但 pendingApprovals 是运行时 Map，需要重建
   * @param {string} sessionId
   */
  const restoreFromSession = (sessionId) => {
    const sessionStore = useSessionStore()

    // 清理不属于当前会话的旧条目
    for (const [key, entry] of pendingApprovals.value.entries()) {
      if (entry.sessionId && entry.sessionId !== sessionId) {
        pendingApprovals.value.delete(key)
      }
    }

    // 从当前会话消息恢复
    const session = sessionStore.sessions.find(s => s.id === sessionId)
    if (!session?.messages) return
    for (const msg of session.messages) {
      if (!msg.toolCalls || !Array.isArray(msg.toolCalls)) continue
      for (const tc of msg.toolCalls) {
        const approval = tc.approval
        if (approval && approval.state === 'pending') {
          const toolCallId = getInterruptId(approval) || tc.id || ''
          if (toolCallId && !pendingApprovals.value.has(toolCallId)) {
            const isDeepResearch = approval.source === 'deep_research'
            const now = Date.now()
            pendingApprovals.value.set(toolCallId, {
              source: isDeepResearch ? 'deep_research' : 'chat',
              taskId: approval.taskId || null,
              sessionId,
              approvalData: approval,
              createdAt: now,
              // 快照恢复同样消费后端 expiresAt（缺失回退 createdAt+常量）
              expiresAt: resolveApprovalExpiryMs(approval.expiresAt, now),
            })
          }
        }
      }
    }
  }

  /**
   * 从 SSE 历史审批数据恢复（深度研究模块刷新/重连场景）
   * 后端 views_stream.py 在 SSE 连接建立时推送 Redis List 中的历史审批
   * @param {Object} approvalData - 历史审批数据
   * @param {string} taskId - 深度研究任务 ID
   * @param {string} [sessionId] - 聊天会话 ID（聊天模块恢复时传入，用于同步到 sessionStore）
   */
  const restoreFromSSEHistory = (approvalData, taskId, sessionId = null) => {
    const toolCallId = getInterruptId(approvalData)
    if (!toolCallId) {
      logger.warn('[ApprovalStore] restoreFromSSEHistory: 无法提取 toolCallId', approvalData)
      return
    }
    // 已存在则跳过（可能已通过实时推送收到）
    if (pendingApprovals.value.has(toolCallId)) {
      logger.debug(`[ApprovalStore] restoreFromSSEHistory: 审批已存在，跳过 ${toolCallId}`)
      return
    }

    const state = approvalData.state || 'pending'
    const effectiveSessionId = sessionId || null

    // 已处理/超时/取消的审批：不加入 pendingApprovals（不需要用户操作），但更新 UI 状态
    if (state === 'timeout' || state === 'approved' || state === 'rejected' || state === 'cancelled') {
      logger.info(`[ApprovalStore] restoreFromSSEHistory: 审批已终态(${state}), 更新 UI: ${toolCallId}`)
      if (effectiveSessionId) {
        const sessionStore = useSessionStore()
        sessionStore.updateToolCallApprovalState(effectiveSessionId, toolCallId, state)
        sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...approvalData, state })
      } else if (taskId) {
        getResearchStore()
          .then((rs) => rs.updateToolCallApprovalState(taskId, toolCallId, state))
          .catch((e) => logger.warn('[ApprovalStore] 同步 researchStore 终态审批失败:', e))
      }
      return
    }

    logger.info(`[ApprovalStore] restoreFromSSEHistory: 恢复审批 ${toolCallId}, taskId=${taskId}, tool=${approvalData.toolName}`)

    const now = Date.now()
    pendingApprovals.value.set(toolCallId, {
      source: 'deep_research',
      taskId,
      sessionId: effectiveSessionId,
      approvalData: { ...approvalData, state: 'pending' },
      createdAt: now,
      // SSE 历史审批同样消费后端 expiresAt（缺失回退 createdAt+常量）
      expiresAt: resolveApprovalExpiryMs(approvalData.expiresAt, now),
    })

    // 同步 UI 状态：聊天关联场景写 session store；独立深研写 researchStore
    // 的 toolCall.approval（否则新开页面 SSE 历史只进 pendingApprovals，工具卡缺
    // approval 数据导致不渲染确认/拒绝面板）。
    if (effectiveSessionId) {
      const sessionStore = useSessionStore()
      sessionStore.setApprovalToToolCall(effectiveSessionId, toolCallId, { ...approvalData, state: 'pending' })
      sessionStore.setApprovalToLastMessage(effectiveSessionId, { ...approvalData, state: 'pending' })
    } else if (taskId) {
      getResearchStore()
        .then((rs) => rs.setApprovalToToolCall(taskId, toolCallId, { ...approvalData, state: 'pending' }))
        .catch((e) => logger.warn('[ApprovalStore] 同步 researchStore 待审批失败:', e))
    }
  }

  return {
    restoreFromSession,
    restoreFromSSEHistory,
  }
}
