"""L1 清单：发现结果的唯一消费出口。

清单只含 name/description/source/path，稳定排序，绝不包含 SKILL.md body。
运行时真相源是目录扫描结果；落盘的 l1_manifest.json 作为可观测快照与验收产物，
不被运行时当作缓存使用（避免目录变更与清单不一致）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from Django_xm.apps.tools.skills.discovery import DiscoveryResult, discover_skills

logger = logging.getLogger(__name__)


def _dirs() -> tuple[Path, Path]:
    from django.conf import settings

    return Path(settings.SKILLS_SYSTEM_DIR), Path(settings.SKILLS_USERS_DIR)


def get_l1_items(user_id: int | None = None, *, include_conditional: bool = False) -> list[dict[str, str]]:
    """返回当前可见技能的 L1 条目，供 prompt / 工具装配 / API 共用。

    带 paths 的技能默认不进常规清单（由 SkillPathsMiddleware 按文件操作条件激活）；
    ``include_conditional=True`` 供 API 展示完整技能列表时使用。
    """
    system_dir, users_dir = _dirs()
    result = discover_skills(system_dir=system_dir, users_dir=users_dir, user_id=user_id)
    return [
        meta.to_l1_item()
        for meta in result.skills
        if include_conditional or not meta.paths
    ]


def get_discovery_result(user_id: int | None = None) -> DiscoveryResult:
    """返回完整发现结果（含告警），供管理工具展示不可用技能原因。"""
    system_dir, users_dir = _dirs()
    return discover_skills(system_dir=system_dir, users_dir=users_dir, user_id=user_id)


def get_path_conditional_skills(user_id: int | None = None) -> list[dict]:
    """返回声明了 paths 的技能（含 name/description/paths），供 chat 路径条件激活。"""
    result = get_discovery_result(user_id=user_id)
    out = []
    for meta in result.skills:
        if meta.paths:
            out.append({
                "name": meta.name,
                "description": meta.description,
                "paths": list(meta.paths),
            })
    return out


def write_manifest(path: Path, user_id: int | None = None) -> int:
    """把系统级 L1 快照写入 JSON（稳定排序），返回条目数。"""
    items = get_l1_items(user_id=user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    logger.info("L1 清单已写入 %s (%d 条)", path, len(items))
    return len(items)


def load_manifest(path: Path) -> list[dict[str, str]]:
    """读取落盘清单快照（诊断/验收用，运行时不依赖）。"""
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("读取 L1 清单失败 %s: %s", path, e)
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]
