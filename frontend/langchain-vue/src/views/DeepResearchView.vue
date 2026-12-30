<template>
  <div class="deep-research-view">
    <div class="view-content">
      <el-card class="start-card">
        <template #header>
          <div class="card-header">
            <span class="page-title">深度研究</span>
          </div>
        </template>
        <el-form :model="researchForm" label-width="120px" @submit.prevent>
          <el-form-item label="研究主题">
            <el-input
              v-model="researchForm.query"
              type="textarea"
              :rows="3"
              placeholder="请输入您想研究的主题..."
            />
          </el-form-item>
          <el-form-item label="启用网络搜索">
            <el-switch v-model="researchForm.useWebSearch" />
          </el-form-item>
          <el-form-item label="沙箱模式">
            <el-switch
              v-model="researchForm.enableSandbox"
              :disabled="!sandboxEnabled"
            />
            <span v-if="!sandboxEnabled" class="sandbox-hint">
              沙箱模式不可用（后端未启用）
            </span>
          </el-form-item>
          <el-form-item label="选择知识库">
            <div class="kb-selector">
              <div class="kb-selector-header">
                <el-input
                  v-model="kbSearchQuery"
                  placeholder="搜索知识库..."
                  clearable
                  size="small"
                  class="kb-search-input"
                  @input="filterKnowledgeBases"
                />
                <el-button size="small" :loading="kbLoading" @click="refreshKnowledgeBases">
                  刷新
                </el-button>
              </div>
              <div v-if="kbLoading" class="kb-loading">
                <el-icon class="is-loading"><Loading /></el-icon>
                <span>加载知识库列表...</span>
              </div>
              <div v-else-if="filteredKnowledgeBases.length === 0" class="kb-empty">
                <span v-if="kbSearchQuery">未找到匹配的知识库</span>
                <span v-else>暂无可用知识库，请先在知识库页面创建并上传文档</span>
              </div>
              <div v-else class="kb-list">
                <el-checkbox-group v-model="researchForm.knowledgeBaseIds">
                  <div
                    v-for="kb in filteredKnowledgeBases"
                    :key="kb.id"
                    class="kb-item"
                  >
                    <el-checkbox :label="kb.id" :value="kb.id">
                      <div class="kb-item-content">
                        <span class="kb-name">{{ kb.name }}</span>
                        <span class="kb-meta">
                          <el-tag size="small" type="info">{{ kb.chunkCount || 0 }} 文档块</el-tag>
                          <span v-if="kb.description" class="kb-desc">{{ kb.description }}</span>
                        </span>
                      </div>
                    </el-checkbox>
                  </div>
                </el-checkbox-group>
              </div>
              <div v-if="researchForm.knowledgeBaseIds.length > 0" class="kb-selected-summary">
                已选择 {{ researchForm.knowledgeBaseIds.length }} 个知识库
              </div>
            </div>
          </el-form-item>
          <el-form-item label="选择模型">
            <ModelSelector @change="onModelChange" />
          </el-form-item>
          <el-form-item label="深度思考">
            <el-switch
              :model-value="useDeepThinking"
              :disabled="!modelSupportsDeepThinking"
              @change="useDeepThinking = $event"
            />
            <span v-if="!modelSupportsDeepThinking" class="deep-thinking-hint">
              当前模型不支持深度思考
            </span>
          </el-form-item>
          <el-form-item label="工具选择">
            <div class="tool-selector-wrapper">
              <ToolSelector
                :model-value="researchForm.selectedTools"
                @update:model-value="(val) => researchForm.selectedTools = val"
                @update:selected-mcp-servers="(val) => researchForm.selectedMcpServers = val"
                @update:use-mcp="(val) => researchForm.useMcp = val"
              />
              <span v-if="researchForm.selectedTools.length > 0" class="tool-selected-hint">
                已选择 {{ researchForm.selectedTools.length }} 个工具
              </span>
            </div>
          </el-form-item>
          <el-form-item>
            <el-button type="primary" :loading="isLoading" @click="startResearch">
              开始研究
            </el-button>
          </el-form-item>
        </el-form>
      </el-card>

      <ResearchTaskWorkspace
        v-if="showTaskDetail && currentTaskId"
        :task-id="currentTaskId"
        @back="showTaskDetail = false"
        @view-task="viewTask"
        @open-continue-dialog="openContinueDialog"
        @open-in-chat="openInChat"
      />

      <el-card v-else class="task-list-card">
        <template #header>
          <div class="card-header">
            <span>历史任务</span>
            <el-button text type="primary" @click="showFileSearch = !showFileSearch">
              {{ showFileSearch ? '收起搜索' : '全局文件搜索' }}
            </el-button>
          </div>
        </template>

        <div v-if="showFileSearch" class="file-search-section">
          <el-input
            v-model="fileSearchQuery"
            placeholder="搜索所有研究任务的文件..."
            clearable
            @keyup.enter="handleFileSearch"
          >
            <template #append>
              <el-button :loading="fileSearchLoading" @click="handleFileSearch">搜索</el-button>
            </template>
          </el-input>
          <div v-if="fileSearchResults.length" class="file-search-results">
            <el-table :data="fileSearchResults" style="width: 100%" size="small">
              <el-table-column prop="filename" label="文件名" />
              <el-table-column prop="taskId" label="任务ID" width="160" />
              <el-table-column prop="size" label="大小" width="100">
                <template #default="scope">
                  {{ scope.row.size ? formatFileSize(scope.row.size) : '-' }}
                </template>
              </el-table-column>
              <el-table-column label="操作" width="100">
                <template #default="scope">
                  <el-button link type="primary" size="small" @click="viewTask({ taskId: scope.row.taskId })">
                    查看任务
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
          <el-empty v-else-if="fileSearchSearched && !fileSearchLoading" description="未找到匹配的文件" :image-size="60" />
        </div>

        <TaskList
          ref="taskListRef"
          module-type="deep-research"
          :api="deepResearchAPI"
          :status-options="statusOptions"
          @view-task="viewTask"
          @delete-task="deleteTask"
          @continue-task="handleContinueTask"
        />
      </el-card>
    </div>

    <ContinueResearchDialog
      v-model="continueDialogVisible"
      :parent-task="continueParentTask"
      :filtered-knowledge-bases="filteredKnowledgeBases"
      :submit-loading="isLoading"
      @submit="submitContinueResearch"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch, onUnmounted, onActivated, onDeactivated, provide } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { deepResearchAPI } from '@/api/research'
