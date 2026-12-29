from __future__ import annotations

from datetime import datetime
import json

import pytest

from src.node_storage import node_conversation_usage as usage_store
from src.node_storage.node_memory_conversation import read_conversation
from src.public_gateway.billing import monthly_billing
from src.public_gateway.pricing import (
    ModelRate,
    PricingCatalog,
    aggregate_costs_deduplicated,
    estimate_usage_cost,
)
from src.public_gateway.usage_stats import PublicGatewayUsageStore


def test_pricing_catalog_resolves_major_providers_prefixes_dates_and_overrides(tmp_path):
    catalog = PricingCatalog()
    for raw_id, expected_key in [
        ("gpt-4o-2024-08-06", "gpt-4o"),
        ("openai/gpt-5.4", "gpt-5.4"),
        ("anthropic/claude-3.5-sonnet-20241022", "claude-3-5-sonnet"),
        ("claude-sonnet-4.5-latest", "claude-sonnet-4-5"),
        ("google/gemini-2.5-pro", "gemini-2.5-pro"),
        ("deepseek/deepseek-reasoner", "deepseek-reasoner"),
        ("volcengine/doubao-1-5-pro-32k-250115", "doubao-1-5-pro-32k"),
    ]:
        resolved = catalog.resolve(raw_id)
        assert resolved is not None, f"expected built-in rate for {raw_id}"
        assert resolved[0] == expected_key

    assert catalog.resolve("private/nonexistent-model-v9") is None

    override_path = tmp_path / "overrides.json"
    catalog.set_override("private/custom-llm", ModelRate(1.5, 4.5, cached_input_per_million=0.5))
    catalog.save_overrides(override_path)

    reloaded = PricingCatalog.from_file(override_path, allow_missing=False)
    matched = reloaded.resolve("private/custom-llm")
    assert matched is not None
    assert matched[1].input_per_million == 1.5
    assert matched[1].cached_input_per_million == 0.5

    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps({"rates": {"m": {"input_per_million": -1, "output_per_million": 2}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative"):
        PricingCatalog.from_file(bad_path, allow_missing=False)


def test_estimate_usage_cost_handles_cached_cache_write_reasoning_and_baseline_delta():
    catalog = PricingCatalog(overrides={
        "reason-pro": ModelRate(
            input_per_million=2.0,
            output_per_million=8.0,
            cached_input_per_million=0.5,
            cache_write_per_million=2.5,
            reasoning_output_per_million=12.0,
        ),
    })
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 400_000,
        "cache_write_input_tokens": 200_000,
        "output_tokens": 500_000,
        "reasoning_output_tokens": 100_000,
    }
    estimate = estimate_usage_cost(usage, "reason-pro", catalog)
    assert estimate.coverage == "complete"
    # uncached input: 0.6M * 2.0 = 1.2
    # cached input:   0.4M * 0.5 = 0.2
    # cache write:    0.2M * 2.5 = 0.5
    # plain output:   0.4M * 8.0 = 3.2
    # reasoning out:  0.1M * 12.0 = 1.2
    assert estimate.input_cost == pytest.approx(1.2)
    assert estimate.cached_input_cost == pytest.approx(0.2)
    assert estimate.cache_write_cost == pytest.approx(0.5)
    assert estimate.output_cost == pytest.approx(3.2)
    assert estimate.reasoning_output_cost == pytest.approx(1.2)
    assert estimate.estimated_cost == pytest.approx(6.3)

    # Resumed thread with baseline_usage must only bill delta tokens.
    resumed_usage = {
        "input_tokens": 1_500_000,
        "cached_input_tokens": 900_000,
        "cache_write_input_tokens": 200_000,
        "output_tokens": 600_000,
        "reasoning_output_tokens": 100_000,
    }
    delta = estimate_usage_cost(resumed_usage, "reason-pro", catalog, baseline_usage=usage)
    assert delta.coverage == "complete"
    # delta input=500k (all 500k cached -> 0.5M * 0.5 = 0.25), delta output=100k plain (0.1M * 8.0 = 0.8)
    assert delta.input_cost == pytest.approx(0.0)
    assert delta.cached_input_cost == pytest.approx(0.25)
    assert delta.output_cost == pytest.approx(0.8)
    assert delta.estimated_cost == pytest.approx(1.05)

    # Identical cumulative usage on resume charges $0.00, never double-charging prior turns.
    zero_delta = estimate_usage_cost(usage, "reason-pro", catalog, baseline_usage=usage)
    assert zero_delta.coverage == "complete"
    assert zero_delta.estimated_cost == 0.0


def test_estimate_usage_cost_never_silently_prices_unknown_or_missing_models():
    catalog = PricingCatalog()
    missing_rate = estimate_usage_cost({"input_tokens": 1000, "output_tokens": 500}, "mystery-llm-42", catalog)
    assert missing_rate.coverage == "missing_rate"
    assert missing_rate.estimated_cost is None
    assert missing_rate.missing_models == ("mystery-llm-42",)

    missing_model = estimate_usage_cost({"input_tokens": 1000, "output_tokens": 500}, None, catalog)
    assert missing_model.coverage == "missing_model"
    assert missing_model.estimated_cost is None

    total_only = estimate_usage_cost({"total_tokens": 5000}, "gpt-4o", catalog)
    assert total_only.coverage == "partial"
    assert total_only.estimated_cost is None

    input_only = estimate_usage_cost({"input_tokens": 1_000_000}, "gpt-4o", catalog)
    assert input_only.coverage == "partial"
    assert input_only.estimated_cost == pytest.approx(2.50)


def test_aggregate_costs_deduplicated_prevents_subagent_and_request_double_counting():
    catalog = PricingCatalog()
    records = [
        # Parent record that rolls up child subagent trace "child-1"
        {
            "trace_id": "parent-1",
            "request_id": "req-parent",
            "task_id": "task-alpha",
            "model_id": "gpt-4o",
            "includes_children": True,
            "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
        },
        # Duplicate delivery of the exact same parent request
        {
            "trace_id": "parent-1",
            "request_id": "req-parent",
            "task_id": "task-alpha",
            "model_id": "gpt-4o",
            "includes_children": True,
            "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
        },
        # Child subagent record linked via parent_trace_id -> must NOT be double-counted
        {
            "trace_id": "child-1",
            "parent_trace_id": "parent-1",
            "request_id": "req-child-1",
            "task_id": "task-alpha",
            "model_id": "gpt-4o",
            "usage": {"input_tokens": 400_000, "output_tokens": 50_000},
        },
        # Independent record with unknown model -> makes overall coverage "partial"
        {
            "trace_id": "other-2",
            "request_id": "req-other",
            "task_id": "task-beta",
            "model_id": "unpriced-model",
            "usage": {"input_tokens": 500_000, "output_tokens": 100_000},
        },
    ]
    report = aggregate_costs_deduplicated(records, catalog)
    assert report.total_records == 4
    assert report.deduplicated_records == 2
    assert report.skipped_duplicate_records == 2
    assert report.coverage == "partial"
    assert report.missing_models == ("unpriced-model",)
    # Only parent-1 counted: 1M * 2.50 + 0.1M * 10.00 = 3.50
    assert report.estimated_cost == pytest.approx(3.50)
    assert report.by_model["gpt-4o"]["coverage"] == "complete"
    assert report.by_model["gpt-4o"]["estimated_cost"] == pytest.approx(3.50)
    assert report.by_model["unpriced-model"]["coverage"] == "missing_rate"
    assert report.by_model["unpriced-model"]["estimated_cost"] is None
    assert report.by_task["task-alpha"]["estimated_cost"] == pytest.approx(3.50)
    assert report.by_task["task-beta"]["estimated_cost"] is None


def test_monthly_billing_wires_cost_summary_while_preserving_token_fields(tmp_path, monkeypatch):
    monkeypatch.setattr("src.public_gateway.billing.list_accounts", lambda _provider: [])
    store = PublicGatewayUsageStore(str(tmp_path))
    store.record_completed(
        request_id="r1",
        client_ip="127.0.0.1",
        model_id="gpt-4o",
        protocol="responses",
        usage={"input_tokens": 1_000_000, "output_tokens": 500_000, "cached_input_tokens": 500_000},
        account_provider="openai",
        account_id="acct-1",
        recorded_at=datetime(2026, 3, 5, 10, 0),
    )
    store.record_completed(
        request_id="r2",
        client_ip="127.0.0.1",
        model_id="custom/unpriced",
        protocol="responses",
        usage={"input_tokens": 100_000, "output_tokens": 50_000},
        account_provider="openai",
        account_id="acct-1",
        recorded_at=datetime(2026, 3, 5, 11, 0),
    )

    report = monthly_billing(store, "2026-03", "provider_account")
    assert report["totals"]["inputTokens"] == 1_100_000
    assert report["totals"]["outputTokens"] == 550_000
    summary = report["cost_summary"]
    assert summary["coverage"] == "partial"
    assert summary["missing_models"] == ["custom/unpriced"]
    # gpt-4o: 0.5M * 2.50 + 0.5M * 1.25 + 0.5M * 10.00 = 1.25 + 0.625 + 5.0 = 6.875
    assert summary["estimated_cost"] == pytest.approx(6.875)
    assert summary["by_model"]["gpt-4o"]["coverage"] == "complete"
    assert summary["by_model"]["gpt-4o"]["estimated_cost"] == pytest.approx(6.875)
    assert summary["by_model"]["custom/unpriced"]["coverage"] == "missing_rate"
    assert summary["by_model"]["custom/unpriced"]["estimated_cost"] is None
    assert report["accounts"][0]["cost_summary"]["estimated_cost"] == pytest.approx(6.875)


def test_node_conversation_usage_attaches_optional_cost_when_model_known(tmp_path):
    node_dir = tmp_path / "node"
    node_dir.mkdir(parents=True)
    (node_dir / "messages.jsonl").write_text(
        "".join(
            json.dumps(item) + "\n"
            for item in [
                {"id": "u1", "role": "user", "trace_id": "t1", "parts": [{"type": "text", "text": "hi"}]},
                {"id": "a1", "role": "assistant", "trace_id": "t1", "parts": [{"type": "text", "text": "hello"}]},
            ]
        ),
        encoding="utf-8",
    )
    (node_dir / "runtime_events.jsonl").write_text(
        json.dumps({
            "ts": "2026-12-03T14:00:00+08:00",
            "trace_id": "t1",
            "runtime_event": {
                "type": "runtime_notice",
                "provider": "openai",
                "stage": "provider_request_completed",
                "message": json.dumps({
                    "request_index": 1,
                    "model": "gpt-4o",
                    "usage": {"input_tokens": 1_000_000, "output_tokens": 200_000, "cached_input_tokens": 500_000},
                }),
            },
        }) + "\n",
        encoding="utf-8",
    )

    messages = read_conversation(str(node_dir / "memory.md"), str(node_dir / "messages.jsonl"), running=False)
    assistant_usage = messages[-1]["token_usage"]
    assert assistant_usage["input_tokens"]["total"] == 1_000_000
    assert assistant_usage["output_tokens"]["total"] == 200_000
    assert assistant_usage["cost"]["coverage"] == "complete"
    assert assistant_usage["cost"]["model_id"] == "gpt-4o"
    # 0.5M * 2.50 + 0.5M * 1.25 + 0.2M * 10.00 = 1.25 + 0.625 + 2.0 = 3.875
    assert assistant_usage["cost"]["estimated_cost"] == pytest.approx(3.875)

    # Explicit override via catalog parameter also works
    custom_catalog = PricingCatalog(overrides={"gpt-4o": ModelRate(10.0, 20.0, cached_input_per_million=5.0)})
    overridden = usage_store.conversation_token_usage(str(node_dir), pricing_catalog=custom_catalog)
    assert overridden["t1"]["cost"]["estimated_cost"] == pytest.approx(11.5)
