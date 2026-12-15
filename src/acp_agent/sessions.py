"""Durable standalone AgentPark sessions, scoped to the launch project.

Native memory stays beside the replay journal. Only the journal is sent back to
clients. Transient MCP credentials and reverse RPCs never enter the journal.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from shutil import rmtree
from threading import Lock
from uuid import uuid4

from src.cli_commands.common import sanitize_graph_id
from src.file_transaction import atomic_write_text
from src.harness.file_lock import file_lease, HarnessBusyError
from src.memory_root import get_memories_root
from src.node_storage.session_snapshot import copy_history, copy_history_file

from .rpc import RpcError, unknown_session


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _encode(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


@dataclass
class Session:
    sid: str
    cwd: str
    defaults: dict
    state: dict
    updated: str
    directories: tuple[str, ...]
    title: str | None = None

    def info(self) -> dict:
        info = {"sessionId": self.sid, "cwd": self.cwd, "updatedAt": self.updated}
        if self.directories:
            info["additionalDirectories"] = list(self.directories)
        if self.title is not None:
            info["title"] = self.title
        return info

    def update(self) -> dict:
        return {"sessionUpdate": "session_info_update", "title": self.title, "updatedAt": self.updated}


class Sessions:
    def __init__(self, graph_id: str, discovery: bool):
        if not isinstance(graph_id, str) or not graph_id or graph_id != sanitize_graph_id(graph_id):
            raise ValueError("Invalid AgentPark graph ID.")
        self.graph_id = graph_id
        self.root = Path(get_memories_root()) / ".acp" / sha256(graph_id.encode("utf-8")).hexdigest()
        self.discovery = discovery
        self._temporary: dict[str, Session] = {}

    def directory(self, sid: str) -> Path:
        if not re.fullmatch("[a-f0-9]{32}", sid):
            raise unknown_session(sid)
        path = self.root / sid
        if path.resolve().parent != self.root.resolve() or path.is_symlink():
            raise unknown_session(sid)
        return path

    def create(self, cwd: str, defaults: dict, state: dict, directories: tuple[str, ...]) -> Session:
        session = Session(uuid4().hex, cwd, defaults, state, _now(), directories)
        if not self.discovery:
            self.directory(session.sid).mkdir(parents=True)
        self.save(session)
        return session

    def read(self, sid: str) -> Session:
        if self.discovery:
            if sid not in self._temporary:
                raise unknown_session(sid)
            return self._temporary[sid]
        path = self.directory(sid) / "session.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise unknown_session(sid) from exc
        if data.get("deleted"):
            raise unknown_session(sid)
        if data["sessionId"] != sid:
            raise RuntimeError("ACP session identity mismatch.")
        return Session(sid, data["cwd"], data["defaults"], data["state"], data["updatedAt"],
                       tuple(data.get("additionalDirectories", [])), data.get("title"))

    def fork(self, source: Session, directories: tuple[str, ...]) -> Session:
        if self.discovery:
            raise RpcError(-32601, "Discovery does not fork persisted sessions.")
        fork = Session(uuid4().hex, source.cwd, dict(source.defaults), dict(source.state),
                       _now(), directories, source.title)
        existing, destination = self.directory(source.sid), self.directory(fork.sid)
        destination.mkdir()
        try:
            copy_history(existing, destination)
            copy_history_file(existing, destination, Path("updates.jsonl"))
            self.save(fork)
        except BaseException:
            rmtree(destination)
            raise
        return fork

    def save(self, session: Session, *, deleted: bool = False) -> None:
        session.updated = _now()
        if self.discovery:
            if deleted:
                self._temporary.pop(session.sid, None)
            else:
                self._temporary[session.sid] = session
            return
        path = self.directory(session.sid) / "session.json"
        data = {**session.info(), "defaults": session.defaults, "state": session.state, "deleted": deleted}
        atomic_write_text(str(path), _encode(data))

    @contextmanager
    def edit(self, sid: str):
        """Acquire for a short metadata change or for the duration of a turn."""
        if self.discovery:
            yield self.read(sid)
            return
        directory = self.directory(sid)
        if not directory.is_dir():
            raise unknown_session(sid)
        try:
            with file_lease(directory / "session.lock", exclusive=True):
                yield self.read(sid)
        except HarnessBusyError as exc:
            raise RpcError(-32010, "Session is in use by another client.", {"sessionId": sid}) from exc

    def delete(self, sid: str) -> None:
        try:
            with self.edit(sid) as session:
                self.save(session, deleted=True)
        except RpcError as exc:
            if exc.payload["code"] != -32002:
                raise

    def page(self, cwd: str | None, cursor: str | None) -> dict:
        if self.discovery:
            ids = self._temporary.keys()
        else:
            ids = (path.parent.name for path in self.root.glob("*/session.json"))
        items = []
        for sid in ids:
            try:
                session = self.read(sid)
            except RpcError as exc:
                if exc.payload["code"] == -32002:
                    continue
                raise
            if cwd is None or Path(cwd) == Path(session.cwd):
                items.append(session.info())
        items.sort(key=lambda item: (item["updatedAt"], item["sessionId"]), reverse=True)
        if cursor is not None:
            index = next((i for i, item in enumerate(items) if item["sessionId"] == cursor), None)
            if index is None:
                raise ValueError("Invalid session/list cursor.")
            items = items[index + 1:]
        result = {"sessions": items[:100]}
        if len(items) > 100:
            result["nextCursor"] = items[99]["sessionId"]
        return result

    def replay(self, sid: str, send) -> None:
        path = self.directory(sid) / "updates.jsonl"
        if path.exists():
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    send(sid, json.loads(line))


class Journal:
    """Serialize provider and parallel tool callbacks in the same order on disk and on the wire."""
    def __init__(self, stream, publish):
        self.stream = stream
        self.publish = publish
        self.lock = Lock()

    def prompt(self, blocks: list[dict]) -> None:
        message_id = uuid4().hex
        for block in blocks:
            self.stream.write(_encode({"sessionUpdate": "user_message_chunk", "content": block,
                                       "messageId": message_id}))
        self.stream.flush()

    def emit(self, update: dict) -> None:
        with self.lock:
            if update["sessionUpdate"] not in {"notice", "available_commands_update",
                                               "config_option_update", "current_mode_update", "session_info_update"}:
                self.stream.write(_encode(update))
                self.stream.flush()
            self.publish(update)
