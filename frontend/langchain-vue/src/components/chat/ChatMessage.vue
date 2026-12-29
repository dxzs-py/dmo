<script setup>
import { computed, ref, watch } from 'vue'
import { User, ChatDotRound, Refresh, CopyDocument, Check, InfoFilled, Search, Loading, Delete, WarningFilled } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useRouter } from 'vue-router'
import MarkdownRenderer from '../common/MarkdownRenderer.vue'
import Sources from './Sources.vue'
import Plan from './Plan.vue'
import AgentContentPipeline from '../common/AgentContentPipeline.vue'
import { ResearchTaskStatus, StreamState } from '../../types'
import AiTask from '../ai-elements/AiTask.vue'
import AiImage from '../ai-elements/AiImage.vue'
import AiControls from '../ai-elements/AiControls.vue'
import { useSessionStore } from '../../stores/session'
import { useChatStore } from '../../stores/chat'
import { logger } from '../../utils/logger'
import { formatFileSize, getFileIcon, formatTokenCount } from '../../utils/format'
import { isApprovalDisabled } from '../../utils/approvalGate'
import { buildSubagentsFromMessage } from '../../utils/subagentAggregation'
import { filterMainToolCalls } from '../../utils/inlineContent'
import { resolveAttachmentProcessingText } from '../../utils/attachmentProcessing'
import { copyToClipboard } from '../../utils/dom'
import { useSubagents } from '../../composables/useSubagents'
import { useSubagentExpansion } from '../../composables/useSubagentExpansion'

const props = defineProps({
  message: {
    type: Object,
    required: true,
    validator: (value) => {
      if (!value || typeof value !== 'object') return false
      const validRoles = ['user', 'assistant', 'system']
      if (!validRoles.includes(value.role)) {
        logger.warn(`ChatMessage: invalid role "${value.role}"`)
        return false
      }
      return true
    }
  },
  index: {
    type: Number,
    required: true,
    validator: (value) => value >= 0
  },
  isLast: {
    type: Boolean,
    default: false
  },
  isLoading: {
    type: Boolean,
    default: false
  },
  isStreaming: {
    type: Boolean,
    default: false
  },
  isSelected: {
    type: Boolean,
    default: false
  },
  showDebug: {
    type: Boolean,
    default: false
  }
})

const emit = defineEmits({
  regenerate: (index) => typeof index === 'number' && index >= 0,
  click: (message) => message && typeof message === 'object',
  approve: (payload) => payload && typeof payload === 'object',
  reject: (payload) => payload && typeof payload === 'object',
  delete: (payload) => payload && typeof payload.messageId !== 'undefined',
  'continue-research': (taskId) => typeof taskId === 'string' && taskId.length > 0,
})

const copied = ref(false)
const approvalInputValues = ref({})  // Map<toolCallId, inputValue> 每个工具调用独立的输入值
const sessionStore = useSessionStore()
const chatStore = useChatStore()
const router = useRouter()

// 收集所有工具调用级的审批数据
// ===== 子代理渲染（spec D10：摘要卡片 + 独立展开，替代 AgentLayerCard 递归）=====

const { getSubagentsByMessage, fetchSubagents } = useSubagents()

// 主 agent 工具调用（subagentThreadId 为空），保留正文内联工具切段能力。
// 过滤 + 排序统一走 filterMainToolCalls（spec：与 ResearchTaskDetail 收敛一致）
const mainToolCalls = computed(() => filterMainToolCalls(props.message.toolCalls))

// 后台命令任务卡片列表（shell_exec run_in_background，状态由事件/刷新持久化恢复）
const backgroundTaskList = computed(() => Object.values(props.message.backgroundTasks || {}))

function backgroundStatusLabel(status) {
  const labels = {
    running: '执行中',
    completed: '已完成',
    failed: '失败',
    cancelled: '已取消',
    timed_out: '已超时',
  }
  return labels[status] || status || '未知'
}

function backgroundTaskLabel(task) {
  if (!task || task.toolName === 'shell_exec') return '后台命令'
  return `后台工具 ${task.toolName || ''}`.trim()
}

// 该消息关联的子代理元数据（按 assistantMessageId 匹配，后端 GET 接口）
const subagentMetaList = computed(() => {
  const msgId = props.message.backendId || props.message.id
  return getSubagentsByMessage(msgId)
})

// 子代理聚合视图（SubAgentCard 数据源）
const subagents = computed(() =>
  buildSubagentsFromMessage(props.message, subagentMetaList.value)
)

// 展开状态 + 待审批自动展开（spec unify-agent-research-display-architecture：与
// ResearchTaskDetail 共用 useSubagentExpansion，不再本地重复实现）
const { expandedThreadIds, toggleSubagent } = useSubagentExpansion(subagents)

// 检测 spawn_sub_agent 工具调用，触发子代理元数据拉取（异步增量，后续事件再刷新）
const hasSpawnTool = computed(() => {
  const tcs = Array.isArray(props.message.toolCalls) ? props.message.toolCalls : []
  return tcs.some(tc => tc.name === 'spawn_sub_agent')
})