import { ElMessage } from 'element-plus'
import { Loading } from '@element-plus/icons-vue'
import TaskList from '../components/chat/TaskList.vue'
import ModelSelector from '../components/common/ModelSelector.vue'
import ToolSelector from '../components/chat/ToolSelector.vue'
import ResearchTaskWorkspace from '../components/research/ResearchTaskWorkspace.vue'
import ContinueResearchDialog from '../components/research/ContinueResearchDialog.vue'
import { useResearchSettingsStore } from '../stores/researchSettings'
import { useResearchStore } from '../stores/research'
import { formatFileSize, getQueryParam } from '../utils/format'
import { logger } from '../utils/logger'
import { useApiTask } from '@/composables/useApiTask'
import { useTaskListRealtimeSync } from '@/composables/useTaskListRealtimeSync'
import { useDeepResearchKnowledge } from '@/composables/useDeepResearchKnowledge'
import { useSandboxAvailability } from '@/composables/useSandboxAvailability'
import { buildResearchStartPayload } from '@/utils/researchPayload'
import { ResearchTaskStatus } from '@/types'

// 根因 C 解耦：深度研究模块使用独立设置 store，
// 与聊天模块的全局 modelStore（模型/深度思考/参数）完全独立
const researchSettings = useResearchSettingsStore()
// 通过 provide/inject 传递给 ModelSelector（避免 Pinia store 经 props 代理导致渲染异常）
provide('modelSettingsStore', researchSettings)
const researchStore = useResearchStore()

const router = useRouter()
const route = useRoute()
const currentTaskId = ref(null)
const task = computed(() => researchStore.getTaskStatus(currentTaskId.value))

const showTaskDetail = ref(false)
const taskListRef = ref(null)
const showFileSearch = ref(false)
const fileSearchQuery = ref('')
const fileSearchResults = ref([])
const fileSearchSearched = ref(false)

