"""Hot-reattach and metadata persistence helpers for Process Broker-backed ACP sessions."""
from __future__ import annotations

import json
import sys
from typing import Any
import uuid

from src.process_broker import (
    BrokerCommitUncertainError,
    BrokerConflictError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
)
from .acp_client import AcpClient
from .acp_events import AcpEvents
from .acp_session_state import AcpSessionState, SESSION_META_FILENAME, normalize_pending_tools
from .acp_state_journal import (
    load_committed_broker_state_snapshot,
    prune_obsolete_state_snapshots,
    stage_immutable_state_snapshot,
)
from .adapters.cli_session import write_json
from .contracts import AcpStatePersistError
from .registry import AGENTPARK_ACP


def commit_versioned_broker_state(
    client,
    session_state: AcpSessionState | None,
    state_dir,
    *,
    metadata_patch: dict[str, Any] | None = None,
    on_after_commit=None,
) -> None:
    """Two-phase immutable snapshot commit: stage immutable file -> save session_meta.json -> atomic Broker commit -> prune."""
    if session_state is None or state_dir is None:
        if client is not None and getattr(client, "is_broker_backed", False):
            client.commit_broker_progress(metadata_patch=metadata_patch)
        if callable(on_after_commit):
            on_after_commit()
        return
    if client is None or not getattr(client, "is_broker_backed", False):
        try:
            session_state.save(state_dir)
            if callable(on_after_commit):
                on_after_commit()
        except OSError as exc:
            raise AcpStatePersistError(f"Failed saving ACP session metadata in {state_dir}: {exc}") from exc
        return
    if getattr(client, "broker_superseded", False):
        raise BrokerStaleWriterError("Refusing to commit state after Broker writer ownership was superseded.")
    if getattr(client, "broker_stream_lost", False):
        raise BrokerStreamDisconnectedError(
            "Refusing to commit state after Broker stdout subscription disconnected."
        )
    committed_ver = int(getattr(client, "broker_state_version", 0) or 0)
    next_ver = committed_ver + 1
    writer_gen = int(client.writer_generation or 1)
    state_dict = session_state.persisted_dict()
    snap_id = stage_immutable_state_snapshot(
        state_dir,
        process_id=client.broker_process_id,
        writer_generation=writer_gen,
        state_version=next_ver,
        state_dict=state_dict,
    )
    try:
        session_state.save(state_dir)
    except OSError as exc:
        raise AcpStatePersistError(f"Failed saving ACP session metadata in {state_dir}: {exc}") from exc
    summary = client.commit_broker_progress(
        state_version=next_ver,
        state_snapshot_id=snap_id,
        metadata_patch=metadata_patch,
    )
    raw_ver = summary.get("state_version") if isinstance(summary, dict) else None
    raw_snap = summary.get("state_snapshot_id") if isinstance(summary, dict) else None
    if (
        not isinstance(summary, dict)
        or type(raw_ver) is not int
        or raw_ver != next_ver
        or not isinstance(raw_snap, str)
        or raw_snap != snap_id
    ):
        raise BrokerCommitUncertainError(
            f"Broker commit did not return verified snapshot confirmation "
            f"(expected version={next_ver}, snapshot_id={snap_id!r}, got version={raw_ver!r}, snapshot_id={raw_snap!r})."
        )
    if callable(on_after_commit):
        try:
            on_after_commit()
        except OSError as exc:
            raise AcpStatePersistError(f"Failed post-commit persistence in {state_dir}: {exc}") from exc
    prune_obsolete_state_snapshots(
        state_dir,
        process_id=client.broker_process_id,
        committed_generation=writer_gen,
        committed_version=next_ver,
    )


