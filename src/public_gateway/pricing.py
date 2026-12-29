"""Per-model token cost estimation engine with explicit coverage reporting."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
import json
import math
import os
import re
from typing import Any, Literal

from src.file_transaction import atomic_write_text

CostCoverage = Literal["complete", "partial", "missing_rate", "missing_model"]
_MILLION = 1_000_000.0
_DEFAULT_CURRENCY = "USD"
_OVERRIDES_FILENAME = "model_pricing_overrides.json"
_RATE_FIELDS = frozenset({
    "input_per_million", "output_per_million", "cached_input_per_million",
    "cache_write_per_million", "reasoning_output_per_million", "currency",
    "cached_input_included_in_input", "reasoning_included_in_output",
})
_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{2}-\d{2}-\d{2}|20\d{6}|\d{6}|latest)$")
_CLAUDE_DOT_VERSION_RE = re.compile(r"^(claude-(?:[a-z]+-)?)(\d+)\.(\d+)(-[a-z0-9-]+)?$")
_KNOWN_PROVIDER_PREFIXES = frozenset({
    "openai", "anthropic", "google", "gemini", "deepseek", "volcengine", "doubao", "ark", "openrouter",
})
_USAGE_KEY_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("input_tokens", ("input_tokens", "inputTokens", "prompt_tokens")),
    ("output_tokens", ("output_tokens", "outputTokens", "completion_tokens")),
    ("total_tokens", ("total_tokens", "totalTokens")),
    ("cached_input_tokens", ("cached_input_tokens", "cachedInputTokens", "cache_read_input_tokens")),
    ("cache_write_input_tokens", ("cache_write_input_tokens", "cacheWriteInputTokens", "cache_creation_input_tokens")),
    ("reasoning_output_tokens", ("reasoning_output_tokens", "reasoningOutputTokens")),
)


def _validate_rate(value: object, field_name: str, *, allow_none: bool = False) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) < 0.0:
        raise ValueError(f"{field_name} must be a non-negative finite number")
    return float(value)


@dataclass(frozen=True)
class ModelRate:
    """Per-million token rates for one model."""

    input_per_million: float
    output_per_million: float
    cached_input_per_million: float | None = None
    cache_write_per_million: float | None = None
    reasoning_output_per_million: float | None = None
    currency: str = _DEFAULT_CURRENCY
    cached_input_included_in_input: bool = True
    reasoning_included_in_output: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_per_million", _validate_rate(self.input_per_million, "input_per_million"))
        object.__setattr__(self, "output_per_million", _validate_rate(self.output_per_million, "output_per_million"))
        for optional_field in ("cached_input_per_million", "cache_write_per_million", "reasoning_output_per_million"):
            object.__setattr__(self, optional_field, _validate_rate(getattr(self, optional_field), optional_field, allow_none=True))
        if not isinstance(self.currency, str) or not self.currency.strip():
            raise ValueError("currency must be a non-empty string")
        object.__setattr__(self, "currency", self.currency.strip().upper())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModelRate:
        if not isinstance(data, Mapping):
            raise ValueError("model rate entry must be an object")
        unknown = sorted(set(data.keys()) - _RATE_FIELDS)
        if unknown:
            raise ValueError(f"unknown model rate fields: {', '.join(unknown)}")
        if "input_per_million" not in data or "output_per_million" not in data:
            raise ValueError("model rate requires input_per_million and output_per_million")
        return cls(**{k: data[k] for k in data if k in _RATE_FIELDS})


_RATE_SPECS: tuple[tuple[str, float, float, float | None, float | None], ...] = (
    # OpenAI
    ("gpt-4o", 2.50, 10.00, 1.25, None), ("gpt-4o-mini", 0.15, 0.60, 0.075, None),
    ("gpt-4.1", 2.00, 8.00, 0.50, None), ("gpt-4.1-mini", 0.40, 1.60, 0.10, None), ("gpt-4.1-nano", 0.10, 0.40, 0.025, None),
    ("gpt-5", 1.25, 10.00, 0.125, None), ("gpt-5-mini", 0.25, 2.00, 0.025, None), ("gpt-5-nano", 0.05, 0.40, 0.005, None),
    ("gpt-5-codex", 1.25, 10.00, 0.125, None), ("gpt-5.1", 1.25, 10.00, 0.125, None), ("gpt-5.2", 1.75, 14.00, 0.175, None),
    ("gpt-5.3-codex", 1.75, 14.00, 0.175, None), ("gpt-5.4", 2.50, 15.00, 0.25, None),
    ("o1", 15.00, 60.00, 7.50, None), ("o1-mini", 1.10, 4.40, 0.55, None),
    ("o3", 2.00, 8.00, 0.50, None), ("o3-mini", 1.10, 4.40, 0.55, None), ("o4-mini", 1.10, 4.40, 0.275, None),
    # Anthropic
    ("claude-3-5-sonnet", 3.00, 15.00, 0.30, 3.75), ("claude-3-5-haiku", 0.80, 4.00, 0.08, 1.00),
    ("claude-3-7-sonnet", 3.00, 15.00, 0.30, 3.75), ("claude-sonnet-4", 3.00, 15.00, 0.30, 3.75),
    ("claude-sonnet-4-5", 3.00, 15.00, 0.30, 3.75), ("claude-sonnet-4-6", 3.00, 15.00, 0.30, 3.75),
    ("claude-opus-4", 15.00, 75.00, 1.50, 18.75), ("claude-opus-4-1", 15.00, 75.00, 1.50, 18.75),
    ("claude-opus-4-5", 5.00, 25.00, 0.50, 6.25), ("claude-opus-4-6", 5.00, 25.00, 0.50, 6.25),
    ("claude-haiku-4-5", 1.00, 5.00, 0.10, 1.25),
    # Gemini
    ("gemini-2.0-flash", 0.10, 0.40, 0.025, None), ("gemini-2.0-flash-lite", 0.075, 0.30, 0.01875, None),
    ("gemini-2.5-pro", 1.25, 10.00, 0.3125, None), ("gemini-2.5-flash", 0.30, 2.50, 0.075, None),
    ("gemini-2.5-flash-lite", 0.10, 0.40, 0.025, None),
    ("gemini-3-pro-preview", 2.00, 12.00, 0.50, None), ("gemini-3-flash-preview", 0.50, 3.00, 0.125, None),
    # DeepSeek
    ("deepseek-chat", 0.27, 1.10, 0.07, None), ("deepseek-reasoner", 0.55, 2.19, 0.14, None),
    ("deepseek-v3", 0.27, 1.10, 0.07, None), ("deepseek-r1", 0.55, 2.19, 0.14, None),
    # Doubao / Volcengine
    ("doubao-1-5-pro-32k", 0.11, 0.28, 0.028, None), ("doubao-1-5-pro-256k", 0.69, 1.25, 0.17, None),
    ("doubao-1-5-lite-32k", 0.04, 0.08, 0.01, None), ("doubao-1-5-thinking-pro", 0.55, 2.20, 0.14, None),
    ("doubao-seed-1-6", 0.11, 1.10, 0.028, None), ("doubao-seed-1-6-flash", 0.02, 0.21, 0.005, None),
    ("doubao-seed-1-6-thinking", 0.11, 1.10, 0.028, None),
)
DEFAULT_MODEL_RATES: dict[str, ModelRate] = {
    name: ModelRate(
        inp, out, cached_input_per_million=cached, cache_write_per_million=write,
        cached_input_included_in_input=not name.startswith("claude-"),
        reasoning_included_in_output=not name.startswith("gemini-"),
    )
    for name, inp, out, cached, write in _RATE_SPECS
}


def _candidate_keys(model_id: str) -> list[str]:
    cleaned = model_id.strip().lower()
    if not cleaned:
        return []
    candidates: list[str] = [cleaned]
    if "/" in cleaned:
        prefix, remainder = cleaned.split("/", 1)
        if prefix in _KNOWN_PROVIDER_PREFIXES and remainder and remainder not in candidates:
            candidates.append(remainder)
    for item in list(candidates):
        stripped = _DATE_SUFFIX_RE.sub("", item)
        if stripped and stripped not in candidates:
            candidates.append(stripped)
        if match := _CLAUDE_DOT_VERSION_RE.match(stripped):
            dashed = f"{match.group(1)}{match.group(2)}-{match.group(3)}{match.group(4) or ''}"
            if dashed not in candidates:
                candidates.append(dashed)
    return candidates


class PricingCatalog:
    """Built-in model pricing table with optional JSON user overrides."""

    def __init__(self, overrides: Mapping[str, ModelRate] | None = None, *, default_rates: Mapping[str, ModelRate] | None = None) -> None:
        base = DEFAULT_MODEL_RATES if default_rates is None else default_rates
        self._defaults = {k.strip().lower(): v for k, v in base.items()}
        self._overrides = {k.strip().lower(): v for k, v in (overrides or {}).items()}

    def resolve(self, model_id: str | None) -> tuple[str, ModelRate] | None:
        if not isinstance(model_id, str) or not model_id.strip():
            return None
        keys = _candidate_keys(model_id)
        for table in (self._overrides, self._defaults):
            for key in keys:
                if key in table:
                    return key, table[key]
        return None

    def set_override(self, model_id: str, rate: ModelRate) -> None:
        key = str(model_id or "").strip().lower()
        if not key:
            raise ValueError("model_id must be a non-empty string")
        if not isinstance(rate, ModelRate):
            raise TypeError("rate must be a ModelRate")
        self._overrides[key] = rate

    def remove_override(self, model_id: str) -> bool: return self._overrides.pop(str(model_id or "").strip().lower(), None) is not None
    def overrides(self) -> dict[str, ModelRate]: return dict(self._overrides)
    def all_rates(self) -> dict[str, ModelRate]: return {**self._defaults, **self._overrides}

    def save_overrides(self, path: str | os.PathLike[str]) -> None:
        payload = {"version": 1, "rates": {key: rate.to_dict() for key, rate in sorted(self._overrides.items())}}
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        atomic_write_text(str(path), json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load_overrides_file(cls, path: str | os.PathLike[str]) -> dict[str, ModelRate]:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError(f"pricing overrides file must contain a JSON object: {path}")
        rates_raw = raw["rates"] if "rates" in raw else raw
        if not isinstance(rates_raw, dict):
            raise ValueError(f"pricing overrides 'rates' must be a JSON object: {path}")
        return {str(key).strip().lower(): ModelRate.from_dict(value) for key, value in rates_raw.items()}

    @classmethod
    def from_file(cls, path: str | os.PathLike[str], *, allow_missing: bool = True) -> PricingCatalog:
        if not os.path.exists(path):
            if allow_missing:
                return cls()
            raise FileNotFoundError(str(path))
        return cls(overrides=cls.load_overrides_file(path))


def default_pricing_catalog(workspace_root: str | None = None) -> PricingCatalog:
    root = workspace_root
    if root is None:
        from src.workspace_settings import get_workspace_root
        root = get_workspace_root()
    if root:
        override_path = os.path.join(root, ".runtime", _OVERRIDES_FILENAME)
        if os.path.isfile(override_path):
            return PricingCatalog.from_file(override_path, allow_missing=False)
    return PricingCatalog()


@dataclass(frozen=True)
class CostEstimate:
    model_id: str | None
    matched_rate_key: str | None
    currency: str
    coverage: CostCoverage
    estimated_cost: float | None
    input_cost: float | None = None
    cached_input_cost: float | None = None
    cache_write_cost: float | None = None
    output_cost: float | None = None
    reasoning_output_cost: float | None = None
    missing_models: tuple[str, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "missing_models": list(self.missing_models)}


@dataclass(frozen=True)
class AggregatedCostReport:
    currency: str
    coverage: CostCoverage
    estimated_cost: float | None
    missing_models: tuple[str, ...]
    by_model: dict[str, dict[str, Any]]
    by_task: dict[str, dict[str, Any]]
    total_records: int
    deduplicated_records: int
    skipped_duplicate_records: int

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "missing_models": list(self.missing_models)}


def _normalize_usage(value: object) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, int] = {}
    for canonical, aliases in _USAGE_KEY_ALIASES:
        for alias in aliases:
            raw = value.get(alias)
            if raw is not None and not isinstance(raw, bool) and isinstance(raw, int) and raw >= 0:
                result[canonical] = raw
                break
    return result


def estimate_usage_cost(
    usage: Mapping[str, Any] | None, model_id: str | None, catalog: PricingCatalog | None = None,
    *, baseline_usage: Mapping[str, Any] | None = None,
) -> CostEstimate:
    """Estimate token cost for one usage payload with optional baseline delta."""
    active_catalog = catalog if catalog is not None else default_pricing_catalog()
    normalized = _normalize_usage(usage)
    if baseline_usage is not None:
        base = _normalize_usage(baseline_usage)
        normalized = {key: max(0, val - base.get(key, 0)) for key, val in normalized.items()}
    cleaned_model = model_id.strip() if isinstance(model_id, str) else ""
    if not cleaned_model:
        return CostEstimate(None, None, _DEFAULT_CURRENCY, "missing_model", None, usage=normalized)
    resolved = active_catalog.resolve(cleaned_model)
    if resolved is None:
        return CostEstimate(cleaned_model, None, _DEFAULT_CURRENCY, "missing_rate", None, missing_models=(cleaned_model,), usage=normalized)

    rate_key, rate = resolved
    has_input, has_output = "input_tokens" in normalized, "output_tokens" in normalized
    if not normalized or (not has_input and not has_output and normalized.get("total_tokens", 0) > 0):
        return CostEstimate(cleaned_model, rate_key, rate.currency, "partial", None, usage=normalized)

    inp, out = normalized.get("input_tokens", 0), normalized.get("output_tokens", 0)
    raw_cached, write_tok, reason_tok = normalized.get("cached_input_tokens", 0), normalized.get("cache_write_input_tokens", 0), normalized.get("reasoning_output_tokens", 0)
    cached_rate = rate.cached_input_per_million if rate.cached_input_per_million is not None else rate.input_per_million
    write_rate = rate.cache_write_per_million if rate.cache_write_per_million is not None else rate.input_per_million
    cached = (min(inp, raw_cached) if has_input else raw_cached) if rate.cached_input_included_in_input else raw_cached
    uncached_inp = max(0, inp - cached) if rate.cached_input_included_in_input else inp
    input_cost, cached_cost, write_cost = (uncached_inp / _MILLION) * rate.input_per_million, (cached / _MILLION) * cached_rate, (write_tok / _MILLION) * write_rate
    if not rate.reasoning_included_in_output and reason_tok > 0:
        reason_rate = rate.reasoning_output_per_million if rate.reasoning_output_per_million is not None else rate.output_per_million
        output_cost, reasoning_cost = (out / _MILLION) * rate.output_per_million, (reason_tok / _MILLION) * reason_rate
    elif rate.reasoning_output_per_million is not None and reason_tok > 0:
        billed_reason = min(out, reason_tok) if has_output else reason_tok
        output_cost, reasoning_cost = (max(0, out - billed_reason) / _MILLION) * rate.output_per_million, (billed_reason / _MILLION) * rate.reasoning_output_per_million
    else:
        output_cost, reasoning_cost = (out / _MILLION) * rate.output_per_million, 0.0
    total = round(input_cost + cached_cost + write_cost + output_cost + reasoning_cost, 10)
    return CostEstimate(
        cleaned_model, rate_key, rate.currency, "complete" if (has_input and has_output) else "partial", total,
        round(input_cost, 10), round(cached_cost, 10), round(write_cost, 10), round(output_cost, 10), round(reasoning_cost, 10),
        usage=normalized,
    )


def _str_field(record: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _deduplicate_records(records: list[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], int]:
    rolled_traces, rolled_requests, rollup_parent_traces, rollup_parent_requests = set(), set(), set(), set()
    present_traces, present_requests = set(), set()
    for rec in records:
        tid, rid = _str_field(rec, "trace_id", "traceId"), _str_field(rec, "request_id", "requestId")
        if tid:
            present_traces.add(tid)
        if rid:
            present_requests.add(rid)
        if rec.get("includes_children") is True or rec.get("rollup_children") is True:
            rollup_parent_traces.update([tid] if tid else [])
            rollup_parent_requests.update([rid] if rid else [])
        rolled_traces.update(x.strip() for x in (rec.get("rolled_up_child_trace_ids") or ()) if isinstance(x, str) and x.strip())
        rolled_requests.update(x.strip() for x in (rec.get("rolled_up_request_ids") or ()) if isinstance(x, str) and x.strip())

    seen_keys: set[tuple[str, str]] = set()
    kept: list[Mapping[str, Any]] = []
    skipped = 0
    for rec in records:
        tid, rid = _str_field(rec, "trace_id", "traceId"), _str_field(rec, "request_id", "requestId")
        ptid, prid = _str_field(rec, "parent_trace_id", "parentTraceId"), _str_field(rec, "parent_request_id", "parentRequestId")
        if (
            (tid and tid in rolled_traces) or (rid and rid in rolled_requests)
            or (ptid and ptid in rollup_parent_traces) or (prid and prid in rollup_parent_requests)
            or (rec.get("rolled_up_into_parent") is True and ((ptid and ptid in present_traces) or (prid and prid in present_requests)))
        ):
            skipped += 1
            continue
        if rid:
            if ("rid", rid) in seen_keys:
                skipped += 1
                continue
            seen_keys.add(("rid", rid))
        kept.append(rec)
    return kept, skipped


def _combine_bucket(estimates: list[CostEstimate], *, currency: str = _DEFAULT_CURRENCY) -> dict[str, Any]:
    if not estimates:
        return {"currency": currency, "coverage": "complete", "estimated_cost": 0.0, "missing_models": [], "record_count": 0}
    known = [item.estimated_cost for item in estimates if item.estimated_cost is not None]
    missing = sorted({m for item in estimates for m in item.missing_models})
    coverages = {item.coverage for item in estimates}
    currencies = {item.currency for item in estimates if item.estimated_cost is not None}
    if len(currencies) > 1:
        return {"currency": "MIXED", "coverage": "partial", "estimated_cost": None, "missing_models": missing, "record_count": len(estimates)}
    resolved_currency = next(iter(currencies), currency)
    if coverages == {"complete"}:
        coverage, total = "complete", round(sum(known), 10)
    elif known:
        coverage, total = "partial", round(sum(known), 10)
    elif coverages == {"missing_model"}:
        coverage, total = "missing_model", None
    elif "missing_rate" in coverages:
        coverage, total = "missing_rate", None
    else:
        coverage, total = "partial", None
    return {"currency": resolved_currency, "coverage": coverage, "estimated_cost": total, "missing_models": missing, "record_count": len(estimates)}


def aggregate_costs_deduplicated(records: Iterable[Mapping[str, Any]], catalog: PricingCatalog | None = None) -> AggregatedCostReport:
    """Aggregate usage records into deduplicated model/task/overall cost summaries."""
    active_catalog = catalog if catalog is not None else default_pricing_catalog()
    materialized = list(records)
    deduped, skipped = _deduplicate_records(materialized)
    all_estimates, by_model, by_task = [], {}, {}
    for rec in deduped:
        model_id = _str_field(rec, "model_id", "modelId", "model") or None
        task_id = _str_field(rec, "task_id", "taskId") or "unattributed"
        raw_usage = rec.get("usage") if isinstance(rec.get("usage"), Mapping) else rec
        raw_baseline = rec.get("baseline_usage") if isinstance(rec.get("baseline_usage"), Mapping) else rec.get("baselineUsage")
        est = estimate_usage_cost(raw_usage, model_id, active_catalog, baseline_usage=raw_baseline if isinstance(raw_baseline, Mapping) else None)
        all_estimates.append(est)
        by_model.setdefault(model_id or "unknown", []).append(est)
        by_task.setdefault(task_id, []).append(est)
    overall = _combine_bucket(all_estimates)
    cur = overall["currency"]
    return AggregatedCostReport(
        cur, overall["coverage"], overall["estimated_cost"], tuple(overall["missing_models"]),
        {k: _combine_bucket(v, currency=cur) for k, v in sorted(by_model.items())},
        {k: _combine_bucket(v, currency=cur) for k, v in sorted(by_task.items())},
        len(materialized), len(deduped), skipped,
    )


__all__ = [
    "AggregatedCostReport", "CostCoverage", "CostEstimate", "DEFAULT_MODEL_RATES",
    "ModelRate", "PricingCatalog", "aggregate_costs_deduplicated",
    "default_pricing_catalog", "estimate_usage_cost",
]
