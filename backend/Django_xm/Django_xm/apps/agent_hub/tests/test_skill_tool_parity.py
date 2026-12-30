"""B2 验收：chat 与深度研究路径的技能工具装配同源、无 deepagents 原生 skills 接线。

断言外部可观察行为：
- get_tools_for_request_async 无条件装配 invoke_skill/read_skill_resource（系统工具）
- 深度研究 build_research_agent 的 tools 与 chat 同源（都经统一工具服务）
- create_deep_agent 的 kwargs 不再含 skills 键
- deep_builder 不再有目录 symlink/copy（_resolve_skills 删除）
- 研究路径 system_prompt 也注入 L1 技能清单（含自定义 prompt 场景）
- 非内置/自定义工具的 selected_tools 名称按 MCP 候选处理（触发 MCP 加载）
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from unittest import TestCase, mock

from Django_xm.apps.agent_hub.builders.deep_builder import DeepAgentBuilder
from Django_xm.apps.tools import get_tools_for_request_async


class SkillToolAssemblyTests(TestCase):
    def test_disclosure_tools_assembled_without_selection(self):
        """无 selected_tools / 无 MCP 时仍装配技能工具（系统工具默认可用）。"""
        import asyncio

        result = asyncio.run(
            get_tools_for_request_async(
                use_tools=True,
                use_mcp=False,
                selected_tools=None,
                user_id=None,
            )
        )
        names = {getattr(t, "name", "") for t in result}
        self.assertIn("invoke_skill", names)
        self.assertIn("read_skill_resource", names)

    def test_deep_builder_has_no_skill_dir_copy(self):
        """_resolve_skills（symlink/copy）已删除。"""
        self.assertFalse(hasattr(DeepAgentBuilder, "_resolve_skills"))

    def test_deep_builder_runtime_returns_three_tuple(self):
        """_resolve_deep_runtime 返回 3-tuple，无 skills 目录项。"""
        config = mock.Mock()
        config.backend_type = "state"
        config.work_dir = None
        result = DeepAgentBuilder()._resolve_deep_runtime(config)
        self.assertEqual(len(result), 3)

    def test_build_kwargs_has_no_skills_key(self):
        """create_deep_agent kwargs 不含 skills 键（即使配置里有脏字段）。"""
        config = mock.Mock()
        config.memory = None
        config.permissions = None
        kwargs = DeepAgentBuilder()._build_deep_agent_kwargs(
            config, mock.Mock(), [], [], None, "system"
        )
        self.assertNotIn("skills", kwargs)

    def test_deep_system_prompt_includes_skill_l1_with_custom_prompt(self):
        """续研自定义 prompt 场景下也注入 L1 清单（不依赖 deep_dynamic_context 开关）。"""
        import asyncio

        from Django_xm.apps.tools.skills.tool import InvokeSkillTool

        skill_tool = mock.Mock(spec=InvokeSkillTool)
        skill_tool.available_skills = [{"name": "demo-skill", "description": "演示技能"}]
        config = mock.Mock()
        config.system_prompt = "自定义研究 prompt"
        config.tool_config = {}
        config.doc_analysis_prompt_suffix = None

        system_prompt, _ = asyncio.run(
            DeepAgentBuilder()._resolve_deep_system_prompt(config, [skill_tool])
        )
        self.assertIn("# 可用技能", system_prompt)
        self.assertIn("demo-skill", system_prompt)
        self.assertIn("自定义研究 prompt", system_prompt)

    def test_unknown_selected_tool_triggers_mcp_loading(self):
        """selected_tools 中非内置/自定义工具名按 MCP 候选处理，触发 MCP 加载。"""
        import asyncio

        with mock.patch("Django_xm.apps.tools._load_mcp_tools_async", new_callable=mock.AsyncMock) as mcp:
            asyncio.run(
                get_tools_for_request_async(
                    use_tools=True,
                    use_mcp=False,
                    selected_tools=["mcp_demo_tool"],
                    user_id=None,
                )
            )
        mcp.assert_awaited_once()

    def test_deep_builder_filters_background_tools_and_middleware(self):
        """深度研究主图不装配 chat 后台工具与通知中间件，仍保留 spawn/wait。"""
        import asyncio

        from langchain_core.tools import tool

        from Django_xm.apps.agent_hub.config import AgentConfig, AgentType
        from Django_xm.apps.agent_hub.subagent_tools.background import list_background_tasks
        from Django_xm.apps.background_tasks.middleware import BackgroundNotificationMiddleware

        @tool
        def echo_tool(text: str) -> str:
            """回显工具"""
            return text

        config = AgentConfig(
            agent_type=AgentType.DEEP_RESEARCH,
            model_name="gpt-4o",
            user_id=1,
            session_id="research-main",
        )
        with mock.patch(
            "Django_xm.apps.agent_hub.tool_resolver.resolve_tools",
            new=mock.AsyncMock(return_value=[echo_tool, list_background_tasks]),
        ):
            _model, tools = asyncio.run(DeepAgentBuilder()._resolve_deep_tools(config))
        names = {t.name for t in tools}
        self.assertIn("echo_tool", names)
        self.assertNotIn("list_background_tasks", names)

        stack, middleware_tools = DeepAgentBuilder()._build_deep_middleware(config, tools)
        self.assertFalse(any(isinstance(m, BackgroundNotificationMiddleware) for m in stack))
        tool_names = {t.name for t in middleware_tools}
        self.assertIn("spawn_sub_agent", tool_names)
        self.assertIn("wait_for_subagent", tool_names)
        self.assertNotIn("list_background_tasks", tool_names)
        self.assertNotIn("wait_for_background_task", tool_names)

    def test_research_subagent_workspace_attaches_filesystem_middleware(self):
        """Depth research 子代理：挂载 deepagents 文件工具并过滤 chat fs_* 冲突工具。"""
        import asyncio
        import tempfile

        from deepagents.middleware.filesystem import FilesystemMiddleware
        from langchain_core.tools import tool

        from Django_xm.apps.agent_hub.builders.base_builder import BaseAgentBuilder
        from Django_xm.apps.agent_hub.config import AgentConfig, AgentType
        from Django_xm.apps.tools.langchain.filesystem import fs_write_file

        @tool
        def echo_workspace_tool(text: str) -> str:
            """回显工具"""
            return text

        captured: dict = {}

        def fake_create_agent(**kwargs):
            captured.update(kwargs)
            return mock.MagicMock(name="agent-graph")

        with tempfile.TemporaryDirectory() as work_dir:
            config = AgentConfig(
                agent_type=AgentType.BASE,
                model_name="gpt-4o",
                user_id=1,
                session_id="research-sub",
                enable_background_tasks=False,
                research_work_dir=work_dir,
            )
            with (
                mock.patch(
                    "Django_xm.apps.agent_hub.tool_resolver.resolve_tools",
                    new=mock.AsyncMock(return_value=[echo_workspace_tool, fs_write_file]),
                ),
                mock.patch(
                    "Django_xm.apps.agent_hub.builders._common.build_dynamic_context_prompt",
                    new=mock.AsyncMock(return_value=None),
                ),
                mock.patch(
                    "Django_xm.apps.ai_engine.prompts.system_prompts.get_system_prompt",
                    return_value="PROMPT",
                ),
                mock.patch("langchain.agents.create_agent", side_effect=fake_create_agent),
            ):
                asyncio.run(BaseAgentBuilder()._build_internal(config))

        names = {t.name for t in captured["tools"]}
        self.assertIn("echo_workspace_tool", names)
        self.assertNotIn("fs_write_file", names)
        self.assertTrue(any(isinstance(m, FilesystemMiddleware) for m in captured["middleware"]))
        self.assertIn("研究工作区文件工具", captured["system_prompt"])
