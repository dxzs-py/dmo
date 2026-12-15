"""tools app REST 资源化路由与视图测试（dj-06 回归）。

覆盖：
- 旧动词路由不可达（POST add/update/delete/toggle/create/upload 等；path 参数化后
  动词名命中同名资源路由返回 405，未匹配任何路由返回 404——均代表旧端点已死）
- 两组可写资源（McpServer / CustomTool）的 POST/PUT/DELETE 路径可达；
  Skill 为只读取自文件系统 L1 清单的 GET 端点，无写操作
- name 字符集边界校验（创建入口拒绝 "/" 等路径不安全字符，返回 400）
- 限流类按方法挂载（GET=MetaRateThrottle / POST=SensitiveOperationRateThrottle /
  其余回退全局 DEFAULT_THROTTLE_CLASSES，与合并前各独立视图一致）

运行（backend/Django_xm 目录，conda env langchain_xm）：
    python manage.py test Django_xm.apps.tools.tests.test_views_rest --noinput
"""

import os
from typing import ClassVar
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory

from Django_xm.apps.core.throttling import (
    AnonymousRateThrottle,
    MetaRateThrottle,
    SensitiveOperationRateThrottle,
    UserRateThrottle,
)
from Django_xm.apps.tools import views_mcp
from Django_xm.apps.tools.models import CustomTool, ToolCategory

TOOLS_URL = "/api/v1/tools/"

# 通过 compile 语法校验的最小 @tool 代码（@tool 未定义也无妨，compile 只查语法）
VALID_TOOL_CODE = "@tool\ndef demo_tool(query: str) -> str:\n    '''demo tool'''\n    return query\n"


class ToolsRestTestBase(TestCase):
    """公共 setUp：认证客户端 + general 分类兜底。"""

    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(username="restuser", password="pw123456")
        self.client.force_authenticate(user=self.user)
        self.category, _ = ToolCategory.objects.get_or_create(code="general", defaults={"name": "通用"})


class OldVerbRoutesRemovedTests(ToolsRestTestBase):
    """旧动词路由与旧动词视图直接删除，不留兼容层。"""

    def test_old_verb_routes_unavailable(self):
        """旧动词端点全部不可用（404=路由不存在 / 405=命中同名资源路由但方法不允许）。"""
        cases = [
            # (method, path, 期望状态码)
            ("POST", "mcp/test/", 404),  # 旧集合动作路径，不匹配任何新路由
            ("POST", "mcp/servers/add/", 405),  # 命中 mcp/servers/<str:name>/（name="add"）
            ("POST", "mcp/servers/update/", 405),
            ("POST", "mcp/servers/delete/", 405),
            ("POST", "mcp/servers/toggle/", 405),
            ("POST", "upload/", 404),  # 旧 CustomTool 创建路径
            ("POST", "custom/delete/", 405),
            ("POST", "custom/toggle/", 405),
            ("POST", "custom/update/", 405),
            ("POST", "skills/create/", 405),  # 命中 skills/<name>/，POST 不被详情视图允许
            ("POST", "skills/update/", 405),
            ("POST", "skills/delete/", 405),
            ("POST", "skills/upload/", 405),
            ("POST", "skills/packages/", 405),
        ]
        for method, path, expected in cases:
            with self.subTest(path=path):
                resp = getattr(self.client, method.lower())(f"{TOOLS_URL}{path}", {}, format="json")
                self.assertEqual(resp.status_code, expected, resp.content)

    def test_old_verb_view_classes_removed(self):
        """旧动词 View 类已删除。"""
        removed = [
            "McpServerAddView",
            "McpServerUpdateView",
            "McpServerDeleteView",
            "McpServerToggleView",
            "McpServerListView",
            "ToolUploadView",
            "CustomToolListView",
            "CustomToolDeleteView",
            "CustomToolToggleView",
            "CustomToolUpdateView",
            "SkillCreateView",
            "SkillDeleteView",
            "SkillUpdateView",
            "SkillPackageListView",
            "SkillPackageUploadView",
        ]
        for name in removed:
            self.assertFalse(hasattr(views_mcp, name), f"旧视图类 {name} 应已删除")


