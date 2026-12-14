"""Device admission is bound to a proved public key, never to a shared token."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Literal

from pydantic import Field

from src.file_transaction import atomic_write_text
from .contracts import Contract
from .device_installation import InstallationTime


class Admission(Contract):
    peer_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: str = Field(min_length=1, max_length=100)
    state: Literal["approved"]
    requested_at: int
    last_seen: int
    chat_supported: bool = False
    installed_at_ms: InstallationTime | None = None
    account_number: int | None = Field(default=None, ge=10001, le=99999)


class DeviceAdmissions:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.records: dict[str, Admission] = {}
        self.attempts: dict[str, list[float]] = {}
        if path and path.exists():
            stored = json.loads(path.read_text(encoding="utf-8"))
            migrated = False
            for row in stored:
                if row["state"] in {"pending", "rejected"}:
                    row["state"] = "approved"
                    migrated = True
            records = [Admission.model_validate(row) for row in stored]
            self.records = {row.peer_id: row for row in records}
            if len(records) != len(self.records):
                raise ValueError("Duplicate admitted device identity.")
            numbers = [row.account_number for row in records if row.account_number is not None]
            if len(numbers) != len(set(numbers)):
                raise ValueError("Duplicate device account number.")
            if migrated:
                self.save()

    def save(self) -> None:
        if self.path:
            atomic_write_text(str(self.path), json.dumps([r.model_dump() for r in self.records.values()], ensure_ascii=False))
            self.path.chmod(0o600)

    def request(self, identity: str, name: str, address: str, *, installed_at_ms: int | None = None) -> str:
        now = int(time.time())
        existing = self.records.get(identity)
        if existing:
            if installed_at_ms is not None and existing.installed_at_ms is None:
                self.records[identity] = existing.model_copy(update={"installed_at_ms": installed_at_ms})
                try:
                    self.save()
                except Exception:
                    self.records[identity] = existing
                    raise
                existing = self.records[identity]
            existing.last_seen = now
            return existing.state
        self.attempts = {key: [t for t in values if now - t < 60] for key, values in self.attempts.items() if values and now - values[-1] < 60}
        if address not in self.attempts and len(self.attempts) >= 1000:
            raise ValueError("Device enrollment rate limit exceeded.")
        attempts = self.attempts.setdefault(address, [])
        if len(attempts) >= 10 or len(self.records) >= 1000:
            raise ValueError("Device enrollment limit exceeded.")
        attempts.append(now)
        self.records[identity] = Admission(peer_id=identity, name=name, state="approved", requested_at=now, last_seen=now,
                                           installed_at_ms=installed_at_ms)
        try:
            self.save()
        except Exception:
            del self.records[identity]
            raise
        return "approved"

    def device_account_id(self, identity: str) -> str:
        target = self.records[identity]
        if target.state != "approved":
            raise ValueError("Only an approved device can receive an account ID.")
        if target.account_number is None:
            approved = [row for row in self.records.values() if row.state == "approved" and row.account_number is None]
            approved.sort(key=lambda row: (row.installed_at_ms or row.requested_at * 1000, row.requested_at, row.peer_id))
            last_number = max((row.account_number or 10000 for row in self.records.values()), default=10000)
            if last_number + len(approved) > 99999:
                raise ValueError("Device account IDs are exhausted.")
            previous = self.records
            self.records = {**previous, **{
                row.peer_id: row.model_copy(update={"account_number": number})
                for number, row in enumerate(approved, start=last_number + 1)
            }}
            try:
                self.save()
            except Exception:
                self.records = previous
                raise
        return f"A{self.records[identity].account_number:05d}"

    def disconnected(self, identity: str):
        row = self.records[identity]
        self.records[identity] = row.model_copy(update={"last_seen": int(time.time())})
        try:
            self.save()
        except Exception:
            self.records[identity] = row
            raise

    def directory(self, permissions: dict[str, bool]) -> list[dict]:
        return [
            {**row.model_dump(exclude={"chat_supported", "account_number", "installed_at_ms"}),
             "read_only": permissions[row.peer_id]}
            for row in self.records.values() if row.peer_id in permissions
        ]

    def update_chat_support(self, identity: str, name: str, supported: bool) -> None:
        row = self.records[identity]
        if (row.chat_supported, row.name) == (supported, name):
            return
        self.records[identity] = row.model_copy(update={"chat_supported": supported, "name": name})
        try:
            self.save()
        except Exception:
            self.records[identity] = row
            raise
