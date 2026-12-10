<script setup>
import { ref, computed, onMounted, inject, watch } from 'vue'
import { ElSelect, ElOption, ElOptionGroup, ElInput, ElSwitch, ElButton, ElTooltip, ElTag, ElSlider, ElInputNumber, ElPopover } from 'element-plus'
import { Check, Loading, Setting, Connection, Warning } from '@element-plus/icons-vue'
import { useModelStore } from '../../stores/model'
import { modelAPI } from '../../api/model'
import { logger } from '../../utils/logger'
import { ElMessage } from 'element-plus'

defineProps({
  disabled: {
    type: Boolean,
    default: false
  }
})

const emit = defineEmits(['change'])

// 根因 C 解耦：深度研究模块通过 provide/inject 注入独立设置 store；
// providers 列表始终由全局 modelStore 加载（唯一数据源），读写目标由注入的 store 决定。
// 不使用 props 传递 store：Pinia store 经 props 代理后会导致 el-select(ElOptions)
// 渲染异常（Cannot read properties of undefined (reading 'indexOf')）。
const globalModelStore = useModelStore()
const injectedStore = inject('modelSettingsStore', null)
const modelStore = injectedStore || globalModelStore
const searchQuery = ref('')
const settingsVisible = ref(false)

const localTemperature = computed({
  get: () => modelStore.temperature,
  set: (val) => modelStore.setTemperature(val)
})

const localMaxTokens = computed({
  get: () => modelStore.maxTokens,
  set: (val) => modelStore.setMaxTokens(val)
})

// 上下文窗口档位：只展示不超过 admin 天花板的档位；null 表示不指定（用天花板）
// 用 128000（而非 131072）作为 128K 档，避免默认天花板 128000 时档位被过滤掉
const CONTEXT_WINDOW_PRESETS = [
  { value: 32768, label: '32K' },
  { value: 64000, label: '64K' },
  { value: 128000, label: '128K' },
  { value: 200000, label: '200K' },
  { value: 1048576, label: '1M' },
]
const contextBounds = ref({})
// admin 逐模型 [min, max]：会话输出上限必须在区间内
const outputBounds = ref({})
const DEFAULT_OUTPUT_MIN = 64
const DEFAULT_OUTPUT_MAX = 32768
const currentOutputBounds = computed(() => {
  const key = modelStore.currentModelName || ''
  const b = outputBounds.value?.[key] || {}
  return {
    min: Number(b.min) || DEFAULT_OUTPUT_MIN,
    max: Number(b.max) || DEFAULT_OUTPUT_MAX,
  }
})
const outputCeiling = computed(() => currentOutputBounds.value.max)
// 天花板变化时（切换模型 / 拉到 admin 配置），当前值不能超过它
watch(currentOutputBounds, (bounds) => {
  if (modelStore.maxTokens > bounds.max) modelStore.setMaxTokens(bounds.max)
  else if (modelStore.maxTokens < bounds.min) modelStore.setMaxTokens(bounds.min)
}, { immediate: true })
const modelCeiling = computed(() => {
  const key = modelStore.currentModelName || ''
  return Number(contextBounds.value?.[key]?.max || 128000)
})
const modelFloor = computed(() => {
  const key = modelStore.currentModelName || ''
  return Number(contextBounds.value?.[key]?.min || 32768)
})
const ceilingLabel = computed(() => {
  const c = modelCeiling.value
  return c >= 1048576 ? '1M' : c >= 200000 ? '200K' : c >= 128000 ? '128K' : `${Math.round(c / 1000)}K`
})
const availableWindows = computed(() => {
  const floor = modelFloor.value
  const ceiling = modelCeiling.value
  const opts = CONTEXT_WINDOW_PRESETS.filter(w => w.value >= floor && w.value <= ceiling)
  return opts.length ? opts : [{ value: ceiling, label: `上限 ${ceilingLabel.value}` }]
})
const localContextWindow = computed({
  get: () => modelStore.contextWindow ?? null,
  set: (val) => modelStore.setContextWindow?.(val)
})

