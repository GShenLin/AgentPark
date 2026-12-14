from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import yaml

from nodes.agent_skill_cache import (
    get_or_load_cached_skill,
    lookup_cached_skill_root,
    remember_skill_root,
)
from nodes.agent_skill_dependencies import SkillDependencyLoadError, collect_skill_dependencies, read_skill_agent_dependencies
from src.capabilities.discovery_cache import cached_discovery_value
from src.workspace_settings import get_workspace_root
from src.name_lists import NameListContract, path_reference_key
from src.skills.resource_index import SkillResource, build_skill_resource_index, skill_resource_keys
from src.skills.script_manifest import SkillScriptDefinition, SkillScriptManifestError, load_skill_script_manifest
from src.skills.roots import configured_skill_roots, configured_skill_sources
from src.skills.activation_policy import read_activation_scope


SKILL_ROOT_RELATIVE_PATH = os.path.join(".agents", "skills")
SKILL_FILENAME = "SKILL.md"
SKILL_OPEN_TAG = "<skills_instructions>"
SKILL_CLOSE_TAG = "</skills_instructions>"


@dataclass(frozen=True)
class SkillDefinition:
    name: str
    description: str
    path: str
    content: str
    version: str = ""
    tools: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    mcp_server_configs: dict[str, dict] = field(default_factory=dict)
    resource_root: str = ""
    resources: tuple[SkillResource, ...] = ()
    script_tools: tuple[SkillScriptDefinition, ...] = ()
    activation_scope: str = "turn"
    reference: str = ""


class SkillLoadError(RuntimeError):
    pass


SKILL_NAME_LIST = NameListContract(
    list_label="skills",
    item_label="skill names",
    error_type=SkillLoadError,
    key_func=path_reference_key,
)


def list_available_skill_options(skill_root: str | None = None) -> list[dict[str, str]]:
    if skill_root is not None:
        return _list_available_skill_options_for_root(os.path.abspath(skill_root))

    options_by_name: dict[str, dict[str, str]] = {}
    for source in configured_skill_sources(default_skill_root(), user_skill_root()):
        for option in _list_available_skill_options_for_root(source["path"]):
            options_by_name.setdefault(path_reference_key(option["value"]), {**option, "source": source["kind"]})
    options = list(options_by_name.values())
    options.sort(key=lambda item: (item["label"].casefold(), item["value"].casefold()))
    return options


def _list_available_skill_options_for_root(root: str) -> list[dict[str, str]]:
    if not os.path.isdir(root):
        return []

    return cached_discovery_value("skills", root, lambda: _list_available_skill_options_uncached(root))


def _list_available_skill_options_uncached(root: str) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    root_real = os.path.realpath(root)
    for current_dir, dirnames, filenames in os.walk(root_real):
        dirnames[:] = [
            name for name in dirnames
            if _is_valid_skill_path_part(name)
        ]
        if SKILL_FILENAME not in filenames:
            continue
        rel = os.path.relpath(current_dir, root_real)
        if rel in {".", ""}:
            continue
        value = rel.replace(os.sep, "/")
        if not _is_valid_skill_reference(value):
            continue
        metadata = _read_skill_option_metadata(os.path.join(current_dir, SKILL_FILENAME), fallback=value)
        option = {"value": value, "label": metadata["label"]}
        if metadata["version"]:
            option["version"] = metadata["version"]
        options.append(option)
    options.sort(key=lambda item: (item["label"].casefold(), item["value"].casefold()))
    return options


def default_skill_root() -> str:
    return os.path.join(get_workspace_root(), SKILL_ROOT_RELATIVE_PATH)


def user_skill_root() -> str:
    return os.path.join(os.path.expanduser("~"), SKILL_ROOT_RELATIVE_PATH)


def default_skill_roots() -> tuple[str, ...]:
    return configured_skill_roots(default_skill_root(), user_skill_root())


def load_node_skills(
    values: object,
    *,
    node_id: object = "",
    skill_root: str | None = None,
    workspace_skill_root: Path | None = None,
) -> list[SkillDefinition]:
    names = SKILL_NAME_LIST.parse(values)
    if not names:
        return []

    if skill_root is not None:
        root = os.path.abspath(skill_root)
        if not os.path.isdir(root):
            raise SkillLoadError(f"skill root does not exist: {root}")
        return [_load_skill(name, root, node_id=node_id) for name in names]

    roots = default_skill_roots()
    return [_load_skill_from_roots(name, roots, node_id=node_id, workspace_skill_root=workspace_skill_root)
            for name in names]


