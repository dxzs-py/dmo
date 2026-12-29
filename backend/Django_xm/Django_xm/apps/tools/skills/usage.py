"""技能调用统计服务（B4）：打点 + 按用户查询使用频率。

数据源为 SkillInvocation 表；查询失败一律降级为空字典（统计不得阻断技能调用）。
"""

from __future__ import annotations

import logging

from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)


def record_invocation_sync(user_id: int | None, skill_name: str) -> None:
    """同步打点：按 (user, skill_name) upsert 并原子自增 count。"""
    if user_id is None or not skill_name:
        return
    try:
        from django.db import IntegrityError, transaction
        from django.db.models import F
        from django.utils import timezone

        from Django_xm.apps.tools.models import SkillInvocation

        try:
            with transaction.atomic():
                _, created = SkillInvocation.objects.get_or_create(
                    user_id=user_id, skill_name=skill_name, defaults={"count": 1}
                )
        except IntegrityError:
            # 并发首次创建竞争：唯一键冲突说明对方已创建，走自增路径
            created = False
        if not created:
            # F 表达式原子自增；auto_now 不在 update 中自动生效，显式赋值
            SkillInvocation.objects.filter(user_id=user_id, skill_name=skill_name).update(
                count=F("count") + 1, last_invoked_at=timezone.now()
            )
    except Exception:
        logger.warning("记录技能调用统计失败: user=%s skill=%s", user_id, skill_name, exc_info=True)


async def record_invocation(user_id: int | None, skill_name: str) -> None:
    """异步打点（线程敏感，避免异步上下文直接 ORM）。"""
    if user_id is None:
        return
    await sync_to_async(record_invocation_sync, thread_sensitive=True)(user_id, skill_name)


def get_invocation_counts_sync(user_id: int | None) -> dict[str, int]:
    """按用户查询各技能调用次数，失败返回空字典。"""
    if user_id is None:
        return {}
    try:
        from Django_xm.apps.tools.models import SkillInvocation

        return dict(
            SkillInvocation.objects.filter(user_id=user_id).values_list("skill_name", "count")
        )
    except Exception:
        logger.warning("查询技能调用统计失败: user=%s", user_id, exc_info=True)
        return {}


async def get_invocation_counts(user_id: int | None) -> dict[str, int]:
    if user_id is None:
        return {}
    return await sync_to_async(get_invocation_counts_sync, thread_sensitive=True)(user_id)
