from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, StringConstraints, model_serializer, model_validator

CHAT_PROTOCOL = "agentpark-device-chat.v3"
QUOTED_REPLIES = "quoted_replies"
MAX_TARGETS = 16
MAX_FILES = 5
FILE_CHUNK = 256 * 1024
MAX_SAFE_BYTES = 2**53 - 1  # Largest exact byte offset shared by Python, SQLite and browser APIs.
PeerId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ChatId = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{64}|[0-9a-f]{96})$")]
MessageId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
ChatText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
ChatAvatar = Literal["device", "fox", "cat", "owl", "panda", "orbit", "leaf", "wave"]
READ_BATCH = 50


class ChatModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ChatDevice(ChatModel):
    peer_id: PeerId
    name: str = Field(min_length=1, max_length=100)
    online: bool


class ChatDirectory(ChatModel):
    kind: Literal["chat_directory"]
    devices: list[ChatDevice] = Field(max_length=1000)

    @model_validator(mode="after")
    def unique_devices(self):
        if len({device.peer_id for device in self.devices}) != len(self.devices):
            raise ValueError("Duplicate device in chat directory.")
        return self


class ChatProfile(ChatModel):
    avatar: ChatAvatar


class ChatReplyCapability(ChatModel):
    kind: Literal["quoted_replies"]


class ChatReadReceipt(ChatModel):
    scope: PeerId
    room_id: ChatId
    messages: list[MessageId] = Field(min_length=1, max_length=READ_BATCH)


class Room(ChatModel):
    scope: PeerId
    id: ChatId
    members: list[PeerId] = Field(min_length=2, max_length=MAX_TARGETS + 1)
    revision: int = Field(ge=1, le=2147483647)
    admitted_at: dict[PeerId, Annotated[int, Field(ge=1)]] = Field(default_factory=dict, max_length=MAX_TARGETS + 1)
    owner_key: str = Field(default="", max_length=44)
    signature: str = Field(default="", max_length=88)

    @model_validator(mode="after")
    def validate_members(self):
        if self.members != sorted(set(self.members)):
            raise ValueError("Chat members must be distinct and sorted.")
        if self.owner_key and (set(self.admitted_at) != set(self.members) or any(
            revision > self.revision for revision in self.admitted_at.values()
        )):
            raise ValueError("Invalid group member revision intervals.")
        return self


class ChatFile(ChatModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=0, le=MAX_SAFE_BYTES)

    @model_validator(mode="after")
    def filename(self):
        if (not self.name.strip() or self.name in {".", ".."}
                or any(char in "/\\" or ord(char) < 32 or 127 <= ord(char) <= 159 for char in self.name)):
            raise ValueError("An attachment has an invalid filename.")
        return self


class ChatFiles(ChatModel):
    attachments: list[ChatFile] = Field(default_factory=list, max_length=MAX_FILES)

    @model_validator(mode="after")
    def exact_total(self):
        if sum(file.size for file in self.attachments) > MAX_SAFE_BYTES:
            raise ValueError("Attachment byte count exceeds the protocol's exact integer range.")
        return self


class ChatMessageRef(ChatModel):
    sender: PeerId
    id: MessageId


class ChatPacket(ChatFiles):
    room: Room
    id: MessageId
    sender: PeerId
    text: ChatText | None = None
    reply_to: ChatMessageRef | None = None

    @model_validator(mode="after")
    def valid_reply(self):
        if self.reply_to and (not self.is_message or (self.reply_to.sender, self.reply_to.id) == (self.sender, self.id)):
            raise ValueError("A reply must be a message and cannot quote itself.")
        return self

    @model_serializer(mode="wrap")
    def serialize_packet(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        # Keep ordinary messages and their existing deletion digests unchanged.
        if self.reply_to is None:
            data.pop("reply_to", None)
        return data

    @property
    def is_message(self) -> bool:
        return self.text is not None or bool(self.attachments)


class ChatAck(ChatModel):
    id: MessageId
    error: Literal["membership_changed", "room_conflict", "message_conflict", "cancelled"] | None = None


class ChatManifest(ChatFiles):
    attachments: list[ChatFile] = Field(min_length=1, max_length=MAX_FILES)


class ChatTransferBase(ChatModel):
    room: Room
    id: MessageId
    sender: PeerId


class ChatOffer(ChatTransferBase, ChatManifest):
    kind: Literal["offer"] = "offer"


class ChatChunk(ChatTransferBase):
    kind: Literal["chunk"] = "chunk"
    position: int = Field(ge=0, lt=MAX_FILES)
    offset: int = Field(ge=0, le=MAX_SAFE_BYTES)
    data: str = Field(min_length=4, max_length=4 * ((FILE_CHUNK + 2) // 3))


class ChatCancel(ChatTransferBase):
    kind: Literal["cancel"] = "cancel"


class ChatRecall(ChatTransferBase):
    """Erase a sender's message, using its original recipient roster."""


ChatTransfer = Annotated[ChatOffer | ChatChunk | ChatCancel, Field(discriminator="kind")]


class ChatTransferAck(ChatAck):
    offsets: list[Annotated[int, Field(ge=0, le=MAX_SAFE_BYTES)]] = Field(default_factory=list, max_length=MAX_FILES)
    committed: bool = False


class ChatSend(ChatFiles):
    id: MessageId
    text: ChatText | None = None
    reply_to: ChatMessageRef | None = None
    room_revision: int | None = Field(default=None, ge=1, le=2147483647)

    @model_validator(mode="after")
    def nonempty(self):
        if self.text is None and not self.attachments:
            raise ValueError("A chat message needs text or an attachment.")
        return self


class ChatTargets(ChatModel):
    peer_ids: list[PeerId] = Field(min_length=1, max_length=MAX_TARGETS)

    @model_validator(mode="after")
    def unique_targets(self):
        if len(self.peer_ids) != len(set(self.peer_ids)):
            raise ValueError("Chat targets must be distinct.")
        return self


class ChatGroupSettings(ChatTargets):
    revision: int = Field(ge=1, le=2147483647)
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