watch(hasSpawnTool, (has) => {
  if (!has) return
  // 父线程 id 与后端子代理 parent_thread_id 权威一致：
  // - 深研模式（聊天内触发）：子代理挂在 research task 下 → researchTaskId
  // - 代理模式（chat/learning）：子代理挂在会话下 → currentSessionId
  const parentThreadId = props.message.researchTaskId || sessionStore.currentSessionId
  if (parentThreadId) {
    fetchSubagents(parentThreadId)
  }
}, { immediate: true })

// 子代理内部工具审批：与主 agent 完全一致（handleToolCallApprove/Reject →
// approvalStore 统一审批端点，gateway 按 extra.subagent_thread_id 路由到子代理恢复）。

// 审批控件交互约束（Task 6.4）：仅「活跃版本 + 未固化 + 末尾轮次」可交互
// 已固化消息 / 历史非末尾轮次消息上的审批按钮置灰（跨浏览器一致）
const approvalDisabled = computed(() =>
  isApprovalDisabled({ isFinalized: props.message.isFinalized, isLast: props.isLast })
)

// ToolCall 级审批确认：从 ToolCallCard 冒泡上来
function handleToolCallApprove(toolCall) {
  const approval = toolCall?.approval
  if (!approval) return
  // ToolCallCard 在 confirm_with_input 模式下会附加 _userInput 字段
  const userInput = toolCall._userInput
  if (userInput !== undefined) {
    emit('approve', { message: props.message, approval, userInput: userInput })
  } else if (approval.action === 'confirm_with_input') {
    emit('approve', { message: props.message, approval, userInput: approvalInputValues.value[toolCall.id] || '' })
  } else {
    emit('approve', { message: props.message, approval })
  }
}

// ToolCall 级审批拒绝：从 ToolCallCard 冒泡上来
function handleToolCallReject(toolCall) {
  const approval = toolCall?.approval
  if (!approval) return
  emit('reject', { message: props.message, approval })
}

const attachmentProcessing = computed(() => chatStore.attachmentProcessing)
const showAttachmentProcessing = computed(() => {
  if (props.message.role !== 'assistant' || !props.isLast) return false
  if (!attachmentProcessing.value) return false
  if (attachmentProcessing.value.stage === 'complete') return false
  if (!props.message.content || props.message.content.trim() === '') return true
  return false
})
// 文案派生：Agent 首调 attachment_search 懒建检索索引是真实耗时窗口
// （后端 _ensure_index 同步阻塞），该阶段经既有 tool_call_* 事件天然可见，
// 从 message.toolCalls 派生索引文案，无需后端新增进度事件；
// 其余阶段回退 attachmentProcessing.message（preparing）或通用兜底。
const attachmentProcessingText = computed(() =>
  resolveAttachmentProcessingText(mainToolCalls.value, attachmentProcessing.value?.message),
)
const showDeepResearchCard = computed(() => {
  return props.message.role === 'assistant' && !!props.message.researchTaskId && !props.message.researchTaskDeleted
})

function navigateToDeepResearch() {
  const taskId = props.message.researchTaskId
  if (taskId) {
    router.push({ path: '/deep-research', query: { task_id: taskId } })
  } else {
    router.push({ path: '/deep-research' })
  }
}

const hasMetadata = computed(() => {
  const m = props.message
  return (
    (m.sources && m.sources.length > 0) ||
    (m.toolCalls && m.toolCalls.length > 0) ||
    (m.reasoning && m.reasoning.content) ||
    (m.plan && typeof m.plan === 'object' && Object.keys(m.plan).length > 0)
  )
})

const sourceCount = computed(() => props.message.sources?.length || 0)

// 本轮 Token 用量（F1 消息级可见性）。数据源实测：
// - 权威：message.tokenCount（后端每轮终态写入 ChatMessage.token_count=本轮用量，
//   经会话接口序列化 + toCamelCase 映射，sessionTransformers transformBackendMessageToFrontend）
// - 兜底：message.context.usedTokens（流式结束 stream_context 事件的本轮用量，
//   全量同步前即可用）；两者同为"本轮"口径，tokenCount 优先防双计
// 无数据（user 消息 / 旧数据 / 流式中尚未结束）时为 0，footer 不显示
const messageTokenTotal = computed(() => {
  if (props.message.role !== 'assistant') return 0
  const count = Number(props.message.tokenCount)
  if (Number.isFinite(count) && count > 0) return count
  const contextUsed = Number(props.message.context?.usedTokens)
  if (Number.isFinite(contextUsed) && contextUsed > 0) return contextUsed
  return 0
})

const showTokenUsage = computed(() => messageTokenTotal.value > 0)

const formattedTime = computed(() => {
  if (!props.message.timestamp) return ''
  const date = new Date(props.message.timestamp)
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
})

const attachments = computed(() => {
  if (props.message.attachments && props.message.attachments.length > 0) {
    return props.message.attachments.map(att => ({
      ...att,
      name: att.name || att.originalName,
      size: att.size || att.fileSize,
      fileType: att.fileType,
    }))
  }
  return []
})

