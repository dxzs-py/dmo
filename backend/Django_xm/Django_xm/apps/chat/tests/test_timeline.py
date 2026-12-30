"""统一有序工作流时间线（Timeline）与流式正文保留测试。"""

from django.test import SimpleTestCase
from langchain_core.messages import AIMessageChunk

from Django_xm.apps.chat.services.stream_chunk_processors import process_stream_chunk
from Django_xm.common.timeline import Timeline, add_tool_block, append_step_blocks


class TimelineTests(SimpleTestCase):
    def test_multi_step_order_reasoning_text_tool(self):
        timeline = Timeline()
        _, created = timeline.append_reasoning("先思考")
        self.assertTrue(created)
        timeline.append_reasoning("一下")
        closed = timeline.close_reasoning(duration=1.2)
        self.assertEqual(closed["content"], "先思考一下")
        self.assertTrue(closed["finished"])

        t1, _ = timeline.append_text("第一段正文")
        self.assertEqual(t1["type"], "text")

        timeline.add_tool("call_1")
        self.assertIsNone(timeline.close_reasoning())

        _, created = timeline.append_reasoning("第二轮思考")
        self.assertTrue(created)
        timeline.close_reasoning(duration=0.8)
        t2, _ = timeline.append_text("第二段正文")
        timeline.add_tool("call_1")  # 幂等
        timeline.add_tool("call_2")

        types = [b["type"] for b in timeline.blocks]
        self.assertEqual(types, ["reasoning", "text", "tool", "reasoning", "text", "tool"])
        self.assertEqual(timeline.blocks[2]["tool_call_id"], "call_1")
        self.assertEqual(timeline.blocks[5]["tool_call_id"], "call_2")
        self.assertEqual(t2["content"], "第二段正文")

    def test_add_divider_and_restore(self):
        timeline = Timeline()
        timeline.append_text("正文")
        divider = timeline.add_divider("后台任务已完成，继续执行")
        restored = Timeline(timeline.to_list())
        self.assertEqual(restored.blocks[1]["type"], "divider")
        self.assertEqual(restored.blocks[1]["label"], divider["label"])
        restored.append_text("新段")
        self.assertEqual([b["type"] for b in restored.blocks], ["text", "divider", "text"])

    def test_subagent_step_and_tool_blocks(self):
        entry = {"content": "", "reasoning_content": ""}
        append_step_blocks(entry, "思考", "正文")
        self.assertEqual([b["type"] for b in entry["blocks"]], ["reasoning", "text"])
        self.assertTrue(add_tool_block(entry, "call_x"))
        self.assertFalse(add_tool_block(entry, "call_x"))
        self.assertEqual(entry["blocks"][-1]["tool_call_id"], "call_x")


class StreamChunkRetainsPreToolContentTests(SimpleTestCase):
    def test_content_before_tool_calls_is_retained(self):
        message = AIMessageChunk(
            content="先说明一下",
            tool_call_chunks=[{"id": "call_1", "name": "web_search", "args": "{}", "index": 0}],
        )
        accumulated = {"content": ""}
        events = list(
            process_stream_chunk(
                (message, {}),
                accumulated_reasoning=accumulated,
                mode="agent",
                enable_deep_thinking=False,
            )
        )
        self.assertEqual(events, [{"type": "chunk", "content": "先说明一下"}])

    def test_reasoning_delta_only_when_deep_thinking_enabled(self):
        message = AIMessageChunk(
            content="",
            additional_kwargs={"reasoning_content": "内部推理"},
        )
        disabled = list(
            process_stream_chunk(
                (message, {}),
                accumulated_reasoning={"content": ""},
                mode="agent",
                enable_deep_thinking=False,
            )
        )
        self.assertEqual(disabled, [])

        enabled = list(
            process_stream_chunk(
                (message, {}),
                accumulated_reasoning={"content": ""},
                mode="agent",
                enable_deep_thinking=True,
            )
        )
        self.assertEqual(enabled, [{"type": "reasoning_delta", "data": {"content": "内部推理"}}])