// 知识库加载/过滤（主表单与续研对话框共用数据源）
const {
  kbSearchQuery,
  filteredKnowledgeBases,
  kbLoading,
  refreshKnowledgeBases,
  filterKnowledgeBases,
} = useDeepResearchKnowledge({ task })

const continueDialogVisible = ref(false)
const continueParentTask = ref(null)

const researchForm = reactive({
  query: '',
  useWebSearch: true,
  // 沙箱任务级开关（默认关闭；仅后端启用 sandbox_enabled 时可开启）
  enableSandbox: false,
  knowledgeBaseIds: [],
  providerId: null,
  modelName: null,
  useMcp: false,
  selectedMcpServers: [],
  selectedTools: [],
})

// 沙箱全局可用性（后端 AI 设置接口 sandbox_enabled，false 时开关置灰）
const {
  sandboxEnabled,
  loadSandboxStatus,
} = useSandboxAvailability()

const useDeepThinking = computed({
  get: () => researchSettings.thinkingEnabled,
  set: (val) => {
    const paramCfg = researchSettings.currentProviderSpecialParams?.thinking
    if (!paramCfg) return
    researchSettings.setSpecialParam('thinking', val ? paramCfg.enabledValue : paramCfg.disabledValue)
  },
})

const statusOptions = [
  { value: ResearchTaskStatus.PENDING, label: '待执行' },
  { value: ResearchTaskStatus.RUNNING, label: '执行中' },
  { value: ResearchTaskStatus.AWAITING_APPROVAL, label: '等待审批' },
  { value: ResearchTaskStatus.COMPLETED, label: '已完成' },
  { value: ResearchTaskStatus.FAILED, label: '失败' },
]

const modelSupportsDeepThinking = computed(() => {
  return researchSettings.currentModelCapabilities.includes('deep_thinking')
})

const onModelChange = ({ providerId, modelName }) => {
  researchForm.providerId = providerId
  researchForm.modelName = modelName
}

const {
  run: runStartResearch,
  loading: startResearchLoading,
} = useApiTask(
  async () => {
    const modelConfig = researchSettings.getModelConfig()
    const response = await deepResearchAPI.start(buildResearchStartPayload({
      form: researchForm,
      modelConfig,
      enableDeepThinking: researchSettings.thinkingEnabled,
    }))
    return response.data.data || response.data
  },
  {
    showErrorToast: false,
    onSuccess: (taskData) => {
      currentTaskId.value = taskData.taskId
      researchStore.setTaskStatus(currentTaskId.value, taskData, { force: true })
      showTaskDetail.value = true
      ElMessage.success('研究任务已启动')
    },
    onError: (error) => {
      logger.error('启动研究任务失败:', error)
      const detail = error.response?.data?.data || error.response?.data?.message
      if (detail) {
        ElMessage.error(detail)
      } else {
        ElMessage.error('启动研究任务失败，请稍后重试')
      }
    },
  }
)

const startResearch = () => {
  if (!researchForm.query.trim()) {
    ElMessage.warning('请输入研究主题')
    return
  }
  currentTaskId.value = null
  return runStartResearch()
}

// 任务列表实时同步（user 频道 task_created/task_status_changed/task_deleted，公共能力）：
// 新任务出现、状态更新、删除均自动刷新；当前详情被其他浏览器删除时关闭详情视图
const taskListSync = useTaskListRealtimeSync('DeepResearch', () => taskListRef.value, {
  onTaskDeleted: (payload) => {
    const deletedTaskId = payload?.taskId
    if (deletedTaskId && currentTaskId.value === deletedTaskId) {
      deleteTask()
    }
  },
})

const viewTask = (selectedTask) => {
  if (!selectedTask?.taskId) return
  currentTaskId.value = selectedTask.taskId
  researchStore.setTaskStatus(currentTaskId.value, selectedTask)
  showTaskDetail.value = true
}

const deleteTask = () => {
  currentTaskId.value = null
  showTaskDetail.value = false
}

// 打开续研对话框（表单初始化由 ContinueResearchDialog 在 visible 切换时自行完成）
const openContinueDialog = (taskData) => {
  continueParentTask.value = taskData
  continueDialogVisible.value = true
}

