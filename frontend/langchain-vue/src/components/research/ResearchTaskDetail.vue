<template>
  <el-card class="task-detail-card">
    <template #header>
      <div class="card-header">
        <span>研究任务详情</span>
        <div class="header-actions">
          <el-tag v-if="progressMessage" type="info" class="progress-message">
            {{ progressMessage }}
          </el-tag>
          <el-tag :type="getTaskStatusTagType(task.status)">
            {{ getTaskStatusText(task.status) }}
          </el-tag>
          <!-- 收起/展开：长时间研究过程可折叠，仅保留任务头/状态 -->
          <el-button link type="primary" size="small" @click="emit('toggle-collapse')">
            <el-icon>
              <ArrowUp v-if="!collapsed" />
              <ArrowDown v-else />
            </el-icon>
            {{ collapsed ? '展开' : '收起' }}
          </el-button>
          <!-- 取消入口（C1/P2-1）：仅活跃态可取消；终态化由后端执行服务完成，
               状态经 status_change 实时通道刷新，已产出部分成果照常展示 -->
          <el-button
            v-if="canCancel"
            link
            type="danger"
            size="small"
            :loading="cancelLoading"
            @click="emit('cancel', task)"
          >
            取消任务
          </el-button>
          <el-button link type="primary" size="small" @click="emit('back')">
            返回列表
          </el-button>
        </div>
      </div>
    </template>

    <div v-if="collapsed && task.query" class="collapsed-summary" :title="task.query">
      {{ task.query }}
    </div>

    <div v-show="!collapsed" class="task-detail-body">
    <el-descriptions :column="2" border>
      <el-descriptions-item label="任务ID">{{ task.taskId }}</el-descriptions-item>
      <el-descriptions-item label="创建时间">{{ formatDate(task.createdAt) }}</el-descriptions-item>
      <el-descriptions-item label="研究主题" :span="2">{{ task.query }}</el-descriptions-item>
      <el-descriptions-item label="网络搜索">
        <el-tag :type="task.useWebSearch ? 'success' : 'info'">
          {{ task.useWebSearch ? '已启用' : '未启用' }}
        </el-tag>
      </el-descriptions-item>
      <el-descriptions-item label="文档分析">
        <el-tag :type="task.useDocAnalysis ? 'success' : 'info'">
          {{ task.useDocAnalysis ? '已启用' : '未启用' }}
        </el-tag>
      </el-descriptions-item>
      <el-descriptions-item label="来源">
        <el-tag v-if="task.source === 'chat'" type="primary">
          <el-icon style="vertical-align: middle; margin-right: 4px;"><ChatDotRound /></el-icon>
          聊天触发
        </el-tag>
        <el-tag v-else type="info">独立研究</el-tag>
      </el-descriptions-item>
      <el-descriptions-item
        v-if="task.useDocAnalysis && task.knowledgeBaseIds && task.knowledgeBaseIds.length"
        label="关联知识库"
        :span="2"
      >
        <el-tag
          v-for="kbId in task.knowledgeBaseIds"
          :key="kbId"
          size="small"
          class="kb-tag"
        >
          {{ kbId }}
        </el-tag>
      </el-descriptions-item>
    </el-descriptions>

    <div
      v-if="task.status === ResearchTaskStatus.RUNNING
        || task.status === ResearchTaskStatus.PENDING
        || task.status === ResearchTaskStatus.AWAITING_APPROVAL"
      class="progress-section"
    >
      <!-- F4/UX-02：阶段真实信息不足以支撑可靠进度分档（status_change 仅
           research_started/waiting_subagent 两个运行中阶段标记），按审计第二案
           去掉时间估算百分比数字，改用不确定态动画条 + 用时计时 + 阶段文本
           （阶段文本 progressMessage 见头部标签）；终态（completed/failed/cancelled）
           不渲染本区域，无残留伪进度 -->
      <el-progress
        :percentage="50"
        :indeterminate="true"
        :show-text="false"
        :duration="2"
        :stroke-width="8"
        striped
      />
      <p class="progress-hint">已用时 {{ formatDuration(elapsedSeconds) }} · 深度研究通常需要 5-10 分钟，请耐心等待...</p>
    </div>

    <!-- 统一渲染管线：推理区 → 正文内联工具切段 → orphans 子代理卡
         （spec unify-agent-research-display-architecture）。content 传主 agent 累计正文
         （ResearchTask.content，对齐 ChatMessage.content），工具卡按 position 内联到
         正文流；最终报告 final_report 由下方 ResearchTaskReport 独立展示。
         原 AiReasoning 的 margin-top:16px 透传到管线根元素，保持与既有展示一致 -->
    <AgentContentPipeline
      style="margin-top: 16px;"
      :blocks="blocks"
      :is-streaming="task.status === ResearchTaskStatus.RUNNING || task.status === ResearchTaskStatus.PENDING"
      :tool-calls="mainToolCalls"
      :subagents="subagents"
      :expanded-thread-ids="expandedThreadIds"
      :approval-disabled="approvalDisabled"
      @toggle-subagent="toggleSubagent"
      @approve="(t) => emit('approve', t)"
      @reject="(t) => emit('reject', t)"
    />

    <ResearchTaskReport
      :task="task"
      :doc-analysis-file="docAnalysisFile"
      :doc-analysis-content="docAnalysisContent"
      :doc-analysis-loading="docAnalysisLoading"
      @view-task="(val) => emit('view-task', val)"
      @open-continue-dialog="(val) => emit('open-continue-dialog', val)"
      @open-in-chat="emit('open-in-chat')"
      @load-doc-analysis="emit('load-doc-analysis')"
    />
    </div>
  </el-card>
