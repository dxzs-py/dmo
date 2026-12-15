import { apiClient } from './axios'

export const toolsAPI = {
  getMcpTools(params = {}) { return apiClient.get('/tools/mcp/tools/', { params }) },
  testMcpServer(serverName) { return apiClient.post(`/tools/mcp/servers/${encodeURIComponent(serverName)}/test/`) },
  getMcpServers() { return apiClient.get('/tools/mcp/servers/') },
  addMcpServer(data) { return apiClient.post('/tools/mcp/servers/', data) },
  updateMcpServer(data) {
    const { name, ...rest } = data
    return apiClient.put(`/tools/mcp/servers/${encodeURIComponent(name)}/`, rest)
  },
  deleteMcpServer(name) { return apiClient.delete(`/tools/mcp/servers/${encodeURIComponent(name)}/`) },
  getToolList(params = {}) { return apiClient.get('/tools/list/', { params }) },
  getToolMeta() { return apiClient.get('/tools/meta/') },
  uploadTool(data) { return apiClient.post('/tools/custom/', data) },
  getCustomTools() { return apiClient.get('/tools/custom/') },
  deleteCustomTool(data) { return apiClient.delete(`/tools/custom/${encodeURIComponent(data.name)}/`) },
  updateCustomTool(data) {
    const { name, ...rest } = data
    return apiClient.put(`/tools/custom/${encodeURIComponent(name)}/`, rest)
  },
  // Skill（文件系统发现，上传走 OS 不写库）
  getSkills() { return apiClient.get('/tools/skills/') },
  uploadSkill(formData) { return apiClient.post('/tools/skills/', formData, { headers: { 'Content-Type': 'multipart/form-data' } }) },
  getSkillDetail(name) { return apiClient.get(`/tools/skills/${encodeURIComponent(name)}/`) },
  deleteSkill(name) { return apiClient.delete(`/tools/skills/${encodeURIComponent(name)}/`) },
  getSkillDebug() { return apiClient.get('/tools/skills/debug/') },
}
