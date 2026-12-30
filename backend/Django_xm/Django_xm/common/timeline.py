"""统一有序工作流时间线构建器（chat / research / 子代理共用）。

时间线是消息过程展示的唯一真源（``ChatMessage.blocks`` /
``ResearchTask.blocks`` / ``subagent_contents[thread_id]["blocks"]``）：
按真实发生顺序记录思考段、正文段、工具调用、分隔线。

块结构：
- ``{"id", "type": "reasoning", "content", "duration", "finished"}``
- ``{"id", "type": "text", "content"}``
- ``{"id", "type": "tool", "tool_call_id"}``
- ``{"id", "type": "divider", "label"}``
"""

from __future__ import annotations

import time
import uuid
from typing import Any


def new_block_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def normalize_blocks(blocks: Any) -> list[dict[str, Any]]:
    """将持久化/事件传入的 blocks 规范化为块列表（仅保留合法字典项）。"""
    if not isinstance(blocks, list):
        return []
    return [dict(block) for block in blocks if isinstance(block, dict) and block.get("type")]


class Timeline:
    """有序时间线构建器。

    - 同一时刻只有一个「进行中的思考块」与「进行中的正文块」；
    - 正文/工具到达自动关闭思考块；
    - 工具到达关闭正文块，后续正文自动开新段；
    - 工具块按 ``tool_call_id`` 幂等去重。
    """

    def __init__(self, blocks: Any = None):
        self.blocks: list[dict[str, Any]] = normalize_blocks(blocks)
        self._open_reasoning_id: str | None = None
        self._open_text_id: str | None = None
        self._reasoning_started: dict[str, float] = {}

    # ── 查询 ──────────────────────────────────────────────

    def _find(self, block_id: str) -> dict[str, Any] | None:
        for block in self.blocks:
            if block.get("id") == block_id:
                return block
        return None

    def find_tool_block(self, tool_call_id: str) -> dict[str, Any] | None:
        for block in self.blocks:
            if block.get("type") == "tool" and block.get("tool_call_id") == tool_call_id:
                return block
        return None

    def has_open_reasoning(self) -> bool:
        return self._open_reasoning_id is not None

    def reasoning_text(self) -> str:
        return "".join(
            block.get("content") or ""
            for block in self.blocks
            if block.get("type") == "reasoning"
        )

    def to_list(self) -> list[dict[str, Any]]:
        return [dict(block) for block in self.blocks]

    # ── 写入 ──────────────────────────────────────────────

    def append_reasoning(self, delta: str) -> tuple[dict[str, Any] | None, bool]:
        """追加思考增量；返回 (当前思考块, 是否新建块)。"""
        if not delta:
            return (self._find(self._open_reasoning_id) if self._open_reasoning_id else None), False
        if self._open_reasoning_id:
            block = self._find(self._open_reasoning_id)
            if block is not None:
                block["content"] = (block.get("content") or "") + delta
                return block, False
        block = {
            "id": new_block_id("reasoning"),
            "type": "reasoning",
            "content": delta,
            "duration": 0,
            "finished": False,
        }
        self.blocks.append(block)
        self._open_reasoning_id = block["id"]
        self._open_text_id = None
        self._reasoning_started[block["id"]] = time.monotonic()
        return block, True

    def close_reasoning(self, duration: float | None = None) -> dict[str, Any] | None:
        """关闭当前进行中的思考块；返回被关闭的块（无则 None）。"""
        if not self._open_reasoning_id:
            return None
        block = self._find(self._open_reasoning_id)
        self._open_reasoning_id = None
        if block is None:
            return None
        if duration is None:
            started = self._reasoning_started.pop(block["id"], None)
            elapsed = max(time.monotonic() - started, 0.1) if started is not None else 0.0
            duration = round(elapsed, 1)
        block["finished"] = True
        block["duration"] = duration
        return block

    def append_text(self, delta: str) -> tuple[dict[str, Any] | None, bool]:
        """追加正文增量；返回 (正文块, 是否新建块)。"""
        if not delta:
            return None, False
        if self._open_text_id:
            block = self._find(self._open_text_id)
            if block is not None:
                block["content"] = (block.get("content") or "") + delta
                return block, False
        block = {
            "id": new_block_id("text"),
            "type": "text",
            "content": delta,
        }
        self.blocks.append(block)
        self._open_text_id = block["id"]
        return block, True

    def close_text(self) -> None:
        self._open_text_id = None

    def add_tool(self, tool_call_id: str) -> tuple[dict[str, Any], bool]:
        """插入工具块（幂等）；返回 (工具块, 是否新建块)。"""
        existing = self.find_tool_block(tool_call_id)
        if existing is not None:
            return existing, False
        self.close_text()
        block = {
            "id": new_block_id("tool"),
            "type": "tool",
            "tool_call_id": tool_call_id,
        }
        self.blocks.append(block)
        return block, True

    def add_divider(self, label: str) -> dict[str, Any]:
        block = {
            "id": new_block_id("divider"),
            "type": "divider",
            "label": label,
        }
        self.blocks.append(block)
        return block


def append_step_blocks(entry: dict[str, Any], reasoning_content: str, content: str) -> list[dict[str, Any]]:
    """向子代理内容条目追加一轮模型输出的思考/正文块并返回 blocks。

    子代理内容由 ``SubAgentContentMiddleware`` 按完整 AIMessage 回调（每轮一次），
    一轮内的顺序固定为：思考块（有则）+ 正文块（有则）。
    """
    blocks = entry.get("blocks")
    if not isinstance(blocks, list):
        blocks = []
        entry["blocks"] = blocks
    if reasoning_content:
        blocks.append(
            {
                "id": new_block_id("reasoning"),
                "type": "reasoning",
                "content": reasoning_content,
                "duration": 0,
                "finished": True,
            }
        )
    if content:
        blocks.append(
            {
                "id": new_block_id("text"),
                "type": "text",
                "content": content,
            }
        )
    return blocks


def add_tool_block(entry: dict[str, Any], tool_call_id: str) -> bool:
    """向子代理/研究内容条目插入工具块（按 tool_call_id 幂等）。"""
    if not tool_call_id:
        return False
    blocks = entry.get("blocks")
    if not isinstance(blocks, list):
        blocks = []
        entry["blocks"] = blocks
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool" and block.get("tool_call_id") == tool_call_id:
            return False
    blocks.append(
        {
            "id": new_block_id("tool"),
            "type": "tool",
            "tool_call_id": tool_call_id,
        }
    )
    return True
