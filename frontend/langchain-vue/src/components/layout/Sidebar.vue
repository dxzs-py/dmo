<script setup>
import { useRouter, useRoute } from 'vue-router'
import { useSessionStore } from '../../stores/session'
import { 
  ChatDotRound, 
  Document, 
  Management, 
  Reading, 
  Setting, 
  Plus,
  Close,
  Search,
  DataAnalysis,
  FolderOpened,
  Files,
  EditPen
} from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { confirmDelete } from '../../utils/dialog'
import { computed, ref, nextTick } from 'vue'
import { logger } from '../../utils/logger'

const props = defineProps({
  // 自定义导航菜单项
  menuItems: {
    type: Array,
    default: null
  },
  // 是否显示会话列表
  showSessions: {
    type: Boolean,
    default: true
  },
  // 是否可以折叠
  collapsible: {
    type: Boolean,
    default: true
  },
  // 折叠状态
  collapsed: {
    type: Boolean,
    default: false
  }
})

const router = useRouter()
const route = useRoute()
const sessionStore = useSessionStore()

const showSearch = ref(false)
const searchQuery = ref('')
const sidebarEl = ref(null)
const editingSessionId = ref(null)
const editingTitle = ref('')

// 默认导航菜单项
const defaultMenuItems = [
  { index: '/chat', label: '智能聊天', icon: ChatDotRound },
  { index: '/rag', label: 'RAG 知识库', icon: Document },
  { index: '/knowledge', label: '知识库管理', icon: FolderOpened },
  { index: '/workflows', label: '学习工作流', icon: Management },
  { index: '/deep-research', label: '深度研究', icon: Reading },
  { index: '/dashboard', label: '数据分析', icon: DataAnalysis },
  { index: '/attachments', label: '附件管理', icon: Files },
  { index: '/settings', label: '设置', icon: Setting },
]

// 使用自定义菜单或默认菜单
const menuItems = computed(() => props.menuItems || defaultMenuItems)

const handleMenuSelect = (index) => {
  router.push(index)
}

const handleNewChat = () => {
  sessionStore.createNewSession('agent')
  if (route.path !== '/chat') {
    router.push('/chat')
  }
}

const handleSessionClick = async (sessionId) => {
  await sessionStore.switchSession(sessionId)
  if (route.path !== '/chat') {
    router.push('/chat')
  }
}

const handleStartRename = async (session) => {
  editingSessionId.value = session.id
  editingTitle.value = session.title || ''
  await nextTick()
  const input = sidebarEl.value?.querySelector('.session-rename-input')
  input?.focus()
  input?.select()
}

const handleCancelRename = () => {
  editingSessionId.value = null
  editingTitle.value = ''
}

const handleSubmitRename = async (session) => {
  if (editingSessionId.value !== session.id) return
  const nextTitle = editingTitle.value.trim()
  const currentTitle = (session.title || '').trim()
  if (!nextTitle) {
    ElMessage.warning('会话标题不能为空')
    return
  }
  if (nextTitle === currentTitle) {
    handleCancelRename()
    return
  }
  editingSessionId.value = null
  editingTitle.value = ''
  await sessionStore.updateSessionTitle(session.id, nextTitle)
  ElMessage.success('会话已重命名')
}

const handleRenameKeydown = (event, session) => {
  if (event.key === 'Enter') {
    event.preventDefault()
    handleSubmitRename(session)
  } else if (event.key === 'Escape') {
    event.preventDefault()
    handleCancelRename()
  }
}

const handleDeleteSession = async (sessionId) => {
  const target = sessionStore.sessions?.find((s) => s.id === sessionId)
  const title = target?.title?.trim() || '未命名会话'
  try {
    await confirmDelete(`确定要删除会话「${title}」吗？此操作不可恢复。`, { confirmButtonText: '确定删除' })
    await sessionStore.deleteSession(sessionId)
    ElMessage.success('会话已删除')
  } catch (err) {
    // 用户取消删除确认或删除失败时保持现状，仅记录
    logger.debug('[Sidebar] 删除会话操作被取消或失败:', err)
  }
}

function getTimeGroup(timestamp) {
  const now = Date.now()
  const date = new Date(timestamp)
  const today = new Date(now)
  const diffDays = Math.floor((today.setHours(0,0,0,0) - new Date(date).setHours(0,0,0,0)) / (1000 * 60 * 60 * 24))
  
  if (diffDays === 0) return 'today'
  if (diffDays === 1) return 'yesterday'
  if (diffDays < 7) return 'week'
  if (diffDays < 30) return 'month'
  return 'older'
}

