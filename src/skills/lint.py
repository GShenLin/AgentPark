"""Pure-Python structural, hygiene, link, and security linter for AgentPark Skill bundles."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal

from nodes.agent_skill_loader import SkillLoadError, _parse_frontmatter
from src.permissions.threat_scanner import scan_text_threats

Severity = Literal["error", "warning"]

WARN_SKILL_MD_BYTES = 12_000
MAX_SKILL_MD_BYTES = 20_000
MAX_DESCRIPTION_CHARS = 1_024

_DEV_DIR_NAMES = frozenset({"test", "tests", "__pycache__", ".pytest_cache", "node_modules"})
_DEV_FILE_RE = re.compile(r"^(?:creation-log\.md|test-[a-z0-9_.-]+\.md|\.env(?:\..+)?)$", re.IGNORECASE)
_WORKFLOW_SPOILER_RE = re.compile(
    r"(?:\bstep\s*1\b.*\bstep\s*2\b|\bfirst\b[^.\n]{1,80}\bthen\b[^.\n]{1,80}\bfinally\b|\bworkflow\s*:|步骤\s*1.{1,40}步骤\s*2)",
    re.IGNORECASE,
)
_HARDCODED_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]{2,40}/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]{2,40}\\)"
)
_REL_LINK_RE = re.compile(
    r"(?:\[[^\]]*\]\(((?:references|scripts|assets)/[^)\s#?]+)\)|`((?:references|scripts|assets)/[^`\s#?]+)`)"
)


@dataclass(frozen=True)
class SkillLintIssue:
    severity: Severity
    code: str
    skill: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "code": self.code,
            "skill": self.skill,
            "path": self.path,
            "message": self.message,
        }


@dataclass(frozen=True)
class SkillLintReport:
    skill: str
    path: str
    issues: tuple[SkillLintIssue, ...]

    @property
    def errors(self) -> tuple[SkillLintIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[SkillLintIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors


def lint_skill_content(
    skill_name: str,
    content: str,
    *,
    skill_path: str = "",
    bundle_dir: Path | None = None,
    max_bytes: int = MAX_SKILL_MD_BYTES,
    warn_bytes: int = WARN_SKILL_MD_BYTES,
    check_threats: bool = True,
) -> SkillLintReport:
    """Lint raw SKILL.md content (usable both for on-disk bundles and staged evolution candidates)."""
    issues: list[SkillLintIssue] = []
    label_path = skill_path or (str(bundle_dir / "SKILL.md") if bundle_dir else f"{skill_name}/SKILL.md")

    raw_bytes = len(content.encode("utf-8"))
    if raw_bytes > max_bytes:
        issues.append(SkillLintIssue(
            "error",
            "SKILL_MD_TOO_LARGE",
            skill_name,
            label_path,
            f"SKILL.md is {raw_bytes:,} bytes (limit {max_bytes:,}); split detail into references/ to avoid post-compaction truncation.",
        ))
    elif raw_bytes > warn_bytes:
        issues.append(SkillLintIssue(
            "warning",
            "SKILL_MD_LARGE",
            skill_name,
            label_path,
            f"SKILL.md is {raw_bytes:,} bytes (warn threshold {warn_bytes:,}); consider moving reference tables to references/.",
        ))

    metadata: dict | None = None
    try:
        metadata = _parse_frontmatter(content, node_id="", requested_name=skill_name, path=label_path)
    except (SkillLoadError, ValueError) as exc:
        issues.append(SkillLintIssue("error", "INVALID_FRONTMATTER", skill_name, label_path, str(exc)))

    if isinstance(metadata, dict):
        for field_name in ("name", "description"):
            val = metadata.get(field_name)
            if not isinstance(val, str) or not val.strip():
                issues.append(SkillLintIssue(
                    "error",
                    "MISSING_FIELD",
                    skill_name,
                    label_path,
                    f"SKILL.md frontmatter requires non-empty string field '{field_name}'.",
                ))
        desc = metadata.get("description")
        if isinstance(desc, str):
            if len(desc) > MAX_DESCRIPTION_CHARS:
                issues.append(SkillLintIssue(
                    "error",
                    "DESCRIPTION_TOO_LONG",
                    skill_name,
                    label_path,
                    f"description is {len(desc)} chars (limit {MAX_DESCRIPTION_CHARS}).",
                ))
            if _WORKFLOW_SPOILER_RE.search(desc):
                issues.append(SkillLintIssue(
                    "warning",
                    "DESCRIPTION_WORKFLOW_SPOILER",
                    skill_name,
                    label_path,
                    "description summarizes workflow steps instead of trigger conditions; models may skip activate_skill.",
                ))

    if _HARDCODED_PATH_RE.search(content):
        issues.append(SkillLintIssue(
            "warning",
            "HARDCODED_HOST_PATH",
            skill_name,
            label_path,
            "SKILL.md contains a hardcoded user home path (/Users/..., /home/..., or C:\\Users\\...).",
        ))

    if bundle_dir is not None and bundle_dir.is_dir():
        _lint_bundle_layout_and_links(skill_name, content, bundle_dir, label_path, issues)

    if check_threats:
        for finding in scan_text_threats(content):
            issues.append(SkillLintIssue(
                "error",
                f"THREAT_{finding.pattern_id.upper()}",
                skill_name,
                label_path,
                f"Security threat detected: {finding.message}",
            ))

    return SkillLintReport(skill=skill_name, path=label_path, issues=tuple(issues))


def _lint_bundle_layout_and_links(
    skill_name: str,
    content: str,
    bundle_dir: Path,
    label_path: str,
    issues: list[SkillLintIssue],
) -> None:
    resolved_root = bundle_dir.resolve()
    for child in sorted(bundle_dir.iterdir(), key=lambda p: p.name.casefold()):
        if child.is_dir() and child.name.lower() in _DEV_DIR_NAMES:
            issues.append(SkillLintIssue(
                "error",
                "DEV_ARTIFACT_IN_SKILL",
                skill_name,
                str(child),
                f"Development/test directory '{child.name}/' must not be shipped inside a live skill bundle.",
            ))
        elif child.is_file() and _DEV_FILE_RE.match(child.name):
            issues.append(SkillLintIssue(
                "error",
                "DEV_ARTIFACT_IN_SKILL",
                skill_name,
                str(child),
                f"Development/secret file '{child.name}' must not be shipped inside a live skill bundle.",
            ))

    seen_refs: set[str] = set()
    for match in _REL_LINK_RE.finditer(content):
        rel = (match.group(1) or match.group(2) or "").strip().rstrip(".,;:")
        if not rel or "<" in rel or "*" in rel or "{" in rel or rel in seen_refs:
            continue
        seen_refs.add(rel)
        target = (bundle_dir / rel).resolve()
        if not target.is_relative_to(resolved_root) or not target.exists():
            issues.append(SkillLintIssue(
                "error",
                "BROKEN_RELATIVE_LINK",
                skill_name,
                label_path,
                f"Referenced bundle resource '{rel}' does not exist inside '{bundle_dir.name}'.",
            ))


def lint_skill_bundle(
    bundle_dir: Path,
    *,
    skill_name: str | None = None,
    max_bytes: int = MAX_SKILL_MD_BYTES,
    warn_bytes: int = WARN_SKILL_MD_BYTES,
    check_threats: bool = True,
) -> SkillLintReport:
    name = skill_name or bundle_dir.name
    skill_md = bundle_dir / "SKILL.md"
    if not skill_md.is_file():
        return SkillLintReport(
            skill=name,
            path=str(bundle_dir),
            issues=(SkillLintIssue(
                "warning",
                "ORPHAN_SKILL_DIR",
                name,
                str(bundle_dir),
                f"Directory '{name}' contains files but no SKILL.md and no nested skill bundles.",
            ),),
        )
    try:
        content = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return SkillLintReport(
            skill=name,
            path=str(skill_md),
            issues=(SkillLintIssue("error", "UNREADABLE_SKILL_MD", name, str(skill_md), str(exc)),),
        )
    return lint_skill_content(
        name,
        content,
        skill_path=str(skill_md),
        bundle_dir=bundle_dir,
        max_bytes=max_bytes,
        warn_bytes=warn_bytes,
        check_threats=check_threats,
    )


def lint_skill_root(
    root: str | Path,
    *,
    max_bytes: int = MAX_SKILL_MD_BYTES,
    warn_bytes: int = WARN_SKILL_MD_BYTES,
    check_threats: bool = True,
) -> list[SkillLintReport]:
    """Lint all skill bundles and detect orphan skill directories under a root."""
    root_path = Path(root)
    if not root_path.is_dir():
        return []
    reports: list[SkillLintReport] = []

    def _has_nested_skill(directory: Path) -> bool:
        for child in directory.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                if (child / "SKILL.md").is_file() or _has_nested_skill(child):
                    return True
        return False

    def _visit(parent: Path) -> None:
        for child in sorted(parent.iterdir(), key=lambda p: p.name.casefold()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            rel = child.relative_to(root_path).as_posix()
            if (child / "SKILL.md").is_file():
                reports.append(lint_skill_bundle(
                    child,
                    skill_name=rel,
                    max_bytes=max_bytes,
                    warn_bytes=warn_bytes,
                    check_threats=check_threats,
                ))
            elif _has_nested_skill(child):
                _visit(child)
            else:
                reports.append(lint_skill_bundle(child, skill_name=rel))

    _visit(root_path)
    return reports


__all__ = [
    "MAX_DESCRIPTION_CHARS",
    "MAX_SKILL_MD_BYTES",
    "WARN_SKILL_MD_BYTES",
    "SkillLintIssue",
    "SkillLintReport",
    "lint_skill_bundle",
    "lint_skill_content",
    "lint_skill_root",
]
