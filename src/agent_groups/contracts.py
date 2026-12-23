from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from src.knowledge_contracts import KnowledgeIds
from .review_contracts import (
    DEFAULT_MAX_REWORK_ROUNDS,
    DiffRange,
    HARD_MAX_REWORK_ROUNDS,
    ReviewFinding,
    ReviewVerdict,
)

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^/\\\x00-\x1f]+$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32000)]
TaskStatus = Literal["todo", "in_progress", "blocked", "done"]
DispatchStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
GroupKind = Literal["board", "chat"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class PatchContract(Contract):
    """Omitted patch fields preserve values; only explicitly listed fields clear with null."""
    nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="after")
    def reject_invalid_null(self):
        for key in self.model_fields_set - self.nullable_fields:
            if getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null; omit it to preserve its value")
        return self

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        for name, field in schema.get("properties", {}).items():
            if name in cls.nullable_fields:
                continue
            if "anyOf" in field:
                alternatives = [part for part in field["anyOf"] if part.get("type") != "null"]
                if len(alternatives) == 1:
                    field.pop("anyOf")
                    field.update(alternatives[0])
                else:
                    field["anyOf"] = alternatives
            if field.get("default", ...) is None:
                field.pop("default")
        return schema


class GroupBounds(Contract):
    x: float
    y: float
    width: float = Field(gt=0)
    height: float = Field(gt=0)


class GroupMember(Contract):
    node_id: Identifier
    role: str = Field(default="", max_length=2000)


class GroupTask(Contract):
    id: Identifier
    title: Title
    description: str = Field(default="", max_length=32000)
    status: TaskStatus = "todo"
    owner_id: Identifier | None = None
    dependencies: list[Identifier] = Field(default_factory=list)
    evidence: str = Field(default="", max_length=32000)
    revision: int = Field(default=1, ge=1)
    created_at: str
    updated_at: str


class AgentGroup(Contract):
    id: Identifier
    name: Title
    kind: GroupKind = "board"
    objective: str = Field(default="", max_length=32000)
    knowledge_ids: KnowledgeIds = Field(default_factory=list)
    bounds: GroupBounds | None = None
    members: list[GroupMember] = Field(default_factory=list)
    leader_id: Identifier | None = None
    tasks: list[GroupTask] = Field(default_factory=list)
    revision: int = Field(default=1, ge=1)
    dissolved: bool = False
    private: bool = False
    created_at: str
    updated_at: str

    @model_validator(mode="after")
    def validate_bounds(self):
        if self.kind == "chat" and self.bounds is not None:
            raise ValueError("group chats cannot have bounds")
        return self


class GroupParticipants(Contract):
    name: Title
    members: list[GroupMember] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_members(self):
        ids = [member.node_id for member in self.members]
        if len(ids) != len(set(ids)):
            raise ValueError("group members must be unique")
        return self


class CreateGroup(GroupParticipants):
    bounds: GroupBounds | None = None
    leader_id: Identifier | None = None
    objective: str = Field(default="", max_length=32000)
    knowledge_ids: KnowledgeIds = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_leader(self):
        if self.leader_id is not None and self.leader_id not in {m.node_id for m in self.members}:
            raise ValueError("leader_id must be a member of the group")
        return self


class AssignGroupMember(Contract):
    member_id: Identifier
    target_id: Identifier
    group_name: Title | None = None

    @model_validator(mode="after")
    def reject_self_target(self):
        if self.member_id == self.target_id:
            raise ValueError("cannot assign a node under itself")
        return self


class GroupHelpRequest(Contract):
    id: Identifier
    message: Text
    artifacts: list[str] = Field(default_factory=list, max_length=50)
    pause_for_reply: bool = True
    created_at: str
    member_session_id: str = Field(default="", max_length=160)
    callback_session_id: str = Field(default="", max_length=160)
    leader_reply: str = Field(default="", max_length=32000)
    reply_session_id: str = Field(default="", max_length=160)
    replied_at: str | None = None


class GroupTaskReportRecord(Contract):
    status: Literal["completed", "failed"]
    summary: Text
    artifacts: list[str] = Field(default_factory=list, max_length=100)
    reported_by_tool: bool = True
    created_at: str
    callback_session_id: str = Field(default="", max_length=160)