const timeGroupLabels = {
  today: '今天',
  yesterday: '昨天',
  week: '近7天',
  month: '近30天',
  older: '更早',
}

const filteredSessions = computed(() => {
  const sessions = sessionStore.sessions
  if (!searchQuery.value.trim()) return sessions
  const q = searchQuery.value.toLowerCase()
  return sessions.filter(s =>
    s.title?.toLowerCase().includes(q)
  )
})

const groupedSessions = computed(() => {
  const groups = {}
  const sessions = filteredSessions.value
  for (const session of sessions) {
    const group = getTimeGroup(session.updatedAt || session.createdAt)
    if (!groups[group]) groups[group] = []
    groups[group].push(session)
  }
  return groups
})

const handleToggleSearch = () => {
  showSearch.value = !showSearch.value
  if (!showSearch.value) searchQuery.value = ''
}
</script>

<template>
  <div ref="sidebarEl" class="app-sidebar" :class="{ 'sidebar-collapsed': collapsed }">
    <div v-if="!collapsed" class="sidebar-top">
      <button class="sidebar-new-chat-btn" @click="handleNewChat">
        <el-icon><Plus /></el-icon>
        <span>新建对话</span>
      </button>
      <button v-if="showSessions" class="sidebar-icon-btn" :title="showSearch ? '关闭搜索' : '搜索会话'" @click="handleToggleSearch">
        <el-icon><Search /></el-icon>
      </button>
    </div>
    
    <div v-if="showSearch && !collapsed && showSessions" class="sidebar-search">
      <el-input
        v-model="searchQuery"
        placeholder="搜索会话..."
        clearable
        size="small"
        :prefix-icon="Search"
      />
    </div>
    
    <div v-if="!collapsed && showSessions" class="sidebar-sessions">
      <template v-for="(sessions, group) in groupedSessions" :key="group">
        <div class="session-group">
          <div class="session-group-label">{{ timeGroupLabels[group] }}</div>
          <div
            v-for="session in sessions"
            :key="session.id"
            :class="['session-item', { active: session.id === sessionStore.currentSessionId }]"
            @click="handleSessionClick(session.id)"
          >
            <div class="session-item-content">
              <input
                v-if="editingSessionId === session.id"
                v-model="editingTitle"
                class="session-rename-input"
                type="text"
                maxlength="200"
                aria-label="重命名会话"
                @click.stop
                @keydown="handleRenameKeydown($event, session)"
                @blur="handleSubmitRename(session)"
              />
              <div v-else class="session-item-title">{{ session.title || '新对话' }}</div>
            </div>
            <div class="session-actions">
              <button
                v-if="editingSessionId !== session.id"
                class="session-action-btn session-rename-btn"
                title="重命名"
                aria-label="重命名会话"
                @click.stop="handleStartRename(session)"
              >
                <el-icon :size="12"><EditPen /></el-icon>
              </button>
              <button
                class="session-action-btn session-delete-btn"
                title="删除会话"
                aria-label="删除会话"
                @click.stop="handleDeleteSession(session.id)"
              >
                <el-icon :size="12"><Close /></el-icon>
              </button>
            </div>
          </div>
        </div>
      </template>

      <div v-if="filteredSessions.length === 0" class="sidebar-empty">
        <span>{{ searchQuery ? '未找到匹配的会话' : '暂无会话' }}</span>
      </div>
    </div>
    
    <div class="sidebar-bottom">
      <div v-if="!collapsed" class="sidebar-nav-items">
        <button
v-for="item in menuItems" :key="item.index" 
                class="sidebar-nav-btn" 
                :class="{ active: route.path === item.index }"
                @click="handleMenuSelect(item.index)">
          <el-icon><component :is="item.icon" /></el-icon>
          <span>{{ item.label }}</span>
        </button>
      </div>
      <div v-else class="sidebar-collapsed-nav">
        <button
v-for="item in menuItems" :key="item.index" 
                v-memo="[route.path === item.index]" 
                class="sidebar-nav-btn"
                :class="{ active: route.path === item.index }"
                @click="handleMenuSelect(item.index)">
          <el-icon><component :is="item.icon" /></el-icon>
        </button>
      </div>
      
      <!-- Collapsed mode -->
      <div v-if="collapsed" class="sidebar-collapsed-buttons">
        <button v-if="showSessions" class="sidebar-collapsed-btn" @click="handleNewChat">
          <el-icon><Plus /></el-icon>
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.app-sidebar {
  width: 260px;
  min-width: 260px;
  height: 100%;
  display: flex;
  flex-direction: column;
  background-color: var(--el-bg-color-page);
  border-right: 1px solid var(--el-border-color-lighter);
  overflow: hidden;
  transition: width 0.3s ease;
}

