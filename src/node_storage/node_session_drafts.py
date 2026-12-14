"""Versioned composer snapshots shared by the WebUI and runtime dispatch."""
from collections.abc import Callable
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from .node_session_store import read_session, session_directory
from .runtime_state_memory_store import runtime_state_memory_store
from .state_store import NodeDeletingError


DRAFT_FILENAME = "composer-draft.json"


class DraftAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    uri: str = Field(min_length=1)
    name: str
    kind: Literal["image", "video", "audio", "doc", "file", "url"]
    mime: str
    source: Literal["node-session"]


class ComposerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str
    attachments: list[DraftAttachment]
    skills: list[str]

    def message(self) -> dict:
        parts = []
        if self.text.strip():
            parts.append({"type": "text", "text": self.text.strip()})
        parts.extend({"type": "resource", "resource": file.model_dump()} for file in self.attachments)
        if self.skills:
            parts.append({"type": "meta", "meta": {"requested_skills": self.skills}})
        return {"role": "user", "parts": parts}


class DraftSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str | None
    draft: ComposerDraft


class DraftConflict(ValueError):
    pass


def empty_draft() -> ComposerDraft:
    return ComposerDraft(text="", attachments=[], skills=[])


class SessionDraftStore:
    def __init__(self, config_path: str, session_id: str):
        self.config_path = config_path
        self.session_id = session_id
        self.path = session_directory(config_path, session_id) / DRAFT_FILENAME

    def read(self, *, active: bool = True) -> DraftSnapshot:
        read_session(self.config_path, self.session_id, active=active)
        return self._read()

    def _read(self) -> DraftSnapshot:
        try:
            return DraftSnapshot.model_validate_json(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return DraftSnapshot(revision=None, draft=empty_draft())

    def _write(self, draft: ComposerDraft) -> DraftSnapshot:
        snapshot = DraftSnapshot(revision=uuid4().hex, draft=draft)
        atomic_write_text(str(self.path), snapshot.model_dump_json(), encoding="utf-8")
        return snapshot

    def _current(self, revision: str | None) -> DraftSnapshot:
        snapshot = self.read()
        if snapshot.revision != revision:
            raise DraftConflict("Session draft changed; reload before saving or sending.")
        return snapshot

    def save(self, update: DraftSnapshot) -> DraftSnapshot:
        def commit():
            result = None

            def save_active(state):
                nonlocal result
                if state.get("_delete_requested"):
                    raise NodeDeletingError("node is being deleted")
                current = self._current(update.revision)
                result = current if current.draft == update.draft else self._write(update.draft)

            runtime_state_memory_store.update(self.config_path, save_active)
            assert result is not None
            return result

        return run_with_interprocess_lock(str(self.path) + ".lock", commit)

    def send(self, revision: str, admit: Callable[[dict], dict], *, require_text: bool = False) -> tuple[dict, str | None]:
        def submit():
            draft = self._current(revision).draft
            if not draft.text.strip() and (require_text or not draft.attachments):
                raise DraftConflict("Session draft has no content to send.")
            result = admit(draft.message())
            return result, self._write(empty_draft()).revision

        return run_with_interprocess_lock(str(self.path) + ".lock", submit)


def publish_draft_change(core, graph_id: str, node_id: str, session_id: str, revision: str | None) -> None:
    core.graph_events.publish(graph_id, {
        "event": "node_session_draft_changed", "node_instance_id": node_id,
        "session_id": session_id, "draft_revision": revision,
    })