def _check_compatibility(
    snapshot: dict[str, Any],
    *,
    target_id: str,
    sig_hash: str,
    request,
) -> tuple[bool, dict[str, Any], dict[str, Any]]:
    """Return (compatible, broker_meta, saved_meta).

    Returns False ONLY on positive proof of incompatibility (dead, config changed, unready, or
    cleanly switched session identity). Raises RuntimeError on corrupt/uncertain persisted state
    so a healthy live Broker process tree is never blindly destroyed.
    """
    if not snapshot.get("alive"):
        return False, {}, {}
    if sig_hash and snapshot.get("signature") != sig_hash:
        return False, {}, {}
    meta = snapshot.get("metadata")
    if not isinstance(meta, dict) or meta.get("acp_ready") is not True:
        return False, {}, {}
    if meta.get("acp_target_id") != target_id:
        return False, {}, {}
    sid = meta.get("acp_session_id")
    if not isinstance(sid, str) or not sid.strip():
        return False, {}, {}

    state_file = request.state_dir / "session.json"
    if not state_file.is_file():
        # Allow completing initial promotion ONLY when Broker committed initial state_version == 1
        # and the immutable v1 snapshot on disk proves exact (sid, target_id, cwd) ownership.
        if (
            int(snapshot.get("state_version") or 0) == 1
            and str(snapshot.get("cwd") or "") == request.cwd
            and str(snapshot.get("state_snapshot_id") or "")
        ):
            v1_meta = load_committed_broker_state_snapshot(
                request.state_dir,
                process_id=str(snapshot.get("process_id") or ""),
                state_version=1,
                state_snapshot_id=str(snapshot.get("state_snapshot_id") or ""),
            )
            if (
                isinstance(v1_meta, dict)
                and v1_meta.get("session_id") == sid
                and v1_meta.get("target_id") == target_id
            ):
                try:
                    write_json(state_file, {"session_id": sid, "cwd": request.cwd})
                except OSError as exc:
                    raise AcpStatePersistError(f"Failed promoting {state_file}: {exc}") from exc
                return True, meta, v1_meta
        raise RuntimeError(
            f"Cannot verify live Broker ACP session {sid!r}: missing {state_file}; preserving live process."
        )
    try:
        record = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cannot verify live Broker ACP session {sid!r}: failed reading {state_file}: {exc}"
        ) from exc
    if not isinstance(record, dict) or not isinstance(record.get("session_id"), str) or not isinstance(record.get("cwd"), str):
        raise RuntimeError(f"Cannot verify live Broker ACP session {sid!r}: malformed {state_file}.")
    if record["session_id"] != sid or record["cwd"] != request.cwd:
        return False, {}, {}

    meta_file = request.state_dir / SESSION_META_FILENAME
    if not meta_file.is_file():
        raise RuntimeError(
            f"Cannot verify live Broker ACP session {sid!r}: missing {meta_file}; preserving live process."
        )
    try:
        saved_meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cannot verify live Broker ACP session {sid!r}: failed reading {meta_file}: {exc}"
        ) from exc
    if not isinstance(saved_meta, dict) or not saved_meta:
        raise RuntimeError(f"Cannot verify live Broker ACP session {sid!r}: empty or malformed {meta_file}.")
    meta_sid = saved_meta.get("session_id")
    meta_target = saved_meta.get("target_id")
    if not isinstance(meta_sid, str) or not meta_sid.strip() or not isinstance(meta_target, str) or not meta_target.strip():
        raise RuntimeError(f"Cannot verify live Broker ACP session {sid!r}: {meta_file} missing identity fields.")
    if meta_sid != sid or meta_target != target_id:
        return False, {}, {}
    return True, meta, saved_meta