.app-sidebar.sidebar-collapsed {
  width: 64px;
  min-width: 64px;
}

.sidebar-top {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.sidebar-new-chat-btn {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 10px 16px;
  border-radius: 10px;
  border: 1px solid var(--el-border-color);
  background: var(--el-bg-color);
  color: var(--el-text-color-primary);
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.2s;
}

.sidebar-new-chat-btn:hover {
  background: var(--el-fill-color-light);
  border-color: var(--el-color-primary-light-5);
}

.sidebar-icon-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: 8px;
  border: none;
  background: transparent;
  color: var(--el-text-color-secondary);
  cursor: pointer;
  transition: all 0.2s;
}

.sidebar-icon-btn:hover {
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
}

.sidebar-search {
  padding: 8px 12px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.sidebar-sessions {
  flex: 1;
  overflow-y: auto;
  padding: 8px;
  scrollbar-width: thin;
  scrollbar-color: var(--el-border-color) transparent;
}

.sidebar-sessions::-webkit-scrollbar {
  width: 4px;
}

.sidebar-sessions::-webkit-scrollbar-thumb {
  background-color: var(--el-border-color);
  border-radius: 2px;
}

.session-group {
  margin-bottom: 4px;
}

.session-group-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
  padding: 8px 8px 4px;
  letter-spacing: 0.3px;
}

.session-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 10px;
  border-radius: 8px;
  cursor: pointer;
  transition: all 0.15s;
  gap: 8px;
}

.session-item:hover {
  background-color: var(--el-fill-color-light);
}

.session-item.active {
  background-color: var(--el-color-primary-light-9);
}

.session-item-content {
  flex: 1;
  min-width: 0;
}

.session-item-title {
  font-size: 13px;
  color: var(--el-text-color-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  line-height: 1.4;
}

.session-rename-input {
  width: 100%;
  box-sizing: border-box;
  padding: 2px 4px;
  border: 1px solid var(--el-color-primary);
  border-radius: 4px;
  background: var(--el-bg-color);
  color: var(--el-text-color-primary);
  font-size: 13px;
  line-height: 1.4;
  outline: none;
  box-shadow: 0 0 0 1px color-mix(in srgb, var(--el-color-primary) 20%, transparent);
}

.session-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.session-action-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: none;
  border-radius: 4px;
  background: transparent;
  color: var(--el-text-color-placeholder);
  cursor: pointer;
  opacity: 0.4;
  transition: all 0.15s;
  flex-shrink: 0;
}

.session-item:hover .session-action-btn {
  opacity: 1;
}

.session-rename-btn:hover {
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}

.session-delete-btn:hover {
  background: var(--el-color-danger-light-9);
  color: var(--el-color-danger);
}

.sidebar-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 32px 16px;
  font-size: 13px;
  color: var(--el-text-color-placeholder);
}

.sidebar-bottom {
  border-top: 1px solid var(--el-border-color-lighter);
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex-shrink: 0;
}

.sidebar-nav-items {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sidebar-nav-btn {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 8px;
  border: none;
  background: transparent;
  color: var(--el-text-color-regular);
  font-size: 13px;
  cursor: pointer;
  transition: all 0.15s;
  width: 100%;
  text-align: left;
}

.sidebar-nav-btn:hover {
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
}

.sidebar-nav-btn.active {
  background-color: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}



.sidebar-collapsed-nav {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sidebar-collapsed-buttons {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding-top: 8px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.sidebar-collapsed-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  border: 1px solid var(--el-border-color);
  background: var(--el-bg-color);
  color: var(--el-text-color-primary);
  cursor: pointer;
  transition: all 0.2s;
}

.sidebar-collapsed-btn:hover {
  background: var(--el-fill-color-light);
  border-color: var(--el-color-primary-light-5);
}

@media (max-width: 1024px) {
  .app-sidebar {
    width: 220px;
    min-width: 220px;
  }

  .app-sidebar.sidebar-collapsed {
    width: 56px;
    min-width: 56px;
  }
}

@media (max-width: 768px) {
  .app-sidebar {
    width: 260px;
    min-width: 260px;
  }

  .app-sidebar.sidebar-collapsed {
    width: 0;
    min-width: 0;
    border-right: none;
  }
}
</style>
