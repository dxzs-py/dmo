"""SkillLoader — 文件系统技能加载器。

文件系统是唯一真相源：
- discover_skills(): Level 1，扫描 system/users 两层目录返回 L1 元数据
- activate_skill(): Level 2，按名称读取 SKILL.md body
- load_resource(): Level 3，按需读取 references/ assets/ scripts/ 资源
- validate/install/uninstall_skill_package(): ZIP 包管理（解压到用户层，不写 ORM）
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
import zipfile
from pathlib import Path

import yaml

from Django_xm.apps.tools.skills.discovery import (
    SkillMetadata,
    _parse_frontmatter,
    _read_metadata,
    discover_skills,
)

logger = logging.getLogger(__name__)

SKILL_NAME_PATTERN = re.compile(r"^(?!.*--)[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")

# ZIP 解压安全上限
SKILL_ZIP_MAX_ENTRIES = 2000
SKILL_ZIP_MAX_FILE_SIZE = 50 * 1024 * 1024
SKILL_ZIP_MAX_TOTAL_SIZE = 500 * 1024 * 1024
SKILL_MD_MAX_SIZE = 1024 * 1024
SKILL_DESCRIPTION_MAX = 1024


class SkillLoader:
    """Agent Skills 规范的文件系统加载器"""

    def __init__(
        self,
        skills_dir: str | Path | None = None,
        *,
        system_dir: str | Path | None = None,
        users_dir: str | Path | None = None,
    ):
        from django.conf import settings

        root = Path(skills_dir) if skills_dir is not None else Path(settings.SKILLS_DIR)
        self.skills_dir = root
        self.system_dir = Path(system_dir) if system_dir is not None else Path(settings.SKILLS_SYSTEM_DIR)
        self.users_dir = Path(users_dir) if users_dir is not None else Path(settings.SKILLS_USERS_DIR)
        for d in (self.skills_dir, self.system_dir, self.users_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ---- Level 1: Discovery ----

    def discover_skills(self, user_id: int | None = None) -> list[SkillMetadata]:
        """扫描两层目录，返回 L1 元数据（不含 body）。"""
        return discover_skills(
            system_dir=self.system_dir, users_dir=self.users_dir, user_id=user_id
        ).skills

    def get_metadata(self, name: str, user_id: int | None = None) -> SkillMetadata | None:
        """读取单个技能的完整元数据（含 context/allowed_tools 等执行字段）。

        B3 fork / allowed-tools 消费点；目录缺失或 frontmatter 非法返回 None。
        """
        skill_dir = self._get_skill_dir(name, user_id)
        if skill_dir is None:
            return None
        try:
            source = "user" if skill_dir.is_relative_to(self.users_dir) else "system"
            return _read_metadata(skill_dir / "SKILL.md", source)
        except (OSError, UnicodeDecodeError, ValueError):
            logger.warning("读取 Skill '%s' 元数据失败", name, exc_info=True)
            return None

    # ---- 内部查找 ----

    def _get_skill_dir(self, name: str, user_id: int | None = None) -> Path | None:
        """按名称定位技能目录：用户级优先，其次系统级。"""
        if user_id is not None:
            candidate = self.users_dir / str(user_id) / name
            if candidate.is_dir() and (candidate / "SKILL.md").is_file():
                return candidate
        candidate = self.system_dir / name
        if candidate.is_dir() and (candidate / "SKILL.md").is_file():
            return candidate
        return None

    # ---- Level 2: Activation ----

    def activate_skill(self, name: str, user_id: int | None = None) -> str | None:
        """读取 SKILL.md body（不含 frontmatter）。"""
        skill_dir = self._get_skill_dir(name, user_id)
        if skill_dir is None:
            return None
        skill_md = skill_dir / "SKILL.md"
        try:
            _, body = _parse_frontmatter(skill_md.read_text(encoding="utf-8"))
            return body or ""
        except (OSError, UnicodeDecodeError):
            logger.exception("加载 Skill '%s' 指令失败", name)
            return None

    # ---- Level 3: Execution ----

    def load_resource(self, name: str, resource_path: str, user_id: int | None = None) -> str | None:
        """按需读取技能资源文件；文本直返，二进制 base64。"""
        skill_dir = self._get_skill_dir(name, user_id)
        if skill_dir is None:
            return None

        full_path = skill_dir / resource_path
        if not self._is_within_base_dir(str(full_path), str(skill_dir)):
            logger.warning("路径遍历攻击检测: %s", resource_path)
            return None
        if not full_path.is_file():
            logger.warning("Skill '%s' 资源文件不存在: %s", name, full_path)
            return None
        try:
            return full_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            import base64

            return base64.b64encode(full_path.read_bytes()).decode("ascii")

    # ---- 包管理 ----

    def validate_skill_package(self, zip_path: str) -> tuple[bool, str, dict | None]:
        """验证 ZIP 是否符合 Agent Skills 规范。"""
        if not os.path.isfile(zip_path):
            return False, f"文件不存在: {zip_path}", None
        if not zipfile.is_zipfile(zip_path):
            return False, "不是有效的 ZIP 文件", None

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                candidates = [
                    n for n in zf.namelist()
                    if n.endswith("SKILL.md") and "__MACOSX" not in n
                ]
                if not candidates:
                    return False, "压缩包中未找到 SKILL.md 文件", None

                skill_md_name = candidates[0]
                if zf.getinfo(skill_md_name).file_size > SKILL_MD_MAX_SIZE:
                    return False, f"SKILL.md 体积超过 {SKILL_MD_MAX_SIZE} 字节上限", None

                parts = [p for p in skill_md_name.split("/") if p]
                dir_name = os.path.splitext(os.path.basename(zip_path))[0] if len(parts) < 2 else parts[-2]

                content = zf.read(skill_md_name).decode("utf-8")
                frontmatter, _ = _parse_frontmatter(content)
                if frontmatter is None:
                    return False, "SKILL.md 缺少 YAML frontmatter", None

                name = frontmatter.get("name", "")
                description = frontmatter.get("description", "")
                if not name:
                    return False, "SKILL.md frontmatter 缺少必填字段 'name'", None
                if not description:
                    return False, "SKILL.md frontmatter 缺少必填字段 'description'", None
                if not SKILL_NAME_PATTERN.match(name):
                    return False, f"name '{name}' 不符合规范", None
                if name != dir_name:
                    return False, f"name '{name}' 与目录名 '{dir_name}' 不匹配", None
                if len(description) > SKILL_DESCRIPTION_MAX:
                    frontmatter["description"] = description[:SKILL_DESCRIPTION_MAX] + "…[描述已截断]"

                return True, "验证通过", frontmatter
        except zipfile.BadZipFile:
            return False, "ZIP 文件损坏", None
        except Exception as e:
            return False, f"验证失败: {e}", None

    def install_skill_package(
        self, zip_path: str, user_id: int, *, source: str = "user"
    ) -> tuple[bool, str, dict | None]:
        """解压安装到用户层目录。source='system' 时装到系统层。"""
        is_valid, msg, frontmatter = self.validate_skill_package(zip_path)
        if not is_valid or frontmatter is None:
            return False, msg, None

        name = frontmatter["name"]
        base = self.system_dir if source == "system" else self.users_dir / str(user_id)
        target_dir = base / name
        tmp_dir = base / f".{name}.tmp-{uuid.uuid4().hex[:8]}"
        backup_dir = base / f".{name}.bak-{uuid.uuid4().hex[:8]}"
        backup_from: Path | None = None
        placed = False

        try:
            base.mkdir(parents=True, exist_ok=True)
            self._extract_skill_zip(zip_path, str(tmp_dir))
            if target_dir.is_dir():
                os.rename(target_dir, backup_dir)
                backup_from = target_dir
            os.rename(tmp_dir, target_dir)
            placed = True
            logger.info("Skill '%s' 安装成功 (source=%s, dir=%s)", name, source, target_dir)
            return (
                True,
                f"Skill '{name}' 安装成功",
                {"name": name, "description": frontmatter["description"], "source": source},
            )
        except Exception as e:
            if placed and target_dir.is_dir():
                shutil.rmtree(target_dir, ignore_errors=True)
            if backup_from is not None and backup_dir.is_dir():
                try:
                    os.rename(backup_dir, backup_from)
                except OSError:
                    logger.exception("恢复旧 Skill 目录失败: %s -> %s", backup_dir, backup_from)
            logger.exception("安装 Skill 失败")
            return False, f"安装失败: {e}", None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if backup_from is not None and not target_dir.is_dir() and backup_dir.is_dir():
                os.rename(backup_dir, backup_from)

    def uninstall_skill_package(self, name: str, user_id: int, *, source: str = "user") -> tuple[bool, str]:
        """删除技能目录（系统级需 source='system'）。"""
        base = self.system_dir if source == "system" else self.users_dir / str(user_id)
        target = base / name
        if not target.is_dir():
            return False, f"未找到 Skill '{name}'"
        shutil.rmtree(target, ignore_errors=True)
        logger.info("Skill '%s' 已卸载 (source=%s)", name, source)
        return True, f"Skill '{name}' 已卸载"

    # ---- 内部方法 ----

    @staticmethod
    def _is_within_base_dir(path: str, base_dir: str) -> bool:
        try:
            return Path(path).resolve().is_relative_to(Path(base_dir).resolve())
        except (OSError, ValueError):
            return False

    @staticmethod
    def _extract_skill_zip(zip_path: str, dest_dir: str) -> None:
        """解压 ZIP 到目标目录，含 ZIP bomb 与 Zip Slip 防护。"""
        os.makedirs(dest_dir, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = [
                info for info in zf.infolist()
                if not info.is_dir() and "__MACOSX" not in info.filename
            ]
            if len(members) > SKILL_ZIP_MAX_ENTRIES:
                raise ValueError(f"ZIP 成员数超限: {len(members)}")
            if sum(i.file_size for i in members) > SKILL_ZIP_MAX_TOTAL_SIZE:
                raise ValueError("ZIP 总解压体积超限")
            for info in members:
                if info.file_size > SKILL_ZIP_MAX_FILE_SIZE:
                    raise ValueError(f"ZIP 单文件解压体积超限: {info.filename}")

            candidates = [
                n for n in zf.namelist() if n.endswith("SKILL.md") and "__MACOSX" not in n
            ]
            prefix = ""
            if candidates:
                parts = candidates[0].split("/")
                non_empty = [p for p in parts if p]
                if len(non_empty) >= 2:
                    prefix = "/".join(parts[: parts.index(non_empty[0]) + 1]) + "/"

            for info in members:
                member = info.filename
                relative = member[len(prefix):] if prefix and member.startswith(prefix) else member
                if not relative:
                    continue
                target_path = os.path.join(dest_dir, relative)
                if not SkillLoader._is_within_base_dir(target_path, dest_dir):
                    raise ValueError(f"ZIP 成员路径非法（Zip Slip）: {member}")
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with open(target_path, "wb") as f:
                    f.write(zf.read(member))