def try_attach_broker_acp_session(
    adapter,
    broker,
    existing: dict[str, Any],
    *,
    target_id: str,
    selections: dict[str, Any],
    sig_hash: str,
    request,
    events,
    startup_updates: list[tuple[str, dict]],
    detach_source=None,
) -> bool:
    """Atomically claim writer ownership and attach to a compatible live Broker session."""
    proc_id = str(existing["process_id"])
    observed_gen = int(existing["writer_generation"])
    owned_id = str(getattr(adapter, "owned_broker_process_id", "") or "")
    owned_gen = getattr(adapter, "owned_broker_generation", None)
    pending_claim = getattr(adapter, "pending_claim", None)
    has_pending_claim = (
        isinstance(pending_claim, tuple)
        and len(pending_claim) == 3
        and str(pending_claim[0]) == proc_id
    )
    is_owned_reconnect = owned_id == proc_id and owned_gen is not None
    if is_owned_reconnect and observed_gen != int(owned_gen) and not has_pending_claim:
        adapter.superseded_process_id = proc_id
        raise BrokerStaleWriterError(
            f"Writer ownership of Broker process {proc_id} advanced from {owned_gen} to {observed_gen}."
        )

    pre_ok, _, _ = _check_compatibility(existing, target_id=target_id, sig_hash=sig_hash, request=request)
    if not pre_ok:
        return False

    if has_pending_claim:
        # Retry MUST reuse the exact immutable (process_id, expected_generation, claim_id) triple;
        # never re-read observed_gen as expected_gen (prevents stealing from a newer third-party owner).
        _, expected_gen, claim_id = pending_claim
        expected_gen = int(expected_gen)
        claim_id = str(claim_id)
    else:
        expected_gen = int(owned_gen) if is_owned_reconnect else observed_gen
        claim_id = uuid.uuid4().hex
        adapter.pending_claim = (proc_id, expected_gen, claim_id)

    # Atomically claim exclusive writer generation conditioned on expected_gen (and idempotent claim_id),
    # reading ALL protocol state exclusively from the locked claim_writer snapshot.
    try:
        claimed = broker.claim_writer(process_id=proc_id, expected_generation=expected_gen, claim_id=claim_id)
    except BrokerStaleWriterError:
        adapter.pending_claim = None
        adapter.superseded_process_id = proc_id
        raise
    adapter.pending_claim = None
    adapter.owned_broker_process_id = proc_id
    adapter.owned_broker_generation = int(claimed["writer_generation"])

    try:
        compatible, meta, saved_meta = _check_compatibility(
            claimed, target_id=target_id, sig_hash=sig_hash, request=request
        )
        if not compatible:
            return False

        broker_state_ver = int(claimed.get("state_version") or 0)
        broker_snap_id = str(claimed.get("state_snapshot_id") or "")
        journal_meta = load_committed_broker_state_snapshot(
            request.state_dir,
            process_id=proc_id,
            state_version=broker_state_ver,
            state_snapshot_id=broker_snap_id,
        )
        if isinstance(journal_meta, dict):
            saved_meta = journal_meta

        sid = str(meta["acp_session_id"])
        writer_generation = int(claimed["writer_generation"])
        raw_inflight = claimed.get("rpc_inflight")
        inflight_map = dict(raw_inflight) if isinstance(raw_inflight, dict) else {}
        max_inflight_id = max((int(k) for k in inflight_map), default=0)
        initial_sequence = max(int(claimed.get("rpc_sequence") or 0), max_inflight_id)
        after_seq = int(claimed.get("rpc_acked_seq") or 0)

        protocol_version = int(meta.get("acp_protocol_version") or saved_meta.get("protocol_version") or 1)
        capabilities = dict(meta.get("acp_capabilities") or {})
        adapter.protocol_version = protocol_version
        adapter.steering_supported = bool(meta.get("acp_steering_supported", False))
        adapter.tool_call_cancel_supported = bool(meta.get("acp_tool_call_cancel_supported", protocol_version >= 2))
        adapter.tool_call_cancel_reason_supported = bool(meta.get("acp_tool_call_cancel_reason_supported", False))
        adapter.prompt_capabilities = dict(meta.get("acp_prompt_capabilities") or {})
        adapter.session_id = sid
        saved_selections = saved_meta.get("selections")
        effective_selections = dict(saved_selections) if isinstance(saved_selections, dict) else dict(selections)
        saved_node_selections = saved_meta.get("node_selections")
        effective_node_selections = (
            dict(saved_node_selections) if isinstance(saved_node_selections, dict) else dict(selections)
        )
        adapter.session_state = AcpSessionState(
            target_id=target_id,
            session_id=sid,
            protocol_version=protocol_version,
            capabilities=capabilities,
            steering_supported=adapter.steering_supported,
            controls=[dict(item) for item in (saved_meta.get("controls") or []) if isinstance(item, dict)],
            commands=list(saved_meta.get("commands") or []),
            session_info=dict(saved_meta.get("session_info") or {}),
            selections=effective_selections,
            node_selections=effective_node_selections,
            pending_tools=normalize_pending_tools(saved_meta.get("pending_tools")),
        )

        parser = AcpEvents(
            events,
            artifacts_dir=request.state_dir / "artifacts",
            on_state_update=lambda kind, update: startup_updates.append((kind, update)),
            pending_tools=adapter.session_state.pending_tools,
            tool_calls=adapter._known_tool_calls,
            resumed_tools=adapter._known_resumed_tools,
            protocol_version=protocol_version,
        )
        parser.bind(sid)

        client = AcpClient.attach_broker(
            broker,
            process_id=str(claimed["process_id"]),
            after_seq=after_seq,
            initial_sequence=initial_sequence,
            claim_writer=False,
            writer_generation=writer_generation,
            cancel_source=request.cancel_source,
            detach_source=detach_source,
            on_update=parser.handle,
            on_client_request=adapter.host.handle_request,
            on_close=adapter.host.close,
        )
        client.protocol_version = protocol_version
        client.tool_call_cancel_supported = adapter.tool_call_cancel_supported
        client.tool_call_cancel_reason_supported = adapter.tool_call_cancel_reason_supported
    except BrokerStaleWriterError:
        adapter.superseded_process_id = proc_id
        raise
    client.broker_state_version = broker_state_ver
    adapter.client = client
    adapter.owned_broker_process_id = proc_id
    adapter.owned_broker_generation = writer_generation
    try:
        if inflight_map:
            client.settle_inflight_requests(sid, inflight_map)
        client.drain_updates(timeout=0.05)
        if not client.is_alive():
            raise RuntimeError("Attached ACP broker process exited during reattach verification.")
        state_changed = False
        for kind, update in startup_updates:
            if adapter.session_state.apply_update(kind, update):
                state_changed = True
        if adapter.session_state.set_pending_tools(parser.all_active_tools()):
            state_changed = True
        if target_id == AGENTPARK_ACP.id:
            parser.on_state_update = adapter._handle_state_update
            client.on_update = parser.handle
        if state_changed or client._pending_commit_ids or client.applied_seq > after_seq or broker_state_ver == 0:
            commit_versioned_broker_state(client, adapter.session_state, request.state_dir)
        else:
            client.commit_broker_progress()
        return True
    except BaseException:
        # Preserve the alive Broker process and do not commit unpersisted RPCs/cursor.
        client.detach(ack_cursor=False)
        adapter.client = None
        raise


