"""
工具管理服务

按模式返回完整工具集：
- agent 模式：能力注册表 + 附件工具 + 额外工具
- deep-research 模式：MCP + 用户选择工具（extended 层级）
"""

import logging
from typing import Any

from Django_xm.apps.tools.tool_flags import resolve_tool_flags

logger = logging.getLogger(__name__)


class ToolService:
    def __init__(self, user_id: int | None = None):
        self.user_id = user_id

    async def get_tools(self, data: dict[str, Any]) -> list:
        """单入口：按 mode 返回工具集。"""
        mode = data.get("mode", "agent")
        if mode == "deep-research":
            return await self._get_deep_research_tools(data)

        from Django_xm.apps.ai_engine.capabilities import registry
        from Django_xm.apps.tools import TOOL_TIER_STANDARD

        use_tools = resolve_tool_flags(data)
        use_web_search = data.get("use_web_search", False)
        selected_mcp_servers = data.get("selected_mcp_servers")
        # 选中 MCP 服务器即视为启用 MCP（与真源、研究链同口径）。
        use_mcp = bool(data.get("use_mcp", False)) or bool(selected_mcp_servers)
        selected_tools = data.get("selected_tools")
        tool_tier = data.get("tool_tier", TOOL_TIER_STANDARD)
        attachment_ids = data.get("_attachment_ids") or data.get("attachment_ids") or []

        logger.info(
            f"[GetTools] mode={mode}, use_tools={use_tools}, use_web={use_web_search}, "
            f"use_mcp={use_mcp}, tier={tool_tier}, attachments={len(attachment_ids)}"
        )

        if not use_tools:
            return []

        capabilities = registry.get_default_capabilities("base")
        tool_config = {
            "use_tools": use_tools,
            "use_web_search": use_web_search,
            "use_mcp": use_mcp,
            "selected_tools": selected_tools,
            "selected_mcp_servers": selected_mcp_servers,
            "user_id": self.user_id,
            "tool_tier": tool_tier,
        }
        tools = await registry.build_tools_for_agent_async("base", capabilities, tool_config=tool_config)
        logger.info(f"[GetTools] 通过 CapabilityRegistry 返回 {len(tools)} 个工具")

        if attachment_ids:
            from Django_xm.apps.tools.langchain.attachment_rag import attachment_search
            from Django_xm.apps.tools.langchain.file_reader import attachment_reader

            existing = {t.name for t in tools}
            if attachment_search.name not in existing:
                tools.append(attachment_search)
                existing.add(attachment_search.name)
            if attachment_reader.name not in existing:
                tools.append(attachment_reader)
                existing.add(attachment_reader.name)

        extra_tools = data.get("_extra_tools", [])
        if extra_tools:
            existing_names = {t.name for t in tools}
            for t in extra_tools:
                if t.name not in existing_names:
                    tools.append(t)
                    existing_names.add(t.name)

        logger.info(f"[GetTools] 最终返回 {len(tools)} 个工具: {[t.name for t in tools]}")
        return tools

    async def _get_deep_research_tools(self, data: dict[str, Any]) -> list:
        """deep-research 模式：MCP + 用户选择工具，extended 层级。"""
        from Django_xm.apps.ai_engine.capabilities import registry
        from Django_xm.apps.tools import TOOL_TIER_EXTENDED

        use_tools = resolve_tool_flags(data)
        if not use_tools:
            return []

        selected_mcp_servers = data.get("selected_mcp_servers") or []
        selected_tools = data.get("selected_tools") or []
        use_mcp = bool(data.get("use_mcp", False)) or bool(selected_mcp_servers)

        if not use_mcp and not selected_tools:
            return []

        capabilities = registry.get_default_capabilities("deep_research")
        tool_config = {
            "use_tools": use_tools,
            "use_web_search": False,
            "use_mcp": use_mcp,
            "selected_tools": selected_tools,
            "selected_mcp_servers": selected_mcp_servers,
            "user_id": self.user_id,
            "tool_tier": TOOL_TIER_EXTENDED,
        }
        extra_tools = await registry.build_tools_for_agent_async(
            "deep_research", capabilities, tool_config=tool_config
        )
        logger.info(f"[DeepResearchTools] 通过 CapabilityRegistry 返回 {len(extra_tools)} 个工具")
        return extra_tools
