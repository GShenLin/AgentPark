from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any

from src.config_loader import ConfigLoader
from src.file_transaction import atomic_write_text
from src.file_transaction import run_with_interprocess_lock
from src.workspace_settings import get_workspace_root
from .protocols import (
    PROTOCOLS, REALTIME_PROTOCOL, provider_descriptor, supported_protocols,
    supports_realtime_calls, validate_realtime_route,
)


CONFIG_VERSION = 1
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_KEY_ID = re.compile(r"^[a-f0-9]{12}$")


class GatewayRouteError(ValueError):
    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason


class PublicGatewayStore:
    def __init__(self, workspace_root: str | None = None) -> None:
        self.workspace_root = os.path.abspath(workspace_root or get_workspace_root())
        self.config_path = os.path.join(self.workspace_root, "config", "publicGateway.json")
        self.keys_path = os.path.join(self.workspace_root, ".auth", "gateway", "keys.json")

    def snapshot(self) -> dict[str, Any]:
        config = self.load_config()
        return {
            "enabled": config["enabled"],
            "requireApiKey": config["requireApiKey"],
            "models": list(config["models"]),
            "keys": self.list_keys(),
            "providers": self.list_providers(),
            "sourceErrors": self.list_source_errors(),
        }

    def load_config(self) -> dict[str, Any]:
        payload = self._read_json(
            self.config_path,
            missing={
                "version": CONFIG_VERSION,
                "enabled": True,
                "requireApiKey": True,
                "models": [],
            },
        )
        return self._validate_config(payload)

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Gateway settings must be an object.")
        config = self._validate_config({**payload, "version": CONFIG_VERSION})
        for model in config["models"]:
            self._validate_model_source(model)

        def mutate() -> dict[str, Any]:
            self._write_json(self.config_path, config)
            return config

        return run_with_interprocess_lock(self.config_path + ".lock", mutate)

    def replace_models(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ValueError("Gateway models payload must contain a models array.")
        models = self._validate_models(payload["models"])
        for model in models:
            self._validate_model_source(model)

        def mutate() -> list[dict[str, Any]]:
            config = self.load_config()
            config["models"] = models
            self._write_json(self.config_path, config)
            return models

        return run_with_interprocess_lock(self.config_path + ".lock", mutate)

    def resolve_model(
        self, model_id: str, protocol: str, provider_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(model_id, str) or not _MODEL_ID.fullmatch(model_id.strip()):
            raise GatewayRouteError(400, "invalid_model_id", "Gateway request requires a valid model ID.")
        safe_id = model_id.strip()
        if protocol not in PROTOCOLS:
            raise ValueError(f"Unsupported Gateway protocol: {protocol!r}.")
        config = self.load_config()
        if not config["enabled"]:
            raise GatewayRouteError(503, "gateway_disabled", "AgentPark Public Gateway is disabled.")
        candidates = [
            item for item in config["models"]
            if item["id"] == safe_id and (provider_id is None or item["providerId"] == provider_id)
        ]
        if not candidates:
            raise GatewayRouteError(
                404, "model_unavailable", f"Gateway model {safe_id!r} is unavailable for this Provider selection.",
            )
        enabled = [item for item in candidates if item["enabled"]]
        if not enabled:
            raise GatewayRouteError(503, "model_disabled", f"Gateway model {safe_id!r} is disabled.")
        if len(enabled) > 1:
            raise GatewayRouteError(
                400, "provider_assignment_required",
                f"Gateway model {safe_id!r} has multiple Providers. Assign a Provider to the Endpoint Key.",
            )
        model = enabled[0]
        if protocol not in model["protocols"]:
            raise GatewayRouteError(
                400, "protocol_not_enabled", f"Gateway model {safe_id!r} does not enable protocol {protocol!r}.",
            )
        provider_config = self._validate_model_source(model)
        return model, {**provider_config, "model": safe_id}

    def list_public_models(
        self, provider_id: str | None = None, *, authenticated: bool = True,
    ) -> list[dict[str, Any]]:
        config = self.load_config()
        if not config["enabled"]:
            return []
        models = {}
        ambiguous = set()
        for item in config["models"]:
            if not item["enabled"] or (provider_id is not None and item["providerId"] != provider_id):
                continue
            model_id = item["id"]
            if model_id in models:
                ambiguous.add(model_id)
            models[model_id] = item
        available = []
        for model_id, item in models.items():
            if model_id in ambiguous:
                continue
            if REALTIME_PROTOCOL in item["protocols"]:
                # The source may have been removed or switched to API key mode
                # since publication. Never resolve account credentials on discovery.
                if not authenticated:
                    continue
                source = ConfigLoader().get_provider_catalog().get(item["providerId"])
                if source is None or not supports_realtime_calls(source):
                    continue
            available.append(item)
        return available

    def list_providers(self) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        for provider_id, config in ConfigLoader().get_provider_catalog().items():
            try:
                descriptor = provider_descriptor(provider_id, config)
            except ValueError:
                continue
            if descriptor:
                output.append(descriptor)
        return sorted(output, key=lambda item: item["id"].lower())

    def list_source_errors(self) -> list[dict[str, str]]:
        return []

    def list_keys(self) -> list[dict[str, Any]]:
        payload = self._load_keys()
        return [
            {
                "id": item["id"],
                "name": item["name"],
                "prefix": item["prefix"],
                "createdAt": item["createdAt"],
                "providerId": item.get("providerId"),
            }
            for item in payload["keys"]
        ]

    def create_key(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Gateway key payload must be an object.")
        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 80:
            raise ValueError("Gateway key name must contain 1 to 80 characters.")
        supplied = payload.get("key")
        if supplied is not None and not isinstance(supplied, str):
            raise ValueError("Gateway custom key must be a string.")
        key_id = secrets.token_hex(6)
        plaintext = str(supplied or "").strip() or f"apg_{key_id}_{secrets.token_urlsafe(32)}"
        if len(plaintext) < 8 or len(plaintext) > 512:
            raise ValueError("Gateway key must contain 8 to 512 characters.")
        digest = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
        record = {
            "id": key_id,
            "name": name,
            "prefix": _key_prefix(plaintext),
            "sha256": digest,
            "createdAt": int(time.time() * 1000),
            "providerId": self._key_provider(payload.get("providerId")),
        }

        def mutate() -> dict[str, Any]:
            keys = self._load_keys()
            if any(hmac.compare_digest(item["sha256"], digest) for item in keys["keys"]):
                raise ValueError("Gateway key already exists.")
            keys["keys"].append(record)
            self._write_json(self.keys_path, keys)
            return {
                "id": key_id,
                "name": name,
                "prefix": record["prefix"],
                "createdAt": record["createdAt"],
                "providerId": record["providerId"],
                "key": plaintext,
            }

        return run_with_interprocess_lock(self.keys_path + ".lock", mutate)

    def update_key(self, key_id: str, payload: dict[str, Any]) -> None:
        if not _KEY_ID.fullmatch(key_id):
            raise ValueError("Invalid Gateway key id.")
        if not isinstance(payload, dict) or "providerId" not in payload:
            raise ValueError("Gateway key update requires providerId.")
        provider_id = self._key_provider(payload["providerId"])

        def mutate() -> None:
            keys = self._load_keys()
            for item in keys["keys"]:
                if item["id"] == key_id:
                    item["providerId"] = provider_id
                    self._write_json(self.keys_path, keys)
                    return
            raise KeyError(f"Gateway key {key_id!r} does not exist.")

        run_with_interprocess_lock(self.keys_path + ".lock", mutate)

    def _key_provider(self, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Gateway key providerId must be a Provider ID or null.")
        provider_id = value.strip()
        if not any(item["id"] == provider_id for item in self.list_providers()):
            raise ValueError(f"Gateway Provider {provider_id!r} is unavailable.")
        return provider_id

    def delete_key(self, key_id: str) -> dict[str, Any]:
        safe_id = str(key_id or "").strip()
        if not _KEY_ID.fullmatch(safe_id):
            raise ValueError("Invalid Gateway key id.")

        def mutate() -> dict[str, Any]:
            keys = self._load_keys()
            retained = [item for item in keys["keys"] if item["id"] != safe_id]
            if len(retained) == len(keys["keys"]):
                raise KeyError(f"Gateway key {safe_id!r} does not exist.")
            keys["keys"] = retained
            self._write_json(self.keys_path, keys)
            return {"deleted": True, "id": safe_id}

        return run_with_interprocess_lock(self.keys_path + ".lock", mutate)

    def authenticate(self, plaintext: str) -> bool:
        return self.authenticated_key_name(plaintext) is not None

    def authenticated_key_name(self, plaintext: str) -> str | None:
        identity = self.authenticated_key(plaintext)
        return identity[1] if identity else None

    def authenticated_key(self, plaintext: str) -> tuple[str, str, str | None] | None:
        value = str(plaintext or "")
        if not value:
            return None
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        for item in self._load_keys()["keys"]:
            if hmac.compare_digest(item["sha256"], digest):
                return item["id"], item["name"], item.get("providerId")
        return None

    def _validate_config(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or payload.get("version") != CONFIG_VERSION:
            raise ValueError("config/publicGateway.json must be a version 1 object.")
        enabled = payload.get("enabled")
        require_key = payload.get("requireApiKey")
        models = payload.get("models")
        if not isinstance(enabled, bool) or not isinstance(require_key, bool):
            raise ValueError("Gateway enabled and requireApiKey must be booleans.")
        if not isinstance(models, list):
            raise ValueError("Gateway models must be an array.")
        normalized = self._validate_models(models)
        return {
            "version": CONFIG_VERSION,
            "enabled": enabled,
            "requireApiKey": require_key,
            "models": normalized,
        }

    def _validate_models(self, models: list[Any]) -> list[dict[str, Any]]:
        normalized = [self._validate_model(item) for item in models]
        identities = {(item["providerId"], item["id"]) for item in normalized}
        if len(identities) != len(normalized):
            raise ValueError("Gateway model IDs must be unique within each Provider.")
        return normalized

    def _validate_model(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Gateway model must be an object.")
        model_id = self._model_id(payload.get("id"))
        provider_id = str(payload.get("providerId") or "").strip()
        if not provider_id:
            raise ValueError("Gateway model providerId is required.")
        protocols = payload.get("protocols")
        if not isinstance(protocols, list) or not protocols:
            raise ValueError("Gateway model protocols must be a non-empty array.")
        normalized_protocols: list[str] = []
        for value in protocols:
            protocol = str(value or "").strip()
            if protocol not in PROTOCOLS:
                raise ValueError(f"Unsupported Gateway protocol: {protocol!r}.")
            if protocol not in normalized_protocols:
                normalized_protocols.append(protocol)
        validate_realtime_route(model_id, normalized_protocols)
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("Gateway model enabled must be a boolean.")
        return {
            "id": model_id,
            "providerId": provider_id,
            "protocols": normalized_protocols,
            "enabled": enabled,
        }

    def _validate_model_source(self, model: dict[str, Any]) -> dict[str, Any]:
        provider = self._resolve_source_config(model["providerId"])
        supported = supported_protocols(provider)
        unsupported = set(model["protocols"]) - set(supported)
        if unsupported:
            raise ValueError(f"Gateway Provider {model['providerId']!r} does not support protocols {sorted(unsupported)!r}.")
        return provider

    def _resolve_source_config(self, source_id: str) -> dict[str, Any]:
        safe_source_id = str(source_id or "").strip()
        return ConfigLoader().get_provider_config(safe_source_id)

    def _load_keys(self) -> dict[str, Any]:
        payload = self._read_json(self.keys_path, missing={"version": CONFIG_VERSION, "keys": []})
        if not isinstance(payload, dict) or payload.get("version") != CONFIG_VERSION:
            raise ValueError("Gateway key store must be a version 1 object.")
        keys = payload.get("keys")
        if not isinstance(keys, list):
            raise ValueError("Gateway key store keys must be an array.")
        for item in keys:
            if (
                not isinstance(item, dict)
                or not _KEY_ID.fullmatch(str(item.get("id") or ""))
                or not isinstance(item.get("sha256"), str)
                or (item.get("providerId") is not None and (
                    not isinstance(item["providerId"], str) or not item["providerId"].strip()
                ))
            ):
                raise ValueError("Gateway key store contains an invalid key record.")
        return payload

    @staticmethod
    def _model_id(value: Any) -> str:
        model_id = str(value or "").strip()
        if not _MODEL_ID.fullmatch(model_id):
            raise ValueError("Gateway model id contains unsupported characters or length.")
        return model_id

    @staticmethod
    def _read_json(path: str, *, missing: Any) -> Any:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return missing
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to read Gateway store {path}: {exc}") from exc

    @staticmethod
    def _write_json(path: str, payload: Any) -> None:
        atomic_write_text(
            path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def _key_prefix(value: str) -> str:
    return value if len(value) <= 12 else f"{value[:12]}…"


__all__ = ["PROTOCOLS", "PublicGatewayStore"]
