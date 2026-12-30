<template>
  <div class="research-workspace" :class="{ 'is-embedded': embedded }">
    <!-- 独立深度研究页：复用 ResearchTaskDetail 完整卡片 -->
    <ResearchTaskDetail
      v-if="!embedded && task"
      :task="task"
      :blocks="blocks"
      :progress-message="progressMessage"
      :reasoning="null"
      :elapsed-seconds="elapsedSeconds"
      :tool-calls="toolCalls"
      :subagent-contents="subagentContents"
      :doc-analysis-file="docAnalysisFile"
      :doc-analysis-content="docAnalysisContent"
      :doc-analysis-loading="docAnalysisLoading"
      :cancel-loading="cancelLoading"
      :collapsed="collapsed"
      @toggle-collapse="toggleCollapsed"
      @back="emit('back')"
      @view-task="(t) => emit('view-task', t)"
      @open-continue-dialog="(t) => emit('open-continue-dialog', t)"
      @open-in-chat="emit('open-in-chat')"
      @load-doc-analysis="loadDocAnalysis"
      @approve="handleApprove"
      @reject="handleReject"
      @cancel="handleCancelTask"
    />

    <!-- 聊天深研消息：内嵌共享工作区（同一数据源、同一审批端点） -->
    <div v-else-if="embedded && task" class="workspace-embedded-card">
      <div class="workspace-embedded-header" @click.stop>
        <div class="workspace-status">
          <el-icon v-if="isActive" :size="16" class="is-loading"><Loading /></el-icon>
          <el-icon v-else-if="isFailed" :size="16" class="status-failed"><WarningFilled /></el-icon>
          <el-icon v-else-if="isCancelled" :size="16" class="status-cancelled"><InfoFilled /></el-icon>
          <el-icon v-else :size="16" class="status-completed"><CircleCheck /></el-icon>
          <span class="workspace-status-text">{{ statusHeadline }}</span>
          <el-tag :type="getTaskStatusTagType(task.status)" size="small" class="workspace-status-tag">
            {{ getTaskStatusText(task.status) }}
          </el-tag>
          <span v-if="isActive" class="workspace-elapsed">已用时 {{ formatDuration(elapsedSeconds) }}</span>
          <el-tag
            v-if="collapsed && pendingApprovalCount > 0"
            type="warning"
            size="small"
          >
            待审批 {{ pendingApprovalCount }}
          </el-tag>
        </div>
        <div class="workspace-header-actions">
          <el-button link type="primary" size="small" @click.stop="toggleCollapsed">
            <el-icon>
              <ArrowUp v-if="!collapsed" />
              <ArrowDown v-else />
            </el-icon>
            {{ collapsed ? '展开' : '收起' }}
          </el-button>
          <el-button
            v-if="canCancel"
            link
            type="danger"
            size="small"
            :loading="cancelLoading"
            @click.stop="handleCancelTask(task)"
          >
            取消任务
          </el-button>
          <el-button link type="primary" size="small" @click.stop="openDetail">
            查看详情
          </el-button>
        </div>
      </div>

      <div v-show="!collapsed" class="workspace-embedded-body">
      <div v-if="isActive" class="workspace-progress">
        <el-progress
          :percentage="50"
          :indeterminate="true"
          :show-text="false"
          :duration="2"
          :stroke-width="6"
          striped
        />
        <span v-if="progressMessage" class="workspace-progress-hint">{{ progressMessage }}</span>
      </div>

      <AgentContentPipeline
        class="workspace-pipeline"
        :blocks="blocks"
        :is-streaming="isActive"
        :tool-calls="mainToolCalls"
        :subagents="subagents"
        :expanded-thread-ids="expandedThreadIds"
        :approval-disabled="approvalDisabled"
        @toggle-subagent="toggleSubagent"
        @approve="handleApprove"
        @reject="handleReject"
      />

      <ResearchTaskReport
        :task="task"
        :doc-analysis-file="docAnalysisFile"
        :doc-analysis-content="docAnalysisContent"
        :doc-analysis-loading="docAnalysisLoading"
        hide-open-in-chat
        @view-task="(t) => emit('view-task', t)"
        @open-continue-dialog="() => emit('continue-research', taskId)"
        @load-doc-analysis="loadDocAnalysis"
      />
      </div>
    </div>

    <div v-else class="workspace-loading">
      <el-icon class="is-loading"><Loading /></el-icon>
      <span>正在加载研究任务...</span>
    </div>
  </div>
