import { useSessionStore } from '@/stores/session'
import { getInterruptId } from '@/utils/messageOperations'
import { resolveApprovalExpiryMs } from './constants'

/**
 * 审批快照恢复（chat 会话）
 *
 * 深度研究任务审批由 researchStore 的 toolCalls[].approval（ResearchTask 权威快照）
 * 直接持有，不再经由 ChatMessage 恢复。
 *
 * @param {Object} ctx - 依赖上下文
 * @param {Object} ctx.pendingApprovals - 统一待审批 Map（ref）
 * @returns {{ restoreFromSession: (sessionId: string) => void }}
 */
export const createRestoreActions = (ctx) => {
  const { pendingApprovals } = ctx

  /**
   * 从聊天会话消息中恢复 chat 审批 pendingApprovals（页面刷新后运行时 Map 重建）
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

    const session = sessionStore.sessions.find(s => s.id === sessionId)
    if (!session?.messages) return
    for (const msg of session.messages) {
      if (!msg.toolCalls || !Array.isArray(msg.toolCalls)) continue
      for (const tc of msg.toolCalls) {
        const approval = tc.approval
        if (approval && approval.state === 'pending' && approval.source !== 'deep_research') {
          const toolCallId = getInterruptId(approval) || tc.id || ''
          if (toolCallId && !pendingApprovals.value.has(toolCallId)) {
            const now = Date.now()
            pendingApprovals.value.set(toolCallId, {
              source: 'chat',
              taskId: null,
              sessionId,
              approvalData: approval,
              createdAt: now,
              expiresAt: resolveApprovalExpiryMs(approval.expiresAt, now),
            })
          }
        }
      }
    }
  }

  return {
    restoreFromSession,
  }
}
