from __future__ import annotations

import base64
import secrets
import time
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from .identity import DeviceIdentity, canonical, peer_id, verify


SIGN_IN_CODE_SECONDS = 120
PROOF_CLOCK_SKEW_SECONDS = 300
SIGN_IN_CODE_MAX_LENGTH = 640
SIGN_IN_CODE_PATTERN = rf"^[A-Za-z0-9_-]{{1,{SIGN_IN_CODE_MAX_LENGTH}}}$"
PORTAL_SESSION_SECONDS = 3 * 24 * 60 * 60


class DeviceProof(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    audience: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    nonce: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    expires_at: int
    public_key: Annotated[str, StringConstraints(min_length=44, max_length=44)]
    signature: Annotated[str, StringConstraints(min_length=88, max_length=88)]

    @classmethod
    def verify(cls, encoded: str, audience: str, now: float) -> tuple[str, Self]:
        decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        code = cls.model_validate_json(decoded)
        if code.audience != audience or not 0 < code.expires_at - now <= SIGN_IN_CODE_SECONDS + PROOF_CLOCK_SKEW_SECONDS:
            raise ValueError("Invalid sign-in code audience or expiry.")
        verify(code.public_key, code.signature, code.model_dump(exclude={"signature"}))
        return peer_id(code.public_key), code


class SignInCode(DeviceProof):
    kind: Literal["portal-workspace-phone-bind-v1"]
    workspace_grant: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class BindingCode(DeviceProof):
    kind: Literal["portal-device-bind-v1"]


class MemberCommand(DeviceProof):
    kind: Literal["portal-device-members-v1"]
    account: Annotated[str, StringConstraints(pattern=r"^(?:[a-f0-9]{32})?$")]


class MemberAccessCommand(DeviceProof):
    kind: Literal["portal-device-member-access-v1"]
    account: Annotated[str, StringConstraints(pattern=r"^(?:[a-f0-9]{32})?$")]
    action: Literal["list", "restrict", "restore"]

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if bool(self.account) == (self.action == "list"):
            raise ValueError("Account is required only when changing access.")
        return self


def issue_member_access(device: DeviceIdentity, coordinator_public_key: str, account: str,
                        action: Literal["list", "restrict", "restore"]) -> str:
    return _issue(device, coordinator_public_key,
                  {"kind": "portal-device-member-access-v1", "account": account, "action": action})


def issue_sign_in_code(device: DeviceIdentity, coordinator_public_key: str, grant_id: str) -> str:
    return _issue(device, coordinator_public_key, {"kind": "portal-workspace-phone-bind-v1", "workspace_grant": grant_id})


def issue_binding_code(device: DeviceIdentity, coordinator_public_key: str) -> str:
    return _issue(device, coordinator_public_key, {"kind": "portal-device-bind-v1"})


def issue_member_command(device: DeviceIdentity, coordinator_public_key: str, account: str) -> str:
    return _issue(device, coordinator_public_key, {"kind": "portal-device-members-v1", "account": account})


def _issue(device: DeviceIdentity, coordinator_public_key: str, fields: dict) -> str:
    claims = {**fields, "audience": peer_id(coordinator_public_key),
              "nonce": secrets.token_hex(16), "expires_at": int(time.time()) + SIGN_IN_CODE_SECONDS,
              "public_key": device.public_key}
    return base64.urlsafe_b64encode(canonical({**claims, "signature": device.sign(claims)})).decode("ascii").rstrip("=")
