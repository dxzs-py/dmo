import { defineStore } from 'pinia'
import { ref, markRaw, triggerRef } from 'vue'
import { logger } from '@/utils/logger'
import { ResearchTaskStatus } from '@/types'
import { createTerminalProtectedStatusMap } from '@/stores/statusMap'
import {
  addOrUpdateToolCallInMap,
  updateOrAddToolResultInMap,
  setApprovalToToolCallInMap,
  updateApprovalStateInMap,
  flushPendingApprovalsInMap,
  isTerminalStatus,
  _mergeToolCalls,
  sortToolCallsForDisplay,
} from '@/utils/messageOperations'

/**
 * 深度研究统一状态 Pinia Store
 *
 * 作为深度研究模块的统一状态管理中心，承担两类数据：
 * 1. 工具调用状态（tasks Map）—— 替代组件级 useResearchToolCalls composable
 * 2. 任务状态（taskInfo Map）—— 替代 DeepResearchView 组件本地 `task` ref，
 *    使任务状态参与统一实时同步，所有模块（聊天模块深度研究模式 / 深度研究模块 /
 *    学习工作流）共享同一底层。
 *
 * 数据结构：
 *   tasks: Map<taskId, {
 *     toolCalls: ref([]),        // 工具调用数组（响应式）
 *     toolCallMap: ref(Map),     // 按 tool_call_id 索引的 Map
 *     pendingApprovals: ref(Map) // 待绑定审批队列
 *   }>
 *   taskInfo: Map<taskId, ref(Object)>  // 任务状态（响应式）
 *
 * 方法签名与 sessionStore 对齐，便于后续统一接入审批流。
 */
