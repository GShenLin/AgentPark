from __future__ import annotations

import threading
import time

import pytest

from src.harness.plugins import registry as plugin_registry
from src.harness.plugins.contracts import (
    CliPluginCapabilities,
    CliPluginCatalog,
    CliPluginItem,
    CliPluginOperationResult,
)
from src.provider_limits.provider_limit_jobs import ProviderLimitJobStore
from src.skills.cache_hooks import invalidate_discovery_cache
from src.web_backend.catalog_events import (
    CatalogChangeEvent,
    CatalogEventBus,
    get_catalog_event_bus,
    get_catalog_revisions,
    publish_model_list_changed,
    publish_plugins_changed,
    publish_skills_changed,
    subscribe_catalog_events,
)
from src.web_backend.graph_event_stream import GraphEventStreamStore


def test_catalog_event_bus_monotonic_revisions_stale_guard_and_dedupe():
    bus = CatalogEventBus()
    received: list[CatalogChangeEvent] = []
    unsub = bus.subscribe(received.append)

    assert bus.get_revisions() == {"model_list": 0, "skills": 0, "plugins": 0}

    first = bus.publish("model_list", provider_id="openai", reason="manual_refresh", dedupe_key="openai", dedupe_window_seconds=10.0)
    assert first is not None and first.revision == 1

    # Overlapping refresh within dedupe window is suppressed
    duplicate = bus.publish("model_list", provider_id="openai", reason="background_refresh", dedupe_key="openai", dedupe_window_seconds=10.0)
    assert duplicate is None
    assert bus.get_revision("model_list") == 1

    # Stale background refresh started at revision 0 cannot overwrite revision 1
    stale = bus.publish("model_list", provider_id="openai", reason="stale_bg", expected_min_revision=0)
    assert stale is None
    assert bus.get_revision("model_list") == 1

    # Fresh refresh with expected_min_revision == current succeeds and increments monotonically
    second = bus.publish("model_list", provider_id="openai", reason="fresh_bg", expected_min_revision=1)
    assert second is not None and second.revision == 2
    assert len(received) == 2

    # Separate topics maintain independent monotonic revisions
    skills_evt = bus.publish("skills", reason="skill_installed", payload={"skill": "demo"})
    assert skills_evt is not None and skills_evt.revision == 1
    assert bus.get_revisions() == {"model_list": 2, "skills": 1, "plugins": 0}

    unsub()
    bus.publish("plugins", provider_id="claude", reason="plugin_install")
    assert len(received) == 3  # no delivery after unsubscribe

    recent = bus.get_recent_events("model_list", since_revision=1)
    assert [item["revision"] for item in recent] == [2]

    with pytest.raises(ValueError, match="unsupported"):
        bus.publish("unknown_topic")  # type: ignore[arg-type]


