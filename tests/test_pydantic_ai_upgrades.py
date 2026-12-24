"""Tests for Pydantic-AI engineering upgrades (Items 1, 2, 3, 5)."""
from __future__ import annotations

import json
import math
from types import SimpleNamespace

from src.providers.http_retry_advice import compute_retry_delay
from src.providers.provider_errors import ProviderHttpError
from src.providers.tool_call_execution import execute_tool_call_envelopes_parallel
from src.providers.tool_schema_transform import (
    resolve_json_pointer,
    transform_schema_for_claude,
    transform_schema_for_gemini,
    transform_schema_for_openai,
)
from src.tool.base_tool import BaseTool
from src.tool.tool_arg_validation import (
    ToolRetryableError,
    coerce_double_encoded_args,
    validate_tool_arguments,
)
from src.tool.tool_call_protocol import ToolCallEnvelope, ToolCallExecution


def test_cross_provider_json_schema_transform_fixes_gemini_crash_and_refs():
    mcp_zod_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "child": {"$ref": "#/$defs/Node"},  # recursive!
                },
                "required": ["id"],
            }
        },
        "type": "object",
        "properties": {
            "query": {"type": ["string", "null"], "format": "uri"},  # previously crashed Gemini .upper()!
            "count": {"anyOf": [{"type": "integer", "exclusiveMinimum": 0}, {"type": "null"}]},
            "mode": {"const": "fast"},
            "level": {"enum": [1, 2, 3]},
            "pair": {"prefixItems": [{"type": "string"}, {"type": "integer"}]},
            "from_addr": {"type": "string", "description": "Origin"},
            "to_addr": {"$ref": "#/properties/from_addr", "description": "Dest"},  # RFC 6901 non-$defs ref!
            "tree": {"$ref": "#/$defs/Node"},
        },
        "required": ["query"],
        "additionalProperties": False,
    }
    assert resolve_json_pointer(mcp_zod_schema, "#/properties/from_addr") == {"type": "string", "description": "Origin"}

    gem = transform_schema_for_gemini(mcp_zod_schema)
    assert gem["type"] == "OBJECT"
    assert "$schema" not in gem and "$defs" not in gem and "additionalProperties" not in gem
    assert gem["properties"]["query"]["type"] == "STRING" and gem["properties"]["query"]["nullable"] is True
    assert "format='uri'" in gem["properties"]["query"]["description"]
    assert gem["properties"]["count"]["type"] == "INTEGER" and gem["properties"]["count"]["nullable"] is True
    assert gem["properties"]["mode"] == {"type": "STRING", "enum": ["fast"]}
    assert "enum" not in gem["properties"]["level"] and "allowed values" in gem["properties"]["level"]["description"]
    assert gem["properties"]["pair"]["minItems"] == 2 and gem["properties"]["pair"]["maxItems"] == 2
    assert gem["properties"]["to_addr"]["type"] == "STRING"
    assert "recursive ref" in gem["properties"]["tree"]["properties"]["child"]["description"]

    oai_strict = transform_schema_for_openai(mcp_zod_schema, strict=True)
    assert oai_strict["additionalProperties"] is False
    assert set(oai_strict["required"]) == set(oai_strict["properties"].keys())
    # Optional 'mode' became nullable in strict mode
    assert any(v.get("type") == "null" for v in oai_strict["properties"]["mode"]["anyOf"])

    claude = transform_schema_for_claude({"type": "object"})
    assert claude == {"type": "object", "properties": {}}


def test_unified_http_retry_advice_status_gating_and_capped_backoff():
    # Deterministic 4xx (400/401/403/404) must NEVER retry
    for code in (400, 401, 403, 404, 422):
        err = ProviderHttpError(code, "bad request")
        ok, delay = compute_retry_delay(err, base_delay=1.0, attempt=0)
        assert ok is False and delay == 0.0

    # x-should-retry: false aborts even on 503
    err_forbid = ProviderHttpError(503, "down", headers={"x-should-retry": "false"})
    assert compute_retry_delay(err_forbid, base_delay=1.0, attempt=0) == (False, 0.0)

    # Retry-After respected and capped at max_delay
    err_429 = ProviderHttpError(429, "slow down", headers={"Retry-After": "12"})
    ok, delay = compute_retry_delay(err_429, base_delay=1.0, attempt=0, max_delay=60.0, jitter=False)
    assert ok is True and delay == 12.0

    err_huge = ProviderHttpError(429, "too long", headers={"Retry-After": "999"})
    assert compute_retry_delay(err_huge, base_delay=1.0, attempt=0, max_delay=60.0) == (False, 0.0)

    # Exponential backoff is strictly capped at max_delay
    err_503 = ProviderHttpError(503, "busy")
    ok, delay = compute_retry_delay(err_503, base_delay=5.0, attempt=10, max_delay=30.0, jitter=False)
    assert ok is True and delay == 30.0


