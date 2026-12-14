"""Read-only skill source scoped to a node's configured local workspace."""
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable

from nodes.agent_skill_loader import SKILL_ROOT_RELATIVE_PATH
from src.runtime_context.agent_environment_context import resolve_agent_configured_working_path
from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.skills.builtins import DEFAULT_AGENT_SKILLS
from src.skills.catalog import SkillCatalog, is_link


BUILTIN_SKILLS = {"knowledge", *DEFAULT_AGENT_SKILLS}


def node_workspace_skill_root(config: dict) -> Path | None:
    agent = SimpleNamespace(config=config)
    context = get_agent_runtime_context(agent)
    if context.remote_enabled:
        return None
    # Only graph identifiers may participate in the environment resolver's disk lookup.
    if context.graph_id and not re.fullmatch(r"[A-Za-z0-9_-]+", context.graph_id):
        return None
    workspace = resolve_agent_configured_working_path(agent)
    if not workspace:
        return None
    root = Path(workspace) / SKILL_ROOT_RELATIVE_PATH
    return root if root.is_dir() and not any(is_link(path) for path in (root, *root.parents)) else None


def workspace_skill_entries(root: Path, managed_roots: Iterable[str]) -> list[dict]:
    """Add only workspace references that would actually be used by the runtime."""
    higher = tuple(Path(path) for path in managed_roots)
    return [entry for entry in SkillCatalog(root).entries()
            if entry["kind"] == "skill" and not entry["error"]
            and entry["path"] not in BUILTIN_SKILLS and entry["name"].strip() not in BUILTIN_SKILLS
            and not any((path / entry["path"]).exists() for path in higher)]