const researchContext = computed(() => {
  return props.message.researchContext || null
})

async function handleCopy() {
  const ok = await copyToClipboard(props.message.content || '')
  if (ok) {
    copied.value = true
    ElMessage.success('已复制到剪贴板')
    setTimeout(() => { copied.value = false }, 2000)
  } else {
    ElMessage.error('复制失败')
  }
}

function handleRegenerate() {
  emit('regenerate', props.index)
}

// 重新生成仅限末轮 AI 回复：历史轮次禁止，规避修改历史导致后续上下文错乱；
// 版本已固化后禁止（固化由发送新消息/超时触发，固化后主消息已参与上下文）；
// 消息自身流式/审批挂起中禁止（跨浏览器一致：非触发浏览器 isLoading 为 false，
// 必须检查消息级 isStreaming 才能拦截流式与审批挂起中的重新生成）
const canRegenerate = computed(() => {
  if (props.message.role !== 'assistant') return false
  if (!props.isLast) return false
  if (props.isLoading) return false
  if (props.message.isStreaming) return false
  if (props.message.isFinalized) return false
  return true
})

const hasResearchTask = computed(() => !!props.message.researchTaskId && !props.message.researchTaskDeleted)

const _isResearchRunning = computed(() => {
  if (!hasResearchTask.value) return false
  // 后端 ResearchTask 权威状态优先（P7 根因修复）
  const researchStatus = props.message.researchTaskStatus
  if (researchStatus) {
    return researchStatus === ResearchTaskStatus.PENDING || researchStatus === ResearchTaskStatus.RUNNING || researchStatus === ResearchTaskStatus.AWAITING_APPROVAL
  }
  // 权威状态缺失（P12 根因修复）：
  // 深度研究触发后聊天流式连接立即结束（信令 + FastAPI 异步执行架构），后端通过
  // stream_interrupted 明确通知"任务未完成"，但 researchTaskStatus 尚未注入
  // （需 research_task_id 写库后才能查询）。此时仅 INTERRUPTED 或流式中的
  // 消息视为"研究进行中"。已完成/历史消息不误显，避免代理模式下旧深度研究
  // 消息（有 researchTaskId 但已完成）显示"研究进行中"。
  if (props.message.streamState === StreamState.INTERRUPTED) return true
  if (props.isStreaming && props.isLast) return true
  return false
})

// 深研任务失败态（与状态单源 ResearchTaskStatus 对齐）：FAILED 不属于运行态，
// 也不应落入"已完成"绿色卡分支（状态误导），单独走失败/终止分支。
// 取消态（深研取消→聊天侧同步修复）：CANCELLED 同为终态，单独分支显示"深度研究
// 已取消"——此前 CANCELLED 缺分支处理，刷新后落入"已完成"绿色卡（用户实测症状）。
const _isResearchFailed = computed(() => {
  if (!hasResearchTask.value) return false
  return props.message.researchTaskStatus === ResearchTaskStatus.FAILED
})

const _isResearchCancelled = computed(() => {
  if (!hasResearchTask.value) return false
  return props.message.researchTaskStatus === ResearchTaskStatus.CANCELLED
})

const showContinueResearch = computed(() => {
  if (props.message.role !== 'assistant' || !hasResearchTask.value) return false
  const researchStatus = props.message.researchTaskStatus
  if (researchStatus) {
    // 权威状态：仅已完成才显示"继续研究"
    return researchStatus === ResearchTaskStatus.COMPLETED && !props.isStreaming
  }
  // 权威状态缺失（P12 根因修复）：无完成证据时不显示"继续研究"，
  // 避免触发浏览器 SSE 结束后误显"继续研究"按钮
  return false
})

/**
 * AiReasoning 的流式状态判定（跨浏览器统一）。
 *
 * 触发浏览器通过 SSE 活跃（组件级 isStreaming && isLast）感知，
 * 非触发浏览器通过 WebSocket stream_event 设置的消息自身状态感知
 * （streamState=STREAMING / message.isStreaming=true）。
 * 深度研究模式的推理进行中由 stream_reasoning 事件写入 reasoning.duration=0 感知。
 * 完成后 duration>0 / streamState=COMPLETED，两个浏览器均转为对勾 + 用时。
 */
const isReasoningStreaming = computed(() => {
  if (props.isStreaming && props.isLast) return true
  if (props.message.isStreaming) return true
  if (props.message.streamState === StreamState.STREAMING) return true
  // duration=0 表示推理进行中（stream_reasoning 事件语义）：仅当消息仍处于活跃
  // 进行态（深度研究进行中 / 审批挂起 INTERRUPTED）时才视为流式。
  // 已完成/刷新加载的历史消息（reasoning.duration=0 因后端持久化进行中状态
  // 遗留）不再因 duration 误判而永久"正在思考"闪烁（根因修复：DB 实测
  // reasoning.duration=0，刷新后 isReasoningStreaming 恒 true）。
  if (props.message.reasoning?.duration === 0) {
    return _isResearchRunning.value || props.message.streamState === StreamState.INTERRUPTED
  }
  return false
})

