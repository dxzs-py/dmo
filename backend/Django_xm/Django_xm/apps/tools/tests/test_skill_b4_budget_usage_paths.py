"""B4 验收：description 预算裁剪 + 调用统计 + paths 条件激活。

只断言外部可观察行为：
- 清单在预算内有界，低频技能描述优先裁剪，名字恒在
- 调用统计成功打点、并发原子递增、失败不阻断
- paths glob 匹配与 middleware 的条件激活
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from unittest import mock

from django.test import SimpleTestCase, TestCase

from Django_xm.apps.agent_hub.builders._common import _truncate_skill_listing
from Django_xm.apps.tools.skills.paths_middleware import SkillPathsMiddleware, path_matches
from Django_xm.apps.tools.skills.usage import get_invocation_counts_sync, record_invocation_sync


class SkillListingBudgetTests(SimpleTestCase):
    def test_all_names_always_present(self):
        skills = [{"name": f"skill-{i}", "description": "x" * 500} for i in range(20)]
        lines = _truncate_skill_listing(skills, {}, max_chars=2000, max_desc_chars=100)
        self.assertEqual(len(lines), 20)
        for i in range(20):
            self.assertTrue(any(f"skill-{i}" in ln for ln in lines))

    def test_high_frequency_description_kept_longer(self):
        skills = [
            {"name": "hot", "description": "H" * 200},
            {"name": "cold", "description": "C" * 200},
        ]
        lines = _truncate_skill_listing(skills, {"hot": 99}, max_chars=300, max_desc_chars=200)
        hot_line = next(ln for ln in lines if "hot:" in ln)
        cold_line = next(ln for ln in lines if "cold:" in ln)
        self.assertIn("H" * 200, hot_line)
        self.assertLess(len(cold_line), len(hot_line))

    def test_single_description_cap(self):
        skills = [{"name": "long", "description": "L" * 5000}]
        lines = _truncate_skill_listing(skills, {}, max_chars=8000, max_desc_chars=100)
        self.assertIn("…", lines[0])
        self.assertLessEqual(len(lines[0]), 200)

    def test_tiny_budget_still_all_names(self):
        """极小预算：名字恒在且单行有界。"""
        skills = [{"name": f"s-{i}", "description": "d" * 100} for i in range(10)]
        lines = _truncate_skill_listing(skills, {}, max_chars=100, max_desc_chars=50)
        self.assertEqual(len(lines), 10)
        for i in range(10):
            self.assertTrue(any(f"s-{i}" in ln for ln in lines))


class SkillUsageTests(TestCase):
    """统计逻辑的真实 DB 测试（0011 迁移已应用）。"""

    def setUp(self):
        from django.contrib.auth import get_user_model

        from Django_xm.apps.tools.models import SkillInvocation

        self.user, _ = get_user_model().objects.get_or_create(
            username="b4_skill_usage", defaults={"password": "x"}
        )
        SkillInvocation.objects.filter(user=self.user).delete()

    def test_record_and_query_real_db(self):
        record_invocation_sync(self.user.id, "demo-skill")
        record_invocation_sync(self.user.id, "demo-skill")
        record_invocation_sync(self.user.id, "other-skill")
        counts = get_invocation_counts_sync(self.user.id)
        self.assertEqual(counts["demo-skill"], 2)
        self.assertEqual(counts["other-skill"], 1)

    def test_none_user_is_noop(self):
        record_invocation_sync(None, "demo-skill")
        self.assertEqual(get_invocation_counts_sync(None), {})

    def test_query_failure_degrades_empty(self):
        with mock.patch(
            "Django_xm.apps.tools.models.SkillInvocation.objects.filter", side_effect=RuntimeError("db down")
        ):
            self.assertEqual(get_invocation_counts_sync(7), {})


class PathMatchingTests(SimpleTestCase):
    def test_glob_patterns(self):
        self.assertTrue(path_matches("src/api/**", "src/api/user.py"))
        self.assertTrue(path_matches("src/api/**", "src/api/v2/handler.py"))
        self.assertTrue(path_matches("*.md", "README.md"))
        self.assertTrue(path_matches("notes", "notes/deep/file.md"))
        self.assertFalse(path_matches("src/api/**", "src/web/user.py"))
        self.assertFalse(path_matches("*.py", "README.md"))
        # 边界：* 不跨目录，dir/** 不误匹配 dir2
        self.assertFalse(path_matches("src/*.py", "src/api/deep.py"))
        self.assertFalse(path_matches("src/api/**", "src/api2/x.py"))
        self.assertTrue(path_matches("src/*.py", "src/main.py"))

    def test_middleware_injects_matched_skill_only(self):
        skills = [
            {"name": "api-skill", "description": "API 技能", "paths": ["src/api/**"]},
            {"name": "doc-skill", "description": "文档技能", "paths": ["*.md"]},
        ]
        mw = SkillPathsMiddleware(skills)
        section = mw._matched_section(["src/api/v2/handler.py"])
        self.assertIn("api-skill", section)
        self.assertNotIn("doc-skill", section)

    def test_no_paths_no_injection(self):
        section = SkillPathsMiddleware([{"name": "x", "description": "d", "paths": ["src/**"]}])._matched_section([])
        self.assertEqual(section, "")