def test_tool_arg_validation_double_encoded_coercion_rust_regex_and_model_retry():
    schema = {
        "type": "object",
        "properties": {
            "paths": {"type": "array", "items": {"type": "string"}},
            "meta": {"type": "object", "properties": {"tag": {"type": "string", "pattern": "^[a-z]{2,8}$"}}},
            "score": {"type": "number"},
        },
        "required": ["paths"],
    }

    # 1. Double-encoded JSON array & object strings are safely unpacked and pass validation!
    coerced, err = validate_tool_arguments(
        "demo",
        {"paths": '["a.py", "b.py"]', "meta": '{"tag": "alpha"}', "score": 1.5},
        schema,
    )
    assert err is None
    assert coerced["paths"] == ["a.py", "b.py"]
    assert coerced["meta"] == {"tag": "alpha"}

    # 2. Non-finite float rejected
    _, err_nan = validate_tool_arguments("demo", {"paths": ["a.py"], "score": math.nan}, schema)
    assert err_nan is not None and "non-finite" in err_nan

    # 3. Rust regex catches invalid pattern with compact dotted path
    _, err_pat = validate_tool_arguments("demo", {"paths": ["a.py"], "meta": {"tag": "INVALID_123"}}, schema)
    assert err_pat is not None and "meta.tag" in err_pat

    # 4. BaseTool integrates validation + ToolRetryableError + consecutive retry cap
    agent = SimpleNamespace(config={}, messages=[])
    tools = BaseTool(agent)
    calls_seen = []

    def my_tool(paths, meta=None, score=0.0):
        calls_seen.append((paths, meta))
        if meta and meta.get("tag") == "retry":
            raise ToolRetryableError("Need a more specific tag.")
        return {"ok": True, "count": len(paths)}

    tools.register_external_tool(
        {"type": "function", "function": {"name": "my_tool", "description": "demo", "parameters": schema}},
        my_tool,
    )
    # Double-encoded args execute cleanly!
    res_ok = tools.execute_tool("my_tool", {"paths": '["x.py", "y.py"]'})
    assert res_ok == {"ok": True, "count": 2}
    # Invalid args return compact retryable feedback and cap after 3 consecutive failures
    for expected_status, expected_retryable in (
        ("invalid_arguments", True),
        ("invalid_arguments", True),
        ("invalid_arguments", True),
        ("blocked", False),
    ):
        res_bad = tools.execute_tool("my_tool", {"paths": "not-an-array"})
        res_bad_dict = json.loads(res_bad) if isinstance(res_bad, str) else res_bad
        assert res_bad_dict["status"] == expected_status
        assert res_bad_dict["retryable"] is expected_retryable
    # Explicit ToolRetryableError resets after a success
    res_ok2 = tools.execute_tool("my_tool", {"paths": ["z.py"]})
    assert res_ok2["ok"] is True
    res_mr = tools.execute_tool("my_tool", {"paths": ["z.py"], "meta": {"tag": "retry"}})
    res_mr_dict = json.loads(res_mr) if isinstance(res_mr, str) else res_mr
    assert res_mr_dict["status"] == "invalid_arguments" and res_mr_dict["retryable"] is True
    assert "Need a more specific tag" in res_mr_dict["error"]


def test_sequential_barrier_execution_and_non_mutating_prepare_hooks():
    timeline: list[str] = []

    def _env(cid: str, name: str) -> ToolCallEnvelope:
        return ToolCallEnvelope(call_id=cid, name=name, arguments={}, arguments_json="{}", provider="test")

    def _exec_one(call: ToolCallEnvelope) -> ToolCallExecution:
        timeline.append(f"exec:{call.name}")
        return ToolCallExecution(func_name=call.name, call_id=call.call_id, cleaned_result="{}", images=(), status="success")

    def _run_parallel(*, tasks, run_task, task_to_meta, build_error_result):
        timeline.append("parallel:" + ",".join(t.name for t in tasks))
        return [run_task(t) for t in tasks]

    batch = [_env("1", "read_a"), _env("2", "read_b"), _env("3", "switch_execution_device"), _env("4", "read_c")]
    out = execute_tool_call_envelopes_parallel(
        tool_calls=batch,
        execute_tool_call=_exec_one,
        execute_tasks_parallel_ordered=_run_parallel,
    )
    assert [e.func_name for e in out] == ["read_a", "read_b", "switch_execution_device", "read_c"]
    assert timeline == [
        "parallel:read_a,read_b",
        "exec:read_a",
        "exec:read_b",
        "exec:switch_execution_device",
        "parallel:read_c",
        "exec:read_c",
    ]

    # Non-mutating prepare_tool_declarations hook
    agent = SimpleNamespace(config={}, messages=[])
    tools = BaseTool(agent)
    tools.register_external_tool({"type": "function", "function": {"name": "alpha", "parameters": {"type": "object"}}}, lambda: "a")
    tools.register_external_tool({"type": "function", "function": {"name": "beta", "parameters": {"type": "object"}}}, lambda: "b")
    tools.add_prepare_hook(lambda _ag, decls: [d for d in decls if d["function"]["name"] != "beta"])
    prepared_names = {d["function"]["name"] for d in tools.prepare_tool_declarations()}
    assert "alpha" in prepared_names and "beta" not in prepared_names
    # Base tool_declarations was NOT destructively mutated!
    assert "beta" in {d["function"]["name"] for d in tools.tool_declarations}