const loadContextLimits = async () => {
  try {
    const res = await modelAPI.getAISettings()
    const data = res?.data?.data || {}
    // axios 拦截器已把 snake_case 转 camelCase：context_bounds → contextBounds
    contextBounds.value = data.contextBounds || {}
    outputBounds.value = data.outputBounds || {}

    // 会话输出上限默认值来自设置页的全局默认（不是本地硬编码）。
    // 只在组件挂载时应用一次；用户在本页手动调整后不会被再次覆盖。
    // 注意：后端把该值放在 current 对象里（current.default_max_output_tokens），
    // 不是 data 顶层。axios 拦截器 camelCase 化后是 data.current.defaultMaxOutputTokens。
    const globalDefault = Number(data.current?.defaultMaxOutputTokens)
    if (globalDefault > 0) {
      const bounds = outputBounds.value?.[modelStore.currentModelName] || {}
      const lo = Number(bounds.min) || DEFAULT_OUTPUT_MIN
      const hi = Number(bounds.max) || DEFAULT_OUTPUT_MAX
      modelStore.setMaxTokens(Math.min(Math.max(globalDefault, lo), hi))
    }
  } catch (e) {
    logger.warn('加载模型上限失败:', e)
  }
}
onMounted(loadContextLimits)

const selectValue = computed(() => {
  if (!modelStore.currentProviderId) return ''
  return `${modelStore.currentProviderId}::${modelStore.currentModelName || ''}`
})

const handleSelect = (val) => {
  const [providerId, modelName] = val.split('::')
  modelStore.selectProvider(providerId, modelName || null)
  emit('change', {
    providerId: modelStore.currentProviderId,
    modelName: modelStore.currentModelName,
    specialParams: modelStore.specialParams,
  })
  ElMessage.success(`已切换到 ${modelStore.currentModelName || providerId}`)
}

const groupedOptions = computed(() => {
  const groups = {}
  for (const provider of modelStore.providers) {
    const label = provider.label
    if (!groups[label]) {
      groups[label] = {
        label,
        icon: provider.icon,
        available: provider.available,
        options: [],
      }
    }
    for (const model of provider.models) {
      const modelName = typeof model === 'string' ? model : model.name
      groups[label].options.push({
        value: `${provider.id}::${modelName}`,
        label: modelName,
        providerId: provider.id,
        modelName: modelName,
        isDefault: modelName === provider.defaultModel,
      })
    }
  }
  return Object.values(groups)
})

const filteredGroups = computed(() => {
  if (!searchQuery.value.trim()) return groupedOptions.value
  const q = searchQuery.value.toLowerCase()
  return groupedOptions.value
    .map(group => ({
      ...group,
      options: group.options.filter(
        opt => opt.label.toLowerCase().includes(q) || group.label.toLowerCase().includes(q)
      ),
    }))
    .filter(group => group.options.length > 0)
})

const handleTest = async () => {
  await modelStore.testConnection()
}

const handleThinkingToggle = (val) => {
  const paramCfg = modelStore.currentProviderSpecialParams?.thinking
  if (!paramCfg) return
  modelStore.setSpecialParam('thinking', val ? paramCfg.enabledValue : paramCfg.disabledValue)
  if (val) {
    ElMessage.info('思考模式已启用')
  } else {
    ElMessage.info('思考模式已关闭')
  }
}

const handleReasoningEffortChange = (val) => {
  modelStore.setSpecialParam('reasoningEffort', val)
}

const thinkingEnabled = computed(() => {
  const paramCfg = modelStore.currentProviderSpecialParams?.thinking
  if (!paramCfg) return false
  const current = modelStore.specialParams?.thinking
  return current?.type === 'enabled'
})

const reasoningEffort = computed(() => {
  return modelStore.specialParams?.reasoningEffort ||
    modelStore.currentProviderSpecialParams?.reasoningEffort?.default ||
    'high'
})

const hasSpecialParams = computed(() => {
  return Object.keys(modelStore.currentProviderSpecialParams).length > 0
})

onMounted(() => {
  // providers 列表唯一数据源：仅首次加载。
  // ⚠️ 不可在每次挂载都调用：loadProviders 内部会重新执行
  // specialParams = _initSpecialParams(...)，覆盖用户手动设置的 thinking 等参数，
  // 导致页面切换（ModelSelector 重新挂载）后深度思考开关状态被重置。
  if (globalModelStore.providers.length === 0) {
    globalModelStore.loadProviders()
  }
})
</script>