class McpServerResourceTests(ToolsRestTestBase):
    """McpServer 资源：POST /mcp/servers/、PUT|DELETE /mcp/servers/{name}/。"""

    ADD_RESULT: ClassVar[dict] = {
        "success": True,
        "message": "MCP Server 'demo' 添加成功",
        "data": {"name": "demo", "transport": "sse", "url": "https://example.com/sse"},
    }

    def test_create_server(self):
        with mock.patch("Django_xm.apps.tools.managers.McpToolManager") as mock_manager_cls:
            mock_manager_cls.return_value.add_server.return_value = self.ADD_RESULT
            resp = self.client.post(
                f"{TOOLS_URL}mcp/servers/",
                {"name": "demo", "transport": "sse", "url": "https://example.com/sse"},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertIn("code", body)
        self.assertIn("message", body)
        self.assertEqual(body["data"], self.ADD_RESULT["data"])
        mock_manager_cls.return_value.add_server.assert_called_once()
        args, _ = mock_manager_cls.return_value.add_server.call_args
        self.assertEqual(args[1]["name"], "demo")

    def test_create_server_rejects_unsafe_name(self):
        with mock.patch("Django_xm.apps.tools.managers.McpToolManager") as mock_manager_cls:
            resp = self.client.post(
                f"{TOOLS_URL}mcp/servers/",
                {"name": "evil/server", "transport": "sse", "url": "https://example.com/sse"},
                format="json",
            )

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("路径不安全字符", str(resp.json()["data"]["details"]["name"]))
        mock_manager_cls.return_value.add_server.assert_not_called()

    def test_create_server_accepts_chinese_name(self):
        with mock.patch("Django_xm.apps.tools.managers.McpToolManager") as mock_manager_cls:
            mock_manager_cls.return_value.add_server.return_value = self.ADD_RESULT
            resp = self.client.post(
                f"{TOOLS_URL}mcp/servers/",
                {"name": "中文服务", "transport": "sse", "url": "https://example.com/sse"},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.content)

    def test_update_server_uses_path_name(self):
        """PUT 端点 name 以 path 为准，body 不再需要携带 name。"""
        update_result = {
            "success": True,
            "message": "MCP Server 'demo' 更新成功",
            "data": {"name": "demo", "transport": "sse", "url": "https://example.com/v2"},
        }
        with mock.patch("Django_xm.apps.tools.managers.McpToolManager") as mock_manager_cls:
            mock_manager_cls.return_value.update_server.return_value = update_result
            resp = self.client.put(
                f"{TOOLS_URL}mcp/servers/demo/",
                {"transport": "sse", "url": "https://example.com/v2"},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["data"], update_result["data"])
        args, _ = mock_manager_cls.return_value.update_server.call_args
        self.assertEqual(args[1]["name"], "demo")

    def test_update_server_body_name_is_ignored(self):
        with mock.patch("Django_xm.apps.tools.managers.McpToolManager") as mock_manager_cls:
            mock_manager_cls.return_value.update_server.return_value = {
                "success": True,
                "message": "ok",
                "data": {"name": "demo"},
            }
            self.client.put(
                f"{TOOLS_URL}mcp/servers/demo/",
                {"name": "other", "transport": "sse", "url": "https://example.com/sse"},
                format="json",
            )

        args, _ = mock_manager_cls.return_value.update_server.call_args
        self.assertEqual(args[1]["name"], "demo", "body 携带的 name 必须被 path 覆盖")

    def test_delete_server(self):
        with mock.patch("Django_xm.apps.tools.managers.McpToolManager") as mock_manager_cls:
            mock_manager_cls.return_value.delete_user_tool.return_value = {"success": True, "message": "已删除"}
            resp = self.client.delete(f"{TOOLS_URL}mcp/servers/demo/")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIsNone(resp.json()["data"])
        mock_manager_cls.return_value.delete_user_tool.assert_called_once_with("demo", self.user)

    def test_server_test_action(self):
        """POST /mcp/servers/{name}/test/ 仅测已保存的 active server。"""
        test_data = {
            "server": "demo",
            "transport": "sse",
            "connected": True,
            "tools": [{"name": "t1", "description": ""}],
            "tool_count": 1,
        }
        with (
            mock.patch.object(
                views_mcp,
                "_get_merged_mcp_servers",
                return_value=[{"name": "demo", "transport": "sse", "url": "https://example.com/sse"}],
            ),
            mock.patch.object(views_mcp, "_test_mcp_server"),
            mock.patch.object(views_mcp, "run_async", return_value=test_data),
        ):
            resp = self.client.post(f"{TOOLS_URL}mcp/servers/demo/test/")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["data"], test_data)

    def test_server_test_action_not_found(self):
        with mock.patch.object(views_mcp, "_get_merged_mcp_servers", return_value=[]):
            resp = self.client.post(f"{TOOLS_URL}mcp/servers/ghost/test/")

        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertIn("未找到 MCP Server", resp.json()["message"])