// 关闭续研对话框时恢复主表单的模型选择（对话框内已切换为父任务模型）
watch(continueDialogVisible, (visible) => {
  if (!visible && researchForm.providerId && researchForm.modelName) {
    researchSettings.selectProvider(researchForm.providerId, researchForm.modelName)
  }
})

const {
  run: runSubmitContinueResearch,
  loading: continueResearchLoading,
} = useApiTask(
  async (formData) => {
    const modelConfig = researchSettings.getModelConfig()
    const response = await deepResearchAPI.continueResearch(
      continueParentTask.value.taskId,
      {
        additionalQuery: formData.additionalQuery,
        useWebSearch: formData.useWebSearch,
        useDocAnalysis: formData.knowledgeBaseIds.length > 0,
        knowledgeBaseIds: formData.knowledgeBaseIds,
        useMcp: formData.useMcp,
        selectedMcpServers: formData.selectedMcpServers,
        selectedTools: formData.selectedTools,
        providerId: formData.providerId || modelConfig.providerId,
        modelName: formData.modelName || modelConfig.modelName,
        enableDeepThinking: researchSettings.thinkingEnabled,
        temperature: modelConfig.temperature,
        maxTokens: modelConfig.maxTokens,
        specialParams: modelConfig.specialParams,
      }
    )
    return response.data.data || response.data
  },
  {
    showErrorToast: false,
    onSuccess: (taskData) => {
      currentTaskId.value = taskData.taskId
      researchStore.setTaskStatus(currentTaskId.value, taskData, { force: true })
      showTaskDetail.value = true
      continueDialogVisible.value = false
      ElMessage.success('续研任务已启动')
    },
    onError: (error) => {
      logger.error('启动续研任务失败:', error)
      const detail = error.response?.data?.data || error.response?.data?.message
      ElMessage.error(detail || '启动续研任务失败')
    },
  }
)

const submitContinueResearch = (formData) => {
  if (!continueParentTask.value) return
  return runSubmitContinueResearch(formData)
}

// 开始研究 / 开始续研按钮共用 loading（两个任务 loading 的合并投影）
const isLoading = computed(() => startResearchLoading.value || continueResearchLoading.value)

const handleContinueTask = (taskData) => {
  openContinueDialog(taskData)
}

const openInChat = () => {
  if (!task.value?.query || !task.value?.taskId) {
    ElMessage.warning('研究任务信息不完整，无法在聊天中讨论')
    return
  }
  const taskId = task.value.taskId
  const sessionId = task.value.sessionId
  const researchQuery = task.value.query
  // 如果研究任务关联了聊天会话，跳转到该会话；否则创建新会话
  const query = {
    research_task_id: taskId,
    q: `关于"${researchQuery}"的深度研究，请帮我进一步分析`,
    session_id: sessionId || undefined,
    research_query: researchQuery,
  }
  logger.log('[DeepResearch] 跳转聊天:', {
    taskId,
    sessionId: sessionId || '(未关联)',
    hasSessionId: !!sessionId,
    researchQuery,
  })
  router.push({ path: '/chat', query })
}

const {
  run: runFileSearch,
  loading: fileSearchLoading,
} = useApiTask(
  (query) => deepResearchAPI.searchFiles(query),
  {
    showErrorToast: false,
    onSuccess: (response) => {
      if (response.data?.code === 200) {
        fileSearchResults.value = response.data.data?.items || response.data.data?.files || []
      }
    },
    onError: (error) => {
      logger.error('文件搜索失败:', error)
      ElMessage.error('文件搜索失败')
    },
  }
)

const handleFileSearch = () => {
  if (!fileSearchQuery.value.trim()) return
  fileSearchSearched.value = true
  return runFileSearch(fileSearchQuery.value)
}

// onActivated 自动选中 URL 指定任务（与当前任务不同时才加载；watch 路由变化复用同一 run）
const {
  run: runLoadTaskOnActivate,
} = useApiTask(
  (taskId) => deepResearchAPI.getStatus(taskId),
  {
    loading: false,
    showErrorToast: false,
    onSuccess: (resp) => {
      const taskData = resp.data?.data || resp.data
      if (taskData) {
        viewTask(taskData)
      }
    },
    onError: (e) => {
      logger.warn('[DeepResearchView] onActivated 加载任务失败:', e)
    },
  }
)

