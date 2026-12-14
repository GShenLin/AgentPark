import json

import pytest

from src.web_backend import theme_settings


@pytest.fixture
def theme_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(theme_settings.workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    return tmp_path


def test_fresh_workspace_starts_in_classic_mode(theme_workspace):
    catalog = theme_settings.list_theme_presets()

    assert catalog["active_preset_id"] == "default"
    assert [preset["id"] for preset in catalog["presets"]] == ["default"]


@pytest.mark.parametrize("state_file", [".cache/theme/active.json", "theme/active.json"])
def test_retired_preset_returns_to_classic_even_with_old_assets(theme_workspace, state_file):
    old_config = theme_workspace / "theme" / "lavender-glass" / "theme.json"
    old_config.parent.mkdir(parents=True)
    old_config.write_text("{}", encoding="utf-8")
    state = theme_workspace / state_file
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"active_preset_id": "lavender-glass"}), encoding="utf-8")

    catalog = theme_settings.list_theme_presets()

    assert catalog["active_preset_id"] == "default"
    assert [preset["id"] for preset in catalog["presets"]] == ["default"]
    current_state = theme_workspace / ".cache" / "theme" / "active.json"
    assert json.loads(current_state.read_text(encoding="utf-8"))["active_preset_id"] == "default"
    with pytest.raises(ValueError, match="retired"):
        theme_settings.load_theme_preset("lavender-glass")
    with pytest.raises(ValueError, match="retired"):
        theme_settings.save_theme_preset("Lavender-Glass", {"panels": {}})


def test_explicit_supported_theme_selection_is_remembered(theme_workspace):
    theme_settings.save_theme_preset("my-theme", {"panels": {}})

    assert theme_settings.list_theme_presets()["active_preset_id"] == "my-theme"
