<script setup>
/**
 * AgentContentPipeline —— 智能体/深度研究/子代理统一有序工作流渲染
 *
 * 以时间线 blocks 为唯一真源，按真实发生顺序渲染：
 *   reasoning → AiReasoning（思考段折叠）
 *   text      → MarkdownRenderer（正文）
 *   tool      → ToolCallCard（工具卡；spawn 后紧跟 SubAgentCard）
 *   divider   → 弱分隔线（自动续跑）
 *
 * 渲染前通过 buildRenderBlocks 补齐尚未落块的工具调用（实时事件时序保护）。
 */
import { computed, defineAsyncComponent } from 'vue'
import AiReasoning from '../ai-elements/AiReasoning.vue'
import MarkdownRenderer from '../common/MarkdownRenderer.vue'
import ToolCallCard from '../chat/ToolCallCard.vue'
// 异步解析打断 SubAgentCard → SubAgentDetailPanel → AgentContentPipeline → SubAgentCard 的静态组件环
const SubAgentCard = defineAsyncComponent(() => import('../chat/SubAgentCard.vue'))
import BackgroundTaskCard from '../chat/BackgroundTaskCard.vue'
import { deriveDisplayStatus } from '../../utils/toolCallStateMachine'
import { mapSubagentsBySpawnToolCall } from '../../utils/subagentAggregation'
import { buildRenderBlocks } from '../../utils/timeline'

const props = defineProps({
  /** 有序时间线（单一真源） */
  blocks: {
    type: Array,
    default: () => [],
  },
  /** 该图层工具调用（主 agent 工具，调用方已过滤+排序） */
  toolCalls: {
    type: Array,
    default: () => [],
  },
  /** 正文引用来源（传给 MarkdownRenderer citations） */
  citations: {
    type: Array,
    default: () => [],
  },
  /** 全量子代理视图数组（spawn 挂载 + orphans 兜底数据源） */
  subagents: {
    type: Array,
    default: () => [],
  },
  /** 已展开的子代理 threadId 集合（宿主统一管理） */
  expandedThreadIds: {
    type: Set,
    default: () => new Set(),
  },
  /** 审批控件置灰（主 agent 工具卡） */
  approvalDisabled: {
    type: Boolean,
    default: false,
  },
  /** 当前层是否仍在流式（用于未完成思考段的"正在思考"状态） */
  isStreaming: {
    type: Boolean,
    default: false,
  },
  /** 后台任务列表（按 toolCallId 关联到对应工具块后内联渲染） */
  backgroundTasks: {
    type: Array,
    default: () => [],
  },
  /** 是否渲染孤儿子代理卡（仅宿主主层渲染一次） */
  showOrphans: {
    type: Boolean,
    default: true,
  },
})

const emit = defineEmits(['toggle-subagent', 'approve', 'reject'])

const renderBlocks = computed(() => buildRenderBlocks(props.blocks, props.toolCalls))

const toolCallMap = computed(() => {
  const map = new Map()
  for (const tc of props.toolCalls || []) {
    const id = tc?.id || tc?.toolCallId
    if (id) map.set(id, tc)
  }
  return map
})

const subagentSpawnIndex = computed(() => mapSubagentsBySpawnToolCall(props.subagents))

const spawnedSubagentOf = (toolCall) => {
  const id = toolCall?.id || toolCall?.toolCallId
  if (!id) return []
  const subagent = subagentSpawnIndex.value.bySpawnToolCallId.get(id)
  return subagent ? [subagent] : []
}

const isReasoningStreaming = (block) => !block.finished && props.isStreaming

// 后台任务按 toolCallId 归属到对应工具块（旧数据无 toolCallId 时回退扫描工具输出中的 task_id）
const backgroundTaskIndex = computed(() => {
  const byToolCall = new Map()
  const unmatched = []
  for (const task of props.backgroundTasks || []) {
    let matchedCallId = task?.toolCallId || ''
    if (!matchedCallId) {
      for (const tc of props.toolCalls || []) {
        const resultText = typeof tc?.result === 'string' ? tc.result : JSON.stringify(tc?.result || '')
        if (resultText && resultText.includes(task.taskId)) {
          matchedCallId = tc.id || tc.toolCallId || ''
          break
        }
      }
    }
    if (matchedCallId) {
      const list = byToolCall.get(matchedCallId) || []
      list.push(task)
      byToolCall.set(matchedCallId, list)
    } else {
      unmatched.push(task)
    }
  }
  return { byToolCall, unmatched }
})

