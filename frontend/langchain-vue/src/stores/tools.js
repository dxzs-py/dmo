import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import { toolsAPI } from '../api/tools'
import { useUserStore } from './user'

export const useToolsStore = defineStore('tools', () => {
  const langchainTools = ref([])
  const mcpServers = ref([])
  const l1Skills = ref([])
  const skillWarnings = ref([])

  const langchainLoading = ref(false)
  const mcpLoading = ref(false)
  const skillLoading = ref(false)

  const langchainLoaded = ref(false)
  const mcpLoaded = ref(false)
  const skillLoaded = ref(false)

  const systemLangchainTools = computed(() => langchainTools.value.filter(t => t.source === 'system'))
  const userLangchainTools = computed(() => langchainTools.value.filter(t => t.source === 'user'))
  const systemMcpServers = computed(() => mcpServers.value.filter(s => s.source === 'system'))
  const userMcpServers = computed(() => mcpServers.value.filter(s => s.source === 'user'))
  const systemSkills = computed(() => l1Skills.value.filter(s => s.source === 'system'))
  const userSkills = computed(() => l1Skills.value.filter(s => s.source === 'user'))

  const loadLangchainTools = async (force = false) => {
    if (!force && langchainLoaded.value && !langchainLoading.value) return
    langchainLoading.value = true
    try {
      const res = await toolsAPI.getToolList({ type: 'langchain' })
      const data = res.data?.data || res.data
      langchainTools.value = (data?.langchain || []).map(t => ({
        ...t,
        category: t.category || 'basic',
        visibility: t.visibility || 'selectable',
        tier: t.tier || 'standard',
      }))
      langchainLoaded.value = true
    } catch {
      langchainTools.value = []
    } finally {
      langchainLoading.value = false
    }
  }

  const loadMcpServers = async (force = false) => {
    if (!force && mcpLoaded.value && !mcpLoading.value) return
    mcpLoading.value = true
    try {
      const res = await toolsAPI.getMcpServers()
      const data = res.data?.data || res.data
      mcpServers.value = data.servers || []
      mcpLoaded.value = true
    } catch {
      mcpServers.value = []
    } finally {
      mcpLoading.value = false
    }
  }

  const loadSkills = async (force = false) => {
    if (!force && skillLoaded.value && !skillLoading.value) return
    skillLoading.value = true
    try {
      const res = await toolsAPI.getSkills()
      const data = res.data?.data || res.data
      l1Skills.value = data?.skills || []
      skillWarnings.value = data?.warnings || []
      skillLoaded.value = true
    } catch {
      l1Skills.value = []
      skillWarnings.value = []
    } finally {
      skillLoading.value = false
    }
  }

  const invalidateLangchainTools = () => { langchainLoaded.value = false }
  const invalidateMcpServers = () => { mcpLoaded.value = false }
  const invalidateSkills = () => { skillLoaded.value = false }

  const clearAll = () => {
    langchainTools.value = []
    mcpServers.value = []
    l1Skills.value = []
    skillWarnings.value = []
    langchainLoaded.value = false
    mcpLoaded.value = false
    skillLoaded.value = false
  }

  // 登出时清除所有工具数据，防止跨用户数据泄露
  const userStore = useUserStore()
  watch(() => userStore.isLoggedIn, (newVal) => {
    if (!newVal) {
      clearAll()
    }
  })

  return {
    langchainTools,
    mcpServers,
    l1Skills,
    skillWarnings,
    langchainLoading,
    mcpLoading,
    skillLoading,
    systemLangchainTools,
    userLangchainTools,
    systemMcpServers,
    userMcpServers,
    systemSkills,
    userSkills,
    loadLangchainTools,
    loadMcpServers,
    loadSkills,
    invalidateLangchainTools,
    invalidateMcpServers,
    invalidateSkills,
    clearAll,
  }
})
