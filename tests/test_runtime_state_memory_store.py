import copy

import pytest

from src.node_storage.runtime_state_memory_store import RuntimeStateContractError, RuntimeStateMemoryStore


def test_update_rejects_existing_invalid_runtime_projection(tmp_path):
    store = RuntimeStateMemoryStore()
    config_path = str(tmp_path / "node" / "config.json")
    key = store._key(config_path)
    store._items[key] = {"pending": "queued"}

    with pytest.raises(RuntimeStateContractError, match="pending must be a list"):
        store.update(config_path, lambda payload: payload.update({"state": "idle"}))


def test_snapshot_rejects_invalid_pending_count(tmp_path):
    store = RuntimeStateMemoryStore()
    config_path = str(tmp_path / "node" / "config.json")
    key = store._key(config_path)
    store._items[key] = {"pending_count": "1"}

    with pytest.raises(RuntimeStateContractError, match="pending_count must be a non-negative integer"):
        store.snapshot(config_path)


def test_field_projection_contains_explicit_defaults_and_tombstones(tmp_path):
    store = RuntimeStateMemoryStore()
    config_path = str(tmp_path / "node" / "config.json")

    projection = store.snapshot_fields(
        config_path,
        {"state", "pending_count", "inflight", "_stop_requested", "node_event_seq"},
    )

    assert projection == {
        "state": "idle",
        "pending_count": 0,
        "inflight": None,
        "_stop_requested": False,
        "node_event_seq": 0,
    }


def test_full_snapshot_has_sequence_but_does_not_materialize_optional_tombstones(tmp_path):
    store = RuntimeStateMemoryStore()
    config_path = str(tmp_path / "node" / "config.json")

    snapshot = store.snapshot(config_path)

    assert snapshot == {"state": "idle", "pending_count": 0, "node_event_seq": 0}


def test_consume_active_session_pending_isolates_metadata_from_hostile_mutations(tmp_path):
    store = RuntimeStateMemoryStore()
    config_path = str(tmp_path / "node" / "config.json")
    original_parts = [{"type": "text", "text": "must survive"}]
    store.replace(
        config_path,
        {
            "state": "working",
            "inflight": {"session_id": "default", "payload": {"role": "user"}},
            "pending": [
                {
                    "source": "emit",
                    "depth": 0,
                    "delivery": "immediate",
                    "payload": {"role": "user", "parts": original_parts},
                }
            ],
            "node_event_seq": 7,
        },
    )
    version_before = store.version(config_path)

    def hostile_matcher(meta):
        assert "parts" not in (meta.get("payload") or {})
        if isinstance(meta.get("payload"), dict):
            meta["payload"]["role"] = "tampered"
            meta["payload"].clear()
        meta.clear()
        return False

    consumed = store.consume_active_session_pending(
        config_path,
        session_id="default",
        default_session_id="default",
        limit=16,
        match_metadata=hostile_matcher,
        on_consume=lambda _item: (_ for _ in ()).throw(AssertionError("must not consume")),
        on_commit=lambda _patch: (_ for _ in ()).throw(AssertionError("must not commit")),
    )

    assert consumed == []
    assert store.version(config_path) == version_before
    in_memory = store.snapshot(config_path)["pending"]
    on_disk = RuntimeStateMemoryStore().snapshot(config_path)["pending"]
    assert in_memory[0]["payload"]["parts"] == original_parts
    assert in_memory == on_disk


def test_consume_active_session_pending_avoids_copying_unrelated_large_fields_and_enforces_contracts(
    tmp_path, monkeypatch
):
    store = RuntimeStateMemoryStore()
    config_path = str(tmp_path / "node" / "config.json")
    large_completed = [{"request_id": "r1", "body": "z" * 200_000}]
    large_inflight = {"session_id": "default", "payload": {"role": "user", "parts": [{"type": "text", "text": "w" * 200_000}]}}
    store.replace(
        config_path,
        {
            "state": "working",
            "inflight": large_inflight,
            "completed_requests": large_completed,
            "pending": [{"source": "emit", "depth": 0, "payload": {"role": "user", "parts": [{"type": "text", "text": "hi"}]}}],
            "node_event_seq": 3,
        },
    )
    stored = store._items[store._key(config_path)]
    forbidden_ids = {id(stored["completed_requests"]), id(stored["inflight"])}
    original_deepcopy = copy.deepcopy
    copied_forbidden = []

    def track_deepcopy(value, *args, **kwargs):
        if id(value) in forbidden_ids:
            copied_forbidden.append(value)
        return original_deepcopy(value, *args, **kwargs)

    monkeypatch.setattr("src.node_storage.runtime_state_memory_store.copy.deepcopy", track_deepcopy)

    # Hostile on_consume mutation before failure must not corrupt internal store state.
    def failing_consume(item):
        item["payload"]["parts"].clear()
        raise RuntimeError("abort before commit")

    with pytest.raises(RuntimeError, match="abort before commit"):
        store.consume_active_session_pending(
            config_path,
            session_id="default",
            default_session_id="default",
            limit=16,
            match_metadata=lambda _meta: True,
            on_consume=failing_consume,
            on_commit=lambda _patch: None,
        )
    assert store.snapshot(config_path)["pending"][0]["payload"]["parts"] == [{"type": "text", "text": "hi"}]

    # Valid commit copies only queue fields, never unrelated large fields or inflight.
    consumed = store.consume_active_session_pending(
        config_path,
        session_id="default",
        default_session_id="default",
        limit=16,
        match_metadata=lambda _meta: True,
        on_consume=lambda _item: None,
        on_commit=lambda patch: patch.update(node_event_seq=4),
    )
    assert len(consumed) == 1
    assert copied_forbidden == []
    snap = store.snapshot(config_path)
    assert snap["pending"] == [] and snap["pending_count"] == 0 and snap["node_event_seq"] == 4
    assert snap["completed_requests"] == large_completed and snap["inflight"] == large_inflight

    # Undeclared fields from on_commit are rejected.
    store.update(config_path, lambda state: state.update(pending=[{"source": "emit", "payload": {"role": "user"}}]))
    with pytest.raises(RuntimeStateContractError, match="undeclared fields"):
        store.consume_active_session_pending(
            config_path,
            session_id="default",
            default_session_id="default",
            limit=16,
            match_metadata=lambda _meta: True,
            on_consume=lambda _item: None,
            on_commit=lambda patch: patch.update(last_message="illegal"),
        )

    # Corrupt pending state is rejected rather than silently ignored.
    store._items[store._key(config_path)] = {"state": "working", "pending": "corrupt"}
    with pytest.raises(RuntimeStateContractError, match="pending must be a list"):
        store.consume_active_session_pending(
            config_path,
            session_id="default",
            default_session_id="default",
            limit=16,
            match_metadata=lambda _meta: False,
            on_consume=lambda _item: None,
            on_commit=lambda _patch: None,
        )
