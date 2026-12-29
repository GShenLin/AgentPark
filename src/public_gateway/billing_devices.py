from __future__ import annotations

import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from ipaddress import ip_address
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .billing import daily_billing_records, monthly_billing, summarize_billing_costs
from .usage_stats import BillingDevice, PublicGatewayUsageStore


class BillingContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AccountDeviceGroup(BillingContract):
    id: str
    providerAccountId: str
    kind: Literal["provider_account", "unattributed"]
    accountProvider: str | None = None
    accountId: str | None = None
    accountAlias: str | None = None
    origin: Literal["device", "gateway_client", "unknown_client"]
    clientAddress: str | None

    @model_validator(mode="after")
    def validate_attribution(self) -> AccountDeviceGroup:
        if self.kind == "provider_account":
            if not self.accountProvider or not self.accountId or self.providerAccountId != f"account:{self.accountProvider}:{self.accountId}":
                raise ValueError("Invalid provider account attribution.")
        elif self.providerAccountId != "unattributed" or any((self.accountProvider, self.accountId, self.accountAlias)):
            raise ValueError("Unexpected provider account information for unattributed usage.")
        if self.origin == "gateway_client":
            address = ip_address(self.clientAddress) if self.clientAddress else None
            if address is None or address.is_loopback or str(address) != self.clientAddress:
                raise ValueError("Invalid gateway client address.")
        elif self.clientAddress is not None:
            raise ValueError("Invalid gateway client attribution.")
        expected_id = json.dumps([self.providerAccountId, self.origin, self.clientAddress], separators=(",", ":"))
        if self.id != expected_id:
            raise ValueError("Invalid billing group identity.")
        return self


class DeviceBillingRecord(BillingContract):
    date: str
    accountId: str
    modelId: str
    requestCount: int = Field(ge=0)
    usageRequestCount: int = Field(ge=0)
    missingUsageRequestCount: int = Field(ge=0)
    inputTokens: int = Field(ge=0)
    outputTokens: int = Field(ge=0)
    totalTokens: int = Field(ge=0)
    cachedInputTokens: int = Field(ge=0)
    cacheWriteInputTokens: int = Field(ge=0)
    reasoningOutputTokens: int = Field(ge=0)
    taskId: str | None = Field(default=None, min_length=1)


class DeviceBillingSnapshot(BillingContract):
    month: str
    today: str
    groups: list[AccountDeviceGroup]
    records: list[DeviceBillingRecord]
    detailDate: str | None = None

    @model_validator(mode="after")
    def validate_records(self) -> DeviceBillingSnapshot:
        if date.fromisoformat(self.today).isoformat() != self.today:
            raise ValueError("Invalid billing snapshot date.")
        group_ids = {group.id for group in self.groups}
        record_ids = {(row.date, row.accountId, row.modelId, row.taskId) for row in self.records}
        if len(group_ids) != len(self.groups) or len(record_ids) != len(self.records):
            raise ValueError("Duplicate billing snapshot entries.")
        if any(row.accountId not in group_ids or row.date[:7] != self.month
               or date.fromisoformat(row.date).isoformat() != row.date for row in self.records):
            raise ValueError("Billing snapshot contains invalid records.")
        if self.detailDate is None:
            if any(row.taskId is not None for row in self.records):
                raise ValueError("Monthly billing records must be aggregated by model.")
        elif (date.fromisoformat(self.detailDate).isoformat() != self.detailDate or self.detailDate[:7] != self.month
              or any(row.date != self.detailDate or row.taskId is None for row in self.records)):
            raise ValueError("Task billing records must match the requested date.")
        return self


class BillingPeerReport(BillingContract):
    status: Literal["ok"]
    snapshot: DeviceBillingSnapshot


class BillingPeerPermissionRequired(BillingContract):
    status: Literal["permission_required"]


billing_peer_reply = TypeAdapter(Annotated[BillingPeerReport | BillingPeerPermissionRequired, Field(discriminator="status")])


@dataclass(frozen=True)
class UnavailableBillingDevice:
    id: str
    name: str
    reason: Literal["offline", "permission_required", "unavailable"]


def load_device_billing(store: PublicGatewayUsageStore, period: str, *, detailed: bool = False) -> DeviceBillingSnapshot:
    if detailed:
        stats = store.aggregate(period, "account_device", by_task=True)
        report = {"month": period[:7], "today": date.today().isoformat(), "accounts": stats["groups"],
                  "records": daily_billing_records(stats)}
    else:
        report = monthly_billing(store, period, "account_device")
    group_fields = AccountDeviceGroup.model_fields
    record_fields = DeviceBillingRecord.model_fields
    return DeviceBillingSnapshot(
        month=report["month"], today=report["today"],
        groups=[AccountDeviceGroup.model_validate({key: value for key, value in group.items() if key in group_fields})
                for group in report["accounts"]],
        records=[DeviceBillingRecord.model_validate({key: value for key, value in row.items() if key in record_fields})
                 for row in report["records"]],
        **({"detailDate": period} if detailed else {}),
    )


def scoped_billing_task(device_id: str, task_id: str) -> str:
    return f"{device_id}/{task_id}"


def combine_device_billing(
    start: date,
    snapshots: list[tuple[BillingDevice, DeviceBillingSnapshot]],
    unavailable: list[UnavailableBillingDevice],
) -> dict:
    devices: dict[str, dict] = {}
    provider_accounts: dict[str, dict] = {}
    records = []
    month = start.isoformat()[:7]
    days = [{"date": start.replace(day=day).isoformat()} for day in range(1, monthrange(start.year, start.month)[1] + 1)]
    for workspace, snapshot in snapshots:
        workspace_id = f"device:{workspace.id}"
        devices[workspace_id] = {"id": workspace_id, "kind": "device", "keyName": None,
                                 "deviceName": workspace.name, "workspaceId": workspace.id, "clientAddress": None}
        groups = {}
        for group in snapshot.groups:
            account = provider_accounts.setdefault(group.providerAccountId, {
                "id": group.providerAccountId, "kind": group.kind, "keyName": None,
                "accountProvider": group.accountProvider, "accountId": group.accountId, "accountAlias": group.accountAlias,
            })
            if not account["accountAlias"] and group.accountAlias:
                account["accountAlias"] = group.accountAlias
            if group.origin == "device":
                device_id = workspace_id
            else:
                address_key = json.dumps([workspace.id, group.clientAddress], separators=(",", ":"))
                device_id = f"gateway-client:{address_key}"
                devices.setdefault(device_id, {
                    "id": device_id, "kind": group.origin, "keyName": None,
                    "deviceName": workspace.name, "workspaceId": workspace.id, "clientAddress": group.clientAddress,
                })
            groups[group.id] = (device_id, group.providerAccountId)
        for row in snapshot.records:
            device_id, account_id = groups[row.accountId]
            record = {**row.model_dump(exclude_unset=True), "accountId": device_id, "providerAccountId": account_id}
            if row.taskId is not None:
                record["taskId"] = scoped_billing_task(workspace.id, row.taskId)
            records.append(record)
    cost_summary = summarize_billing_costs(records)
    return {
        "month": month, "today": max(snapshot.today for _, snapshot in snapshots), "days": days,
        "accounts": list(devices.values()), "providerAccounts": list(provider_accounts.values()),
        "records": records,
        "cost_summary": cost_summary,
        "unavailableDevices": [{"id": item.id, "name": item.name, "reason": item.reason} for item in unavailable],
    }
