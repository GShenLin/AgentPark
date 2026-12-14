from __future__ import annotations

import json
from pathlib import Path

from src.file_transaction import atomic_write_text
from .contracts import DeviceSetup, NetworkSettings, PeerGrant
from .lan_contracts import LanDevice


class PeerStore:
    """Owned by the backend event loop; private config is never returned verbatim."""

    def __init__(self, root: Path):
        self.root = root
        self.settings = DeviceSetup().connection_settings()
        self.grants: dict[str, PeerGrant] = {}
        self.lan_devices: dict[str, LanDevice] = {}
        path = root / "network.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if set(data) not in ({"settings", "grants"}, {"settings", "grants", "lan_devices"}):
                raise ValueError("Invalid peer network configuration.")
            self.settings = NetworkSettings.model_validate(data["settings"])
            grants = []
            for item in data["grants"]:
                if isinstance(item, dict):
                    item = {key: value for key, value in item.items()
                            if key not in {"egress_accept_hosts", "egress_use_hosts"}}
                    if "view" in item and "read_only" not in item:
                        # Paired devices previously stored three flags, all false by default.
                        flags = [item.pop(key) for key in ("view", "control", "collaborate")]
                        if any(type(value) is not bool for value in flags):
                            raise ValueError("Invalid stored peer permissions.")
                        item["read_only"] = flags == [True, False, False]
                grants.append(PeerGrant.model_validate(item))
            self.grants = {item.peer_id: item for item in grants}
            if len(grants) != len(self.grants):
                raise ValueError("Duplicate peer grants.")
            devices = [LanDevice.model_validate(item) for item in data.get("lan_devices", [])]
            self.lan_devices = {item.peer_id: item for item in devices}
            if (len(devices) != len(self.lan_devices) or len({item.endpoint for item in devices}) != len(devices)
                    or self.lan_devices.keys() - self.grants.keys()):
                raise ValueError("Invalid LAN device registry.")

    def save(self) -> None:
        self.replace_peers(self.grants, self.lan_devices)

    def replace_peers(self, grants: dict[str, PeerGrant], lan_devices: dict[str, LanDevice]) -> None:
        path = self.root / "network.json"
        data = {"settings": self.settings.model_dump(), "grants": [g.model_dump() for g in grants.values()],
                "lan_devices": [device.model_dump() for device in lan_devices.values()]}
        atomic_write_text(str(path), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        path.chmod(0o600)
        self.grants, self.lan_devices = grants, lan_devices

    def public_settings(self) -> dict:
        return {"enabled": self.settings.enabled, "server_ip": self.settings.server_ip,
                "display_name": self.settings.display_name}
