"""Stat-validated, bounded LRU cache for parsed SkillDefinitions and root lookups."""
from __future__ import annotations

from collections import OrderedDict
import copy
from dataclasses import dataclass, replace
import os
from pathlib import Path
import threading
import time
from typing import Callable, TypeVar

from src.skills.cache_hooks import register_discovery_cache_invalidator

TSkill = TypeVar("TSkill")
MAX_CACHED_SKILLS = 256
MAX_CACHED_ROOT_LOOKUPS = 512
RESOURCE_REVALIDATE_SECONDS = 2.0


@dataclass
class _SkillCacheEntry:
    skill: object
    skill_dir: str
    skill_md_path: str
    skill_dir_stamp: tuple[int, int] | None
    skill_md_stamp: tuple[int, int, int] | None
    eager_stamps: tuple[tuple[str, tuple[int, int, int] | None], ...]
    resource_stamps: tuple[tuple[str, tuple[int, int, int] | None], ...]
    full_validated_at: float


@dataclass(frozen=True)
class _RootLookupEntry:
    matched_root: str
    is_workspace: bool
    preceding_checks: tuple[tuple[str, str, tuple[int, int] | None, tuple[int, int] | None], ...]
    target_dir: str


_LOCK = threading.Lock()
_SKILL_CACHE: OrderedDict[tuple[str, str], _SkillCacheEntry] = OrderedDict()
_ROOT_CACHE: OrderedDict[tuple[tuple[str, ...], str, str], _RootLookupEntry] = OrderedDict()
_REALPATH_CACHE: dict[str, str] = {}


def _dir_stamp(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_mtime_ns), int(st.st_ctime_ns))


def _file_stamp(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns))


def _canonical_root(root: str) -> str:
    abs_key = os.path.normcase(os.path.abspath(root))
    with _LOCK:
        cached = _REALPATH_CACHE.get(abs_key)
    if cached is not None:
        return cached
    resolved = os.path.normcase(os.path.realpath(abs_key))
    with _LOCK:
        if len(_REALPATH_CACHE) < 256:
            _REALPATH_CACHE[abs_key] = resolved
    return resolved


def _clone_skill(skill: TSkill) -> TSkill:
    configs = getattr(skill, "mcp_server_configs", None)
    if not isinstance(configs, dict):
        return skill
    cloned_configs = {k: copy.deepcopy(v) for k, v in configs.items()} if configs else {}
    return replace(skill, mcp_server_configs=cloned_configs)  # type: ignore[arg-type]


def _collect_eager_stamps(skill_dir: str) -> tuple[tuple[str, tuple[int, int, int] | None], ...]:
    watched: list[tuple[str, tuple[int, int, int] | None]] = []
    manifest = os.path.join(skill_dir, "skill.json")
    manifest_stamp = _file_stamp(manifest)
    if manifest_stamp is not None:
        watched.append((manifest, manifest_stamp))
    agents_dir = os.path.join(skill_dir, "agents")
    agents_stamp = _file_stamp(agents_dir)
    if agents_stamp is not None:
        watched.append((agents_dir, agents_stamp))
        try:
            with os.scandir(agents_dir) as it:
                for entry in it:
                    if entry.name.lower().endswith((".yaml", ".yml")):
                        watched.append((entry.path, _file_stamp(entry.path)))
        except OSError:
            pass
    return tuple(watched)


def _collect_resource_stamps(skill: object, skill_dir: str) -> tuple[tuple[str, tuple[int, int, int] | None], ...]:
    watched: list[tuple[str, tuple[int, int, int] | None]] = []
    for sub in ("references", "scripts", "assets"):
        sub_path = os.path.join(skill_dir, sub)
        sub_stamp = _file_stamp(sub_path)
        if sub_stamp is not None:
            watched.append((sub_path, sub_stamp))
    root = str(getattr(skill, "resource_root", "") or skill_dir)
    for res in getattr(skill, "resources", ()) or ():
        rel = str(getattr(res, "path", "") or "").strip()
        if rel:
            res_path = os.path.join(root, *rel.split("/"))
            watched.append((res_path, _file_stamp(res_path)))
    return tuple(watched)


def _stamps_match(stamps: tuple[tuple[str, tuple[int, int, int] | None], ...]) -> bool:
    return all(_file_stamp(path) == expected for path, expected in stamps)


