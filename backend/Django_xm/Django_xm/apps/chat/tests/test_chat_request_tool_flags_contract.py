"""聊天请求契约：工具开关字段的"未传"与"显式"必须可区分。"""

import unittest

from Django_xm.apps.chat.serializers import ChatRequestSerializer
from Django_xm.apps.tools.tool_flags import resolve_tool_flags


class ChatRequestToolFlagsContractTests(unittest.TestCase):
    def _validated(self, **extra):
        data = {"message": "你好", "session_id": "11111111-1111-1111-1111-111111111111"}
        data.update(extra)
        serializer = ChatRequestSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer.validated_data

    def test_absent_use_tools_stays_absent(self):
        validated = self._validated()
        self.assertNotIn("use_tools", validated)

    def test_absent_use_tools_infers_from_attachment(self):
        validated = self._validated(attachment_ids=[1])
        self.assertTrue(resolve_tool_flags(validated))

    def test_explicit_false_is_preserved(self):
        validated = self._validated(use_tools=False, attachment_ids=[1])
        self.assertIn("use_tools", validated)
        self.assertIs(validated["use_tools"], False)
        self.assertFalse(resolve_tool_flags(validated))

    def test_explicit_true_with_no_signals(self):
        validated = self._validated(use_tools=True)
        self.assertTrue(resolve_tool_flags(validated))

    def test_absent_use_tools_no_signals_disabled(self):
        validated = self._validated()
        self.assertFalse(resolve_tool_flags(validated))