</template>

<script setup>
import { computed, watch } from 'vue'
import { ArrowDown, ArrowUp, ChatDotRound } from '@element-plus/icons-vue'
import AgentContentPipeline from '@/components/common/AgentContentPipeline.vue'
import { filterMainToolCalls } from '@/utils/inlineContent'
import { buildSubagentsFromMessage } from '@/utils/subagentAggregation'
import { useSubagents, subagentsMetaMap } from '@/composables/useSubagents'
import { useSubagentExpansion } from '@/composables/useSubagentExpansion'
import ResearchTaskReport from './ResearchTaskReport.vue'
import { formatDate, formatDuration } from '@/utils/format'
import { getTaskStatusText, getTaskStatusTagType } from '@/utils/researchTaskStatus'
import { isApprovalDisabled } from '@/utils/approvalGate'
import { ResearchTaskStatus } from '@/types'

/**
 * 深度研究 - 任务详情卡片
 * 包含：任务描述 / 进度条 / 审批面板 / 报告区（嵌入 ResearchTaskReport）
 *
 * 任务状态文案 / 标签色统一走 utils/researchTaskStatus.js（getTaskStatusText /
 * getTaskStatusTagType），与 TaskList.vue / AiNode.vue 共用单一权威。
 */
const props = defineProps({
  /** 当前任务对象 */
  task: {
    type: Object,
    required: true,
  },
  /** 主 agent 有序时间线（blocks 单一真源） */
  blocks: {
    type: Array,
    default: () => [],
  },
  /** 进度提示消息（SSE 推送） */
  progressMessage: {
    type: String,
    default: '',
  },
  /** AI 推理内容（来自 stream_reasoning 事件） */
  reasoning: {
    type: Object,
    default: null,
  },
  /** 研究已用时（秒，useDeepResearchPolling elapsed timer；F4/UX-02 替代原伪进度百分比） */
  elapsedSeconds: {
    type: Number,
    default: 0,
  },
  /** 当前任务的工具调用历史数组（全量扁平，含主/子代理） */
  toolCalls: {
    type: Array,
    default: () => [],
  },
  /** 子代理正文/思考索引（spec D10）：
   *  { [subagentThreadId]: { content, reasoningContent } } */
  subagentContents: {
    type: Object,
    default: () => ({}),
  },
  /** 文档分析文件路径 */
  docAnalysisFile: {
    type: String,
    default: null,
  },
  /** 文档分析内容 */
  docAnalysisContent: {
    type: String,
    default: null,
  },
  /** 文档分析加载中 */
  docAnalysisLoading: {
    type: Boolean,
    default: false,
  },
  /** 取消请求进行中（按钮 loading 态） */
  cancelLoading: {
    type: Boolean,
    default: false,
  },
  /** 是否收起研究详情主体（仅保留任务头/状态） */
  collapsed: {
    type: Boolean,
    default: false,
  },
})

const emit = defineEmits([
  'back',
  'view-task',
  'open-continue-dialog',
  'open-in-chat',
  'load-doc-analysis',
  'approve',
  'reject',
  'cancel',
  'toggle-collapse',
])

// 取消按钮可见性：仅活跃态（pending/running/awaiting_approval）可取消，
// 与后端 CANCELLABLE_STATUSES 口径一致（终态拒绝并返回 409）
const ACTIVE_STATUSES = [
  ResearchTaskStatus.PENDING,
  ResearchTaskStatus.RUNNING,
  ResearchTaskStatus.AWAITING_APPROVAL,
]
const canCancel = computed(() => ACTIVE_STATUSES.includes(props.task?.status))

