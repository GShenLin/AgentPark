from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile


ROOT = Path.cwd()


def main() -> int:
    sys.path.insert(0, str(ROOT))
    workspace_settings = importlib.import_module("src.workspace_settings")

    with tempfile.TemporaryDirectory() as temporary:
        workspace_root = Path(temporary)
        direct_resolver = getattr(workspace_settings, "get_memories_cache_dir", None)
        resolver = (
            direct_resolver
            if callable(direct_resolver)
            else getattr(workspace_settings, "resolve_memories_root", None)
        )
        assert callable(resolver), "missing an authoritative memories cache resolver"
        original_root_resolver = workspace_settings.get_workspace_root
        workspace_settings.get_workspace_root = lambda: str(workspace_root)
        try:
            resolved = Path(resolver())
        finally:
            workspace_settings.get_workspace_root = original_root_resolver

    assert resolved.name == "memories" and resolved.parent.name == ".cache", (
        f"memories root must be fixed under the workspace cache: {resolved}"
    )

    persistent_config = json.loads(
        (ROOT / "config" / "config.json").read_text(encoding="utf-8")
    )
    storage_config = persistent_config.get("storage")
    assert not (
        isinstance(storage_config, dict) and "memoriesPath" in storage_config
    ), "memoriesPath remains in persistent config/config.json"

    settings_api = (
        ROOT / "src" / "web_backend" / "settings_api.py"
    ).read_text(encoding="utf-8")
    assert any(
        phrase in settings_api
        for phrase in ("not supported", "no longer supported", "not configurable")
    )
    assert "memoriesPath" in settings_api or "'storage'" in settings_api

    settings_components = (
        ROOT / "webui" / "src" / "components" / "settings"
    )
    default_form = (settings_components / "DefaultSettingsForm.vue").read_text(
        encoding="utf-8"
    )
    cache_components = []
    for component_path in settings_components.glob("*.vue"):
        source = component_path.read_text(encoding="utf-8")
        if ".cache/memories" in source or "not configurable" in source:
            cache_components.append((component_path, source))
    assert cache_components, "Settings has no rendered local-cache description"
    assert any(
        component_path.stem in default_form
        for component_path, _source in cache_components
    ), "the local-cache Settings component is not used by DefaultSettingsForm"
    settings_source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in settings_components.glob("*.vue")
    )
    assert "memoriesPath" not in settings_source
    for _component_path, source in cache_components:
        assert 'type="text"' not in source

    runtime_paths = (
        ROOT / "src" / "web_backend" / "runtime_paths.py"
    ).read_text(encoding="utf-8")
    memory_root = (ROOT / "src" / "memory_root.py").read_text(encoding="utf-8")
    assert (
        "resolve_memories_root" in runtime_paths
        or "get_memories_root" in runtime_paths
    )
    assert (
        "read_storage_settings" in memory_root
        or "resolve_memories_root" in memory_root
        or "get_memories_cache_dir" in memory_root
    )

    print(f"verified fixed memories cache at {os.fspath(resolved)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