def test_catalog_event_bus_forwards_to_graph_event_stream_and_is_thread_safe():
    bus = CatalogEventBus()
    stream = GraphEventStreamStore()
    unsub = bus.attach_graph_event_stream(stream, graph_id="default")

    barrier = threading.Barrier(4)

    def worker(idx: int) -> None:
        barrier.wait()
        for step in range(10):
            bus.publish("model_list", provider_id=f"p{idx}", reason=f"step-{step}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert bus.get_revision("model_list") == 40
    assert stream.get_global_version() == 40
    latest = stream.get("default")
    assert latest["event"] == "catalog_changed"
    assert latest["topic"] == "model_list"
    assert latest["revision"] == 40
    unsub()


def test_provider_limit_job_store_publishes_model_list_event_and_guards_stale_refresh(monkeypatch):
    received: list[CatalogChangeEvent] = []
    unsub = subscribe_catalog_events(received.append)
    try:
        start_rev = get_catalog_revisions()["model_list"]
        monkeypatch.setattr(
            "src.provider_limits.provider_limit_jobs.run_provider_model_discovery",
            lambda **kwargs: {"providers": ["openai"]},
        )
        store = ProviderLimitJobStore()
        job = store.start_model_discovery(timeout_seconds=5.0, provider_ids=("openai",))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            current = store.get(job["job_id"])
            if current["status"] != "running":
                break
            time.sleep(0.01)

        finished = store.get(job["job_id"])
        assert finished["status"] == "finished"
        assert finished["catalog_revision"] == start_rev + 1
        assert any(e.topic == "model_list" and e.provider_id == "openai" and e.revision == start_rev + 1 for e in received)

        # Simulate a newer manual refresh advancing revision while a slower background job runs
        started_event = threading.Event()
        release_event = threading.Event()

        def slow_discovery(**kwargs):
            started_event.set()
            release_event.wait(timeout=5.0)
            return {"providers": ["openai"]}

        monkeypatch.setattr("src.provider_limits.provider_limit_jobs.run_provider_model_discovery", slow_discovery)
        bg_job = store.start_model_discovery(timeout_seconds=5.0, provider_ids=("openai",))
        assert started_event.wait(timeout=5.0)
        manual_event = publish_model_list_changed("openai", reason="manual_override")
        assert manual_event is not None
        release_event.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if store.get(bg_job["job_id"])["status"] != "running":
                break
            time.sleep(0.01)

        stale_finished = store.get(bg_job["job_id"])
        assert stale_finished["status"] == "finished"
        assert "catalog_revision" not in stale_finished
        assert get_catalog_revisions()["model_list"] == manual_event.revision
    finally:
        unsub()


def test_skills_cache_invalidation_emits_skills_catalog_event():
    received: list[CatalogChangeEvent] = []
    unsub = subscribe_catalog_events(received.append)
    try:
        before = get_catalog_revisions()["skills"]
        invalidate_discovery_cache("other_namespace", "/tmp/root")
        assert get_catalog_revisions()["skills"] == before

        invalidate_discovery_cache("skills", "/tmp/skills")
        assert get_catalog_revisions()["skills"] == before + 1
        assert received[-1].topic == "skills"
        assert received[-1].payload["root"] == "/tmp/skills"
    finally:
        unsub()


def test_harness_plugin_registry_preserves_installed_path_and_emits_plugins_event(monkeypatch):
    class _FakeManager:
        harness_id = "claude"

        def list_plugins(self, argv, env, *, profile="", locale=""):
            return CliPluginCatalog(
                harness_id="claude",
                supported=True,
                capabilities=CliPluginCapabilities(can_install=True, can_toggle=True),
                plugins=[CliPluginItem(id="demo@market", name="Demo", path="/opt/claude/plugins/demo")],
            )

        def operate(self, argv, env, action, target, *, profile="", locale=""):
            return CliPluginOperationResult(
                harness_id="claude",
                action=action,
                target=target,
                output="installed",
                restart_required=True,
                catalog=self.list_plugins(argv, env, profile=profile, locale=locale),
            )

    from contextlib import nullcontext

    monkeypatch.setitem(plugin_registry._MANAGERS, "claude", _FakeManager())
    monkeypatch.setattr(plugin_registry, "runtime_lease", lambda _hid: nullcontext())
    monkeypatch.setattr(plugin_registry, "command_argv", lambda _hid: ["claude"])
    monkeypatch.setattr(plugin_registry, "_plugin_env", lambda _hid: {})

    received: list[CatalogChangeEvent] = []
    unsub = subscribe_catalog_events(received.append)
    try:
        listed = plugin_registry.list_harness_plugins("claude")
        assert listed["plugins"][0]["path"] == "/opt/claude/plugins/demo"
        assert listed["plugins"][0]["installed_path"] == "/opt/claude/plugins/demo"

        before = get_catalog_revisions()["plugins"]
        operated = plugin_registry.operate_harness_plugin("claude", "install", "demo@market")
        assert operated["catalog"]["plugins"][0]["installed_path"] == "/opt/claude/plugins/demo"
        assert get_catalog_revisions()["plugins"] == before + 1
        assert received[-1].topic == "plugins"
        assert received[-1].provider_id == "claude"
        assert received[-1].reason == "plugin_install"
        assert received[-1].payload["target"] == "demo@market"
    finally:
        unsub()


def test_module_helpers_share_default_bus():
    bus = get_catalog_event_bus()
    before_p = bus.get_revision("plugins")
    before_s = bus.get_revision("skills")
    assert publish_plugins_changed("codex", reason="test") is not None
    assert publish_skills_changed(reason="test") is not None
    assert bus.get_revision("plugins") == before_p + 1
    assert bus.get_revision("skills") == before_s + 1