def _load_skill_from_roots(name: str, roots: Iterable[str], *, node_id: object = "",
                           workspace_skill_root: Path | None = None) -> SkillDefinition:
    roots_tuple = tuple(os.path.abspath(root) for root in roots)
    ref_key = path_reference_key(name)
    cached_loc = lookup_cached_skill_root(roots_tuple, workspace_skill_root, ref_key)
    if cached_loc is not None:
        matched_root, is_ws = cached_loc
        if is_ws:
            return _load_workspace_skill(ref_key, Path(matched_root), node_id=node_id)
        return _load_skill(name, matched_root, node_id=node_id)

    searched_roots: list[str] = []
    preceding_dirs: list[tuple[str, str]] = []
    for resolved_root in roots_tuple:
        searched_roots.append(resolved_root)
        if not os.path.isdir(resolved_root):
            preceding_dirs.append((resolved_root, os.path.join(resolved_root, *re.split(r"[\\/]+", ref_key))))
            continue
        skill_dir = _resolve_skill_dir(resolved_root, name, node_id=node_id)
        if os.path.lexists(skill_dir):
            remember_skill_root(
                roots_tuple, workspace_skill_root, ref_key,
                matched_root=resolved_root, is_workspace=False,
                preceding_dirs=preceding_dirs, target_dir=skill_dir,
            )
            return _load_skill(name, resolved_root, node_id=node_id, skill_dir=skill_dir)
        preceding_dirs.append((resolved_root, skill_dir))

    if workspace_skill_root is not None:
        searched_roots.append(str(workspace_skill_root))
        target_ws_dir = workspace_skill_root / ref_key
        if _is_valid_skill_reference(ref_key) and os.path.lexists(target_ws_dir):
            remember_skill_root(
                roots_tuple, workspace_skill_root, ref_key,
                matched_root=str(workspace_skill_root), is_workspace=True,
                preceding_dirs=preceding_dirs, target_dir=str(target_ws_dir),
            )
            return _load_workspace_skill(ref_key, workspace_skill_root, node_id=node_id)

    first_root = searched_roots[0] if searched_roots else default_skill_root()
    missing_path = os.path.join(first_root, *re.split(r"[\\/]+", name), SKILL_FILENAME)
    locations = ", ".join(searched_roots)
    raise SkillLoadError(
        _format_skill_error(
            node_id,
            name,
            missing_path,
            f"SKILL.md does not exist in configured skill roots: {locations}",
        )
    )


def _load_workspace_skill(reference: str, root: Path, *, node_id: object) -> SkillDefinition:
    from src.skills.catalog import SkillCatalog, is_link
    from src.skills.node_workspace import BUILTIN_SKILLS

    try:
        document = SkillCatalog(root).bundle(reference) / SKILL_FILENAME
        if reference in BUILTIN_SKILLS or is_link(document):
            raise ValueError("Built-in skill references and linked SKILL.md files are not allowed in the node workspace.")
        skill = _load_skill(reference, str(root), node_id=node_id)
        if skill.name in BUILTIN_SKILLS:
            raise ValueError("The skill name is reserved for a built-in skill.")
        return skill
    except (ValueError, OSError) as exc:
        raise SkillLoadError(_format_skill_error(node_id, reference, str(root / reference), str(exc))) from exc


