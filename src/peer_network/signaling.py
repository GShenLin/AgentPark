"""Run the coordination-only service: python -m src.peer_network.signaling.

The service never receives data-channel frames or implements TURN/HTTP proxying.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from cryptography.exceptions import InvalidSignature
from pydantic import TypeAdapter, ValidationError

from .contracts import NetworkSettings, Signal
from .identity import DeviceIdentity, peer_id, verify, verify_signal
from .coordinator_registry import CoordinatorRegistry, DeviceConnection
from .aliyun_sms import AliyunSms
from .account_verification import VerificationProvider
from .verification_routes import ContactVerification
from .smtp_verification import SmtpVerification
from .personal_accounts import PersonalAccounts
from .portal_routes import register_portal_routes
from .enrollment import DeviceAdmissions
from .ice import TurnIssuer
from .pairing import PairBook
from .pairing_routes import register_pairing
from .remote_contracts import validate_descriptors
from .portal_ice import DEVICE_SIGNAL, PortalFailure
from .device_chat_contracts import CHAT_PROTOCOL
from .device_installation import DEVICE_ACCOUNTS_CHAT_PROTOCOL, DEVICE_ACCOUNTS_PROTOCOL, InstallationTime


def create_signaling_app(*, max_devices: int = 100, portal_password: str = "", portal_username: str = "admin",
                         web_root: Path | None = None, signing_identity: DeviceIdentity | None = None,
                         admissions: DeviceAdmissions | None = None, pairs: PairBook | None = None, turn: TurnIssuer | None = None,
                         sms: VerificationProvider | None = None, sms_daily_limit: int = 1000,
                         email: VerificationProvider | None = None, email_daily_limit: int = 1000,
                         trusted_device_chat: bool = False) -> FastAPI:
    admissions = admissions or DeviceAdmissions()
    registry = CoordinatorRegistry(pairs or PairBook(admissions.path.with_name("pairings.json") if admissions.path else None))
    accounts = PersonalAccounts(admissions.path.with_name('personal-accounts.sqlite3') if admissions.path else None)
    turn = turn or TurnIssuer()
    devices = registry.devices
    signing_identity = signing_identity or DeviceIdentity(Ed25519PrivateKey.generate())

    @asynccontextmanager
    async def lifespan(app):
        yield
        accounts.db.close()
        for device in list(devices.values()):
            await device.socket.close(code=1001)
        for socket in list(registry.browsers.values()):
            await socket.close(code=1001)

    app = FastAPI(title="AgentPark connection coordinator", lifespan=lifespan, docs_url=None, redoc_url=None)
    verification = ContactVerification(accounts, {"sms": sms, "email": email},
                                       {"sms": sms_daily_limit, "email": email_daily_limit})
    auth = register_portal_routes(app, registry, signing_identity, portal_password, web_root, turn, username=portal_username,
                                  accounts=accounts, verification=verification, admissions=admissions)
    pairing_packet = register_pairing(app, registry, admissions, auth)
    send = registry.send_device
    handshakes = set()

    @app.get("/api/remote-workers/service")
    def remote_service():
        return {"service": "agentpark-coordinator", "remote_protocol": 2}

    @app.websocket("/connect")
    async def connect(socket: WebSocket):
        if socket.headers.get("origin") or len(handshakes) >= 100 or len(devices) >= max_devices:
            await socket.close(code=1008)
            return
        handshakes.add(socket)
        device = None
        try:
            offered = socket.scope.get("subprotocols", [])
            chat_enabled = trusted_device_chat and (CHAT_PROTOCOL in offered or DEVICE_ACCOUNTS_CHAT_PROTOCOL in offered)
            if chat_enabled and DEVICE_ACCOUNTS_CHAT_PROTOCOL in offered:
                protocol = DEVICE_ACCOUNTS_CHAT_PROTOCOL
            elif DEVICE_ACCOUNTS_PROTOCOL in offered:
                protocol = DEVICE_ACCOUNTS_PROTOCOL
                chat_enabled = False
            else:
                protocol = CHAT_PROTOCOL if chat_enabled else None
            account_enabled = protocol in {DEVICE_ACCOUNTS_PROTOCOL, DEVICE_ACCOUNTS_CHAT_PROTOCOL}
            await socket.accept(subprotocol=protocol)
            challenge = secrets.token_hex(32)
            await socket.send_json({"kind": "challenge", "challenge": challenge})
            raw = await asyncio.wait_for(socket.receive_text(), 10)
            if len(raw) > 2048:
                raise ValueError("Identity proof is too large.")
            proof = json.loads(raw)
            metadata_fields = {"display_name", "portal_board", "stun_urls"}
            if account_enabled:
                metadata_fields.add("installed_at_ms")
            if set(proof) != metadata_fields | {"public_key", "signature"}:
                raise ValueError("Invalid identity proof.")
            if not isinstance(proof["display_name"], str) or not 1 <= len(proof["display_name"]) <= 100 or not isinstance(proof["portal_board"], bool):
                raise ValueError("Invalid device metadata.")
            verify(proof["public_key"], proof["signature"], {"challenge": challenge, **{key: proof[key] for key in metadata_fields}})
            NetworkSettings(stun_urls=proof["stun_urls"])
            installed_at_ms = TypeAdapter(InstallationTime | None).validate_python(proof.get("installed_at_ms"), strict=True)
            device = peer_id(proof["public_key"])
            state = admissions.request(device, proof["display_name"], socket.client.host, installed_at_ms=installed_at_ms)
            if state != "approved":
                await socket.send_json({"kind": "enrollment", "state": state, "peer_id": device})
                await socket.close(code=1000)
                return
            if device in devices or len(devices) >= max_devices:
                raise ValueError("Device is already connected or server is full.")
            devices[device] = DeviceConnection(socket, proof["display_name"], proof["portal_board"], proof["stun_urls"])
            ready = {"kind": "ready", "peer_id": device, "coordinator_public_key": signing_identity.public_key,
                     "ice": turn.issue(device).model_dump()}
            if account_enabled:
                ready["device_account_id"] = admissions.device_account_id(device)
            await send(device, ready)
            old_chat_support = admissions.records[device].chat_supported
            admissions.update_chat_support(device, proof["display_name"], chat_enabled)
            devices[device].chat_enabled = chat_enabled
            if trusted_device_chat and (old_chat_support or chat_enabled):
                await registry.publish_chat_directory(admissions)
            handshakes.discard(socket)
            window, count = time.monotonic(), 0
            while True:
                raw = await socket.receive_text()
                if len(raw.encode("utf-8")) > 70000:
                    raise ValueError("Signal is too large.")
                if time.monotonic() - window > 60:
                    window, count = time.monotonic(), 0
                count += 1
                if count > 120:
                    raise ValueError("Signaling rate limit exceeded.")
                packet = json.loads(raw)
                if packet.get("kind") in {"pairing_subscribe", "pairing_command"}:
                    await pairing_packet(device, packet)
                    continue
                if packet.get("kind") == "remote_publish":
                    if set(packet) != {"kind", "remote_workers"}:
                        raise ValueError("Invalid remote publication.")
                    devices[device].remote_workers = validate_descriptors(packet["remote_workers"])
                    devices[device].remote_directory_enabled = True
                    await registry.publish_remote_directory()
                    continue
                if packet == {"kind": "ice_refresh"}:
                    await send(device, {"kind": "ice", "ice": turn.issue(device).model_dump()})
                    continue
                signal = DEVICE_SIGNAL.validate_python(packet)
                sender = verify_signal(signal, signal.target)
                if sender != device or signal.target == device:
                    raise ValueError("Signal sender does not match registered identity.")
                if signal.target in registry.browsers:
                    if (signal.kind not in {"answer", "board_failure"}
                            or registry.browser_targets.get(signal.target) != device
                            or registry.browser_sessions.get(signal.target) != signal.session_id):
                        raise ValueError("Device is not serving this browser Board.")
                    await registry.send_browser(signal.target, {"kind": "signal", "signal": signal.model_dump()})
                elif isinstance(signal, PortalFailure):
                    # A browser may have already closed; do not disconnect a
                    # healthy device for delivering that session's final result.
                    continue
                elif (signal.target not in devices or not devices[device].pairing_enabled
                      or not devices[signal.target].pairing_enabled or not registry.pairs.linked(device, signal.target)):
                    await send(device, {"kind": "unavailable", "peer_id": signal.target})
                else:
                    await send(signal.target, {"kind": "signal", "signal": signal.model_dump()})
        except WebSocketDisconnect:
            pass
        except (ValueError, TypeError, KeyError, InvalidSignature, ValidationError, asyncio.TimeoutError):
            await socket.close(code=1008)
        finally:
            handshakes.discard(socket)
            if device is not None and device in devices and devices[device].socket is socket:
                disconnected = devices.pop(device)
                admissions.disconnected(device)
                if disconnected.chat_enabled:
                    await registry.publish_chat_directory(admissions)
                await registry.publish_remote_directory()

    return app


def main() -> None:
    import uvicorn
    identity_root = Path(os.environ.get("AGENTPARK_SIGNALING_STATE", ".auth/coordinator"))
    app = create_signaling_app(portal_password=os.environ.get("AGENTPARK_PORTAL_PASSWORD", ""),
                              portal_username=os.environ.get("AGENTPARK_PORTAL_USERNAME", "admin"),
                              admissions=DeviceAdmissions(identity_root / "devices.json"),
                              web_root=Path(os.environ.get("AGENTPARK_PORTAL_WEB_ROOT", "webui/dist")),
                              signing_identity=DeviceIdentity.load(identity_root / "identity.json"),
                              sms=AliyunSms.from_environment(), email=SmtpVerification.from_environment(),
                              email_daily_limit=int(os.environ.get('AGENTPARK_EMAIL_DAILY_LIMIT', '1000')),
                              sms_daily_limit=int(os.environ.get('AGENTPARK_SMS_DAILY_LIMIT', '1000')),
                              turn=TurnIssuer.from_environment(),
                              trusted_device_chat=os.environ.get("AGENTPARK_TRUSTED_DEVICE_CHAT") == "1")
    # Terminate WSS at the deployment's HTTPS server; bind locally by default.
    uvicorn.run(app, host=os.environ.get("AGENTPARK_SIGNALING_HOST", "127.0.0.1"),
                port=int(os.environ.get("AGENTPARK_SIGNALING_PORT", "8790")), ws_max_size=70000)


if __name__ == "__main__":
    main()
