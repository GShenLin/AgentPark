"""Track completed visible messages separately from execution completion."""
import uuid
from collections.abc import Callable


class AssistantMessageStream:
    def __init__(self, emit: Callable[[dict], None]):
        self.emit = emit
        self.last_id = ""
        self.last_text = ""

    def commit(
        self,
        text: str,
        *,
        message_id: str = "",
        stream_reset: bool = False,
        parts: list[dict] | None = None,
        role: str = "assistant",
    ) -> str:
        if not isinstance(text, str):
            raise ValueError("Assistant message text must be a string.")
        if role not in {"assistant", "assistant_progress"}:
            raise ValueError(f"Unsupported assistant message role: {role!r}")
        if not text.strip() and not parts:
            return ""
        message_id = message_id or uuid.uuid4().hex
        event: dict = {
            "type": "node_assistant_message_committed",
            "message_id": message_id,
            "text": text,
            "stream_reset": stream_reset,
        }
        if role != "assistant":
            event["role"] = role
        if parts:
            event["parts"] = list(parts)
        self.emit(event)
        if role == "assistant":
            self.last_id, self.last_text = message_id, text
        return message_id

    def final_id(self, text: str) -> str:
        # The terminal result may repeat the most recently completed message.
        # This never creates a boundary from text similarity or punctuation.
        return self.last_id if text == self.last_text else ""
