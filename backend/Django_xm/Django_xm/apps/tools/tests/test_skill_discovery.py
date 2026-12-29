"""Skill 发现验收测试（B1 验收点①）。

- 扫描 system/users 两层得到技能元数据
- 真实 data/skills/system 下三个技能可发现，L1 清单无 body
- 非法 frontmatter / 目录名不一致被拒且不阻断其他技能
"""

import os
import shutil
import tempfile

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from Django_xm.apps.tools.skills.discovery import discover_skills


class DiscoveryTests(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="skill_discovery_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.system = self.tmp / "system"
        self.users = self.tmp / "users"
        self.system.mkdir()
        self.users.mkdir()

    def _write(self, base, name, frontmatter, body="body-marker"):
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(frontmatter + "\n\n" + body, encoding="utf-8")

    def test_discovers_valid_skill(self):
        self._write(self.system, "good-skill", "---\nname: good-skill\ndescription: 好技能\n---")
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        self.assertEqual([s.name for s in result.skills], ["good-skill"])
        self.assertEqual(result.skills[0].description, "好技能")
        self.assertEqual(result.skills[0].source, "system")

    def test_invalid_frontmatter_is_warning_not_crash(self):
        self._write(self.system, "bad-skill", "---\nname: bad-skill\n---")
        self._write(self.system, "good-skill", "---\nname: good-skill\ndescription: 好技能\n---")
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        self.assertEqual([s.name for s in result.skills], ["good-skill"])
        self.assertTrue(any("bad-skill" in w for w in result.warnings))

    def test_name_directory_mismatch_rejected(self):
        self._write(self.system, "dir-name", "---\nname: other-name\ndescription: 描述\n---")
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        self.assertEqual(result.skills, [])
        self.assertTrue(result.warnings)

    def test_l1_manifest_excludes_body(self):
        self._write(self.system, "good-skill", "---\nname: good-skill\ndescription: 好技能\n---", body="SECRET_BODY")
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        l1 = [s.to_l1_item() for s in result.skills]
        self.assertEqual(len(l1), 1)
        self.assertNotIn("SECRET_BODY", str(l1))
        self.assertIn("description", l1[0])
        self.assertNotIn("allowed_tools", l1[0])  # 执行字段不进 L1

    def test_frontmatter_extensions_parsed(self):
        fm = (
            "---\nname: ext-skill\ndescription: 扩展字段\n"
            "allowed-tools: web_search web_fetch\n"
            "context: fork\n"
            "paths:\n  - src/api/**\n"
            "disable-model-invocation: true\n"
            "when_to_use: 处理 API 时\n"
            "license: MIT\n"
            "metadata:\n  vendor: acme\n---"
        )
        self._write(self.system, "ext-skill", fm)
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        meta = result.skills[0]
        self.assertEqual(meta.allowed_tools, ("web_search", "web_fetch"))
        self.assertEqual(meta.context, "fork")
        self.assertEqual(meta.paths, ("src/api/**",))
        self.assertTrue(meta.disable_model_invocation)
        self.assertEqual(meta.license, "MIT")
        self.assertEqual(meta.metadata, {"vendor": "acme"})
        self.assertIn("处理 API 时", meta.description)
        # to_manifest_item 承载全部执行字段，to_l1_item 不承载
        manifest = meta.to_manifest_item()
        self.assertEqual(manifest["allowed_tools"], ["web_search", "web_fetch"])
        self.assertEqual(manifest["context"], "fork")

    def test_sidecar_parsed(self):
        self._write(self.system, "side-skill", "---\nname: side-skill\ndescription: side\n---")
        d = self.system / "side-skill"
        (d / "agents").mkdir()
        (d / "agents" / "openai.yaml").write_text(
            'interface:\n  display_name: "My Skill"\npolicy:\n  allow_implicit_invocation: false\n',
            encoding="utf-8",
        )
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        meta = result.skills[0]
        self.assertEqual(meta.sidecar["interface"]["display_name"], "My Skill")
        self.assertFalse(meta.sidecar["policy"]["allow_implicit_invocation"])

    def test_long_description_truncated_not_rejected(self):
        long_desc = "x" * 1100
        self._write(self.system, "long-desc", f"---\nname: long-desc\ndescription: {long_desc}\n---")
        result = discover_skills(system_dir=self.system, users_dir=self.users)
        self.assertEqual([s.name for s in result.skills], ["long-desc"])
        self.assertIn("描述已截断", result.skills[0].description)
        self.assertEqual(result.warnings, [])


class RealSystemSkillsTests(SimpleTestCase):
    """验收点：真实 system 目录下三个技能可发现。"""

    def test_three_system_skills_discoverable(self):
        system_dir = Path(settings.SKILLS_SYSTEM_DIR)
        users_dir = Path(settings.SKILLS_USERS_DIR)
        result = discover_skills(system_dir=system_dir, users_dir=users_dir, user_id=None)
        names = sorted(s.name for s in result.skills)
        self.assertEqual(names, ["agent-browser", "baidu-search", "ontology"])
        for meta in result.skills:
            self.assertEqual(meta.source, "system")
            self.assertTrue(meta.description)
            self.assertTrue(meta.path.is_file())
            body = (meta.path.parent / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn(body, str(meta.to_l1_item()))
