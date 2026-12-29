"""Skill 发现与校验：文件系统为唯一真相源。

两层目录：
- system: SKILLS_SYSTEM_DIR/<name>/SKILL.md
- user:   SKILLS_USERS_DIR/<user_id>/<name>/SKILL.md

发现期只产出 L1 元数据（name/description/source/path），不读取 SKILL.md body。
非法技能不进入清单，转为 warning，不阻断构建。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Agent Skills 规范：小写字母数字与连字符，1-64 字符，前后无连字符，无连续连字符
SKILL_NAME_PATTERN = re.compile(r"^(?!.*--)[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
SKILL_DESCRIPTION_MAX = 1024


@dataclass(frozen=True)
class SkillMetadata:
    """L1 元数据：发现期产出，可安全进入 system prompt。

    字段对齐 Agent Skills 规范六字段 + 四个精选扩展（见 spec §元数据与文件契约）。
    运行时才用到的执行字段（context/allowed-tools/paths）随元数据承载，
    由 B2/B3/B4 消费；解析阶段只读取、不解释。
    """

    name: str
    description: str
    source: str  # "system" | "user"
    path: Path
    license: str = ""
    compatibility: str = ""
    metadata: dict = field(default_factory=dict)
    allowed_tools: tuple[str, ...] = ()
    disable_model_invocation: bool = False
    context: str = ""
    paths: tuple[str, ...] = ()
    when_to_use: str = ""
    sidecar: dict = field(default_factory=dict)

    def to_l1_item(self) -> dict[str, object]:
        """L1 清单项：只含 name/description/source/path，不含 body 与执行字段。"""
        return {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "path": str(self.path),
        }

    def to_manifest_item(self) -> dict[str, object]:
        """内部清单：承载完整元数据契约，供执行层与调试端点使用，不进 system prompt。"""
        return {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "path": str(self.path),
            "license": self.license,
            "compatibility": self.compatibility,
            "metadata": self.metadata,
            "allowed_tools": list(self.allowed_tools),
            "disable_model_invocation": self.disable_model_invocation,
            "context": self.context,
            "paths": list(self.paths),
            "when_to_use": self.when_to_use,
            "sidecar": self.sidecar,
        }


@dataclass
class DiscoveryResult:
    skills: list[SkillMetadata] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _parse_frontmatter(content: str) -> tuple[dict | None, str]:
    """解析 SKILL.md 的 YAML frontmatter，返回 (frontmatter, body)。"""
    pattern = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)", re.DOTALL)
    match = pattern.match(content)
    if not match:
        return None, content
    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return None, content
    if not isinstance(frontmatter, dict):
        return None, content
    return frontmatter, match.group(2).strip()


def _read_sidecar(skill_dir: Path) -> dict:
    """读取 side-car agents/openai.yaml（宿主专属元数据），缺失/损坏均降级为空。"""
    sidecar_path = skill_dir / "agents" / "openai.yaml"
    if not sidecar_path.is_file():
        return {}
    try:
        data = yaml.safe_load(sidecar_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}


def _as_str_tuple(value: object) -> tuple[str, ...]:
    """把 allowed-tools / paths 归一化为字符串元组，兼容 YAML 列表与空格分隔字符串。"""
    if isinstance(value, list):
        return tuple(str(v) for v in value if isinstance(v, str) and v)
    if isinstance(value, str) and value.strip():
        return tuple(value.split())
    return ()


def _read_metadata(skill_md: Path, source: str) -> SkillMetadata:
    """读取并校验一个 SKILL.md 的 frontmatter，失败抛 ValueError。

    description 超长时截断并追加标记（spec §描述长度），不排除技能。
    """
    content = skill_md.read_text(encoding="utf-8")
    frontmatter, _ = _parse_frontmatter(content)
    if frontmatter is None:
        raise ValueError("缺少合法的 YAML frontmatter")

    name = frontmatter.get("name")
    description = frontmatter.get("description")
    if not isinstance(name, str) or not name:
        raise ValueError("frontmatter 缺少必填字段 'name'")
    if not isinstance(description, str) or not description:
        raise ValueError("frontmatter 缺少必填字段 'description'")

    if not SKILL_NAME_PATTERN.match(name):
        raise ValueError(
            f"name '{name}' 不符合规范：1-64 字符，小写字母数字与单个连字符，前后无连字符"
        )
    if name != skill_md.parent.name:
        raise ValueError(
            f"name '{name}' 与目录名 '{skill_md.parent.name}' 不一致"
        )
    if len(description) > SKILL_DESCRIPTION_MAX:
        description = description[:SKILL_DESCRIPTION_MAX] + "…[描述已截断]"

    when_to_use = frontmatter.get("when_to_use", "")
    if isinstance(when_to_use, str) and when_to_use:
        description = f"{description} {when_to_use}".strip()

    metadata = frontmatter.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}

    return SkillMetadata(
        name=name,
        description=description,
        source=source,
        path=skill_md,
        license=str(frontmatter.get("license", "") or ""),
        compatibility=str(frontmatter.get("compatibility", "") or ""),
        metadata=metadata,
        allowed_tools=_as_str_tuple(frontmatter.get("allowed-tools")),
        disable_model_invocation=bool(frontmatter.get("disable-model-invocation", False)),
        context=str(frontmatter.get("context", "") or ""),
        paths=_as_str_tuple(frontmatter.get("paths")),
        when_to_use=str(when_to_use or ""),
        sidecar=_read_sidecar(skill_md.parent),
    )


def _scan_root(root: Path, source: str, user_id: int | None, warnings: list[str]) -> dict[str, SkillMetadata]:
    """扫描一层目录，返回 name -> SkillMetadata（本层内后者覆盖前者，实际不会重名）。"""
    found: dict[str, SkillMetadata] = {}
    if not root.is_dir():
        return found

    # 用户层按 user_id 子目录组织；系统层直接是 <name>/SKILL.md
    if source == "user":
        if user_id is None:
            candidates = [d for u in sorted(root.iterdir()) if u.is_dir() for d in sorted(u.iterdir()) if d.is_dir()]
        else:
            user_root = root / str(user_id)
            candidates = [d for d in sorted(user_root.iterdir()) if d.is_dir()] if user_root.is_dir() else []
    else:
        candidates = [d for d in sorted(root.iterdir()) if d.is_dir()]

    for skill_dir in candidates:
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            warnings.append(f"跳过 {skill_md.parent}: 缺少 SKILL.md")
            continue
        try:
            meta = _read_metadata(skill_md, source)
            found[meta.name] = meta
        except (OSError, UnicodeDecodeError) as e:
            warnings.append(f"跳过 {skill_md}: 读取失败 {e}")
        except ValueError as e:
            warnings.append(f"跳过 {skill_md}: {e}")

    return found


def discover_skills(
    *,
    system_dir: Path,
    users_dir: Path,
    user_id: int | None = None,
) -> DiscoveryResult:
    """扫描两层目录，返回 L1 元数据与告警。

    优先级：用户级覆盖系统级（同名 skill 以用户级为准）。
    """
    result = DiscoveryResult()
    system = _scan_root(system_dir, "system", user_id, result.warnings)
    user = _scan_root(users_dir, "user", user_id, result.warnings)
    merged = {**system, **user}
    result.skills = [merged[name] for name in sorted(merged)]
    if result.warnings:
        logger.warning("Skill 发现告警 (%d 条): %s", len(result.warnings), result.warnings)
    return result
