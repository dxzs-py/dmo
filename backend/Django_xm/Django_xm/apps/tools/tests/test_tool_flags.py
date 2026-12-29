"""工具启用标志唯一真源的真值表测试（外部行为，不测内部实现）。"""

import unittest

from Django_xm.apps.tools.tool_flags import resolve_tool_flags


class ResolveToolFlagsTests(unittest.TestCase):
    def test_no_signals_disabled(self):
        self.assertFalse(resolve_tool_flags({}))

    def test_explicit_false_overrides_every_signal(self):
        data = {
            "use_tools": False,
            "use_web_search": True,
            "use_mcp": True,
            "selected_tools": ["calculator"],
            "selected_mcp_servers": ["srv"],
            "use_knowledge_base": True,
            "attachment_ids": [1],
            "_extra_tools": [object()],
        }
        self.assertFalse(resolve_tool_flags(data))

    def test_explicit_true_enables_without_signals(self):
        self.assertTrue(resolve_tool_flags({"use_tools": True}))

    def test_each_signal_alone_enables(self):
        signals = (
            {"use_web_search": True},
            {"use_mcp": True},
            {"selected_mcp_servers": ["srv"]},
            {"selected_tools": ["calculator"]},
            {"use_knowledge_base": True},
            {"attachment_ids": [1]},
            {"_attachment_ids": [2]},
            {"_extra_tools": [object()]},
        )
        for signal in signals:
            with self.subTest(signal=signal):
                self.assertTrue(resolve_tool_flags(signal))

    def test_falsey_signals_do_not_enable(self):
        data = {
            "use_web_search": False,
            "use_mcp": False,
            "selected_mcp_servers": [],
            "selected_tools": None,
            "use_knowledge_base": False,
            "attachment_ids": [],
            "_attachment_ids": None,
            "_extra_tools": [],
        }
        self.assertFalse(resolve_tool_flags(data))

    def test_explicit_true_with_falsey_signals(self):
        data = {"use_tools": True, "use_web_search": False, "selected_tools": []}
        self.assertTrue(resolve_tool_flags(data))
