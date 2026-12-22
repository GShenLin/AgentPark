"""DeepSeek Harness (dsh) profile manifest, bundle metadata, and platform helpers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from src.file_transaction import atomic_write_text
from ..node_runtime import find_node_runtime
from .contracts import parse_json_output, run_plugin_command

DEFAULT_PROFILE = "acp"
RESERVED_PROFILES = frozenset({"desktop"})
_FALLBACK_TEMPLATES: dict[str, list[str]] = {
    "acp": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-acp-app"],
    "web": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web-app"],
    "headless": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-headless"],
    "sdk": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-sdk-app"],
    "sdk-minimal": ["@deepseek-ai/dsh-sdk-minimal"],
}
_NODE_CATALOG_SCRIPT = (
    "import { pathToFileURL } from 'node:url';"
    "const mod = await import(pathToFileURL(process.argv[1]).href);"
    "console.log(JSON.stringify({"
    "templates: mod.PROFILE_TEMPLATES ?? {},"
    "defaultBundles: mod.DEFAULT_PROFILE_BUNDLES ?? ['@deepseek-ai/dsh-base'],"
    "optionalBundles: mod.OPTIONAL_BUNDLES ?? [],"
    "onDemandBundles: mod.ON_DEMAND_BUNDLES ?? [],"
    "hiddenBundles: Array.from(mod.HIDDEN_BUNDLES ?? []),"
    "officialOnDemandCatalog: mod.OFFICIAL_ON_DEMAND_CATALOG ?? []"
    "}));"
)


def dsh_home_dir(env: dict[str, str]) -> Path:
    configured = env.get("DSH_HOME", "").strip()
    return Path(configured).expanduser() if configured else (Path.home() / ".dsh")


def normalize_profile(profile: str) -> str:
    cleaned = profile.strip() or DEFAULT_PROFILE
    if cleaned in RESERVED_PROFILES:
        raise ValueError("The 'desktop' profile is reserved for DeepSeek Harness Desktop.")
    if any(token in cleaned for token in ("/", "\\", "..")) or not all(
        ch.isalnum() or ch in {"-", "_"} for ch in cleaned
    ):
        raise ValueError(f"Invalid DeepSeek Harness profile: {profile!r}")
    return cleaned


def dsh_package_dirs(argv: list[str]) -> tuple[Path | None, Path | None]:
    """Locate @deepseek-ai/dsh root and its enclosing node_modules directory."""
    if not argv:
        return None, None
    entry = Path(argv[-1]).resolve()
    for parent in (entry.parent, *entry.parents):
        manifest = parent / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and data.get("name") == "@deepseek-ai/dsh":
                return parent, parent.parent.parent
    return None, None


def read_dsh_version(dsh_root: Path | None) -> str:
    if dsh_root is None:
        return ""
    try:
        data = json.loads((dsh_root / "package.json").read_text(encoding="utf-8"))
        return str(data.get("version") or "").strip()
    except (OSError, json.JSONDecodeError):
        return ""


def load_official_bundles_metadata(
    node_modules: Path | None,
    env: dict[str, str],
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if node_modules is None:
        return {}, warnings
    module_path = node_modules / "@deepseek-ai" / "dsh-official-bundles" / "lib" / "index.js"
    if not module_path.is_file():
        return {}, warnings
    active_node = find_node_runtime()
    if active_node is None:
        warnings.append("Node.js 22.12+ was not found; official DSH bundle catalog could not be loaded.")
        return {}, warnings
    node = str(active_node.node)
    try:
        stdout, _ = run_plugin_command(
            [node, "--input-type=module", "-e", _NODE_CATALOG_SCRIPT, str(module_path)],
            env=env,
            timeout=15.0,
        )
        data = parse_json_output(stdout, context="DSH official bundles catalog")
        return data if isinstance(data, dict) else {}, warnings
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        warnings.append(f"Could not read DSH official bundles catalog: {exc}")
        return {}, warnings


def _language_candidates(locale: str) -> tuple[str, ...]:
    return ("zh", "en") if locale.strip().lower().startswith("zh") else ("en", "zh")


def pick_localized(mapping: object, locale: str) -> str:
    if not isinstance(mapping, dict):
        return ""
    for lang in _language_candidates(locale):
        value = mapping.get(lang)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for value in mapping.values():
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def read_bundle_package_meta(pkg_dir: Path, locale: str) -> dict[str, Any]:
    manifest_path = pkg_dir / "package.json"
    if not manifest_path.is_file():
        return {}
    try:
        pkg = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(pkg, dict):
        return {}
    title = ""
    description = str(pkg.get("description") or "").strip()
    locale_dir = pkg_dir / "locale"
    if locale_dir.is_dir():
        for lang in _language_candidates(locale):
            loc_file = locale_dir / f"{lang}.json"
            if not loc_file.is_file():
                continue
            try:
                loc_data = json.loads(loc_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            meta = loc_data.get("meta") if isinstance(loc_data, dict) else None
            if isinstance(meta, dict):
                if isinstance(meta.get("title"), str) and meta["title"].strip():
                    title = meta["title"].strip()
                if isinstance(meta.get("description"), str) and meta["description"].strip():
                    description = meta["description"].strip()
                break
    dsh_block = pkg.get("dsh") if isinstance(pkg.get("dsh"), dict) else {}
    bundle_block = dsh_block.get("bundle") if isinstance(dsh_block.get("bundle"), dict) else {}
    platforms_raw = bundle_block.get("platforms")
    platforms = [str(p) for p in platforms_raw if isinstance(p, str)] if isinstance(platforms_raw, list) else []
    return {
        "name": title or str(pkg.get("name") or pkg_dir.name),
        "version": str(pkg.get("version") or "").strip(),
        "description": description,
        "platforms": platforms,
        "path": str(pkg_dir),
    }


def platform_support(platforms: list[str]) -> tuple[bool, str]:
    if not platforms:
        return True, ""
    current = "win32" if os.name == "nt" else ("darwin" if sys.platform == "darwin" else "linux")
    if current in platforms:
        return True, ""
    return False, f"Supported platforms: {', '.join(platforms)} (current: {current})"


def list_profiles(home: Path) -> tuple[str, ...]:
    ordered: list[str] = ["acp", "web"]
    profiles_dir = home / "profiles"
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir()):
            if entry.is_dir() and entry.name not in RESERVED_PROFILES and entry.name not in ordered:
                ordered.append(entry.name)
    return tuple(ordered)


def template_bundles(catalog_meta: dict[str, Any], profile: str) -> list[str]:
    templates = catalog_meta.get("templates")
    if isinstance(templates, dict):
        entry = templates.get(profile)
        if isinstance(entry, dict) and isinstance(entry.get("bundles"), list):
            return [str(item) for item in entry["bundles"] if isinstance(item, str) and item]
    if profile in _FALLBACK_TEMPLATES:
        return list(_FALLBACK_TEMPLATES[profile])
    default_bundles = catalog_meta.get("defaultBundles")
    if isinstance(default_bundles, list) and default_bundles:
        return [str(item) for item in default_bundles if isinstance(item, str) and item]
    return ["@deepseek-ai/dsh-base"]


def read_profile_manifest(profile_dir: Path, default_bundles: list[str]) -> dict[str, Any]:
    manifest_path = profile_dir / "package.json"
    if not manifest_path.is_file():
        return {
            "name": f"dsh-profile-{profile_dir.name}",
            "private": True,
            "dependencies": {},
            "dsh": {"profile": {"bundles": list(default_bundles)}},
        }
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid DSH profile manifest: {manifest_path}")
    return data


def write_profile_manifest(profile_dir: Path, manifest: dict[str, Any]) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    patch_file = profile_dir / "cordis.patch.yml"
    if not patch_file.exists():
        atomic_write_text(str(patch_file), "[]\n", encoding="utf-8")
    atomic_write_text(
        str(profile_dir / "package.json"),
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def package_dir_from_name(node_modules: Path, pkg_name: str) -> Path:
    parts = [part for part in pkg_name.split("/") if part]
    return node_modules.joinpath(*parts)