<template>
  <div class="model-selector">
    <div class="selector-main">
      <el-select
        :model-value="selectValue"
        :disabled="disabled || modelStore.isLoading"
        placeholder="选择模型"
        class="model-select"
        :suffix-icon="modelStore.isLoading ? Loading : undefined"
        filterable
        :filter-method="(val) => { searchQuery = val }"
        popper-class="model-selector-popper"
        @update:model-value="handleSelect"
      >
        <template #header>
          <div class="selector-header">
            <el-input
              v-model="searchQuery"
              placeholder="搜索模型..."
              size="small"
              clearable
              @click.stop
            />
          </div>
        </template>
        <el-option-group
          v-for="group in filteredGroups"
          :key="group.label"
          :label="group.label"
        >
          <template #label>
            <span class="group-label">
              <span class="group-icon">{{ group.icon }}</span>
              <span>{{ group.label }}</span>
            </span>
          </template>
          <el-option
            v-for="opt in group.options"
            :key="opt.value"
            :label="opt.label"
            :value="opt.value"
          >
            <div class="model-option-content">
              <span class="model-name">{{ opt.label }}</span>
              <el-tag v-if="opt.isDefault" type="success" size="small">默认</el-tag>
              <el-icon v-if="opt.value === selectValue" class="check-icon" color="#409EFF">
                <Check />
              </el-icon>
            </div>
          </el-option>
        </el-option-group>
      </el-select>

      <el-popover
        v-model:visible="settingsVisible"
        placement="bottom-end"
        :width="340"
        trigger="click"
        :show-arrow="true"
        popper-class="model-settings-popover"
      >
        <template #reference>
          <el-button
            :class="['settings-trigger', { active: settingsVisible }]"
            :disabled="!modelStore.currentProviderId"
            size="small"
            title="模型参数配置"
          >
            <el-icon :size="14"><Setting /></el-icon>
          </el-button>
        </template>

        <div class="settings-panel">
          <div class="settings-header">
            <span class="settings-title">参数配置</span>
            <span class="settings-model-name">{{ modelStore.currentModelName }}</span>
          </div>

          <div class="settings-section">
            <div class="section-title">通用参数</div>

            <div class="param-row">
              <span class="param-label">
                Temperature
                <el-tooltip content="控制生成随机性，0 更确定，1 更随机" placement="top">
                  <el-icon class="param-help"><Warning /></el-icon>
                </el-tooltip>
              </span>
              <div class="param-control">
                <el-slider
                  v-model="localTemperature"
                  :min="0"
                  :max="1"
                  :step="0.05"
                  :show-tooltip="false"
                  style="flex: 1; min-width: 80px"
                />
                <el-input-number
                  v-model="localTemperature"
                  :min="0"
                  :max="1"
                  :step="0.05"
                  :precision="2"
                  size="small"
                  style="width: 76px"
                  controls-position="right"
                />
              </div>
            </div>

            <div class="param-row">
              <span class="param-label">
                输出上限
                <el-tooltip :content="`单次生成的最大 token 数，不能超过管理员设置的上限 ${outputCeiling}`" placement="top">
                  <el-icon class="param-help"><Warning /></el-icon>
                </el-tooltip>
              </span>
              <div class="param-control">
                <el-input-number
                  v-model="localMaxTokens"
                  :min="currentOutputBounds.min"
                  :max="currentOutputBounds.max"
                  :step="256"
                  size="small"
                  style="width: 120px"
                  controls-position="right"
                />
              </div>
            </div>

            <div class="param-row">
              <span class="param-label">
                上下文窗口
                <el-tooltip content="当前会话可用的上下文 tokens。档位由管理员上限决定；窗口越大记得越多，但 Token 成本越高。" placement="top">
                  <el-icon class="param-help"><Warning /></el-icon>
                </el-tooltip>
              </span>
              <div class="param-control">
                <el-select
                  v-model="localContextWindow"
                  size="small"
                  clearable
                  :teleported="false"
                  :placeholder="`跟随上限 ${ceilingLabel}`"
                  style="width: 130px"
                >
                  <el-option
                    v-for="w in availableWindows"
                    :key="w.value"
                    :label="w.label"
                    :value="w.value"
                  />
                </el-select>
              </div>
            </div>
          </div>

          <template v-if="hasSpecialParams">
            <div class="settings-section">
              <div class="section-title">{{ modelStore.currentProvider?.label }} 专属</div>

              <template v-if="modelStore.currentProviderSpecialParams?.thinking">
                <div class="param-row">
                  <span class="param-label">
                    {{ modelStore.currentProviderSpecialParams.thinking.label }}
                    <el-tooltip :content="modelStore.currentProviderSpecialParams.thinking.description" placement="top">
                      <el-icon class="param-help"><Warning /></el-icon>
                    </el-tooltip>
                  </span>
                  <el-switch
                    :model-value="thinkingEnabled"
                    @change="handleThinkingToggle"
                  />
                </div>
              </template>

              <template v-if="modelStore.currentProviderSpecialParams?.reasoningEffort && thinkingEnabled">
                <div class="param-row">
                  <span class="param-label">
                    {{ modelStore.currentProviderSpecialParams.reasoningEffort.label }}
                    <el-tooltip :content="modelStore.currentProviderSpecialParams.reasoningEffort.description" placement="top">
                      <el-icon class="param-help"><Warning /></el-icon>
                    </el-tooltip>
                  </span>
                  <el-select
                    :model-value="reasoningEffort"
                    size="small"
                    :teleported="false"
                    style="width: 100px"
                    @update:model-value="handleReasoningEffortChange"
                  >
                    <el-option
                      v-for="opt in modelStore.currentProviderSpecialParams.reasoningEffort.options"
                      :key="opt"
                      :label="opt"
                      :value="opt"
                    />
                  </el-select>
                </div>
              </template>
            </div>
          </template>

          <div class="settings-footer">
            <el-button
              size="small"
              :loading="modelStore.isTesting"
              @click="handleTest"
            >
              <template #icon>
                <el-icon v-if="!modelStore.isTesting"><Connection /></el-icon>
              </template>
              测试连接
            </el-button>
            <div v-if="modelStore.testResult" class="test-result-inline" :class="modelStore.testResult.success ? 'success' : 'error'">
              <el-icon v-if="modelStore.testResult.success"><Check /></el-icon>
              <el-icon v-else><Warning /></el-icon>
              <span>{{ modelStore.testResult.message }}</span>
            </div>
          </div>
        </div>
      </el-popover>
    </div>
  </div>