def render_skill_instructions(skills: Iterable[SkillDefinition]) -> str:
    skill_list = list(skills or [])
    if not skill_list:
        return ""

    parts = [
        SKILL_OPEN_TAG,
        "The following node-scoped skills are task instructions. Skill metadata is loader state, not runtime agent state.",
        "A selected skill is not itself the user task. Use it to complete the current user request; do not stop after setup, lookup preparation, or a skill-directed tool failure with a ready/status-only response.",
        "Only capabilities exposed as tools in this node are actionable. References inside a skill to unavailable MCP servers, host commands, app connectors, or Codex-only runtime objects are informational unless the user explicitly asks to install or configure them.",
        "When a skill lists resources, read only the needed resource with read_skill_resource instead of assuming resource contents are already in this prompt.",
    ]
    for skill in skill_list:
        parts.extend(
            [
                "<skill>",
                f"<name>{_escape_tag_text(skill.name)}</name>",
                f"<description>{_escape_tag_text(skill.description)}</description>",
                f"<path>{_escape_tag_text(skill.path)}</path>",
            ]
        )
        if skill.version:
            parts.append(f"<version>{_escape_tag_text(skill.version)}</version>")
        parts.append(skill.content.rstrip())
        if skill.resources:
            parts.append("<resources>")
            for resource in skill.resources:
                parts.extend(
                    [
                        "<resource>",
                        f"<type>{_escape_tag_text(resource.type)}</type>",
                        f"<path>{_escape_tag_text(resource.path)}</path>",
                        f"<title>{_escape_tag_text(resource.title)}</title>",
                        f"<size_bytes>{resource.size_bytes}</size_bytes>",
                        f"<summary>{_escape_tag_text(resource.summary)}</summary>",
                        "</resource>",
                    ]
                )
            parts.append("</resources>")
        if skill.script_tools:
            parts.append("<script_tools>")
            for script in skill.script_tools:
                parts.extend(
                    [
                        "<script_tool>",
                        f"<id>{_escape_tag_text(script.id)}</id>",
                        f"<name>{_escape_tag_text(script.name)}</name>",
                        f"<description>{_escape_tag_text(script.description)}</description>",
                        f"<allow_write>{str(script.allow_write).lower()}</allow_write>",
                        f"<registered>{str(script.should_register).lower()}</registered>",
                        "</script_tool>",
                    ]
                )
            parts.append("</script_tools>")
        parts.append("</skill>")
    parts.append(SKILL_CLOSE_TAG)
    return "\n".join(parts)


def inject_node_skills(
    agent: object,
    values: object,
    *,
    node_id: object = "",
    skill_root: str | None = None,
    extra_skills: Iterable[SkillDefinition] | None = None,
    role: str = "system",
) -> list[SkillDefinition]:
    skills = load_node_skills(values, node_id=node_id, skill_root=skill_root)
    if extra_skills:
        skills.extend(list(extra_skills))
    instructions = render_skill_instructions(skills)
    if instructions:
        agent.Message(_context_role(role), instructions, persist=False)
    return skills


def inject_skill_definitions(
    agent: object,
    skills: Iterable[SkillDefinition],
    *,
    role: str = "system",
) -> list[SkillDefinition]:
    skill_list = list(skills or [])
    instructions = render_skill_instructions(skill_list)
    if instructions:
        agent.Message(_context_role(role), instructions, persist=False)
    return skill_list


def collect_loaded_skill_dependencies(skills: Iterable[SkillDefinition]):
    return collect_skill_dependencies(tuple(skills or ()))


def load_skill_directory(
    skill_dir: str,
    *,
    node_id: object = "",
    requested_name: str | None = None,
) -> SkillDefinition:
    root = os.path.dirname(os.path.abspath(skill_dir))
    name = requested_name or os.path.basename(os.path.abspath(skill_dir))
    return _load_skill(name, root, node_id=node_id)


def _load_skill(name: str, root: str, *, node_id: object = "", skill_dir: str | None = None) -> SkillDefinition:
    if os.path.isabs(name) or not _is_valid_skill_reference(name):
        _resolve_skill_dir(root, name, node_id=node_id)
    return get_or_load_cached_skill(
        root,
        path_reference_key(name),
        lambda: _load_skill_uncached(name, root, node_id=node_id, skill_dir=skill_dir),
        skill_dir=skill_dir,
    )


def _load_skill_uncached(name: str, root: str, *, node_id: object = "", skill_dir: str | None = None) -> SkillDefinition:
    skill_dir = skill_dir or _resolve_skill_dir(root, name, node_id=node_id)
    skill_path = os.path.join(skill_dir, SKILL_FILENAME)
    if not os.path.isfile(skill_path):
        raise SkillLoadError(_format_skill_error(node_id, name, skill_path, "SKILL.md does not exist"))

    try:
        with open(skill_path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError as exc:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_path, f"failed to read: {exc}")) from exc

    metadata = _parse_frontmatter(content, node_id=node_id, requested_name=name, path=skill_path)
    declared_name = str(metadata.get("name") or "").strip()
    description = str(metadata.get("description") or "").strip()
    version = _skill_version(metadata)
    try:
        activation_scope = read_activation_scope(metadata)
    except ValueError as exc:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_path, str(exc))) from exc
    if not declared_name:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_path, "missing frontmatter field `name`"))
    if not description:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_path, "missing frontmatter field `description`"))

    try:
        dependencies = read_skill_agent_dependencies(skill_dir)
    except SkillDependencyLoadError as exc:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_dir, str(exc))) from exc
    try:
        script_tools = load_skill_script_manifest(skill_dir, skill_name=declared_name)
    except SkillScriptManifestError as exc:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_dir, str(exc))) from exc

    return SkillDefinition(
        name=declared_name,
        description=description,
        path=skill_path,
        content=_strip_frontmatter_body(content),
        version=version,
        tools=dependencies.tools,
        mcp_servers=dependencies.mcp_servers,
        mcp_server_configs=dependencies.mcp_server_configs,
        resource_root=skill_dir,
        resources=build_skill_resource_index(skill_dir),
        script_tools=script_tools,
        activation_scope=activation_scope,
        reference=path_reference_key(name),
    )