// keep-alive 首挂 mounted→activated 依次触发，初始化统一收敛 onActivated 单一入口
let isFirstActivate = true
onActivated(() => {
  taskListSync.start()
  if (isFirstActivate) {
    isFirstActivate = false
    // 根因 C：确保独立设置 store 已从全局 modelStore 同步初始模型配置
    researchSettings.syncFromModelStore()
    refreshKnowledgeBases()
    // 沙箱全局可用性（后端 sandbox_enabled 只读字段；失败/未启用均回落 false 置灰）
    loadSandboxStatus()
  }
  const taskId = getQueryParam(route, 'task_id')
  // URL 带 task_id 且与当前查看任务不同时加载（支持从聊天模块跳转/多次跳转）
  if (taskId && currentTaskId.value !== taskId) {
    runLoadTaskOnActivate(taskId)
  }
})

// keep-alive 停用时停止列表事件监听，避免后台资源浪费
onDeactivated(() => {
  taskListSync.stop()
})

// 路由参数变化自动加载任务（支持从聊天页面多次跳转到不同任务）
watch(() => getQueryParam(route, 'task_id'), (newTaskId) => {
  if (!newTaskId) return
  if (currentTaskId.value === newTaskId) return
  runLoadTaskOnActivate(newTaskId)
})

onUnmounted(() => {
  taskListSync.stop()
})
</script>

<style scoped>
.deep-research-view {
  height: 100%;
  padding: 24px;
  overflow-y: auto;
}

.view-content {
  max-width: 1200px;
  margin: 0 auto;
}

.page-title {
  font-size: 18px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.start-card {
  margin-bottom: 20px;
}

.task-list-card {
  margin-bottom: 20px;
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.kb-selector {
  width: 100%;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 12px;
  background: var(--el-fill-color-lighter);
}

.kb-selector-header {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}

.kb-search-input {
  flex: 1;
}

.kb-loading,
.kb-empty {
  padding: 20px;
  text-align: center;
  color: var(--el-text-color-secondary);
  font-size: 13px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
}

.kb-list {
  max-height: 240px;
  overflow-y: auto;
}

.kb-item {
  padding: 8px 4px;
  border-bottom: 1px solid var(--el-border-color-extra-light);
}

.kb-item:last-child {
  border-bottom: none;
}

.kb-item-content {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.kb-name {
  font-weight: 500;
  font-size: 14px;
}

.kb-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.kb-desc {
  max-width: 300px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.kb-selected-summary {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--el-border-color-extra-light);
  font-size: 12px;
  color: var(--el-color-primary);
}

.tool-selector-wrapper {
  display: flex;
  align-items: center;
  gap: 12px;
}

.tool-selected-hint {
  font-size: 12px;
  color: var(--el-color-primary);
}

.deep-thinking-hint {
  margin-left: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.sandbox-hint {
  margin-left: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

@media (max-width: 1024px) {
  .deep-research-view {
    padding: 16px;
  }

  .page-title {
    font-size: 16px;
  }
}

@media (max-width: 768px) {
  .deep-research-view {
    padding: 12px;
  }

  .page-title {
    font-size: 15px;
  }

  .kb-selector {
    padding: 8px;
  }

  .kb-list {
    max-height: 180px;
  }
}

@media (max-width: 480px) {
  .deep-research-view {
    padding: 8px;
  }

  .page-title {
    font-size: 14px;
  }

  .card-header {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }

  .kb-selector-header {
    flex-direction: column;
  }

  .kb-desc {
    max-width: 180px;
  }
}
.file-search-section {
  margin-bottom: 16px;
  padding: 16px;
  background: var(--el-fill-color-lighter);
  border-radius: 8px;
}

.file-search-results {
  margin-top: 12px;
}

@media (max-width: 768px) {
  .deep-research-view {
    padding: 12px;
  }

  .card-header {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }

  .kb-desc {
    max-width: 160px;
  }
}

@media (max-width: 480px) {
  .deep-research-view {
    padding: 8px;
  }

  .page-title {
    font-size: 16px;
  }
}
</style>