// 子代理渲染（spec D10：摘要卡片 + 独立展开，替代 AgentLayerCard 递归）。
// 深度研究模块子代理按 parent_thread_id = taskId 关联（无 assistantMessageId 分消息）。
const { fetchSubagents } = useSubagents()

// 主 agent 工具调用（subagentThreadId 为空）
// 过滤 + 排序统一走 filterMainToolCalls（seq 升序，唯一权威排序实现，与
// ChatMessage 收敛一致）。源数组可能来自 researchStore 快照合并
// （合并顺序非 seq），不排序会导致 wait 等工具卡乱序渲染。
const mainToolCalls = computed(() => filterMainToolCalls(props.toolCalls))

// 审批控件置灰（统一 chat 语义：任务终态视为固化，其余可交互）。
// C1：cancelled 同为终态（服务端正在收尾遗留审批批次），控件必须禁用
const approvalDisabled = computed(() =>
  isApprovalDisabled({
    isFinalized:
      props.task?.status === ResearchTaskStatus.COMPLETED ||
      props.task?.status === ResearchTaskStatus.FAILED ||
      props.task?.status === ResearchTaskStatus.CANCELLED,
  })
)

// 该任务下子代理元数据列表：从模块级响应式缓存按 parentThreadId 过滤
// （fetchSubagents / scheduleSubagentsRefresh 刷新后自动更新，双浏览器一致）。
// 根因修复（嵌套子代理卡跑到主层/平级）：直接子代理按 parent_thread_id=taskId
// 关联，但嵌套后代（depth≥2，如 A 内 spawn 的 B）的 parent 是父子代理 threadId，
// 不在直接过滤范围 → meta 缺失 → buildSubagentsFromMessage 的 toolCalls 时序兜底
// 仍会把 B 加入视图（props.toolCalls 全量扁平含子代理工具），meta 为空导致
// task=''/depth 回退 1/spawnToolCallId 空 → B 渲染为顶层孤儿（L1「子代理」）。
// 修复：从任务根 BFS 收集全部后代（直接子代理 + 递归嵌套），保证嵌套 meta 齐全，
// 嵌套层经 spawnToolCallId 精确挂载到父子代理内部，不再落入顶层孤儿。
const subagentMetaList = computed(() => {
  const taskId = props.task?.taskId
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

// 子代理聚合视图（spawn 顺序索引与 orphans 兜底已收敛到 AgentContentPipeline 内部）
const subagents = computed(() =>
  buildSubagentsFromMessage(
    { toolCalls: props.toolCalls, subagentContents: props.subagentContents },
    subagentMetaList.value
  )
)

// 展开状态 + 待审批自动展开（spec unify-agent-research-display-architecture：与
// ChatMessage 共用 useSubagentExpansion，不再本地重复实现）
const { expandedThreadIds, toggleSubagent } = useSubagentExpansion(subagents)

// 任务 ID 变化时拉取元数据（幂等合并到模块级缓存；后续子代理工具/审批事件
// 由 toolCallHandler 触发 scheduleSubagentsRefresh 增量刷新，无需组件轮询）
watch(
  () => props.task?.taskId,
  (taskId) => {
    if (taskId) {
      fetchSubagents(taskId)
    }
  },
  { immediate: true }
)

// 子代理内部工具审批：与主 agent 完全一致，emit('approve'/'reject') 冒泡到
// DeepResearchView.handleApprove/handleReject → approvalStore.executeApproval
// → 统一审批端点 /approvals/{interrupt_id}/resume/（gateway 按 extra.
// subagent_thread_id 路由到子代理恢复）。本组件不做任何审批分支处理。

</script>

<style scoped>
.task-detail-card {
  margin-bottom: 20px;
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 12px;
}

.collapsed-summary {
  margin-top: 8px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.progress-message {
  animation: pulse-opacity 2s ease-in-out infinite;
}

@keyframes pulse-opacity {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.6; }
}

.progress-section {
  margin-top: 24px;
  padding: 16px;
  background: var(--el-fill-color-lighter);
  border-radius: 8px;
}

.progress-hint {
  margin: 12px 0 0 0;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  text-align: center;
}

.kb-tag {
  margin-right: 6px;
  margin-bottom: 4px;
}

@media (max-width: 768px) {
  .card-header {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }

  .header-actions {
    width: 100%;
    flex-wrap: wrap;
  }

  .progress-section {
    padding: 12px;
  }
}

@media (max-width: 480px) {
  .card-header {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }

  .header-actions {
    flex-wrap: wrap;
    gap: 8px;
  }
}
</style>
