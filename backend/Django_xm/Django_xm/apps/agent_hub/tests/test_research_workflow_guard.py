"""ResearchWorkflowGuardMiddleware 单元测试。

验证深度研究主 agent 在尝试直接结束时被结构拦截：
- 无子代理派发 → 注入提醒并 jump_to=model；
- 已派发但未等待/仍有 pending 子代理 → 注入提醒并要求 wait_for_subagent；
- 已派发且已等待、无 pending → 放行；
- 连续提醒达到上限 → 放行并记录 WARNING。
"""

from __future__ import annotations

import asyncio
from unittest import mock

from django.test import SimpleTestCase
from langchain_core.messages import AIMessage, HumanMessage

from Django_xm.apps.agent_hub.builders.research_workflow_guard import (
    GUARD_MARKER,
    MAX_GUARD_NUDGES,
    ResearchWorkflowGuardMiddleware,
)

_GUARD_MODULE = "Django_xm.apps.agent_hub.builders.research_workflow_guard"


def _ai_with_tool(name: str, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": {}, "id": call_id, "type": "tool_call"}],
    )


class ResearchWorkflowGuardTests(SimpleTestCase):
    def _run(self, messages, *, pending=False):
        middleware = ResearchWorkflowGuardMiddleware()
        with mock.patch(
            f"{_GUARD_MODULE}._has_pending_direct_children_sync",
            return_value=pending,
        ), mock.patch(f"{_GUARD_MODULE}._current_thread_id", return_value="research-t1"):
            return asyncio.run(middleware.aafter_model({"messages": messages}, None))

    def test_tool_call_message_bypasses_guard(self):
        messages = [HumanMessage(content="研究问题"), _ai_with_tool("spawn_sub_agent", "c1")]
        self.assertIsNone(self._run(messages))

    def test_no_spawn_nudges_model_to_spawn(self):
        messages = [HumanMessage(content="简单问题"), AIMessage(content="直接回答")]
        result = self._run(messages)
        self.assertIsNotNone(result)
        self.assertEqual(result["jump_to"], "model")
        self.assertIn(GUARD_MARKER, result["messages"][0].content)
        self.assertIn("spawn_sub_agent", result["messages"][0].content)

    def test_spawn_without_wait_nudges_to_wait(self):
        messages = [
            HumanMessage(content="研究问题"),
            _ai_with_tool("spawn_sub_agent", "c1"),
            AIMessage(content="直接结束"),
        ]
        result = self._run(messages)
        self.assertIsNotNone(result)
        self.assertIn("wait_for_subagent", result["messages"][0].content)

    def test_spawn_and_wait_with_pending_children_still_blocks(self):
        messages = [
            HumanMessage(content="研究问题"),
            _ai_with_tool("spawn_sub_agent", "c1"),
            _ai_with_tool("wait_for_subagent", "c2"),
            AIMessage(content="直接结束"),
        ]
        result = self._run(messages, pending=True)
        self.assertIsNotNone(result)
        self.assertIn("wait_for_subagent", result["messages"][0].content)

    def test_spawn_wait_no_pending_allows_finish(self):
        messages = [
            HumanMessage(content="研究问题"),
            _ai_with_tool("spawn_sub_agent", "c1"),
            _ai_with_tool("wait_for_subagent", "c2"),
            AIMessage(content="汇总报告"),
        ]
        self.assertIsNone(self._run(messages))

    def test_max_nudges_releases_finish(self):
        messages = [
            HumanMessage(content=f"{GUARD_MARKER} 提醒") for _ in range(MAX_GUARD_NUDGES)
        ] + [HumanMessage(content="研究问题"), AIMessage(content="直接回答")]
        with mock.patch(f"{_GUARD_MODULE}.logger.warning") as warn_mock:
            result = self._run(messages)
        self.assertIsNone(result)
        warn_mock.assert_called_once()