</template>

<style scoped>
.model-selector {
  display: flex;
  flex-direction: column;
}

.selector-main {
  display: flex;
  align-items: center;
  gap: 4px;
}

.model-select {
  width: 220px;
}

.settings-trigger {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border: 1px solid var(--el-border-color) !important;
  border-radius: 6px !important;
  background: transparent !important;
  color: var(--el-text-color-secondary) !important;
  cursor: pointer;
  transition: all 0.2s;
  padding: 0 !important;
  --el-button-size: 28px;
}

.settings-trigger:hover:not(:disabled):not(.is-disabled) {
  background: var(--el-fill-color-light) !important;
  color: var(--el-color-primary) !important;
  border-color: var(--el-color-primary-light-5) !important;
}

.settings-trigger.active {
  background: var(--el-color-primary-light-9) !important;
  color: var(--el-color-primary) !important;
  border-color: var(--el-color-primary-light-5) !important;
}

.settings-trigger:disabled,
.settings-trigger.is-disabled {
  opacity: 0.5;
  cursor: not-allowed;
  background: transparent !important;
}

.settings-panel {
  padding: 4px 0;
}

.settings-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 4px 12px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  margin-bottom: 12px;
}

.settings-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.settings-model-name {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light);
  padding: 2px 8px;
  border-radius: 4px;
}

.settings-section {
  margin-bottom: 12px;
}

.settings-section:last-of-type {
  margin-bottom: 8px;
}

.section-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
  text-transform: uppercase;
  letter-spacing: 0.5px;
  margin-bottom: 8px;
  padding: 0 4px;
}

.param-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 4px;
  border-radius: 4px;
  transition: background 0.15s;
}

.param-row:hover {
  background: var(--el-fill-color-lighter);
}

.param-label {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 13px;
  color: var(--el-text-color-regular);
  white-space: nowrap;
}

.param-control {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1;
  justify-content: flex-end;
  margin-left: 12px;
}

.param-help {
  color: var(--el-text-color-placeholder);
  cursor: help;
  font-size: 12px;
}

.settings-footer {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.test-result-inline {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
}

.test-result-inline.success {
  color: var(--el-color-success);
}

.test-result-inline.error {
  color: var(--el-color-danger);
}

.selector-header {
  padding: 4px 0;
}

.group-label {
  display: flex;
  align-items: center;
  gap: 6px;
}

.group-icon {
  font-size: 16px;
}

.model-option-content {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  width: 100%;
}

.model-name {
  font-weight: 500;
  font-size: 13.5px;
  flex: 1;
  line-height: 1.4;
}

.check-icon {
  margin-left: auto;
}

@media (max-width: 768px) {
  .model-select {
    width: 180px;
  }
}
</style>

<style>
.model-selector-popper .el-select-dropdown__header {
  padding: 10px 14px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.model-selector-popper .el-select-dropdown__item {
  padding: 10px 14px;
  height: auto;
  min-height: 36px;
}

.model-selector-popper .el-select-dropdown__item.hover,
.model-selector-popper .el-select-dropdown__item:hover {
  background-color: var(--el-fill-color-light);
}

.model-selector-popper .el-select-dropdown__item.selected {
  color: var(--el-color-primary);
}

.model-settings-popover {
  padding: 16px !important;
}
</style>
