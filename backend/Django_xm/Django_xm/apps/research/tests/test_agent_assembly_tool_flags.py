"""研究链 agent 装配：显式关闭工具时不得构建任何工具。"""

import asyncio
import unittest
from unittest import mock

from Django_xm.apps.ai_engine.capabilities import registry
from Django_xm.apps.research.services.agent_assembly import build_research_agent


class ResearchAgentToolFlagsTests(unittest.TestCase):
    def test_explicit_false_yields_no_tools(self):
        params = {
            "use_tools": False,
            "use_web_search": True,
            "use_mcp": True,
            "selected_mcp_servers": ["srv"],
            "selected_tools": ["calculator"],
            "use_doc_analysis": True,
            "knowledge_base_ids": ["kb-1"],
        }
        with mock.patch(
            "Django_xm.apps.tools.get_tools_for_request_async",
            new_callable=mock.AsyncMock,
            return_value=[],
        ) as get_tools_fn, mock.patch.object(
            registry,
            "build_tools_for_agent_async",
            new_callable=mock.AsyncMock,
            return_value=[],
        ) as build_fn, mock.patch(
            "Django_xm.apps.knowledge.services.kb_tool_builder.build_kb_tool_for_research",
            new_callable=mock.MagicMock,
        ) as kb_fn, mock.patch(
            "Django_xm.apps.agent_hub.create",
            new_callable=mock.AsyncMock,
            return_value=mock.Mock(),
        ):
            asyncio.run(build_research_agent(params, thread_id="t1", user_id=1))

        # 基础工具服务仍被调用，但 use_tools=False 使其返回空列表（底层契约）
        get_tools_fn.assert_called_once()
        self.assertIs(get_tools_fn.await_args.kwargs["use_tools"], False)
        build_fn.assert_not_called()
        kb_fn.assert_not_called()