function handleContinueResearch() {
  if (props.message.researchTaskId) {
    emit('continue-research', props.message.researchTaskId)
  }
}

async function handleDelete() {
  let confirmMsg = '确定删除这条消息吗？'
  if (hasResearchTask.value) {
    confirmMsg += '该消息关联了深度研究任务，删除后研究任务仍可在深度研究模块查看。'
  }
  try {
    await ElMessageBox.confirm(confirmMsg, '删除确认', {
      confirmButtonText: '删除',
      cancelButtonText: '取消',
      type: 'warning',
    })
    emit('delete', { messageId: props.message.id, researchTaskId: props.message.researchTaskId })
  } catch { /* 用户取消删除，静默忽略 */ }
}

function handleBranchChange(versionIndex) {
  sessionStore.switchMessageVersion(sessionStore.currentSessionId, props.index, versionIndex)
}
</script>

<template>
  <div
    :class="[
      'message',
      message.role,
      {
        'is-selected': isSelected,
        'has-metadata': hasMetadata && message.role === 'assistant',
        'is-streaming': (isStreaming && isLast || message.isStreaming) && message.role === 'assistant'
      }
    ]"
  >
    <div class="message-avatar">
      <el-icon v-if="message.role === 'user'" :size="18"><User /></el-icon>
      <el-icon v-else :size="18"><ChatDotRound /></el-icon>
    </div>
    <div class="message-content">
      <div class="message-header">
        <div class="message-role-row">
          <span class="message-role">
            {{ message.role === 'user' ? '用户' : message.role === 'system' ? '系统通知' : 'AI助手' }}
          </span>
          <span v-if="formattedTime" class="message-time">{{ formattedTime }}</span>
        </div>
        <div v-if="message.role === 'assistant' && !isLoading" class="message-actions">
          <el-tooltip content="复制" placement="top" :show-after="500">
            <el-button
              link
              size="small"
              :icon="copied ? Check : CopyDocument"
              :class="{ 'copy-success': copied }"
              @click.stop="handleCopy"
            />
          </el-tooltip>
          <el-tooltip v-if="canRegenerate" content="重新生成" placement="top" :show-after="500">
            <el-button
              link
              size="small"
              :icon="Refresh"
              @click.stop="handleRegenerate"
            />
          </el-tooltip>
          <el-tooltip v-if="hasMetadata" content="查看详情" placement="top" :show-after="500">
            <el-button
              link
              size="small"
              :icon="InfoFilled"
              :class="{ 'is-active': isSelected }"
              @click.stop="emit('click', message)"
            />
          </el-tooltip>
          <el-tooltip content="删除" placement="top" :show-after="500">
            <el-button
              link
              size="small"
              :icon="Delete"
              class="delete-btn"
              @click.stop="handleDelete"
            />
          </el-tooltip>
        </div>
        <div v-if="message.role === 'user'" class="message-actions">
          <el-tooltip content="删除" placement="top" :show-after="500">
            <el-button
              link
              size="small"
              :icon="Delete"
              class="delete-btn"
              @click.stop="handleDelete"
            />
          </el-tooltip>
        </div>
      </div>

      <div v-if="message.role !== 'user' && researchContext" class="attachment-list">
        <div class="attachment-item research-attachment-item">
          <span class="attachment-icon">🔬</span>
          <div class="attachment-info">
            <div class="attachment-name-row">
              <span class="attachment-name">深度研究</span>
              <el-icon class="attachment-status status-success" :size="14"><Check /></el-icon>
            </div>
            <span v-if="researchContext.query" class="attachment-size research-query">{{ researchContext.query }}</span>
          </div>
        </div>
      </div>

      <div v-if="attachments.length > 0" class="attachment-list">
        <div v-for="(att, idx) in attachments" :key="idx" class="attachment-item">
          <span class="attachment-icon">{{ getFileIcon(att.fileType) }}</span>
          <div class="attachment-info">
            <div class="attachment-name-row">
              <span class="attachment-name">{{ att.name }}</span>
            </div>
            <span v-if="att.size" class="attachment-size">{{ formatFileSize(att.size) }}</span>
          </div>
        </div>
      </div>

      <div v-if="message.role === 'user'" class="message-text user-text">
        <MarkdownRenderer :content="message.content" />
      </div>
      <div v-else-if="message.role === 'system'" class="message-text system-notice">
        <MarkdownRenderer :content="message.content" />
      </div>
      <div v-else class="message-text assistant-text">
        <div v-if="showAttachmentProcessing" class="attachment-processing-bar">
          <el-icon class="is-loading" :size="14"><Loading /></el-icon>
          <span class="attachment-processing-text">{{ attachmentProcessingText }}</span>
        </div>
        <!-- 统一渲染管线：推理区 → 正文内联工具切段（ToolCallCard + spawn 后
             SubAgentCard）→ orphans 子代理卡（spec unify-agent-research-display-architecture） -->
        <AgentContentPipeline
          :content="message.content"
          :reasoning-content="message.reasoning?.content"
          :reasoning-duration="message.reasoning?.duration"
          :is-streaming="isReasoningStreaming"
          :tool-calls="mainToolCalls"
          :citations="message.sources || []"
          :subagents="subagents"
          :expanded-thread-ids="expandedThreadIds"
          :approval-disabled="approvalDisabled"
          @toggle-subagent="toggleSubagent"
          @approve="handleToolCallApprove"
          @reject="handleToolCallReject"
        />

        <!-- 后台命令任务卡片（shell_exec run_in_background） -->
        <div v-if="backgroundTaskList.length > 0" class="background-tasks">
          <div
            v-for="task in backgroundTaskList"
            :key="task.taskId"
            class="background-task-card"
            :class="`status-${task.status}`"
          >
            <div class="background-task-head">
              <span class="background-task-title">
                {{ backgroundTaskLabel(task) }}<template v-if="task.title">：{{ task.title }}</template>
              </span>
              <span class="background-task-status">{{ backgroundStatusLabel(task.status) }}</span>
            </div>
            <div class="background-task-meta">
              task_id: {{ task.taskId }}
              <span v-if="task.exitCode !== null && task.exitCode !== undefined"> · 退出码: {{ task.exitCode }}</span>
            </div>
            <pre v-if="task.outputPreview" class="background-task-output">{{ task.outputPreview }}</pre>
            <div v-else-if="task.error" class="background-task-error">{{ task.error }}</div>
          </div>
        </div>

        <!-- 多版本切换器（仅多版本消息显示） -->
        <div
          v-if="message.versions && message.versions.length > 1"
          class="message-branch-selector"
        >
          <span class="branch-label">版本</span>
          <button
            v-for="vIdx in message.versions.length"
            :key="vIdx"
            :class="['branch-btn', { active: (vIdx - 1) === (message.currentVersion || 0) }]"
            @click="handleBranchChange(vIdx - 1)"
          >
            {{ vIdx }}
          </button>
        </div>
      </div>

      <!-- 本轮 Token 用量徽标（F1）：常态弱化展示，hover 显示精确值 -->
      <div
        v-if="showTokenUsage"
        class="message-token-usage"
        :title="`本轮消耗 ${messageTokenTotal} tokens`"
      >
        <span>本轮 {{ formatTokenCount(messageTokenTotal) }} tokens</span>
      </div>

      <div v-if="message.images && message.images.length > 0" class="message-images">
        <AiImage
          v-for="(img, imgIdx) in message.images"
          :key="imgIdx"
          :base64="img.base64 || img.data"
          :uint8-array="img.uint8Array"
          :media-type="img.mediaType || 'image/png'"
          :alt="img.alt || `AI生成图片 ${imgIdx + 1}`"
          class="message-ai-image"
        />
      </div>

      <div
        v-if="message.role === 'assistant' && sourceCount > 0"
        class="source-badges"
        @click.stop="emit('click', message)"
      >
        <div class="source-badge">
          <el-icon :size="12"><InfoFilled /></el-icon>
          <span>引用了 {{ sourceCount }} 个来源</span>
        </div>
      </div>

      <Sources
        v-if="message.role !== 'user' && message.sources && message.sources.length > 0"
        :sources="message.sources"
        :is-streaming="isStreaming && isLast"
      />

      <Plan
        v-if="message.role !== 'user' && message.plan && typeof message.plan === 'object' && Object.keys(message.plan).length > 0"
        :title="message.plan.title"
        :description="message.plan.description"
        :steps="message.plan.steps"
        :is-streaming="isStreaming && isLast"
      />

      <!-- 深度研究进度卡片 -->
      <div
        v-if="showDeepResearchCard"
        class="deep-research-card"
        :class="{
          'research-running': _isResearchRunning,
          'research-failed': _isResearchFailed,
          'research-cancelled': _isResearchCancelled,
          'research-completed': !_isResearchRunning && !_isResearchFailed && !_isResearchCancelled
        }"
        :style="{
          background: _isResearchRunning
            ? 'linear-gradient(135deg, var(--el-color-primary-light-9) 0%, var(--el-color-primary-light-7) 100%)'
            : _isResearchFailed
              ? 'linear-gradient(135deg, #fef2f2 0%, #fee2e2 100%)'
              : _isResearchCancelled
                ? 'linear-gradient(135deg, #f8fafc 0%, #f1f5f9 100%)'
                : 'linear-gradient(135deg, #f0fdf4 0%, #dcfce7 100%)'
        }"
        @click.stop="navigateToDeepResearch"
      >
        <div class="deep-research-card-icon">
          <el-icon v-if="_isResearchRunning" :size="20" class="is-loading"><Loading /></el-icon>
          <el-icon v-else-if="_isResearchFailed" :size="20"><WarningFilled /></el-icon>
          <el-icon v-else-if="_isResearchCancelled" :size="20"><InfoFilled /></el-icon>
          <el-icon v-else :size="20"><Search /></el-icon>
        </div>
        <div class="deep-research-card-content">
          <div class="deep-research-card-title">
            {{ _isResearchRunning ? '正在进行深度研究' : _isResearchFailed ? '深度研究失败' : _isResearchCancelled ? '深度研究已取消' : '深度研究已完成' }}
          </div>
          <div class="deep-research-card-desc">
            {{ _isResearchRunning ? '点击查看实时进度' : _isResearchFailed ? '点击查看失败详情' : _isResearchCancelled ? '点击查看任务详情' : '点击查看详细报告和文件' }}
          </div>
        </div>
        <el-button
          class="deep-research-card-jump"
          size="small"
          type="primary"
          text
          @click.stop="router.push({ name: 'deep-research', query: { task_id: message.researchTaskId } })"
        >
          查看详情
        </el-button>
      </div>

      <!-- 继续研究按钮 -->
      <div v-if="showContinueResearch" class="continue-research-btn" @click.stop="handleContinueResearch">
        <el-icon :size="14"><Search /></el-icon>
        <span>继续研究</span>
      </div>

      <div v-if="message.role !== 'user' && message.tasks && message.tasks.length > 0" class="message-tasks">
        <AiTask
          v-for="(task, idx) in message.tasks"
          :key="idx"
          :task="task"
          @click="emit('click', message)"
        />
      </div>

      <div v-if="showDebug && message.role === 'assistant'" class="debug-panel">
        <div class="debug-panel-header">
          <span class="debug-panel-title">🐛 调试信息</span>
        </div>
        <div class="debug-panel-body">
          <div class="debug-field">
            <span class="debug-label">消息 ID:</span>
            <span class="debug-value">{{ message.id || 'N/A' }}</span>
          </div>
          <div class="debug-field">
            <span class="debug-label">角色:</span>
            <span class="debug-value">{{ message.role }}</span>
          </div>
          <div class="debug-field">
            <span class="debug-label">时间:</span>
            <span class="debug-value">{{ message.timestamp || 'N/A' }}</span>
          </div>
          <div v-if="message.model" class="debug-field">
            <span class="debug-label">模型:</span>
            <span class="debug-value">{{ message.model }}</span>
          </div>
          <div v-if="messageTokenTotal > 0 || message.tokenDetail" class="debug-field">
            <span class="debug-label">Token 用量:</span>
            <span class="debug-value">
              输入 {{ message.tokenDetail?.llm?.input || 0 }} / 输出 {{ message.tokenDetail?.llm?.output || 0 }} / 总计 {{ messageTokenTotal || 0 }}
            </span>
          </div>
          <div v-if="message.context" class="debug-field">
            <span class="debug-label">上下文:</span>
            <span class="debug-value">{{ message.context.usedTokens || 0 }} / {{ message.context.maxTokens || '128K' }} tokens ({{ ((message.context.percentage || 0) * 100).toFixed(1) }}%)</span>
          </div>
          <div v-if="message.toolCalls && message.toolCalls.length > 0" class="debug-field">
            <span class="debug-label">工具调用:</span>
            <span class="debug-value">{{ message.toolCalls.length }} 次调用</span>
          </div>
          <div v-if="message.sources && message.sources.length > 0" class="debug-field">
            <span class="debug-label">来源数:</span>
            <span class="debug-value">{{ message.sources.length }}</span>
          </div>
          <div v-if="message.latency" class="debug-field">
            <span class="debug-label">延迟:</span>
            <span class="debug-value">{{ message.latency }}ms</span>
          </div>
          <details v-if="message.rawResponse" class="debug-details">
            <summary class="debug-summary">原始响应</summary>
            <pre class="debug-json">{{ typeof message.rawResponse === 'string' ? message.rawResponse : JSON.stringify(message.rawResponse, null, 2) }}</pre>
          </details>
          <details class="debug-details">
            <summary class="debug-summary">完整消息数据</summary>
            <pre class="debug-json">{{ JSON.stringify(message, null, 2) }}</pre>
          </details>
        </div>
      </div>

      <AiControls v-if="message.role === 'assistant' && !isLoading" class="message-bottom-controls">
        <el-button link size="small" :icon="copied ? Check : CopyDocument" @click.stop="handleCopy">
          {{ copied ? '已复制' : '复制' }}
        </el-button>
        <el-button v-if="canRegenerate" link size="small" :icon="Refresh" @click.stop="handleRegenerate">
          重新生成
        </el-button>
        <el-button link size="small" :icon="Delete" class="delete-btn" @click.stop="handleDelete">
          删除
        </el-button>
      </AiControls>
    </div>
  </div>