def get_or_load_cached_skill(
    root: str,
    ref_key: str,
    loader: Callable[[], TSkill],
    *,
    skill_dir: str | None = None,
) -> TSkill:
    key = (_canonical_root(root), ref_key)
    now = time.monotonic()
    with _LOCK:
        entry = _SKILL_CACHE.get(key)
    if entry is not None:
        if (
            _dir_stamp(entry.skill_dir) == entry.skill_dir_stamp
            and _file_stamp(entry.skill_md_path) == entry.skill_md_stamp
            and (not entry.eager_stamps or _stamps_match(entry.eager_stamps))
        ):
            resources_fresh = (
                not entry.resource_stamps
                or (now - entry.full_validated_at) < RESOURCE_REVALIDATE_SECONDS
                or _stamps_match(entry.resource_stamps)
            )
            if resources_fresh:
                with _LOCK:
                    if key in _SKILL_CACHE:
                        _SKILL_CACHE.move_to_end(key)
                        if (now - entry.full_validated_at) >= RESOURCE_REVALIDATE_SECONDS and entry.resource_stamps:
                            entry.full_validated_at = now
                return _clone_skill(entry.skill)  # type: ignore[return-value]

    skill = loader()
    resolved_dir = skill_dir or os.path.dirname(str(getattr(skill, "path", "")))
    skill_md_path = os.path.join(resolved_dir, "SKILL.md")
    new_entry = _SkillCacheEntry(
        skill=skill,
        skill_dir=resolved_dir,
        skill_md_path=skill_md_path,
        skill_dir_stamp=_dir_stamp(resolved_dir),
        skill_md_stamp=_file_stamp(skill_md_path),
        eager_stamps=_collect_eager_stamps(resolved_dir),
        resource_stamps=_collect_resource_stamps(skill, resolved_dir),
        full_validated_at=time.monotonic(),
    )
    with _LOCK:
        _SKILL_CACHE[key] = new_entry
        _SKILL_CACHE.move_to_end(key)
        if len(_SKILL_CACHE) > MAX_CACHED_SKILLS:
            _SKILL_CACHE.popitem(last=False)
    return _clone_skill(skill)


def lookup_cached_skill_root(
    roots: tuple[str, ...],
    workspace_skill_root: Path | None,
    ref_key: str,
) -> tuple[str, bool] | None:
    cache_key = (roots, str(workspace_skill_root) if workspace_skill_root is not None else "", ref_key)
    with _LOCK:
        entry = _ROOT_CACHE.get(cache_key)
    if entry is None:
        return None
    if not os.path.lexists(entry.target_dir):
        with _LOCK:
            _ROOT_CACHE.pop(cache_key, None)
        return None
    for root_path, candidate_dir, expected_root_stamp, expected_dir_stamp in entry.preceding_checks:
        if _dir_stamp(root_path) != expected_root_stamp:
            return None
        if _dir_stamp(candidate_dir) != expected_dir_stamp:
            return None
    with _LOCK:
        if cache_key in _ROOT_CACHE:
            _ROOT_CACHE.move_to_end(cache_key)
    return entry.matched_root, entry.is_workspace


def remember_skill_root(
    roots: tuple[str, ...],
    workspace_skill_root: Path | None,
    ref_key: str,
    *,
    matched_root: str,
    is_workspace: bool,
    preceding_dirs: list[tuple[str, str]],
    target_dir: str,
) -> None:
    cache_key = (roots, str(workspace_skill_root) if workspace_skill_root is not None else "", ref_key)
    checks = tuple(
        (root_path, candidate_dir, _dir_stamp(root_path), _dir_stamp(candidate_dir))
        for root_path, candidate_dir in preceding_dirs
    )
    entry = _RootLookupEntry(
        matched_root=matched_root,
        is_workspace=is_workspace,
        preceding_checks=checks,
        target_dir=target_dir,
    )
    with _LOCK:
        _ROOT_CACHE[cache_key] = entry
        _ROOT_CACHE.move_to_end(cache_key)
        if len(_ROOT_CACHE) > MAX_CACHED_ROOT_LOOKUPS:
            _ROOT_CACHE.popitem(last=False)


def invalidate_skill_load_cache(namespace: str | None = None, root: str | None = None) -> None:
    if namespace and str(namespace).strip() != "skills":
        return
    normalized_root = _canonical_root(root) if root else ""
    with _LOCK:
        _ROOT_CACHE.clear()
        if not normalized_root:
            _SKILL_CACHE.clear()
            return
        for key in list(_SKILL_CACHE):
            if key[0] == normalized_root:
                _SKILL_CACHE.pop(key, None)


register_discovery_cache_invalidator(invalidate_skill_load_cache)
