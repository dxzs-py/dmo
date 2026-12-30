<script setup>
import { computed } from 'vue'

const props = defineProps({
  task: {
    type: Object,
    required: true,
  },
})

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

const taskLabel = computed(() => {
  if (!props.task || props.task.toolName === 'shell_exec') return '后台命令'
  return `后台工具 ${props.task.toolName || ''}`.trim()
})
</script>

<template>
  <div class="background-task-card" :class="`status-${task.status}`">
    <div class="background-task-head">
      <span class="background-task-title">
        {{ taskLabel }}<template v-if="task.title">：{{ task.title }}</template>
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
</template>

<style scoped>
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
</style>
