"""工具获取出口的集成测试：判定结果必须反映到最终工具集。"""

import asyncio
import unittest
from unittest import mock

from Django_xm.apps.ai_engine.capabilities import registry
from Django_xm.apps.chat.services.tool_service import ToolService


def _fake_tool(name: str):
    tool = mock.Mock()
    tool.name = name
    return tool


class ToolServiceFlagIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.service = ToolService(user_id=1)

    def _mock_build(self, **kwargs):
        return mock.patch.object(
            registry,
            "build_tools_for_agent_async",
            new_callable=mock.AsyncMock,
            return_value=[_fake_tool("builtin")],
            **kwargs,
        )

    def test_explicit_false_yields_empty_toolset(self):
        data = {
            "mode": "agent",
            "use_tools": False,
            "use_web_search": True,
            "selected_tools": ["calculator"],
            "attachment_ids": [1],
        }
        tools = asyncio.run(self.service.get_tools(data))
        self.assertEqual(tools, [])

    def test_attachment_ids_enable_tools_and_include_attachment_tools(self):
        data = {"mode": "agent", "attachment_ids": [1]}
        with self._mock_build():
            tools = asyncio.run(self.service.get_tools(data))
        names = {t.name for t in tools}
        self.assertIn("attachment_search", names)
        self.assertIn("attachment_reader", names)

    def test_extra_tools_enable_toolset_and_are_included(self):
        extra = _fake_tool("knowledge_base_search")
        data = {"mode": "agent", "_extra_tools": [extra]}
        with self._mock_build():
            tools = asyncio.run(self.service.get_tools(data))
        names = {t.name for t in tools}
        self.assertIn("knowledge_base_search", names)

    def test_no_signals_yields_empty_toolset(self):
        tools = asyncio.run(self.service.get_tools({"mode": "agent"}))
        self.assertEqual(tools, [])

    def test_selected_mcp_servers_enable_without_use_mcp(self):
        data = {"mode": "agent", "selected_mcp_servers": ["srv"]}
        with self._mock_build() as build:
            tools = asyncio.run(self.service.get_tools(data))
        names = {t.name for t in tools}
        self.assertIn("builtin", names)
        self.assertTrue(build.called)
        config = build.call_args.kwargs["tool_config"]
        self.assertIs(config["use_mcp"], True)
        self.assertEqual(config["selected_mcp_servers"], ["srv"])

    def test_mcp_signal_reaches_unified_tool_service(self):
        data = {"mode": "agent", "selected_mcp_servers": ["srv"]}
        with mock.patch(
            "Django_xm.apps.tools.get_tools_for_request_async",
            new_callable=mock.AsyncMock,
            return_value=[_fake_tool("mcp_tool")],
        ) as get_tools_fn:
            asyncio.run(self.service.get_tools(data))
        get_tools_fn.assert_awaited_once()
        self.assertIs(get_tools_fn.await_args.kwargs["use_mcp"], True)
        self.assertEqual(get_tools_fn.await_args.kwargs["selected_mcp_servers"], ["srv"])

    def test_deep_research_mode_dispatches_to_extended_toolset(self):
        data = {"mode": "deep-research", "selected_mcp_servers": ["srv"]}
        with self._mock_build() as build:
            tools = asyncio.run(self.service.get_tools(data))
        self.assertIn("builtin", {t.name for t in tools})
        self.assertEqual(build.call_args.args[0], "deep_research")
        self.assertEqual(build.call_args.kwargs["tool_config"]["tool_tier"], "extended")

    def test_deep_research_mode_no_signals_yields_empty(self):
        tools = asyncio.run(self.service.get_tools({"mode": "deep-research"}))
        self.assertEqual(tools, [])

    def test_deep_research_mode_explicit_false_overrides_signals(self):
        data = {
            "mode": "deep-research",
            "use_tools": False,
            "selected_mcp_servers": ["srv"],
            "selected_tools": ["calculator"],
        }
        tools = asyncio.run(self.service.get_tools(data))
        self.assertEqual(tools, [])