def retire_desynchronized_broker_process(
    adapter,
    broker,
    *,
    process_id: str,
    reason: Exception,
) -> None:
    """Retire an exclusively claimed Broker child whose stdout ring buffer has an irrecoverable gap.

    Uses writer_generation fencing (force_admin=False) so a superseded control plane can never
    terminate a process claimed by another control plane.
    """
    own_gen = getattr(adapter, "owned_broker_generation", None)
    if getattr(adapter, "owned_broker_process_id", "") != process_id or own_gen is None:
        raise reason
    try:
        closed = broker.close_process(
            process_id=process_id,
            writer_generation=int(own_gen),
            force_admin=False,
        )
    except BrokerStaleWriterError:
        adapter.superseded_process_id = process_id
        adapter.pending_claim = None
        raise
    if not closed:
        refreshed = broker.inspect(process_id=process_id)
        if refreshed is not None and (refreshed.get("alive") or refreshed.get("close_failed")):
            raise BrokerConflictError(
                f"Failed to retire desynchronized Broker ACP process {process_id} after buffer gap: {reason}"
            ) from reason
    adapter.owned_broker_process_id = ""
    adapter.owned_broker_generation = None
    adapter.pending_claim = None
    adapter.session_state = None
    adapter.session_id = None
    print(
        f"[acp-agent] retired desynchronized broker process {process_id} after stdout buffer gap "
        f"({reason}); restarting session.",
        file=sys.stderr,
    )


def record_broker_acp_ready(
    client,
    *,
    session_id: str,
    target_id: str,
    capabilities: dict[str, Any],
    steering_supported: bool,
    prompt_capabilities: dict[str, Any],
    protocol_version: int = 1,
    tool_call_cancel_supported: bool | None = None,
    tool_call_cancel_reason_supported: bool = False,
    session_state: AcpSessionState | None = None,
    state_dir=None,
    on_after_commit=None,
) -> None:
    if not getattr(client, "is_broker_backed", False):
        return
    resolved_version = int(protocol_version or 1)
    resolved_cancel = (
        bool(tool_call_cancel_supported)
        if tool_call_cancel_supported is not None
        else resolved_version >= 2
    )
    # Stage initial immutable snapshot + session_meta.json FIRST, atomically publish acp_ready=True,
    # then promote session.json via on_after_commit (avoiding orphan session.json on pre-commit crash).
    commit_versioned_broker_state(
        client,
        session_state,
        state_dir,
        metadata_patch={
            "acp_ready": True,
            "acp_session_id": session_id,
            "acp_target_id": target_id,
            "acp_protocol_version": resolved_version,
            "acp_capabilities": dict(capabilities),
            "acp_steering_supported": bool(steering_supported),
            "acp_tool_call_cancel_supported": resolved_cancel,
            "acp_tool_call_cancel_reason_supported": bool(tool_call_cancel_reason_supported),
            "acp_prompt_capabilities": dict(prompt_capabilities),
        },
        on_after_commit=on_after_commit,
    )