</template>

<style scoped>
.message {
  display: flex;
  margin-bottom: 24px;
  max-width: 100%;
  border-radius: var(--radius-lg);
  padding: 4px 0;
}

.message.user {
  flex-direction: row-reverse;
}

.message.is-selected {
  background-color: color-mix(in srgb, var(--sidebar-primary) 5%, transparent);
}

.message.is-streaming {
  animation: none;
}

.message-avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  background: var(--gradient-primary);
  display: flex;
  align-items: center;
  justify-content: center;
  color: white;
  flex-shrink: 0;
  margin: 0 12px;
  box-shadow: var(--shadow-sm);
}

.message.user .message-avatar {
  background: var(--gradient-secondary);
}

.message-content {
  flex: 1;
  min-width: 0;
}

.message.user .message-content {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
}

.message.assistant .message-content {
  padding: 0 20px;
}

.message-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
  gap: 8px;
}

.message-role-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.message-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  opacity: 0;
  transition: opacity var(--transition-fast);
}

.message:hover .message-actions {
  opacity: 1;
}

/* 触摸设备（无悬停能力）始终显示操作按钮 */
@media (hover: none) {
  .message-actions {
    opacity: 1;
  }
}

.message-actions .el-button.is-active {
  color: var(--sidebar-primary);
}

