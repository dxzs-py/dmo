"""SkillProvider — 统一技能工具装配入口。

从 L1 清单装配 Level 2/3 披露工具（invoke_skill / read_skill_resource）。
不再有 pipeline 工具、ORM 查询或预置技能；chat 与深度研究共用此入口。
"""

from __future__ import annotations

import logging

from langchain_core.tools import BaseTool

logger = logging.getLogger(__name__)


class SkillProvider:
    """统一技能加载器：从 L1 清单装配披露工具。"""

    @staticmethod
    async def get_skill_tools(
        user_id: int | None = None,
        available_tools: list[BaseTool] | None = None,
        selected_tools: list[str] | None = None,
    ) -> list[BaseTool]:
        """获取当前可见技能对应的披露工具列表。

        selected_tools 保留签名兼容，但技能默认全部可用（系统工具），
        不因选择与否而改变装配结果。
        """
        from Django_xm.apps.tools.skills.manifest import get_l1_items
        from Django_xm.apps.tools.skills.tool import create_skill_disclosure_tools

        # 工具需知道全部可激活技能（含 paths 条件技能）；L1 清单仍只展示非条件技能，
        # 条件技能由 SkillPathsMiddleware 按文件操作注入（B4）。
        all_items = get_l1_items(user_id=user_id, include_conditional=True)
        if not all_items:
            return []
        tools = create_skill_disclosure_tools(user_id=user_id, available_skills=all_items)
        logger.info("技能披露工具已装配（可激活技能 %d 个）", len(all_items))
        return tools