</template>

<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Loading, WarningFilled, InfoFilled, CircleCheck, ArrowDown, ArrowUp } from '@element-plus/icons-vue'
import AgentContentPipeline from '@/components/common/AgentContentPipeline.vue'
import ResearchTaskDetail from './ResearchTaskDetail.vue'
import ResearchTaskReport from './ResearchTaskReport.vue'
import { deepResearchAPI } from '@/api/research'
import { filterMainToolCalls } from '@/utils/inlineContent'
import { buildSubagentsFromMessage } from '@/utils/subagentAggregation'
import { useSubagents, subagentsMetaMap } from '@/composables/useSubagents'
import { useSubagentExpansion } from '@/composables/useSubagentExpansion'
import { useDeepResearchKnowledge } from '@/composables/useDeepResearchKnowledge'
import { useRealtimeSync } from '@/composables/useRealtimeSync'
import { useSyncStore } from '@/stores/sync'
import { useResearchStore } from '@/stores/research'
import { useApprovalStore } from '@/stores/approval'
import { useApiTask } from '@/composables/useApiTask'
import { confirmAction } from '@/utils/dialog'
import { getInterruptId } from '@/utils/messageOperations'
import { logger } from '@/utils/logger'
import { formatDuration } from '@/utils/format'
import { getTaskStatusText, getTaskStatusTagType } from '@/utils/researchTaskStatus'
import { isApprovalDisabled } from '@/utils/approvalGate'
import { ResearchTaskStatus } from '@/types'

/**
 * 深度研究共享任务工作区
 *
 * 深度研究为独立任务域，本组件是研究任务在「独立深度研究页」与「聊天深度研究消息」
 * 两个入口共用的唯一渲染与交互载体：
 * - 数据源唯一：researchStore（taskInfo / toolCalls / subagentContents），由本组件
 *   负责初始 hydration（getStatus 快照）与 task:{taskId} 频道订阅；
 * - 审批交互唯一：直接调用统一审批端点并只更新 researchStore（不再写 sessionStore）；
 * - 过程渲染复用 AgentContentPipeline，报告/文件复用 ResearchTaskReport。
 */
const props = defineProps({
  /** 研究任务 ID（唯一标识） */
  taskId: {
    type: String,
    required: true,
  },
  /** 是否嵌入聊天消息内渲染（紧凑布局） */
  embedded: {
    type: Boolean,
    default: false,
  },
})

const emit = defineEmits([
  'back',
  'view-task',
  'open-continue-dialog',
  'open-in-chat',
  'continue-research',
])

const router = useRouter()
const researchStore = useResearchStore()
const approvalStore = useApprovalStore()
const realtime = useRealtimeSync()
const syncStore = useSyncStore()
const { fetchSubagents } = useSubagents()

const task = computed(() => {
  const current = researchStore.getTaskStatus(props.taskId)
  if (current && !current.taskId) return { ...current, taskId: props.taskId }
  return current
})

