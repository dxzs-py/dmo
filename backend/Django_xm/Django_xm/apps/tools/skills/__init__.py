"""Skills 子系统 — 统一技能管理（文件系统为唯一真相源）

基于 Anthropic Agent Skills 规范实现三级渐进式披露：
- Level 1：L1 清单（name + description）进 system prompt，body 不进
- Level 2：invoke_skill 按需读取 SKILL.md 指令
- Level 3：read_skill_resource 按需读取 references/assets/scripts 资源
"""

from Django_xm.apps.tools.skills.discovery import SkillMetadata, discover_skills
from Django_xm.apps.tools.skills.loader import SkillLoader
from Django_xm.apps.tools.skills.manifest import get_l1_items, load_manifest, write_manifest
from Django_xm.apps.tools.skills.provider import SkillProvider
from Django_xm.apps.tools.skills.tool import (
    INVOKE_SKILL_TOOL_NAME,
    READ_SKILL_RESOURCE_TOOL_NAME,
    SYSTEM_SKILL_TOOL_NAMES,
    InvokeSkillTool,
    ReadSkillResourceTool,
    create_skill_disclosure_tools,
    wrap_skill_instructions,
    wrap_skill_resource,
)

__all__ = [
    "INVOKE_SKILL_TOOL_NAME",
    "READ_SKILL_RESOURCE_TOOL_NAME",
    "SYSTEM_SKILL_TOOL_NAMES",
    "InvokeSkillTool",
    "ReadSkillResourceTool",
    "SkillLoader",
    "SkillMetadata",
    "SkillProvider",
    "create_skill_disclosure_tools",
    "discover_skills",
    "get_l1_items",
    "load_manifest",
    "wrap_skill_instructions",
    "wrap_skill_resource",
    "write_manifest",
]