const backgroundTasksOf = (toolCall) => {
  const id = toolCall?.id || toolCall?.toolCallId
  if (!id) return []
  return backgroundTaskIndex.value.byToolCall.get(id) || []
}
</script>

<template>
  <div class="agent-content-pipeline">
    <template v-for="block in renderBlocks" :key="block.id">
      <!-- 思考段：分段内联、默认收起，生成中展开显示"正在思考" -->
      <AiReasoning
        v-if="block.type === 'reasoning'"
        :content="block.content || ''"
        :duration="block.duration"
        :is-streaming="isReasoningStreaming(block)"
      />

      <!-- 正文段 -->
      <MarkdownRenderer
        v-else-if="block.type === 'text'"
        :content="block.content || ''"
        :citations="citations"
      />

      <!-- 工具调用卡片（含 spawn 后挂载的子代理卡） -->
      <div v-else-if="block.type === 'tool'" class="timeline-tool-segment">
        <template v-for="toolCall in [toolCallMap.get(block.toolCallId)]" :key="toolCall?.id || block.toolCallId">
          <template v-if="toolCall">
            <ToolCallCard
              :tool-name="toolCall.name"
              :input="toolCall.input || toolCall.parameters"
              :output="toolCall.output || toolCall.result"
              :status="deriveDisplayStatus(toolCall)"
              :tool-call="toolCall"
              :approval-disabled="approvalDisabled"
              :is-subagent-trigger="toolCall.name === 'spawn_sub_agent'"
              @approve="(tc) => emit('approve', tc)"
              @reject="(tc) => emit('reject', tc)"
            />
            <template v-for="task in backgroundTasksOf(toolCall)" :key="task.taskId">
              <BackgroundTaskCard :task="task" />
            </template>
            <template v-if="toolCall.name === 'spawn_sub_agent'">
              <template v-for="sa in spawnedSubagentOf(toolCall)" :key="sa.threadId">
                <SubAgentCard
                  :subagent="sa"
                  :expanded="expandedThreadIds.has(sa.threadId)"
                  :subagents="subagents"
                  :expanded-thread-ids="expandedThreadIds"
                  @toggle="(threadId) => emit('toggle-subagent', threadId)"
                  @approve="(tc) => emit('approve', tc)"
                  @reject="(tc) => emit('reject', tc)"
                />
              </template>
            </template>
          </template>
        </template>
      </div>

      <!-- 弱分隔线（后台任务完成自动续跑，挂回同一轮工作流） -->
      <div v-else-if="block.type === 'divider'" class="timeline-divider">
        <span class="timeline-divider__line"></span>
        <span class="timeline-divider__label">{{ block.label || '' }}</span>
        <span class="timeline-divider__line"></span>
      </div>
    </template>

    <!-- 孤儿兜底：无法关联工具块的后台任务在时间线末尾渲染 -->
    <template v-for="task in backgroundTaskIndex.unmatched" :key="task.taskId">
      <div class="timeline-tool-segment">
        <BackgroundTaskCard :task="task" />
      </div>
    </template>

    <!-- 孤儿兜底：无 spawnToolCallId 的子代理在主工具流末尾渲染（仅宿主主层） -->
    <template v-if="showOrphans">
      <template v-for="sa in subagentSpawnIndex.orphans" :key="sa.threadId">
        <SubAgentCard
          :subagent="sa"
          :expanded="expandedThreadIds.has(sa.threadId)"
          :subagents="subagents"
          :expanded-thread-ids="expandedThreadIds"
          @toggle="(threadId) => emit('toggle-subagent', threadId)"
          @approve="(tc) => emit('approve', tc)"
          @reject="(tc) => emit('reject', tc)"
        />
      </template>
    </template>
  </div>
</template>

<style scoped>
.agent-content-pipeline {
  width: 100%;
}

.timeline-tool-segment {
  width: 100%;
  margin: 8px 0;
}

.timeline-divider {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 14px 0 10px;
  color: var(--muted-foreground);
  font-size: 12px;
  user-select: none;
}

.timeline-divider__line {
  flex: 1;
  height: 1px;
  background: color-mix(in srgb, var(--border) 70%, transparent);
}

.timeline-divider__label {
  white-space: nowrap;
  opacity: 0.85;
}
</style>