.copy-success {
  color: var(--el-color-success) !important;
}

.delete-btn {
  color: var(--muted-foreground) !important;
}

.delete-btn:hover {
  color: var(--el-color-danger) !important;
}

.message-images {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 8px;
}

.message-ai-image {
  max-width: 300px;
  border-radius: var(--radius);
  overflow: hidden;
  box-shadow: var(--shadow-sm);
  cursor: pointer;
  transition: transform var(--transition-normal), box-shadow var(--transition-normal);
}

.message-ai-image:hover {
  transform: scale(1.02);
  box-shadow: var(--shadow-md);
}

.message-role {
  font-size: 12px;
  color: var(--muted-foreground);
  padding: 0 4px;
  font-weight: 500;
}

.system-notice {
  background: var(--muted);
  border-left: 3px solid var(--sidebar-primary);
  border-radius: var(--radius);
  padding: 8px 12px;
  font-size: 13px;
  color: var(--foreground);
}

.background-tasks {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
}

.background-task-card {
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 8px 12px;
  background: var(--card);
}

.background-task-card.status-running {
  border-color: var(--el-color-primary-light-5);
}

.background-task-card.status-completed {
  border-color: var(--el-color-success-light-5);
}

.background-task-card.status-failed,
.background-task-card.status-timed_out {
  border-color: var(--el-color-danger-light-5);
}

