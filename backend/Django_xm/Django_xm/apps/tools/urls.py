from django.urls import path

from . import views_mcp

app_name = "tools"

urlpatterns = [
    # MCP 只读端点（保留）
    path("mcp/tools/", views_mcp.McpToolsView.as_view(), name="mcp_tools"),
    # MCP Server 资源（显式动作路由须先于 <str:name> 注册，避免被当作资源名吞掉）
    path("mcp/servers/", views_mcp.McpServerView.as_view(), name="mcp_servers"),
    path("mcp/servers/<str:name>/test/", views_mcp.McpServerTestView.as_view(), name="mcp_server_test"),
    path("mcp/servers/<str:name>/", views_mcp.McpServerDetailView.as_view(), name="mcp_server_detail"),
    # 工具汇总与元数据（保留）
    path("list/", views_mcp.ToolListView.as_view(), name="tools_list"),
    path("meta/", views_mcp.ToolMetaView.as_view(), name="tools_meta"),
    # 自定义工具资源
    path("custom/", views_mcp.CustomToolView.as_view(), name="custom_tools_list"),
    path("custom/<str:name>/", views_mcp.CustomToolDetailView.as_view(), name="custom_tool_detail"),
    # Skill 资源（文件系统发现，上传走 OS 不写库）
    path("skills/debug/", views_mcp.SkillDebugView.as_view(), name="skill_debug"),
    path("skills/", views_mcp.SkillView.as_view(), name="skills_list"),
    path("skills/<str:name>/", views_mcp.SkillDetailView.as_view(), name="skill_detail"),
]
