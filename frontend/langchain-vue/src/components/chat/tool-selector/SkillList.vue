<script setup>
import { ref, computed, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Delete, View, Refresh, Upload } from '@element-plus/icons-vue'
import { useToolsStore } from '../../../stores/tools'
import { toolsAPI } from '../../../api/tools'
import { extractErrorMessage } from '../../../utils/apiErrorHandler'

const toolsStore = useToolsStore()
const emit = defineEmits(['dialog-visibility-change'])

const l1Skills = computed(() => toolsStore.l1Skills)
const skillWarnings = computed(() => toolsStore.skillWarnings)
const skillLoading = computed(() => toolsStore.skillLoading)
const systemSkills = computed(() => toolsStore.systemSkills)
const userSkills = computed(() => toolsStore.userSkills)

const showUpload = ref(false)
const previewVisible = ref(false)
const previewTitle = ref('')
const previewContent = ref('')
const uploadFile = ref(null)
const uploading = ref(false)

const fetchSkills = (force = false) => toolsStore.loadSkills(force)
fetchSkills()

watch([showUpload, previewVisible], ([a, b]) => emit('dialog-visibility-change', a || b))

function openUploadDialog() {
  uploadFile.value = null
  showUpload.value = true
}
defineExpose({ openUploadDialog })

async function submitUpload() {
  if (!uploadFile.value) {
    ElMessage.warning('请选择 ZIP 文件')
    return
  }
  uploading.value = true
  try {
    const form = new FormData()
    form.append('file', uploadFile.value)
    await toolsAPI.uploadSkill(form)
    ElMessage.success('技能上传成功')
    showUpload.value = false
    await fetchSkills(true)
  } catch (e) {
    ElMessage.error('上传失败：' + extractErrorMessage(e))
  } finally {
    uploading.value = false
  }
}

async function previewSkill(skill) {
  try {
    const res = await toolsAPI.getSkillDetail(skill.name)
    previewTitle.value = `技能：${skill.name}`
    previewContent.value = res.data?.data?.instructions || '无指令内容'
    previewVisible.value = true
  } catch (e) {
    ElMessage.error('预览失败：' + extractErrorMessage(e))
  }
}

async function deleteSkill(skill) {
  try {
    await ElMessageBox.confirm(`确定卸载技能 "${skill.name}"？`, '确认', { type: 'warning' })
  } catch { return }
  try {
    await toolsAPI.deleteSkill(skill.name)
    ElMessage.success(`技能 "${skill.name}" 已卸载`)
    await fetchSkills(true)
  } catch (e) {
    ElMessage.error('卸载失败：' + extractErrorMessage(e))
  }
}
</script>

<template>
  <div>
    <div class="skill-hint">技能来自文件系统，默认全部可用，无需勾选。模型会在匹配场景时自动调用。</div>

    <div v-if="skillWarnings.length > 0" class="skill-warnings">
      <div class="warnings-title">以下技能不可用：</div>
      <div v-for="(warning, idx) in skillWarnings" :key="idx" class="warning-item">{{ warning }}</div>
    </div>

    <div v-if="skillLoading" class="tool-loading">
      <el-icon class="is-loading"><Refresh /></el-icon> 加载中...
    </div>
    <div v-else-if="l1Skills.length === 0 && skillWarnings.length === 0" class="tool-empty">暂无可用技能</div>
    <div v-else class="tool-list">
      <div v-if="systemSkills.length > 0" class="tool-group">
        <div class="tool-group-label">系统技能</div>
        <div v-for="skill in systemSkills" :key="skill.name" class="tool-item">
          <div class="tool-info">
            <span class="tool-name">{{ skill.name }}</span>
            <span v-if="skill.description" class="tool-desc">{{ skill.description }}</span>
          </div>
          <div class="tool-actions">
            <el-button size="small" circle text title="预览" @click.stop="previewSkill(skill)">
              <el-icon><View /></el-icon>
            </el-button>
          </div>
        </div>
      </div>

      <div v-if="userSkills.length > 0" class="tool-group">
        <div class="tool-group-label">用户技能</div>
        <div v-for="skill in userSkills" :key="skill.name" class="tool-item">
          <div class="tool-info">
            <span class="tool-name">{{ skill.name }}</span>
            <span v-if="skill.description" class="tool-desc">{{ skill.description }}</span>
          </div>
          <div class="tool-actions">
            <el-button size="small" circle text title="预览" @click.stop="previewSkill(skill)">
              <el-icon><View /></el-icon>
            </el-button>
            <el-button size="small" circle text type="danger" title="卸载" @click.stop="deleteSkill(skill)">
              <el-icon><Delete /></el-icon>
            </el-button>
          </div>
        </div>
      </div>
    </div>

    <el-dialog v-model="showUpload" title="上传技能包（ZIP）" width="480px" append-to-body>
      <div class="upload-hint">ZIP 内需包含 &lt;name&gt;/SKILL.md，支持 references/、scripts/、assets/ 附属目录。上传后落到你的用户技能目录，立即可用。</div>
      <el-upload
        :auto-upload="false"
        :limit="1"
        accept=".zip"
        :on-change="(file) => { uploadFile = file.raw }"
      >
        <el-button type="primary" :icon="Upload">选择 ZIP 文件</el-button>
      </el-upload>
      <template #footer>
        <el-button @click="showUpload = false">取消</el-button>
        <el-button type="primary" :loading="uploading" @click="submitUpload">上传</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="previewVisible" :title="previewTitle" width="640px" append-to-body>
      <pre class="preview-body">{{ previewContent }}</pre>
    </el-dialog>
  </div>
</template>

<style scoped>
.skill-hint {
  padding: 8px 12px;
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--muted-foreground);
  background: var(--muted);
  border-radius: 6px;
}

.skill-warnings {
  padding: 8px 12px;
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9);
  border-radius: 6px;
}

.warnings-title { font-weight: 600; margin-bottom: 4px; }
.warning-item { word-break: break-word; }

.tool-list { max-height: 340px; overflow-y: auto; }
.tool-group + .tool-group { margin-top: 12px; }
.tool-group-label { padding: 4px 0; font-size: 12px; color: var(--muted-foreground); }
.tool-item { display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-radius: 6px; }
.tool-item:hover { background: var(--accent); }
.tool-info { display: flex; flex-direction: column; gap: 2px; min-width: 0; flex: 1; }
.tool-name { font-size: 13px; font-weight: 600; }
.tool-desc { font-size: 12px; color: var(--muted-foreground); white-space: normal; word-break: break-word; }
.tool-actions { display: flex; gap: 2px; }
.tool-loading, .tool-empty { padding: 16px; text-align: center; font-size: 12px; color: var(--muted-foreground); }
.upload-hint { font-size: 12px; color: var(--muted-foreground); margin-bottom: 12px; }
.preview-body { max-height: 60vh; overflow: auto; white-space: pre-wrap; word-break: break-word; font-size: 12px; }
</style>