// ==================== 收起/展开（按任务记忆，刷新保持） ====================
const COLLAPSE_STORAGE_KEY = 'research-workspace-collapsed'
const readCollapsedMap = () => {
  try {
    const raw = localStorage.getItem(COLLAPSE_STORAGE_KEY)
    const parsed = raw ? JSON.parse(raw) : {}
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}
const collapsed = ref(false)
const applyCollapsedState = (taskId) => {
  collapsed.value = !!(taskId && readCollapsedMap()[taskId])
}
const toggleCollapsed = () => {
  collapsed.value = !collapsed.value
  const taskId = props.taskId
  if (!taskId) return
  try {
    const map = readCollapsedMap()
    if (collapsed.value) map[taskId] = true
    else delete map[taskId]
    localStorage.setItem(COLLAPSE_STORAGE_KEY, JSON.stringify(map))
  } catch {
    // localStorage 不可用时仅保留内存态
  }
}

const ACTIVE_STATUSES = [
  ResearchTaskStatus.PENDING,
  ResearchTaskStatus.RUNNING,
  ResearchTaskStatus.AWAITING_APPROVAL,
]
const isActive = computed(() => ACTIVE_STATUSES.includes(task.value?.status))
const isFailed = computed(() => task.value?.status === ResearchTaskStatus.FAILED)
const isCancelled = computed(() => task.value?.status === ResearchTaskStatus.CANCELLED)
const canCancel = computed(() => isActive.value)
const statusHeadline = computed(() => {
  if (isActive.value) return '正在进行深度研究'
  if (isFailed.value) return '深度研究失败'
  if (isCancelled.value) return '深度研究已取消'
  return '深度研究已完成'
})
const progressMessage = computed(() => {
  const t = task.value
  if (!t) return ''
  if (t.status === ResearchTaskStatus.PENDING) return '研究任务已创建，等待执行...'
  if (t.status === ResearchTaskStatus.AWAITING_APPROVAL) return '等待工具审批...'
  if (t.status === ResearchTaskStatus.RUNNING) {
    return t.currentStep === 'waiting_subagent' ? '等待子代理执行...' : '研究进行中...'
  }
  return ''
})

// ==================== 任务数据（唯一权威：researchStore） ====================
const toolCalls = computed(() => researchStore.getToolCalls(props.taskId))
const blocks = computed(() => (Array.isArray(task.value?.blocks) ? task.value.blocks : []))
const subagentContents = computed(() => researchStore.getTaskSubagentContents(props.taskId))
const mainToolCalls = computed(() => filterMainToolCalls(toolCalls.value))
const pendingApprovalCount = computed(() =>
  toolCalls.value.filter((tc) => tc?.approval?.state === 'pending').length
)

// 子代理元数据：从任务根 BFS 收集全部后代（含嵌套），与 ResearchTaskDetail 一致
const subagentMetaList = computed(() => {
  const taskId = props.taskId
  if (!taskId) return []
  const all = Object.values(subagentsMetaMap.value)
  const result = []
  const queue = [taskId]
  const visited = new Set([taskId])
  while (queue.length) {
    const pid = queue.shift()
    for (const sa of all) {
      if (sa && sa.parentThreadId === pid && !visited.has(sa.threadId)) {
        visited.add(sa.threadId)
        result.push(sa)
        queue.push(sa.threadId)
      }
    }
  }
  return result
})

const subagents = computed(() =>
  buildSubagentsFromMessage(
    { toolCalls: toolCalls.value, subagentContents: subagentContents.value },
    subagentMetaList.value
  )
)

const { expandedThreadIds, toggleSubagent } = useSubagentExpansion(subagents)

const approvalDisabled = computed(() =>
  isApprovalDisabled({
    isFinalized:
      task.value?.status === ResearchTaskStatus.COMPLETED ||
      task.value?.status === ResearchTaskStatus.FAILED ||
      task.value?.status === ResearchTaskStatus.CANCELLED,
  })
)

// ==================== 文档分析（报告区复用） ====================
const {
  docAnalysisContent,
  docAnalysisFile,
  docAnalysisLoading,
  loadDocAnalysis,
  checkDocAnalysisFile,
  autoLoadDocAnalysis,
} = useDeepResearchKnowledge({ task })

// ==================== 用时计时 ====================
const elapsedSeconds = ref(0)
let elapsedTimer = null
const startElapsedTimer = () => {
  stopElapsedTimer()
  elapsedSeconds.value = 0
  elapsedTimer = setInterval(() => { elapsedSeconds.value++ }, 1000)
}
const stopElapsedTimer = () => {
  if (elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
}
watch(isActive, (active) => {
  if (active) startElapsedTimer()
  else stopElapsedTimer()
}, { immediate: true })
watch(
  () => task.value?.status,
  (status) => {
    if (status === ResearchTaskStatus.COMPLETED) autoLoadDocAnalysis()
  }
)

// ==================== 初始 hydration + task 频道订阅 ====================
const hydrateTask = async (taskId) => {
  if (!taskId) return
  try {
    const resp = await deepResearchAPI.getStatus(taskId)
    const data = resp?.data?.data || resp?.data
    if (!data || data.taskId !== taskId) return
    researchStore.setTaskStatus(taskId, data)
    researchStore.setTaskToolCallsFromSnapshot(taskId, Array.isArray(data.toolCalls) ? data.toolCalls : [])
    researchStore.setTaskSubagentContentsFromSnapshot(taskId, data.subagentContents || {})
    fetchSubagents(taskId)
    if (data.status === ResearchTaskStatus.COMPLETED) {
      await autoLoadDocAnalysis()
    }
  } catch (e) {
    logger.warn(`[ResearchWorkspace] 加载任务失败: task=${taskId}`, e)
  }
}

let unsubscribeTask = null
const resubscribeTask = (taskId) => {
  if (unsubscribeTask) {
    unsubscribeTask()
    unsubscribeTask = null
  }
  if (!taskId) return
  unsubscribeTask = realtime.subscribeTask(taskId, syncStore.handleRealtimeEvent, { replayFromSeq: 0 })
}

watch(
  () => props.taskId,
  (taskId, oldTaskId) => {
    if (oldTaskId) checkDocAnalysisFile()
    applyCollapsedState(taskId)
    resubscribeTask(taskId)
    hydrateTask(taskId)
  },
  { immediate: true }
)

onUnmounted(() => {
  if (unsubscribeTask) unsubscribeTask()
  stopElapsedTimer()
})

// ==================== 审批交互（唯一入口：统一审批端点 → researchStore） ====================
const APPROVAL_EXECUTED = 'approval-executed'
const {
  run: runExecuteApproval,
  error: approvalError,
} = useApiTask(
  async ({ approval, approved, userInput }) => {
    await approvalStore.executeApproval(approval, approved, userInput, { taskId: props.taskId })
    return APPROVAL_EXECUTED
  },
  { loading: false, showErrorToast: false }
)

const handleApprove = async (toolCallData) => {
  const approval = toolCallData?.approval || toolCallData
  const interruptId = getInterruptId(approval) || toolCallData?.id
  if (!interruptId) return
  const entry = approvalStore.pendingApprovals.get(interruptId)
  if (entry?.approvalData?.state === 'processing') return
  const result = await runExecuteApproval({
    approval,
    approved: true,
    userInput: toolCallData?._userInput,
  })
  if (result === APPROVAL_EXECUTED) {
    ElMessage.success('已确认操作')
  } else if (approvalError.value) {
    researchStore.updateToolCallApprovalState(props.taskId, interruptId, 'pending')
    ElMessage.error('确认操作失败')
  }
}

const handleReject = async (toolCallData) => {
  const approval = toolCallData?.approval || toolCallData
  const interruptId = getInterruptId(approval) || toolCallData?.id
  if (!interruptId) return
  const entry = approvalStore.pendingApprovals.get(interruptId)
  if (entry?.approvalData?.state === 'processing') return
  const result = await runExecuteApproval({
    approval,
    approved: false,
  })
  if (result === APPROVAL_EXECUTED) {
    ElMessage.info('已拒绝操作')
  } else if (approvalError.value) {
    researchStore.updateToolCallApprovalState(props.taskId, interruptId, 'pending')
    ElMessage.error('拒绝操作失败')
  }
}

// ==================== 取消任务 ====================
const {
  run: runCancelTask,
  loading: cancelLoading,
} = useApiTask(
  async (taskId) => {
    await deepResearchAPI.cancelTask(taskId)
    return taskId
  },
  {
    showErrorToast: false,
    onSuccess: () => {
      ElMessage.success('取消请求已发送，任务即将终止')
    },
    onError: (error) => {
      const detail = error?.response?.data?.data || error?.response?.data?.message
      ElMessage.error(detail || '取消研究任务失败，请稍后重试')
    },
  }
)

const handleCancelTask = async (taskData) => {
  const taskId = taskData?.taskId || props.taskId
  if (!taskId) return
  try {
    await confirmAction(
      `确定要取消研究任务"${taskId}"吗？已产出的部分成果将保留，任务不可恢复继续执行。`,
      { confirmButtonText: '取消任务', type: 'warning' }
    )
  } catch {
    return
  }
  await runCancelTask(taskId)
}

const openDetail = () => {
  router.push({ path: '/deep-research', query: { task_id: props.taskId } })
}
</script>

<style scoped>
.workspace-embedded-card {
  margin: 8px 0 4px;
  padding: 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
}

.workspace-embedded-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.workspace-status {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.workspace-status-text {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.workspace-status-tag {
  margin-left: 2px;
}

.workspace-elapsed {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.status-failed {
  color: var(--el-color-danger);
}

.status-cancelled {
  color: var(--el-text-color-secondary);
}

.status-completed {
  color: var(--el-color-success);
}

.workspace-header-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.workspace-progress {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.workspace-progress-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.workspace-pipeline {
  margin-top: 10px;
}

.workspace-loading {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
</style>
