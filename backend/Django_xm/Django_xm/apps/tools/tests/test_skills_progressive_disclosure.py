"""Skills 三级渐进披露验收测试（文件系统为真相源版本）。

- Level 1：_build_skill_metadata_section 仅含 name/description，不含 SKILL.md body
- Level 2：invoke_skill 返回 SKILL.md body（信封包裹）、$ARGUMENTS/${SKILL_DIR} 替换、
  超长 body 截断
- Level 3：read_skill_resource 读取 references/assets（二进制 base64）、路径穿越拒绝
- 装配：披露工具作为系统工具默认装配，用户隔离
- 发现：system/users 两层、用户覆盖系统、非法 frontmatter 非阻塞告警

运行（backend/Django_xm 目录，conda env langchain_xm）：
    python manage.py test Django_xm.apps.tools.tests.test_skills_progressive_disclosure --noinput
"""

import os
import shutil
import tempfile

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from pathlib import Path

from django.test import SimpleTestCase

from Django_xm.apps.agent_hub.builders._common import _build_skill_metadata_section
from Django_xm.apps.tools.skills.loader import SkillLoader
from Django_xm.apps.tools.skills.tool import (
    SKILL_INSTRUCTIONS_END,
    SKILL_INSTRUCTIONS_START,
    SKILL_OUTPUT_MAX_CHARS,
    InvokeSkillTool,
    ReadSkillResourceTool,
    _truncate_skill_output,
    create_skill_disclosure_tools,
    wrap_skill_instructions,
)

BODY_MARKER = "SECRET_BODY_MARKER_V1_XYZ"
REF_MARKER = "REFERENCE_DOC_MARKER_ABC"
SKILL_NAME = "disclosure-skill"


class _FSFixture:
    def _setup_dirs(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="skills_disclosure_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.system = self.tmp / "system"
        self.users = self.tmp / "users"
        self.system.mkdir()
        self.users.mkdir()
        self.loader = SkillLoader(skills_dir=self.tmp, system_dir=self.system, users_dir=self.users)

    def _write_skill(self, base: Path, name: str, body: str, *, description: str = "测试技能"):
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n", encoding="utf-8"
        )
        return d


class Level1MetadataTests(SimpleTestCase, _FSFixture):
    def setUp(self):
        self._setup_dirs()

    def test_l1_section_excludes_body(self):
        self._write_skill(self.system, SKILL_NAME, BODY_MARKER)
        tools = create_skill_disclosure_tools(
            user_id=None,
            available_skills=[m.to_l1_item() for m in self.loader.discover_skills()],
            skills_loader=self.loader,
        )
        section = _build_skill_metadata_section(tools)
        self.assertIsNotNone(section)
        self.assertIn(SKILL_NAME, section)
        self.assertIn("测试技能", section)
        self.assertNotIn(BODY_MARKER, section)

    def test_no_skills_yields_none(self):
        tools = create_skill_disclosure_tools(user_id=None, available_skills=[], skills_loader=self.loader)
        self.assertIsNone(_build_skill_metadata_section(tools))


class InvokeSkillToolTests(SimpleTestCase, _FSFixture):
    def setUp(self):
        self._setup_dirs()
        self._write_skill(self.system, SKILL_NAME, f"{BODY_MARKER}\n\n参数: $ARGUMENTS\n目录: ${{SKILL_DIR}}")

    def _tool(self):
        return InvokeSkillTool(user_id=None, skills_loader=self.loader)

    def test_returns_body_with_envelope(self):
        result = self._tool()._run(SKILL_NAME)
        self.assertIn(SKILL_INSTRUCTIONS_START.format(name=SKILL_NAME), result)
        self.assertIn(SKILL_INSTRUCTIONS_END, result)
        self.assertIn(BODY_MARKER, result)

    def test_argument_and_dir_substitution(self):
        result = self._tool()._run(SKILL_NAME, args="hello")
        self.assertIn("参数: hello", result)
        self.assertIn("目录: " + str(self.system / SKILL_NAME), result)
        self.assertNotIn("$ARGUMENTS", result)

    def test_missing_skill_returns_error(self):
        result = self._tool()._run("no-such-skill")
        self.assertIn("未找到技能", result)

    def test_truncation_marker(self):
        long_body = "x" * (SKILL_OUTPUT_MAX_CHARS + 100)
        self._write_skill(self.system, SKILL_NAME, long_body)
        result = self._tool()._run(SKILL_NAME)
        self.assertIn("技能内容过长已截断", result)
        self.assertIn(SKILL_INSTRUCTIONS_END, result)


class ReadSkillResourceToolTests(SimpleTestCase, _FSFixture):
    def setUp(self):
        self._setup_dirs()
        d = self._write_skill(self.system, SKILL_NAME, BODY_MARKER)
        (d / "references").mkdir()
        (d / "references" / "api.md").write_text(f"# API\n{REF_MARKER}\n", encoding="utf-8")
        (d / "assets").mkdir()
        (d / "assets" / "blob.bin").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")

    def _tool(self):
        return ReadSkillResourceTool(user_id=None, skills_loader=self.loader)

    def test_read_text_resource(self):
        result = self._tool()._run(SKILL_NAME, "references/api.md")
        self.assertIn(REF_MARKER, result)

    def test_binary_resource_base64(self):
        result = self._tool()._run(SKILL_NAME, "assets/blob.bin")
        self.assertIn("base64", result)

    def test_path_traversal_rejected(self):
        result = self._tool()._run(SKILL_NAME, "../../etc/passwd")
        self.assertIn("路径非法", result)

    def test_missing_resource(self):
        result = self._tool()._run(SKILL_NAME, "references/nope.md")
        self.assertIn("不存在", result)


class UserIsolationTests(SimpleTestCase, _FSFixture):
    def setUp(self):
        self._setup_dirs()

    def test_user_skill_overrides_system(self):
        self._write_skill(self.system, SKILL_NAME, "system body", description="系统版")
        self._write_skill(self.users / "7", SKILL_NAME, "user body", description="用户版")
        skills = self.loader.discover_skills(user_id=7)
        item = next(s for s in skills if s.name == SKILL_NAME)
        self.assertEqual(item.source, "user")
        self.assertEqual(item.description, "用户版")
        body = self.loader.activate_skill(SKILL_NAME, user_id=7)
        self.assertIn("user body", body)

    def test_other_user_cannot_see(self):
        self._write_skill(self.users / "7", SKILL_NAME, "secret")
        skills = self.loader.discover_skills(user_id=8)
        self.assertNotIn(SKILL_NAME, [s.name for s in skills])
        self.assertIsNone(self.loader.activate_skill(SKILL_NAME, user_id=8))