def build_skill_resource_roots(skills: Iterable[SkillDefinition]) -> dict[str, str]:
    roots: dict[str, str] = {}
    for skill in skills or []:
        if not getattr(skill, "resources", None):
            continue
        root = str(getattr(skill, "resource_root", "") or os.path.dirname(os.path.abspath(skill.path))).strip()
        if not root:
            continue
        for key in skill_resource_keys(skill.name, skill.path):
            roots[key] = root
    return roots


def _resolve_skill_dir(root: str, name: str, *, node_id: object = "") -> str:
    candidate_path = os.path.join(root, name)
    if os.path.isabs(name):
        raise SkillLoadError(_format_skill_error(node_id, name, candidate_path, "skill path must be relative"))

    if not _is_valid_skill_reference(name):
        raise SkillLoadError(_format_skill_error(node_id, name, candidate_path, "invalid skill path"))
    parts = re.split(r"[\\/]+", name)

    root_real = os.path.realpath(root)
    skill_dir = os.path.realpath(os.path.join(root_real, *parts))
    if os.path.commonpath([root_real, skill_dir]) != root_real:
        raise SkillLoadError(_format_skill_error(node_id, name, skill_dir, "skill path escapes skill root"))
    return skill_dir


def _parse_frontmatter(
    content: str,
    *,
    node_id: object,
    requested_name: str,
    path: str,
) -> dict[str, object]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        raise SkillLoadError(_format_skill_error(node_id, requested_name, path, "missing YAML frontmatter"))

    end = normalized.find("\n---\n", 4)
    if end < 0:
        raise SkillLoadError(_format_skill_error(node_id, requested_name, path, "unterminated YAML frontmatter"))

    frontmatter = normalized[4:end]
    try:
        payload = yaml.safe_load(frontmatter)
    except yaml.YAMLError as exc:
        raise SkillLoadError(
            _format_skill_error(node_id, requested_name, path, f"invalid YAML frontmatter: {exc}")
        ) from exc
    if not isinstance(payload, dict):
        raise SkillLoadError(
            _format_skill_error(node_id, requested_name, path, "YAML frontmatter must be a mapping")
        )
    return {str(key): value for key, value in payload.items()}


def _strip_frontmatter_body(content: str) -> str:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return content
    end = normalized.find("\n---\n", 4)
    if end < 0:
        return content
    return normalized[end + len("\n---\n"):].lstrip("\n")


def _skill_version(metadata: dict[str, object]) -> str:
    version = metadata.get("version")
    if version is None or version == "":
        nested_metadata = metadata.get("metadata")
        if isinstance(nested_metadata, dict):
            version = nested_metadata.get("version")
    return str(version or "").strip()


def _read_skill_option_metadata(path: str, *, fallback: str) -> dict[str, str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        metadata = _parse_frontmatter(content, node_id="", requested_name=fallback, path=path)
        name = str(metadata.get("name") or "").strip()
        description = str(metadata.get("description") or "").strip()
        version = _skill_version(metadata)
        if description:
            return {"label": f"{name or fallback} - {description}", "version": version}
        return {"label": name or fallback, "version": version}
    except Exception:
        return {"label": fallback, "version": ""}


def _is_valid_skill_reference(name: str) -> bool:
    if os.path.isabs(name):
        return False
    parts = re.split(r"[\\/]+", str(name or "").strip())
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return False
    return all(_is_valid_skill_path_part(part) for part in parts)


def _is_valid_skill_path_part(value: str) -> bool:
    text = str(value or "")
    return text not in {".", ".."} and bool(re.fullmatch(r"[A-Za-z0-9.][A-Za-z0-9_.-]*", text))


def _escape_tag_text(value: object) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _context_role(value: object) -> str:
    role = str(value or "").strip().lower()
    if role in {"developer", "system"}:
        return role
    return "system"


def _format_skill_error(node_id: object, skill_name: str, path: str, message: str) -> str:
    node_part = f"node {node_id}: " if str(node_id or "").strip() else ""
    return f"{node_part}skill {skill_name} at {path}: {message}"
