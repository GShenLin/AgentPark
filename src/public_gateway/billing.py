from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable
from datetime import date
from typing import Any

from src.provider_auth.store import list_accounts

from .pricing import CostCoverage, CostEstimate, PricingCatalog, default_pricing_catalog, estimate_usage_cost
from .usage_stats import BillingBreakdown, BillingDevice, PublicGatewayUsageStore


def billing_month_start(month: str | None, today: date) -> date:
    month_text = today.isoformat()[:7] if month is None else month
    try:
        start = date.fromisoformat(f"{month_text}-01")
        if start.isoformat()[:7] != month_text:
            raise ValueError
    except ValueError as exc:
        raise ValueError("Billing month must use YYYY-MM format.") from exc
    return start


def monthly_billing(
    store: PublicGatewayUsageStore,
    month: str | None,
    breakdown: BillingBreakdown,
    *,
    device: BillingDevice | None = None,
    pricing_catalog: PricingCatalog | None = None,
) -> dict[str, Any]:
    today = date.today()
    start = billing_month_start(month, today)
    month_text = start.isoformat()[:7]

    days = []
    records = []
    totals: dict[str, int] = {}
    accounts: dict[str, dict[str, Any]] = {}
    last_day = monthrange(start.year, start.month)[1]
    for day in range(1, last_day + 1):
        stats = store.aggregate(start.replace(day=day).isoformat(), breakdown, device=device)
        fields = stats["totals"].keys()
        _add_totals(totals, stats["totals"], fields)
        daily_accounts = {}
        for group in stats["groups"]:
            account = accounts.setdefault(
                group["id"], {key: value for key, value in group.items() if key not in fields and key != "models"},
            )
            account["keyName"] = group["keyName"]
            _add_totals(account, group, fields)
            daily_accounts[group["id"]] = {key: group[key] for key in fields}
        records.extend(daily_billing_records(stats))
        days.append({"date": stats["date"], "totals": stats["totals"], "accounts": daily_accounts})

    aliases: dict[str, dict[str, str]] = {}
    for account in accounts.values():
        if account["kind"] == "provider_account":
            provider = account["accountProvider"]
            if provider not in aliases:
                aliases[provider] = {item["id"]: item["alias"] for item in list_accounts(provider)}
            account["accountAlias"] = aliases[provider].get(account["accountId"]) or None

    catalog = pricing_catalog if pricing_catalog is not None else default_pricing_catalog()
    cost_summary = summarize_billing_costs(records, catalog=catalog)
    for account_id, account in accounts.items():
        account["cost_summary"] = cost_summary["by_account"].get(
            account_id,
            {"currency": cost_summary["currency"], "coverage": "complete", "estimated_cost": 0.0, "missing_models": []},
        )

    return {
        "month": month_text,
        "today": today.isoformat(),
        "totals": totals,
        "days": days,
        "records": records,
        "accounts": sorted(accounts.values(), key=lambda item: (-item["totalTokens"], item["id"])),
        "cost_summary": cost_summary,
    }


def _estimate_billing_row(row: dict[str, Any], catalog: PricingCatalog) -> tuple[CostEstimate, bool]:
    has_missing_usage = int(row.get("missingUsageRequestCount") or 0) > 0
    usage_requests = int(row.get("usageRequestCount") or 0)
    if usage_requests == 0:
        usage_payload: dict[str, int] = {}
    else:
        usage_payload = {
            "cached_input_tokens": int(row.get("cachedInputTokens") or 0),
            "cache_write_input_tokens": int(row.get("cacheWriteInputTokens") or 0),
            "reasoning_output_tokens": int(row.get("reasoningOutputTokens") or 0),
            "total_tokens": int(row.get("totalTokens") or 0),
        }
        input_tokens = int(row.get("inputTokens") or 0)
        output_tokens = int(row.get("outputTokens") or 0)
        if input_tokens > 0 or output_tokens > 0 or usage_payload["total_tokens"] == 0:
            usage_payload["input_tokens"] = input_tokens
            usage_payload["output_tokens"] = output_tokens
    estimate = estimate_usage_cost(usage_payload, str(row.get("modelId") or "") or None, catalog)
    return estimate, has_missing_usage


def _rollup_cost_bucket(items: list[tuple[CostEstimate, bool]]) -> dict[str, Any]:
    if not items:
        return {"currency": "USD", "coverage": "complete", "estimated_cost": 0.0, "missing_models": []}
    known = [est.estimated_cost for est, _ in items if est.estimated_cost is not None]
    missing_models = sorted({m for est, _ in items for m in est.missing_models})
    coverages = {est.coverage for est, _ in items}
    any_missing_usage = any(flag for _, flag in items)
    currencies = {est.currency for est, _ in items if est.estimated_cost is not None}
    if len(currencies) > 1:
        return {"currency": "MIXED", "coverage": "partial", "estimated_cost": None, "missing_models": missing_models}
    currency = next(iter(currencies), "USD")

    if coverages == {"complete"} and not any_missing_usage:
        coverage: CostCoverage = "complete"
        estimated_cost: float | None = round(sum(known), 10)
    elif known:
        coverage = "partial"
        estimated_cost = round(sum(known), 10)
    elif coverages == {"missing_model"}:
        coverage = "missing_model"
        estimated_cost = None
    elif "missing_rate" in coverages:
        coverage = "missing_rate"
        estimated_cost = None
    else:
        coverage = "partial"
        estimated_cost = None

    return {
        "currency": currency,
        "coverage": coverage,
        "estimated_cost": estimated_cost,
        "missing_models": missing_models,
    }


def summarize_billing_costs(
    records: Iterable[dict[str, Any]],
    *,
    catalog: PricingCatalog | None = None,
) -> dict[str, Any]:
    """Compute overall, per-model, per-account, and per-date cost summaries."""
    active_catalog = catalog if catalog is not None else default_pricing_catalog()
    all_items: list[tuple[CostEstimate, bool]] = []
    by_model_items: dict[str, list[tuple[CostEstimate, bool]]] = {}
    by_account_items: dict[str, list[tuple[CostEstimate, bool]]] = {}
    by_date_items: dict[str, list[tuple[CostEstimate, bool]]] = {}

    for row in records:
        pair = _estimate_billing_row(row, active_catalog)
        est, has_missing_usage = pair
        row_coverage: CostCoverage = "partial" if (est.coverage == "complete" and has_missing_usage) else est.coverage
        row["estimated_cost"] = est.estimated_cost
        row["currency"] = est.currency
        row["coverage"] = row_coverage
        row["missing_models"] = list(est.missing_models)
        all_items.append(pair)
        by_model_items.setdefault(str(row.get("modelId") or "unknown"), []).append(pair)
        by_account_items.setdefault(str(row.get("accountId") or "unattributed"), []).append(pair)
        by_date_items.setdefault(str(row.get("date") or ""), []).append(pair)

    overall = _rollup_cost_bucket(all_items)
    return {
        **overall,
        "by_model": {key: _rollup_cost_bucket(val) for key, val in sorted(by_model_items.items())},
        "by_account": {key: _rollup_cost_bucket(val) for key, val in sorted(by_account_items.items())},
        "by_date": {key: _rollup_cost_bucket(val) for key, val in sorted(by_date_items.items()) if key},
    }


def _add_totals(target: dict[str, Any], source: dict[str, Any], fields: Iterable[str]) -> None:
    for key in fields:
        target[key] = target.get(key, 0) + source[key]


def daily_billing_records(stats: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"date": stats["date"], "accountId": group["id"], **model}
            for group in stats["groups"] for model in group["models"]]
