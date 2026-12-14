from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

from pydantic import Field, StringConstraints

from src.file_transaction import atomic_write_text, run_with_interprocess_lock

from .contracts import Contract


DEVICE_ACCOUNTS_PROTOCOL = "agentpark.device-accounts.v1"
DEVICE_ACCOUNTS_CHAT_PROTOCOL = "agentpark.device-accounts-chat.v1"
ACCOUNT_PROTOCOLS = {DEVICE_ACCOUNTS_PROTOCOL, DEVICE_ACCOUNTS_CHAT_PROTOCOL}
AccountId = Annotated[str, StringConstraints(pattern=r"^A[1-9][0-9]{4}$")]
InstallationTime = Annotated[int, Field(gt=0, le=253402300799999)]


class DeviceInstallation(Contract):
    installed_at_ms: InstallationTime | None
    account_ids: dict[str, AccountId] = Field(default_factory=dict)

    @classmethod
    def load(cls, root: Path) -> DeviceInstallation:
        path = root / "installation.json"
        return run_with_interprocess_lock(f"{path}.lock", lambda: cls._load_or_create(path))

    @classmethod
    def _load_or_create(cls, path: Path) -> DeviceInstallation:
        try:
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            identity = path.with_name("identity.json")
            try:
                created_ns = getattr(identity.stat(), "st_birthtime_ns", None)
                installed_at_ms = created_ns // 1_000_000 if created_ns else None
            except FileNotFoundError:
                installed_at_ms = time.time_ns() // 1_000_000
            result = cls(installed_at_ms=installed_at_ms)
            atomic_write_text(str(path), result.model_dump_json() + "\n")
            return result

    def with_account(self, root: Path, coordinator_url: str, account_id: AccountId) -> DeviceInstallation:
        if self.account_ids.get(coordinator_url) == account_id:
            return self
        path = root / "installation.json"

        def assign() -> DeviceInstallation:
            current = self._load_or_create(path)
            updated = current.model_copy(update={"account_ids": {**current.account_ids, coordinator_url: account_id}})
            atomic_write_text(str(path), updated.model_dump_json() + "\n")
            return updated

        return run_with_interprocess_lock(f"{path}.lock", assign)