.background-task-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  font-weight: 500;
}

.background-task-status {
  font-size: 12px;
  color: var(--muted-foreground);
}

.background-task-meta {
  margin-top: 4px;
  font-size: 11px;
  color: var(--muted-foreground);
  word-break: break-all;
}

.background-task-output {
  margin: 6px 0 0;
  max-height: 160px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 12px;
  background: var(--muted);
  border-radius: var(--radius);
  padding: 6px 8px;
}

.background-task-error {
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-color-danger);
}

.message-time {
  font-size: 11px;
  color: var(--muted-foreground);
  opacity: 0.7;
}

.user-text {
  background: color-mix(in srgb, var(--sidebar-primary) 10%, transparent);
  color: var(--foreground);
  border-radius: 18px 18px 4px 18px;
  padding: 10px 16px;
  max-width: 85%;
  word-break: break-word;
}

.attachment-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}

.attachment-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 6px 10px;
  font-size: 13px;
  color: var(--foreground);
  transition: all var(--transition-fast);
  max-width: 200px;
}

.attachment-item:hover {
  border-color: var(--sidebar-primary);
  box-shadow: var(--shadow-sm);
}

.attachment-icon {
  font-size: 16px;
  flex-shrink: 0;
}

.attachment-info {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.attachment-name-row {
  display: flex;
  align-items: center;
  gap: 4px;
}

.attachment-name {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--foreground);
  font-size: 12px;
  line-height: 1.3;
  max-width: 120px;
}

.attachment-size {
  color: var(--muted-foreground);
  font-size: 11px;
  flex-shrink: 0;
}

.research-attachment-item {
  max-width: 280px;
}

.research-query {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 200px;
}

.attachment-status {
  flex-shrink: 0;
  line-height: 1;
}

.status-success {
  color: var(--el-color-success, #67c23a);
}

.assistant-text {
  background: transparent;
  padding: 4px 0;
  max-width: 100%;
  word-break: break-word;
}

.attachment-processing-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 14px;
  margin-bottom: 8px;
  border-radius: 8px;
  background: linear-gradient(135deg, color-mix(in srgb, var(--sidebar-primary) 12%, transparent), color-mix(in srgb, var(--sidebar-primary) 6%, transparent));
  border: 1px solid color-mix(in srgb, var(--sidebar-primary) 25%, transparent);
  animation: processing-pulse 2s ease-in-out infinite;
}

@keyframes processing-pulse {
  0%, 100% { border-color: color-mix(in srgb, var(--sidebar-primary) 25%, transparent); }
  50% { border-color: color-mix(in srgb, var(--sidebar-primary) 50%, transparent); }
}

.attachment-processing-bar .is-loading {
  color: var(--sidebar-primary);
  animation: rotating 1.5s linear infinite;
}

