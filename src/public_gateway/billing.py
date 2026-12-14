from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable
from datetime import date
from typing import Any

from src.provider_auth.store import list_accounts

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
    store: PublicGatewayUsageStore, month: str | None, breakdown: BillingBreakdown, *, device: BillingDevice | None = None,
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

    return {"month": month_text, "today": today.isoformat(), "totals": totals, "days": days, "records": records,
            "accounts": sorted(accounts.values(), key=lambda item: (-item["totalTokens"], item["id"]))}


def _add_totals(target: dict[str, Any], source: dict[str, Any], fields: Iterable[str]) -> None:
    for key in fields:
        target[key] = target.get(key, 0) + source[key]


def daily_billing_records(stats: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"date": stats["date"], "accountId": group["id"], **model}
            for group in stats["groups"] for model in group["models"]]