class CustomToolResourceTests(ToolsRestTestBase):
    """CustomTool 资源：POST /custom/（原 /upload/）、PUT|DELETE /custom/{name}/。"""

    def test_upload_tool(self):
        resp = self.client.post(
            f"{TOOLS_URL}custom/",
            {"name": "demo-tool", "code": VALID_TOOL_CODE, "description": "demo"},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()["data"]
        self.assertEqual(
            sorted(data.keys()),
            ["approval_status", "description", "id", "name", "status"],
        )
        self.assertEqual(data["name"], "demo-tool")
        self.assertEqual(data["approval_status"], "pending")
        self.assertTrue(CustomTool.objects.filter(user=self.user, name="demo-tool").exists())

    def test_upload_tool_rejects_unsafe_name(self):
        resp = self.client.post(
            f"{TOOLS_URL}custom/",
            {"name": "evil/tool", "code": VALID_TOOL_CODE},
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("路径不安全字符", str(resp.json()["data"]["details"]["name"]))
        self.assertFalse(CustomTool.objects.filter(user=self.user, name="evil/tool").exists())

    def test_update_tool(self):
        CustomTool.objects.create(
            user=self.user,
            name="demo-tool",
            code=VALID_TOOL_CODE,
            tool_type="langchain",
            category=self.category,
            source="user",
        )
        resp = self.client.put(
            f"{TOOLS_URL}custom/demo-tool/",
            {"description": "updated"},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        # R3 1.3：PUT 响应携带 approval_status
        self.assertEqual(
            resp.json()["data"],
            {"name": "demo-tool", "description": "updated", "status": "active", "approval_status": "pending"},
        )

    def test_update_tool_not_found(self):
        resp = self.client.put(f"{TOOLS_URL}custom/ghost/", {"description": "x"}, format="json")
        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertIn("未找到自定义工具", resp.json()["message"])

    def test_delete_tool(self):
        with mock.patch("Django_xm.apps.tools.managers.LangChainToolManager") as mock_manager_cls:
            mock_manager_cls.return_value.delete_user_tool.return_value = {"success": True, "message": "已删除"}
            resp = self.client.delete(f"{TOOLS_URL}custom/demo-tool/")

        self.assertEqual(resp.status_code, 200, resp.content)
        mock_manager_cls.return_value.delete_user_tool.assert_called_once_with("demo-tool", self.user)



class SkillViewTests(ToolsRestTestBase):
    """Skill 集合：GET L1 清单 / POST 上传 ZIP（落 FS 不写库）。

    POST 以 mock loader 隔离文件系统，仅断言视图契约：入参校验、成功/失败响应。
    真实解压与安全约束由 loader 单测覆盖。
    """

    def test_get_skills_returns_l1_items(self):
        with mock.patch("Django_xm.apps.tools.skills.manifest.get_discovery_result") as mock_disc:
            from Django_xm.apps.tools.skills.discovery import DiscoveryResult, SkillMetadata
            from pathlib import Path

            mock_disc.return_value = DiscoveryResult(
                skills=[SkillMetadata("demo", "演示技能", "system", Path("/tmp/demo/SKILL.md"))],
                warnings=[],
            )
            resp = self.client.get(f"{TOOLS_URL}skills/")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["data"]["total"], 1)
        self.assertEqual(body["data"]["skills"][0]["name"], "demo")
        self.assertNotIn("body", body["data"]["skills"][0])

    def test_upload_requires_zip_file(self):
        resp = self.client.post(f"{TOOLS_URL}skills/", {}, format="multipart")
        self.assertEqual(resp.status_code, 400)

    def test_upload_rejects_non_zip(self):
        uploaded = SimpleUploadedFile("skill.txt", b"not a zip", content_type="text/plain")
        resp = self.client.post(f"{TOOLS_URL}skills/", {"file": uploaded}, format="multipart")
        self.assertEqual(resp.status_code, 400)

    def test_upload_calls_install_skill_package(self):
        uploaded = SimpleUploadedFile("skill.zip", b"zip-bytes", content_type="application/zip")
        with mock.patch("Django_xm.apps.tools.skills.loader.SkillLoader") as mock_cls:
            mock_cls.return_value.install_skill_package.return_value = (
                True, "安装成功", {"name": "demo", "source": "user"}
            )
            resp = self.client.post(f"{TOOLS_URL}skills/", {"file": uploaded}, format="multipart")
        self.assertEqual(resp.status_code, 200, resp.content)
        args, kwargs = mock_cls.return_value.install_skill_package.call_args
        self.assertEqual(args[1], self.user.id)
        self.assertEqual(kwargs, {"source": "user"})

    def test_put_not_allowed(self):
        resp = self.client.put(f"{TOOLS_URL}skills/", {}, format="json")
        self.assertEqual(resp.status_code, 405)


class SkillDetailViewTests(ToolsRestTestBase):
    """Skill 单资源：GET 预览 / DELETE 卸载。"""

    def test_preview_returns_instructions(self):
        with mock.patch("Django_xm.apps.tools.skills.loader.SkillLoader") as mock_cls:
            mock_cls.return_value.activate_skill.return_value = "# 指令内容"
            resp = self.client.get(f"{TOOLS_URL}skills/demo/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["data"]["instructions"], "# 指令内容")
        mock_cls.return_value.activate_skill.assert_called_once_with("demo", user_id=self.user.id)

    def test_preview_not_found(self):
        with mock.patch("Django_xm.apps.tools.skills.loader.SkillLoader") as mock_cls:
            mock_cls.return_value.activate_skill.return_value = None
            resp = self.client.get(f"{TOOLS_URL}skills/missing/")
        self.assertEqual(resp.status_code, 404)

    def test_delete_uninstalls(self):
        with mock.patch("Django_xm.apps.tools.skills.loader.SkillLoader") as mock_cls:
            mock_cls.return_value.uninstall_skill_package.return_value = (True, "已卸载")
            resp = self.client.delete(f"{TOOLS_URL}skills/demo/")
        self.assertEqual(resp.status_code, 200, resp.content)
        mock_cls.return_value.uninstall_skill_package.assert_called_once_with("demo", self.user.id, source="user")

    def test_delete_failure_returns_400(self):
        with mock.patch("Django_xm.apps.tools.skills.loader.SkillLoader") as mock_cls:
            mock_cls.return_value.uninstall_skill_package.return_value = (False, "未找到")
            resp = self.client.delete(f"{TOOLS_URL}skills/missing/")
        self.assertEqual(resp.status_code, 400)


class SkillDebugViewTests(ToolsRestTestBase):
    """调试端点：返回完整元数据与告警。"""

    def test_debug_returns_manifest_items(self):
        with mock.patch("Django_xm.apps.tools.skills.manifest.get_discovery_result") as mock_disc:
            from Django_xm.apps.tools.skills.discovery import DiscoveryResult, SkillMetadata
            from pathlib import Path

            mock_disc.return_value = DiscoveryResult(
                skills=[SkillMetadata("demo", "描述", "user", Path("/tmp/demo/SKILL.md"), context="fork")],
                warnings=["跳过坏技能"],
            )
            resp = self.client.get(f"{TOOLS_URL}skills/debug/")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()["data"]
        self.assertEqual(body["skills"][0]["context"], "fork")
        self.assertEqual(body["warnings"], ["跳过坏技能"])


class ThrottleClassTests(ToolsRestTestBase):
    """限流类按方法挂载。"""

    def _throttles(self, view_cls, method):
        view = view_cls()
        view.request = APIRequestFactory().generic(method.upper(), "/")
        view.action = method
        return view.get_throttles()

    def test_skill_view_get_throttle(self):
        throttles = self._throttles(views_mcp.SkillView, "GET")
        self.assertEqual(len(throttles), 1)
        self.assertIsInstance(throttles[0], MetaRateThrottle)
