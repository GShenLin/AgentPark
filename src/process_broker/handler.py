"""TCP request handler for the local Process Broker daemon."""
from __future__ import annotations

import os
import queue
import secrets
import select
import socket
import socketserver
import threading
from typing import Any

from .managed_child import ManagedChild, peer_disconnected
from .protocol import BROKER_PROTOCOL_VERSION, read_frame, send_frame

SUBSCRIBER_WRITE_TIMEOUT = 5.0


class BrokerRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(15.0)
        try:
            req = read_frame(self.rfile)
        except Exception as exc:
            self._reply({"ok": False, "error": str(exc)})
            return
        if req is None:
            return
        token = str(req.get("token") or "")
        if not secrets.compare_digest(token, self.server.token):
            self._reply({"ok": False, "error_code": "unauthorized", "error": "Invalid broker token."})
            return

        op = str(req.get("op") or "").strip()
        try:
            if op == "ping":
                self._reply({
                    "ok": True,
                    "protocol_version": BROKER_PROTOCOL_VERSION,
                    "pid": os.getpid(),
                    "process_count": self.server.process_count(),
                    "draining": self.server.draining,
                })
                return
            if op == "list":
                self._reply({"ok": True, "processes": self.server.list_processes()})
                return
            if op == "inspect":
                child = self.server.get_child(
                    process_id=str(req.get("process_id") or ""),
                    process_key=str(req.get("process_key") or ""),
                )
                self._reply({"ok": True, "process": child.summary() if child is not None else None})
                return
            if op == "spawn":
                self._handle_spawn(req)
                return
            if op == "claim_writer":
                child = self._require_child(req)
                expected = req.get("expected_generation")
                claim_id = str(req.get("claim_id") or "")
                self._reply({"ok": True, "process": child.claim_writer(expected_generation=expected, claim_id=claim_id)})
                return
            if op == "set_metadata":
                child = self._require_child(req)
                patch = req.get("metadata")
                if not isinstance(patch, dict):
                    raise ValueError("set_metadata requires an object metadata payload.")
                summary = child.update_metadata(
                    patch,
                    merge=bool(req.get("merge", True)),
                    writer_generation=req.get("writer_generation"),
                )
                self._reply({"ok": True, "process": summary})
                return
            if op == "send_rpc":
                child = self._require_child(req)
                data = req.get("data")
                if not isinstance(data, str):
                    raise ValueError("send_rpc requires string data.")
                summary = child.send_rpc(
                    request_id=int(req["request_id"]),
                    method=str(req.get("method") or ""),
                    data=data,
                    writer_generation=req.get("writer_generation"),
                )
                self._reply({"ok": True, "process": summary})
                return
            if op == "commit_rpc":
                child = self._require_child(req)
                raw_ids = req.get("completed_ids")
                if not isinstance(raw_ids, list):
                    raise ValueError("commit_rpc requires a list completed_ids.")
                summary = child.commit_rpc(
                    completed_ids=[int(x) for x in raw_ids],
                    applied_seq=req.get("applied_seq"),
                    state_version=req.get("state_version"),
                    state_snapshot_id=req.get("state_snapshot_id"),
                    metadata_patch=req.get("metadata_patch"),
                    writer_generation=req.get("writer_generation"),
                )
                self._reply({"ok": True, "process": summary})
                return
            if op == "complete_rpc":
                child = self._require_child(req)
                summary = child.complete_rpc(
                    request_id=int(req["request_id"]),
                    applied_seq=req.get("applied_seq"),
                    writer_generation=req.get("writer_generation"),
                )
                self._reply({"ok": True, "process": summary})
                return
            if op == "ack_seq":
                child = self._require_child(req)
                summary = child.ack_seq(
                    applied_seq=int(req["applied_seq"]),
                    state_version=req.get("state_version"),
                    state_snapshot_id=req.get("state_snapshot_id"),
                    metadata_patch=req.get("metadata_patch"),
                    writer_generation=req.get("writer_generation"),
                )
                self._reply({"ok": True, "process": summary})
                return
            if op == "write":
                child = self._require_child(req)
                data = req.get("data")
                if not isinstance(data, str):
                    raise ValueError("write requires string data.")
                child.write(data, writer_generation=req.get("writer_generation"))
                self._reply({"ok": True})
                return
            if op == "close":
                closed = self.server.close_child(
                    process_id=str(req.get("process_id") or ""),
                    process_key=str(req.get("process_key") or ""),
                    graceful_timeout=float(req.get("graceful_timeout", 3.0)),
                    writer_generation=req.get("writer_generation"),
                    force_admin=bool(req.get("force_admin", False)),
                    require_idle=bool(req.get("require_idle", False)),
                    require_unattached=bool(req.get("require_unattached", False)),
                )
                self._reply({"ok": True, "closed": closed})
                return
            if op == "close_matching":
                closed_ids = self.server.close_matching_installation(
                    str(req.get("installation") or ""),
                    graceful_timeout=float(req.get("graceful_timeout", 3.0)),
                )
                self._reply({"ok": True, "closed_ids": closed_ids})
                return
            if op == "shutdown":
                errors = self.server.drain_and_close_all_children()
                self._reply({"ok": not errors, "errors": errors, "error": "; ".join(errors) if errors else ""})
                if not errors:
                    self.server.shutdown_event.set()
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if op == "subscribe":
                self._handle_subscribe(req)
                return
            self._reply({"ok": False, "error_code": "unknown_op", "error": f"Unknown broker op: {op!r}"})
        except PermissionError as exc:
            self._reply({"ok": False, "error_code": "stale_writer", "error": str(exc)})
        except FileExistsError as exc:
            self._reply({"ok": False, "error_code": "already_exists", "error": str(exc)})
        except KeyError as exc:
            self._reply({"ok": False, "error_code": "not_found", "error": str(exc)})
        except Exception as exc:
            self._reply({"ok": False, "error_code": "error", "error": f"{type(exc).__name__}: {exc}"})

    def _require_child(self, req: dict[str, Any]) -> ManagedChild:
        child = self.server.get_child(
            process_id=str(req.get("process_id") or ""),
            process_key=str(req.get("process_key") or ""),
        )
        if child is None:
            raise KeyError("Unknown managed process.")
        return child

    def _handle_spawn(self, req: dict[str, Any]) -> None:
        argv = req.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            raise ValueError("spawn requires a non-empty string list argv.")
        cwd = str(req.get("cwd") or "").strip()
        if not cwd or not os.path.isdir(cwd):
            raise ValueError(f"spawn cwd does not exist: {cwd!r}")
        raw_env = req.get("env")
        env: dict[str, str] | None = None
        if raw_env is not None:
            if not isinstance(raw_env, dict):
                raise ValueError("spawn env must be an object or null.")
            env = {str(k): str(v) for k, v in raw_env.items()}
        metadata = req.get("metadata")
        if metadata is None:
            metadata = {}
        elif not isinstance(metadata, dict):
            raise ValueError("spawn metadata must be an object.")
        summary = self.server.spawn(
            process_key=str(req.get("process_key") or ""),
            argv=argv,
            cwd=cwd,
            env=env,
            signature=str(req.get("signature") or ""),
            metadata=metadata,
        )
        self._reply({"ok": True, "process": summary})

    def _handle_subscribe(self, req: dict[str, Any]) -> None:
        child = self.server.get_child(
            process_id=str(req.get("process_id") or ""),
            process_key=str(req.get("process_key") or ""),
        )
        if child is None:
            self._reply({"ok": False, "error_code": "not_found", "error": "Unknown managed process."})
            return
        after_seq = int(req.get("after_seq", 0) or 0)
        writer_gen = req.get("writer_generation")
        self.connection.settimeout(SUBSCRIBER_WRITE_TIMEOUT)
        sub, backlog, gap, snap, eof_event = child.attach_subscriber(
            after_seq, writer_generation=writer_gen, sock=self.connection
        )
        try:
            self._reply({"ok": True, "subscribed": True, "process": snap, "gap": gap})
            for seq, line in backlog:
                if sub is not None and (sub.overflow.is_set() or sub.invalidated.is_set()):
                    msg = "Subscriber superseded by newer writer." if sub.invalidated.is_set() else "Broker subscriber queue overflow."
                    send_frame(self.connection, {"event": "error", "error": msg})
                    return
                send_frame(self.connection, {"event": "stdout", "seq": seq, "line": line})
            if eof_event is not None:
                send_frame(self.connection, eof_event)
                return
            assert sub is not None
            while not self.server.shutdown_event.is_set():
                if sub.invalidated.is_set():
                    send_frame(self.connection, {"event": "error", "error": "Subscriber superseded by newer writer."})
                    return
                if sub.overflow.is_set():
                    send_frame(self.connection, {"event": "error", "error": "Broker subscriber queue overflow."})
                    return
                try:
                    event = sub.events.get(timeout=0.1)
                except queue.Empty:
                    if peer_disconnected(self.connection):
                        return
                    continue
                if sub.invalidated.is_set() or sub.overflow.is_set():
                    msg = "Subscriber superseded by newer writer." if sub.invalidated.is_set() else "Broker subscriber queue overflow."
                    send_frame(self.connection, {"event": "error", "error": msg})
                    return
                send_frame(self.connection, event)
                if event.get("event") in {"eof", "error"}:
                    return
        except OSError:
            return
        finally:
            if sub is not None:
                child.detach_subscriber(sub)

    def _reply(self, payload: dict[str, Any]) -> None:
        try:
            send_frame(self.connection, payload)
        except OSError:
            pass
