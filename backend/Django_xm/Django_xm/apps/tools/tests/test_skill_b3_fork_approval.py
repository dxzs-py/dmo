"""B3 验收：context:fork 执行路径 + allowed-tools 审批预授权。

断言外部可观察行为：
- invoke_skill 对非 fork 技能保持 inline（to_thread）语义
- context=fork 技能走隔离子代理（system prompt=SKILL body，工具集=主工具∩allowed-tools）
- fork configurable 携带 _skill_allowed_tools 供子代理审批读取
- allowed-tools 仅降 CONTROLLED→SAFE，HIGH 永不降级
- 子代理 configurable 透传与重启恢复兜底带 _skill_allowed_tools
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

import asyncio
from types import SimpleNamespace
from unittest import TestCase, mock

from Django_xm.apps.agent_hub.approval.middleware import apply_skill_allowed_tools
from Django_xm.apps.tools.skills.tool import InvokeSkillTool
from Django_xm.common.risk_levels import RiskLevel


class _FakeLoader:
    def __init__(self, meta=None, body="技能正文"):
        self.meta = meta
        self.body = body

    def get_metadata(self, name, user_id=None):
        return self.meta

    def activate_skill(self, name, user_id=None):
        return self.body

    def _get_skill_dir(self, name, user_id=None):
        return None


class ForkRoutingTests(TestCase):
    def test_inline_skill_uses_mixin(self):
        """非 fork 技能：_arun 委托 AsyncToolMixin（to_thread），不走 _run_fork。"""
        tool = InvokeSkillTool(user_id=1, skills_loader=_FakeLoader(meta=SimpleNamespace(context="")))
        with mock.patch.object(tool, "_run_fork", new=mock.AsyncMock()) as fork, \
             mock.patch("Django_xm.apps.tools.base.AsyncToolMixin._arun", new=mock.AsyncMock(return_value="inline")):
            result = asyncio.run(tool._arun("demo-skill", args="x"))
        self.assertEqual(result, "inline")
        fork.assert_not_called()

    def test_fork_skill_routes_to_run_fork(self):
        """context=fork 技能：_arun 走 _run_fork。"""
        meta = SimpleNamespace(context="fork", allowed_tools=())
        tool = InvokeSkillTool(user_id=1, skills_loader=_FakeLoader(meta=meta))
        with mock.patch.object(tool, "_run_fork", new=mock.AsyncMock(return_value="forked")) as fork:
            result = asyncio.run(tool._arun("demo-skill", args="x"))
        self.assertEqual(result, "forked")
        fork.assert_awaited_once()

    def test_run_fork_sets_allowed_tools_in_configurable(self):
        """fork 子代理 configurable 携带 _skill_allowed_tools。"""
        from langchain_core.runnables import RunnableConfig

        meta = SimpleNamespace(context="fork", allowed_tools=("web_search",))
        tool = InvokeSkillTool(user_id=1, skills_loader=_FakeLoader(meta=meta))
        cfg = RunnableConfig(configurable={"thread_id": "t1", "user_id": 1, "tool_names": ["web_search", "shell_exec"]})

        captured = {}

        async def fake_spawn(*, parent_thread_id, agent_config, task, configurable, **kwargs):
            captured["configurable"] = configurable
            captured["agent_config"] = agent_config
            return SimpleNamespace(thread_id="subagent_x")

        with (
            mock.patch("Django_xm.apps.ai_engine.subagent_runtime.get_subagent_runtime") as runtime,
            mock.patch("Django_xm.apps.tools.get_tools_for_request_async", new=mock.AsyncMock(return_value=[
                SimpleNamespace(name="web_search"), SimpleNamespace(name="shell_exec")
            ])),
            mock.patch.object(InvokeSkillTool, "_wait_fork_result",
                              new=mock.AsyncMock(return_value="子代理结果")),
        ):
            runtime.return_value.spawn = mock.AsyncMock(side_effect=fake_spawn)
            result = asyncio.run(tool._run_fork("demo-skill", "任务", meta, cfg))

        self.assertEqual(captured["configurable"]["_skill_allowed_tools"], ["web_search"])
        # 工具集 = 主工具 ∩ allowed-tools
        self.assertEqual([t.name for t in captured["agent_config"].tools], ["web_search"])
        self.assertEqual(captured["agent_config"].system_prompt, "技能正文")
        self.assertIn("子代理结果", result)

    def test_wait_fork_result_reads_terminal_status(self):
        """同步等待：终态 COMPLETED 取 result_preview；不触发 interrupt。"""
        from Django_xm.apps.ai_engine.models import SubAgentStatus

        runtime = mock.Mock()
        runtime.get_instance = mock.AsyncMock(
            return_value=SimpleNamespace(
                status=SubAgentStatus.COMPLETED, result_preview="fork 结果"
            )
        )
        result = asyncio.run(InvokeSkillTool._wait_fork_result(runtime, "sub_x", "demo-skill"))
        self.assertEqual(result, "fork 结果")

    def test_fork_idempotent_reuses_existing_instance(self):
        """同一 tool_call_id 重入时不重复 spawn，复用既有实例。"""
        meta = SimpleNamespace(context="fork", allowed_tools=())
        tool = InvokeSkillTool(user_id=1, skills_loader=_FakeLoader(meta=meta))
        runtime = mock.Mock()
        runtime.list_instances = mock.AsyncMock(return_value=[
            SimpleNamespace(
                thread_id="existing",
                metadata={"spawn_tool_call_id": "tc_1"},
            )
        ])
        runtime.spawn = mock.AsyncMock()

        with (
            mock.patch("Django_xm.apps.ai_engine.subagent_runtime.get_subagent_runtime", return_value=runtime),
            mock.patch("Django_xm.apps.tools.get_tools_for_request_async", new=mock.AsyncMock(return_value=[])),
            mock.patch.object(InvokeSkillTool, "_wait_fork_result",
                              new=mock.AsyncMock(return_value="复用结果")),
        ):
            cfg_with_thread = {"configurable": {"thread_id": "t_parent", "user_id": 1}}
            result = asyncio.run(tool._run_fork("demo-skill", "任务", meta, cfg_with_thread, "tc_1"))

        runtime.spawn.assert_not_called()
        self.assertIn("复用结果", result)


class AllowedToolsApprovalTests(TestCase):
    def test_controlled_downgraded(self):
        self.assertEqual(
            apply_skill_allowed_tools(RiskLevel.CONTROLLED, "web_fetch", ("web_fetch",)),
            RiskLevel.SAFE,
        )

    def test_high_never_downgraded(self):
        self.assertEqual(
            apply_skill_allowed_tools(RiskLevel.HIGH, "shell_exec", ("shell_exec",)),
            RiskLevel.HIGH,
        )

    def test_unlisted_tool_unchanged(self):
        self.assertEqual(
            apply_skill_allowed_tools(RiskLevel.CONTROLLED, "shell_exec", ("web_fetch",)),
            RiskLevel.CONTROLLED,
        )
