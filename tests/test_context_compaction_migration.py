import json

import pytest

from src.context_compaction_migration import migrate_compaction_files
from src.context_compaction_settings import compaction_catalog, RUNTIME_COMPACTION_FIELDS


def files(tmp_path):
    workspace = tmp_path / "config.json"
    provider = tmp_path / "modelProvider.json"
    workspace.write_text(json.dumps({"other": 42, "conversationContext": {"profile_id": "compact", "summary_tokens": 4000}}), encoding="utf-8")
    provider.write_text(json.dumps({"providers": {
        "GPT": {"type": "openai", "model": "model-a", "toolContextCompactionInputTokens": 0},
        "DaBaoJi": {"type": "openai", "models": ["model-a", "model-b"], "apiKey": "keep-reference",
                    "toolContextCompactionInputTokens": 200000, "toolContextCompactionEnabled": True},
        "other": {"type": "openai", "model": "other-model", "toolResultSubmissionMaxChars": 12000},
    }, "providerOrder": ["GPT", "DaBaoJi", "other"]}), encoding="utf-8")
    return workspace, provider


def test_conflicting_model_policies_require_a_decision_before_writing(tmp_path):
    workspace, provider = files(tmp_path)
    original = workspace.read_bytes(), provider.read_bytes()
    with pytest.raises(ValueError, match="model-a.*GPT.*DaBaoJi"):
        migrate_compaction_files(workspace, provider)
    assert (workspace.read_bytes(), provider.read_bytes()) == original
    assert not list(tmp_path.glob('*.before-*'))


def test_migration_preserves_history_and_unrelated_provider_data_and_is_idempotent(tmp_path):
    workspace, provider = files(tmp_path)
    original = workspace.read_bytes(), provider.read_bytes()
    backups = migrate_compaction_files(workspace, provider, preferred_provider="DaBaoJi")
    from pathlib import Path
    assert [Path(p).read_bytes() for p in backups] == list(original)
    data = json.loads(workspace.read_text(encoding="utf-8"))
    catalog = compaction_catalog(data)
    assert data["other"] == 42
    assert catalog.profile_id == "compact" and catalog.summary_tokens == 4000
    assert catalog.resolve("model-a").runtime.toolContextCompactionInputTokens == 200000
    assert catalog.resolve("model-b").runtime.toolContextCompactionInputTokens == 200000
    assert catalog.resolve("unknown").runtime.toolContextCompactionInputTokens == 200000
    assert catalog.resolve("other-model").runtime.toolResultSubmissionMaxChars == 12000
    providers = json.loads(provider.read_text(encoding="utf-8"))
    assert providers["providers"]["DaBaoJi"]["apiKey"] == "keep-reference"
    assert providers["providerOrder"] == ["GPT", "DaBaoJi", "other"]
    assert all(not RUNTIME_COMPACTION_FIELDS.intersection(p) for p in providers["providers"].values())
    after = workspace.read_bytes(), provider.read_bytes()
    assert migrate_compaction_files(workspace, provider) == []
    assert (workspace.read_bytes(), provider.read_bytes()) == after


def test_failed_provider_write_restores_workspace(tmp_path, monkeypatch):
    from src import context_compaction_migration as module
    workspace, provider = files(tmp_path)
    original = workspace.read_bytes(), provider.read_bytes()
    write = module.atomic_write_text

    def fail_provider(path, text, **kwargs):
        if path == str(provider):
            raise OSError("provider is read-only")
        write(path, text, **kwargs)

    monkeypatch.setattr(module, "atomic_write_text", fail_provider)
    with pytest.raises(OSError, match="read-only"):
        migrate_compaction_files(workspace, provider, preferred_provider="DaBaoJi")
    assert (workspace.read_bytes(), provider.read_bytes()) == original


def test_startup_consumes_the_saved_conflict_decision(tmp_path, monkeypatch):
    from src.config_loader import ConfigLoader
    from src.context_compaction_migration import migrate_workspace_compaction
    workspace, provider = files(tmp_path)
    decision = tmp_path / ".context-compaction-migration.json"
    decision.write_text('{"preferred_provider":"DaBaoJi"}', encoding="utf-8")
    monkeypatch.setenv(ConfigLoader.CONFIG_PATH_ENV, str(provider))
    assert len(migrate_workspace_compaction()) == 2
    assert not decision.exists()
    assert compaction_catalog(json.loads(workspace.read_text(encoding="utf-8"))).runtime.toolContextCompactionInputTokens == 200000


def test_first_start_initializes_empty_catalog_only_once(tmp_path, monkeypatch):
    from src.config_loader import ConfigLoader
    from src.context_compaction_migration import migrate_workspace_compaction

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv(ConfigLoader.CONFIG_PATH_ENV, raising=False)
    catalog = tmp_path / "config" / "modelProvider.json"
    assert migrate_workspace_compaction() == []
    assert json.loads(catalog.read_text(encoding="utf-8")) == {"providers": {}}
    assert ConfigLoader().get_provider_catalog() == {}
    existing = '{"providers": {"custom": {}}}'
    catalog.write_text(existing, encoding="utf-8")
    assert migrate_workspace_compaction() == []
    assert catalog.read_text(encoding="utf-8") == existing
    catalog.write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        migrate_workspace_compaction()
    assert catalog.read_text(encoding="utf-8") == "{"


def test_first_start_rejects_missing_explicit_catalog(tmp_path, monkeypatch):
    from src.context_compaction_migration import migrate_workspace_compaction

    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(tmp_path / "other.json"))
    with pytest.raises(FileNotFoundError, match="AGENTPARK_CONFIG_PATH"):
        migrate_workspace_compaction()
    assert not (tmp_path / "other.json").exists()
    assert not (tmp_path / "config" / "modelProvider.json").exists()
