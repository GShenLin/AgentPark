"""Admission, streaming and completion of one foreground ACP prompt."""
from __future__ import annotations

from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import partial
import json
from pathlib import Path
from threading import Lock, Thread

from src.file_transaction import atomic_write_text
from src.provider_models import DiscoveredModel, use_discovered_model
from src.runtime_cancellation import CancellationRequested, CancellationSignal

from .rpc import Connection, RequestId
from .sessions import Journal, Session
from .turn import run_turn


COMMANDS = [
    {"name": "help", "description": "Show AgentPark session commands."},
    {"name": "status", "description": "Show the model, mode and working directory."},
]


@contextmanager
def prompt_journal(directory: Path, connection: Connection, sid: str, blocks: list[dict]):
    with (directory / "updates.jsonl").open("a", encoding="utf-8") as stream:
        journal = Journal(stream, partial(connection.update, sid))
        journal.prompt(blocks)
        yield journal


def local_command(session: Session, blocks: list[dict]) -> str | None:
    """Session commands work before a user has selected a provider."""
    if len(blocks) != 1 or blocks[0]["type"] != "text":
        return None
    command = blocks[0]["text"].strip()
    if command == "/help":
        return "\n".join(f"/{c['name']} — {c['description']}" for c in COMMANDS)
    if command == "/status":
        return "\n".join(("AgentPark Agent", f"Model: {session.state['model']}",
                          f"Mode: {session.state['mode']}", f"cwd: {session.cwd}",
                          *(f"Root: {root}" for root in session.directories)))
    return None


@dataclass(frozen=True)
class Attachment:
    servers: list[dict]
    directories: tuple[str, ...]
    instructions: str
    override: bool


@dataclass
class Prompt:
    rid: RequestId
    session: Session
    attachment: Attachment
    directory: Path
    config: dict
    blocks: list[dict]
    connection: Connection
    capabilities: dict
    lease: ExitStack
    discovered_model: DiscoveredModel | None = None
    cancel: CancellationSignal = field(default_factory=CancellationSignal)
    closing: list[RequestId] = field(default_factory=list)
    thread: Thread = field(init=False)
    _lock: Lock = field(default_factory=Lock)
    _pending: list[tuple[RequestId, list[dict]]] = field(default_factory=list)
    _tool_cancels: dict[str, CancellationSignal] = field(default_factory=dict)

    def begin_tool_call_cancellation(self, call_id: str) -> CancellationSignal:
        clean = str(call_id or "").strip()
        if not clean:
            raise ValueError("tool call cancellation requires call_id")
        signal = CancellationSignal()
        with self._lock:
            if clean in self._tool_cancels:
                raise RuntimeError(f"tool call is already active: {clean}")
            self._tool_cancels[clean] = signal
        return signal

    def end_tool_call_cancellation(self, call_id: str, signal: CancellationSignal) -> None:
        clean = str(call_id or "").strip()
        if not clean:
            return
        with self._lock:
            if self._tool_cancels.get(clean) is signal:
                self._tool_cancels.pop(clean, None)

    def cancel_tool_call(self, call_id: str, *, reason: str = "") -> bool:
        clean = str(call_id or "").strip()
        if not clean:
            return False
        with self._lock:
            if self.cancel.is_set():
                return False
            signal = self._tool_cancels.get(clean)
        if signal is None:
            return False
        signal.set(reason=str(reason or "").strip())
        return True

    def steer(self, rid: RequestId, prompt: list[dict]) -> None:
        with self._lock:
            self._pending.append((rid, prompt))

    def _consume(self) -> list[list[dict]]:
        with self._lock:
            if self.cancel.is_set():
                return []
            pending, self._pending = self._pending, []
        for rid, _ in pending:
            self.connection.reply(rid, {"outcome": "injected"})
        return [blocks for _, blocks in pending]

    def finish(self, result: dict | None, error: Exception | None) -> None:
        self.lease.close()
        for rid, _ in self._pending:
            self.connection.reply(rid, {"outcome": "promptRequired"})
        if error is not None:
            self.connection.fail(self.rid, error)
        else:
            self.connection.reply(self.rid, result)
        for rid in self.closing:
            self.connection.reply(rid, {})

    def execute(self) -> dict:
        if self.cancel.is_set():
            return {"stopReason": "cancelled"}
        if self.attachment.override:
            # The Responses runtime uses instruction for its top-level
            # instructions field. An empty value would restore model defaults.
            self.config["instruction"] = self.attachment.instructions
            self.config.pop("system_prompt", None)
        elif self.attachment.instructions:
            original = self.config.get("system_prompt", "")
            self.config["system_prompt"] = "\n\n".join(filter(None, [original, self.attachment.instructions]))
        atomic_write_text(str(self.directory / "config.json"), json.dumps(self.config, ensure_ascii=False))
        sid = self.session.sid
        with (prompt_journal(self.directory, self.connection, sid, self.blocks) as journal,
              use_discovered_model(self.discovered_model)):
            try:
                return run_turn(
                    directory=self.directory, graph_id=self.config["graph_id"], node_id=self.config["node_id"],
                    session_id=sid, cwd=self.session.cwd, prompt=self.blocks,
                    mcp_servers=self.attachment.servers, emit=journal.emit,
                    additional_directories=self.attachment.directories,
                    request=partial(self.connection.request, self.cancel), cancelled=self.cancel,
                    client_capabilities=self.capabilities, consume_steering=self._consume,
                    cleanup=self.connection.cleanup,
                    begin_tool_call_cancellation=self.begin_tool_call_cancellation,
                    end_tool_call_cancellation=self.end_tool_call_cancellation,
                )
            except (CancelledError, CancellationRequested):
                return {"stopReason": "cancelled"}