class GroupTaskDispatch(Contract):
    id: Identifier
    group_id: Identifier
    leader_node_id: Identifier
    leader_session_id: str = Field(default="default", min_length=1, max_length=160)
    origin_leader_message_id: str = Field(default="", max_length=160)
    origin_context_excerpt: str = Field(default="", max_length=16000)
    parent_dispatch_id: str = Field(default="", max_length=160)
    last_callback_session_id: str = Field(default="", max_length=160)
    member_node_id: Identifier
    member_session_id: str = Field(default="", max_length=160)
    title: Title
    prompt: Text
    status: DispatchStatus = "queued"
    waiting_for_leader: bool = False
    help_requests: list[GroupHelpRequest] = Field(default_factory=list, max_length=50)
    report_history: list[GroupTaskReportRecord] = Field(default_factory=list, max_length=50)
    result_summary: str = Field(default="", max_length=32000)
    artifacts: list[str] = Field(default_factory=list, max_length=100)
    rework_round: int = Field(default=0, ge=0, le=HARD_MAX_REWORK_ROUNDS)
    max_rework_rounds: int = Field(default=DEFAULT_MAX_REWORK_ROUNDS, ge=0, le=HARD_MAX_REWORK_ROUNDS)
    rework_exhausted: bool = False
    diff_range: DiffRange | None = None
    review_verdict: ReviewVerdict | None = None
    error: str = Field(default="", max_length=8000)
    reported_by_tool: bool = False
    feedback_delivered: bool = False
    feedback_error: str = Field(default="", max_length=8000)
    access_role: Literal["developer", "nondeveloper"] = "developer"
    created_at: str
    started_at: str | None = None
    updated_at: str
    completed_at: str | None = None


class CreateGroupChat(GroupParticipants):
    members: list[GroupMember] = Field(min_length=2)


class CreateTask(Contract):
    title: Title
    description: str = Field(default="", max_length=32000)
    owner_id: Identifier | None = None
    dependencies: list[Identifier] = Field(default_factory=list)


class UpdateTask(PatchContract):
    nullable_fields = frozenset({"owner_id"})
    expected_revision: int = Field(ge=1)
    title: Title | None = None
    description: str | None = Field(default=None, max_length=32000)
    status: TaskStatus | None = None
    owner_id: Identifier | None = None
    dependencies: list[Identifier] | None = None
    evidence: str | None = Field(default=None, max_length=32000)

class MessageAttachment(Contract):
    uri: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8192)]
    name: str = Field(default="", max_length=1024)
    kind: Literal["image", "video", "audio", "doc", "file", "url"]
    mime: str = Field(default="", max_length=255)
    source: str = Field(default="", max_length=160)


class MessageContent(Contract):
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32000)] = ""
    attachments: list[MessageAttachment] = Field(default_factory=list, max_length=100)
    request_id: Identifier

    @model_validator(mode="after")
    def require_content(self):
        if not self.text and not self.attachments:
            raise ValueError("a message requires text or attachments")
        return self


class PublishMessage(MessageContent):
    recipient_id: Identifier | None = None
    recipient_ids: list[Identifier] | None = None
    intent: Literal["action", "update"] = "action"
    broadcast_reason: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def validate_routing(self):
        if self.recipient_ids is not None:
            if not self.recipient_ids:
                raise ValueError("recipient_ids must not be empty")
            if len(self.recipient_ids) != len(set(self.recipient_ids)):
                raise ValueError("recipient_ids must be unique")
            if self.recipient_id is not None:
                raise ValueError("specify either recipient_id or recipient_ids, not both")
        has_recipient = self.recipient_id is not None or self.recipient_ids is not None
        if self.intent == "update" and (has_recipient or self.broadcast_reason):
            raise ValueError("shared updates have no recipient or broadcast reason")
        if has_recipient and self.broadcast_reason:
            raise ValueError("direct messages have no broadcast reason")
        return self


class DirectMessage(MessageContent):
    recipient_id: Identifier


class BroadcastMessage(MessageContent):
    broadcast_reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class UpdateGroup(PatchContract):
    expected_revision: int = Field(ge=1)
    name: Title | None = None
    objective: str | None = Field(default=None, max_length=32000)
    bounds: GroupBounds | None = None
    knowledge_ids: KnowledgeIds | None = None

class MoveMember(Contract):
    target_group_id: Identifier | None
    expected_source: Identifier | None
    role: str = Field(default="", max_length=2000)
    dissolve_if_singleton: bool = False


class UpdateMemberRole(Contract):
    expected_role: str = Field(max_length=2000)
    role: str = Field(max_length=2000)


class UpdateLeader(Contract):
    expected_leader_id: Identifier | None
    leader_id: Identifier


class UpdatePlan(Contract):
    expected_name: Title
    expected_objective: str = Field(max_length=32000)
    name: Title
    objective: str = Field(max_length=32000)


class GroupError(ValueError):
    """A rejected command, never an implicit state reset."""


class GroupNotFound(GroupError):
    pass


class GroupConflict(GroupError):
    pass


class GroupPermissionError(GroupError):
    pass