export const useResearchStore = defineStore('research', () => {
  /** 所有研究任务的工具调用状态（按 taskId 索引） */
  const tasks = ref(new Map())

  // ==================== 内部辅助 ====================

  /**
   * 获取或创建指定 task 的数据结构
   * 使用 markRaw 包装 task 对象，避免 reactive 自动解包内部 ref，
   * 保留与原 composable 一致的 .value 访问方式
   * @param {string} taskId - 研究任务 ID
   * @returns {Object} task 数据对象 { toolCalls, toolCallMap, pendingApprovals }
   */
  const _ensureTask = (taskId) => {
    if (!tasks.value.has(taskId)) {
      tasks.value.set(taskId, markRaw({
        toolCalls: ref([]),
        toolCallMap: ref(new Map()),
        pendingApprovals: ref(new Map()),
        // 子代理图层正文/中间思考（spec MODIFIED：按 subagentThreadId 键累计）：
        // key = subagentThreadId，value = { content, reasoningContent }
        subagentContents: ref({}),
      }))
    }
    return tasks.value.get(taskId)
  }

  /**
   * 更新任务子代理正文/中间思考（spec D10；阶段 2 改覆盖语义）
   *
   * 由 task 频道 stream_subagent_content 事件调用（独立深度研究模式）；
   * 按 subagentThreadId 聚合（替代旧 agentPath 聚合）。
   *
   * 阶段 2（eliminate-priority-debts，BREAKING）：payload 为该子代理**累积
   * 全量正文快照**（后端 TimeWindowThrottle 合流 + persist_history=False），
   * 直接整帧替换对应线程条目，禁止再按增量追加累计；刷新/断线恢复走权威源
   * （getStatus 快照 subagentContents + setTaskSubagentContentsFromSnapshot）。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {string} subagentThreadId - 子代理 thread_id
   * @param {string} content - 该子代理累积全量正文快照
   * @param {string} reasoningContent - 该子代理累积全量中间思考快照
   */
  const setTaskSubagentContent = (taskId, subagentThreadId, content, reasoningContent, blocks) => {
    if (!taskId || !subagentThreadId) return
    const task = _ensureTask(taskId)
    if (!content && !reasoningContent && !Array.isArray(blocks)) return
    // 整帧覆盖（阶段 2 BREAKING）：新对象替换，content/reasoningContent 为权威全量；
    // 与 chat 模块 applySubagentContent 同构（防共享引用隐患）。
    const entry = task.subagentContents.value[subagentThreadId] || { content: '', reasoningContent: '' }
    const nextEntry = { ...entry, content: content || '', reasoningContent: reasoningContent || '' }
    if (Array.isArray(blocks)) nextEntry.blocks = blocks
    task.subagentContents.value = { ...task.subagentContents.value, [subagentThreadId]: nextEntry }
  }

  /**
   * 同步 toolCallMap 到 toolCalls 数组（触发响应式更新）
   * 修改 toolCallMap 内对象属性后必须调用，确保 UI 刷新
   * @param {Object} task - task 数据对象
   */
  const _syncToolCalls = (task) => {
    // 跨浏览器统一排序：seq（register 分配的 (module, module_id) 内跨 LLM 轮次
    // 全局递增序号，所有链路统一透传，含 Approval.extra 持久化）是唯一排序依据。
    // 与 sessionStore 共用 sortToolCallsForDisplay（messageOperations.js 唯一权威
    // 排序实现），保证深度研究详情与聊天深度研究模式工具调用顺序跨浏览器一致
    sortToolCallsForDisplay(Array.from(task.toolCallMap.value.values()))
    task.toolCalls.value = Array.from(task.toolCallMap.value.values())
  }

  // ==================== 任务状态管理 ====================
  //
  // 替代 DeepResearchView 组件本地 `task` ref，作为深度研究模块统一任务状态源。
  // 所有模块（聊天模块深度研究模式 / 深度研究模块 / 学习工作流）共享同一底层，
  // 通过 setTaskStatus 写入，通过 getTaskStatus 读取，通过 updateTaskFromEvent
  // 接收 stream_completed 等实时事件。
  //
  // 状态优先级保护：终态（completed/failed/cancelled）不被非终态覆盖，
  // 防止后端滞后快照（running/pending）覆盖本地已完成状态。
  // 与 messageOperations.js 中 STATUS_PRIORITY 对 toolCall.status 的保护机制对齐。

  // 任务状态 Map 操作集（spec D10：ensure/get/set 与 workflow.js 收敛为
  // statusMap.js 的 createTerminalProtectedStatusMap 单一实现；日志前缀与
  // 方法名保持原 [Research] setTaskStatus 文案，终态保护规则见工厂 JSDoc）
  const {
    ensure: _ensureTaskInfo,
    get: getTaskStatus,
    set: _setTaskStatusRaw,
  } = createTerminalProtectedStatusMap({ logTag: 'Research', actionName: 'setTaskStatus' })

  /**
   * 写入任务状态（统一保证 taskId 字段存在）
   *
   * WS status_change / stream_event 等增量 patch 可能不含 taskId，直接落 store 会让
   * 消费方（如 FileBrowser / 报告区）在初始 hydration 完成前拿到 task.taskId=undefined，
   * 进而请求 /research/undefined/files/。此处于唯一写入口补齐 taskId。
   */
  const setTaskStatus = (taskId, fresh, options) => {
    if (!taskId || !fresh || typeof fresh !== 'object') return null
    return _setTaskStatusRaw(taskId, fresh.taskId ? fresh : { ...fresh, taskId }, options)
  }

  /**
   * 从 stream_completed 实时事件更新任务状态
   *
   * 由 sync.js handleTaskEvent 在收到 stream_completed 事件时调用，
   * 用于跨浏览器同步任务完成/失败/取消状态。
   *
   * 与 setTaskStatus 的区别：
   * - 此方法专用于 stream_completed 事件，使用 force=true 强制覆盖终态
   *   （stream_completed 是权威完成事件，必须更新）
   * - 自动从 payload 提取 status / finalReport / error 等字段
   * - 取消语义（stopped=true，深研取消→聊天侧同步修复）：映射 CANCELLED 而非
   *   FAILED，对齐 chat 侧停止生成的 stream_completed(stopped) 语义，防止取消
   *   被详情页/卡片误显"深度研究失败"
   *
   * @param {string} taskId - 研究任务 ID
   * @param {Object} payload - stream_completed 事件 payload
   * @param {boolean} [payload.success] - 是否成功
   * @param {boolean} [payload.stopped] - 是否用户取消（取消终态标记）
   * @param {string} [payload.finalReport] - 最终报告内容
   * @param {string} [payload.error] - 错误信息
   * @param {string} [payload.messageId] - 关联的 ChatMessage ID
   * @returns {Object|null} 更新后的任务状态
   */
  const updateTaskFromEvent = (taskId, payload) => {
    if (!taskId || !payload) return null
    // 入站已转换：stream_completed 事件 payload 在 useRealtimeSync dispatcher
    // 边界经 parseProtocolEvent 整体 toCamelCase，此处不再二次转换
    const data = payload
    const success = data.success !== false
    const patch = {
      status: data.stopped === true
        ? ResearchTaskStatus.CANCELLED
        : (success ? ResearchTaskStatus.COMPLETED : ResearchTaskStatus.FAILED),
    }
    if (data.finalReport !== undefined) patch.finalReport = data.finalReport
    if (data.content !== undefined) patch.content = data.content
    if (data.error) patch.error = data.error
    if (data.messageId) patch.messageId = data.messageId
    logger.info(
      `[Research] updateTaskFromEvent stream_completed: taskId=${taskId}, ` +
      `success=${success}, stopped=${data.stopped === true}, hasReport=${!!data.finalReport}, error=${data.error || ''}`
    )
    return setTaskStatus(taskId, patch, { force: true })
  }

  // ==================== 公共方法 ====================

  /**
   * 创建/更新 toolCall（对应 SSE tool 事件）
   *
   * 委托通用函数 addOrUpdateToolCallInMap 处理 toolCallMap 操作（含 isSynthetic 占位机制、
   * parameters 参数回查），保留 store 特定的 _syncToolCalls 和 flushPendingApprovals 调用。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {Object} data - 工具事件数据
   */
  const addOrUpdateToolCall = (taskId, data) => {
    if (!taskId || !data) return
    const task = _ensureTask(taskId)
    const toolCallMap = task.toolCallMap.value

    const toolCallId = addOrUpdateToolCallInMap(toolCallMap, data)
    if (!toolCallId) return

    _syncToolCalls(task)
    // toolCall 创建后，检查是否有待绑定的审批（时序保护：审批事件先到达）
    flushPendingApprovals(taskId, toolCallId)
  }

  /**
   * 更新/添加工具结果（对应 SSE tool_result 事件）
   *
   * 委托通用函数 updateOrAddToolResultInMap 处理 toolCallMap 操作（含结果更新、parameters 补充），
   * 保留 store 特定的 _syncToolCalls 和 flushPendingApprovals 调用。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {Object} data - 工具结果事件数据
   */
  const updateOrAddToolResult = (taskId, data) => {
    if (!taskId || !data) return
    const task = _ensureTask(taskId)
    const toolCallMap = task.toolCallMap.value

    const toolCallId = updateOrAddToolResultInMap(toolCallMap, data)
    if (!toolCallId) return

    // 仅当工具未进入终态时才刷新待绑审批（与 session.js 对齐：
    // 终态时 approval 已置 null，flush 会重设导致审批面板残留）
    const isTerminal = isTerminalStatus(data.status)
    if (!isTerminal) {
      flushPendingApprovals(taskId, toolCallId)
    }
    _syncToolCalls(task)
  }

  /**
   * 将审批数据附加到对应 toolCall 的 approval 字段
   *
   * 委托通用函数 setApprovalToToolCallInMap 处理 toolCallMap 操作（含匹配查找、isSynthetic 占位机制、
   * operation/command 参数回填），保留 store 特定的 _syncToolCalls 和 pendingApprovals 队列管理。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {string} toolCallId - 工具调用 ID（interrupt_id 或 tool_call_id）
   * @param {Object} approvalData - 审批事件数据
   */
  const setApprovalToToolCall = (taskId, toolCallId, approvalData) => {
    if (!taskId || !toolCallId || !approvalData) return
    const task = _ensureTask(taskId)
    const toolCallMap = task.toolCallMap.value

    const isSynthetic = setApprovalToToolCallInMap(toolCallMap, toolCallId, approvalData)
    _syncToolCalls(task)

    // 如果创建了占位条目，同时存入 pendingApprovals 队列（兜底机制，确保后续 tool 事件能正确合并）
    if (isSynthetic) {
      const pendingIds = [toolCallId, approvalData.toolCallId].filter(Boolean)
      for (const pid of pendingIds) {
        task.pendingApprovals.value.set(pid, { approvalData, toolCallId })
      }
      logger.info(
        `[Research] 占位 toolCall 已加入 pendingApprovals 队列: taskId=${taskId}, toolCallId=${toolCallId}, pendingIds=${pendingIds}`
      )
    }
  }

  /**
   * 更新审批状态并联动 toolCall.status（审批通过/拒绝/超时时同步更新 status）
   *
   * 与 session.js 的 updateToolCallApprovalState 签名和语义完全对齐，
   * 供 approval.js 统一调用，确保代理模式和深度研究模块行为一致。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {string} toolCallId - 工具调用 ID
   * @param {string} state - 新的 approval.state（如 'processing' / 'approved' / 'rejected' / 'timeout'）
   */
  const updateToolCallApprovalState = (taskId, toolCallId, state) => {
    if (!taskId || !toolCallId) return
    const task = tasks.value.get(taskId)
    if (!task) {
      logger.warn(`[Research] updateToolCallApprovalState: task 不存在, taskId=${taskId}`)
      return
    }
    const toolCallMap = task.toolCallMap.value
    // 1. 更新 approval.state（不修改 status，由 updateApprovalStateInMap 保证）
    const stateUpdated = updateApprovalStateInMap(toolCallMap, toolCallId, state)
    if (!stateUpdated) return
    triggerRef(task.toolCallMap)
    _syncToolCalls(task)
  }

  /**
   * 获取指定 task 的工具调用数组（响应式）
   *
   * 建议在 computed 或模板中使用以获得响应式更新：
   *   const toolCalls = computed(() => researchStore.getToolCalls(taskId))
   *
   * @param {string} taskId - 研究任务 ID
   * @returns {Array} 工具调用数组（task 不存在时返回空数组）
   */
  const getToolCalls = (taskId) => {
    const task = tasks.value.get(taskId)
    return task ? task.toolCalls.value : []
  }

  /**
   * 获取指定 task 的子代理图层正文/思考索引（Agent 图层嵌套规范 Task 8.3）
   *
   * 独立深度研究模式子代理正文的读取入口；聊天触发场景由 session 消息
   * （message.subagentContents）优先提供，此处为回退来源。
   *
   * @param {string} taskId - 研究任务 ID
   * @returns {Object} { [pathKey]: { content, reasoningContent } }（task 不存在时返回空对象）
   */
  const getTaskSubagentContents = (taskId) => {
    const task = tasks.value.get(taskId)
    return task ? task.subagentContents.value : {}
  }

  /**
   * 从后端快照合并工具调用（含 result，刷新还原权威来源）
   *
   * 数据源为 ResearchTask.tool_calls（后端 status 接口返回，含 result），
   * 替代原 Approval 历史重建（Approval 不持久化 result，刷新后丢失）。
   * 合并策略与 sessionStore.loadSessionDetail 一致：_mergeToolCalls 增量合并，
   * 保留本地审批中间状态与更完整的 result/status。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {Array} backendToolCalls - 后端 tool_calls 数组（camelCase）
   */
  const setTaskToolCallsFromSnapshot = (taskId, backendToolCalls) => {
    if (!taskId) return
    const task = _ensureTask(taskId)
    const existingList = task.toolCalls.value || []
    const backendList = Array.isArray(backendToolCalls) ? backendToolCalls : []
    const mergedList = _mergeToolCalls(existingList, backendList)

    // 同步更新 toolCallMap：重建 Map 以确保一致性
    const mergedMap = new Map(mergedList.map(tc => [tc.id || tc.toolCallId, tc]))
    // 保留 Map 中已有但 mergedList 中不存在的条目（WebSocket 事件写入的高优先级数据）
    for (const [key, value] of task.toolCallMap.value.entries()) {
      if (!mergedMap.has(key)) {
        mergedMap.set(key, value)
      }
    }

    task.toolCallMap.value = mergedMap
    task.toolCalls.value = mergedList
  }

  /**
   * 从后端快照合并子代理正文（刷新还原权威来源）
   *
   * 数据源为 ResearchTask.subagent_contents（后端 status 接口返回，key=threadId）。
   * 后端为持久化权威，但本地实时累计更超前时保留本地（快照滞后保护）。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {Object} contents - 后端 subagent_contents（camelCase，key=threadId）
   */
  const setTaskSubagentContentsFromSnapshot = (taskId, contents) => {
    if (!taskId || !contents || typeof contents !== 'object') return
    const task = _ensureTask(taskId)
    const merged = { ...task.subagentContents.value }
    for (const [threadId, entry] of Object.entries(contents)) {
      if (!entry || typeof entry !== 'object') continue
      const local = merged[threadId] || {}
      merged[threadId] = {
        content: (local.content?.length ?? 0) >= (entry.content?.length ?? 0)
          ? (local.content || '')
          : (entry.content || ''),
        reasoningContent: (local.reasoningContent?.length ?? 0) >= (entry.reasoningContent?.length ?? 0)
          ? (local.reasoningContent || '')
          : (entry.reasoningContent || ''),
        blocks: (Array.isArray(entry.blocks) && entry.blocks.length >= (local.blocks?.length || 0))
          ? entry.blocks
          : (local.blocks || []),
        ...(entry.agentName ? { agentName: entry.agentName } : {}),
        ...(typeof entry.depth === 'number' ? { depth: entry.depth } : {}),
      }
    }
    task.subagentContents.value = merged
  }

  /**
   * 刷新待绑定的审批数据，将其附加到对应 toolCall
   *
   * 在 addOrUpdateToolCall / updateOrAddToolResult 创建/更新 toolCall 后调用，
   * 处理审批事件先于 tool 事件到达的时序场景：
   * 1. 从 pendingApprovals Map 中查找匹配的审批
   * 2. 从队列移除后调用 setApprovalToToolCall 绑定（此时 toolCallMap 中已有目标条目）
   *
   * @param {string} taskId - 研究任务 ID
   * @param {string} toolCallId - 工具调用 ID
   */
  const flushPendingApprovals = (taskId, toolCallId) => {
    if (!taskId || !toolCallId) return
    const task = tasks.value.get(taskId)
    if (!task) return
    const didBind = flushPendingApprovalsInMap(
      task.pendingApprovals.value,
      task.toolCallMap.value,
      toolCallId
    )
    if (didBind) {
      _syncToolCalls(task)
      logger.info(`[Research] pending 审批已绑定: taskId=${taskId}, toolCallId=${toolCallId}`)
    }
  }

  /**
   * 设置任务推理内容（来自 stream_reasoning WebSocket 事件）
   *
   * 后端 writeback.py 广播的 payload 结构（toCamelCase 后）：
   * { source, sourceId, messageId, sessionId, taskId, data: { content } }
   * content 位于 payload.data.content；推理中状态由 task.status 驱动
   * （ResearchTaskDetail :is-streaming="status === RUNNING/PENDING"），
   * 此处不写 duration=0，避免任务完成后仍显示"正在思考"。
   *
   * @param {string} taskId - 研究任务 ID
   * @param {Object} payload - stream_reasoning 事件 payload
   */
  const setTaskReasoning = (taskId, payload) => {
    if (!taskId || !payload) return
    const taskRef = _ensureTaskInfo(taskId)
    if (!taskRef) return
    const current = taskRef.value || { taskId }
    const data = payload.data || payload
    const reasoning = {
      content: data.content || payload.content || '',
      source: payload.source || 'deep_thinking',
      ...(typeof data.duration === 'number' && { duration: data.duration }),
    }
    const next = { ...current, taskId, reasoning }
    if (Array.isArray(data.blocks) && data.blocks.length > 0) {
      next.blocks = data.blocks
    }
    taskRef.value = next
  }

  return {
    tasks,
    addOrUpdateToolCall,
    updateOrAddToolResult,
    setApprovalToToolCall,
    updateToolCallApprovalState,     // 与 session.js 对齐：审批状态 + toolCall.status 联动更新
    getToolCalls,
    getTaskSubagentContents,
    setTaskToolCallsFromSnapshot,
    setTaskSubagentContentsFromSnapshot,
    flushPendingApprovals,
    // 子代理图层正文（Agent 图层嵌套规范 Task 1.5）
    setTaskSubagentContent,
    // 任务状态管理（统一底层：替代 DeepResearchView 本地 task ref）
    setTaskStatus,
    getTaskStatus,
    updateTaskFromEvent,
    setTaskReasoning,
  }
})