@keyframes rotating {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

.attachment-processing-text {
  font-size: 13px;
  color: var(--sidebar-primary);
  font-weight: 500;
}

.source-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.message-token-usage {
  display: inline-flex;
  align-items: center;
  margin-top: 6px;
  padding: 2px 8px;
  border-radius: 10px;
  background: var(--el-fill-color-lighter, rgba(0, 0, 0, 0.04));
  color: var(--muted-foreground);
  font-size: 11px;
  line-height: 1.5;
  user-select: none;
}

.source-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 10px;
  border-radius: 12px;
  background: color-mix(in srgb, var(--sidebar-primary) 8%, transparent);
  color: var(--sidebar-primary);
  font-size: 12px;
  cursor: pointer;
  transition: all var(--transition-fast);
  border: 1px solid color-mix(in srgb, var(--sidebar-primary) 15%, transparent);
}

.source-badge:hover {
  background: color-mix(in srgb, var(--sidebar-primary) 15%, transparent);
  box-shadow: var(--shadow-sm);
}

.deep-research-card {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 12px;
  padding: 12px;
  border-radius: 10px;
  border: 1px solid var(--border);
  cursor: pointer;
  transition: all var(--transition-fast);
  position: relative;
}

.deep-research-card:hover {
  box-shadow: var(--shadow-sm);
  transform: translateY(-1px);
}

.deep-research-card.research-running {
  animation: research-pulse 2s ease-in-out infinite;
}

@keyframes research-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.92; }
}

.deep-research-card-icon {
  width: 36px;
  height: 36px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.6);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--sidebar-primary);
  flex-shrink: 0;
}

.deep-research-card.research-completed .deep-research-card-icon {
  color: #16a34a;
  background: rgba(255, 255, 255, 0.8);
}

.deep-research-card.research-failed .deep-research-card-icon {
  color: #dc2626;
  background: rgba(255, 255, 255, 0.8);
}

.deep-research-card-content {
  flex: 1;
  min-width: 0;
}

.deep-research-card-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--foreground);
}

.deep-research-card-desc {
  font-size: 12px;
  color: var(--muted-foreground);
  margin-top: 2px;
}

.deep-research-card-jump {
  position: absolute;
  bottom: 8px;
  right: 10px;
}

.continue-research-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 10px;
  padding: 6px 14px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--sidebar-primary) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--sidebar-primary) 20%, transparent);
  color: var(--sidebar-primary);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: all var(--transition-fast);
  user-select: none;
}

.continue-research-btn:hover {
  background: color-mix(in srgb, var(--sidebar-primary) 15%, transparent);
  border-color: color-mix(in srgb, var(--sidebar-primary) 35%, transparent);
  box-shadow: var(--shadow-sm);
  transform: translateY(-1px);
}

.continue-research-btn:active {
  transform: translateY(0);
}

.message-branch {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.message-branch-content {
  display: none;
}

.message-branch-content.is-active {
  display: block;
}

.message-branch-selector {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-top: 4px;
}

.branch-label {
  font-size: 12px;
  color: var(--muted-foreground);
  margin-right: 4px;
}

.branch-btn {
  width: 24px;
  height: 24px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: transparent;
  color: var(--muted-foreground);
  font-size: 12px;
  cursor: pointer;
  transition: all var(--transition-fast);
  display: flex;
  align-items: center;
  justify-content: center;
}

.branch-btn:hover {
  border-color: var(--sidebar-primary);
  color: var(--sidebar-primary);
}

.branch-btn.active {
  background: var(--sidebar-primary);
  border-color: var(--sidebar-primary);
  color: white;
}

.message-context {
  margin-top: 12px;
}

.message-bottom-controls {
  margin-top: 8px;
  opacity: 0;
  transition: opacity var(--transition-fast);
}

.message:hover .message-bottom-controls {
  opacity: 1;
}

@media (max-width: 768px) {
  .message-avatar {
    width: 30px;
    height: 30px;
    margin: 0 8px;
  }

  .message-actions {
    opacity: 1;
  }

  .user-text {
    max-width: 92%;
    padding: 8px 12px;
  }

  .message-bottom-controls {
    opacity: 1;
  }
}

.debug-panel {
  margin-top: 12px;
  border: 1px solid color-mix(in srgb, #f59e0b 30%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, #f59e0b 4%, var(--card));
  overflow: hidden;
}

.debug-panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px;
  background: color-mix(in srgb, #f59e0b 8%, transparent);
  border-bottom: 1px solid color-mix(in srgb, #f59e0b 15%, transparent);
}

.debug-panel-title {
  font-size: 12px;
  font-weight: 600;
  color: #f59e0b;
}

.debug-panel-body {
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.debug-field {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
}

.debug-label {
  color: var(--muted-foreground);
  white-space: nowrap;
  min-width: 70px;
}

.debug-value {
  color: var(--foreground);
  word-break: break-all;
}

.debug-details {
  margin-top: 4px;
}

.debug-summary {
  font-size: 12px;
  color: #f59e0b;
  cursor: pointer;
  padding: 4px 0;
  user-select: none;
}

.debug-summary:hover {
  text-decoration: underline;
}

.debug-json {
  margin: 4px 0 0;
  padding: 8px;
  background: var(--background);
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 11px;
  font-family: var(--font-mono);
  max-height: 200px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--foreground);
}
</style>
