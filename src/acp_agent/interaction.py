"""Reverse ACP calls for tool authorization and native ask_user forms."""
from __future__ import annotations

from collections.abc import Callable
import uuid

from src.tool.tool_call_protocol import ToolCallEnvelope
from src.user_interaction_schema import validate_interaction_response


def _field_schema(field: dict) -> dict:
    kind = field["type"]
    prop = {"title": field["label"], "type": "string"}
    if field.get("description"):
        prop["description"] = field["description"]
    if "default" in field:
        prop["default"] = field["default"]
    if kind == "checkbox":
        prop["type"] = "boolean"
    elif kind in ("select", "multiselect"):
        choices = [{"const": item["value"], "title": item["label"]}
                   for item in field["options"] if not item["disabled"]]
        if not choices:
            raise ValueError("No enabled choices for ACP elicitation.")
        if kind == "select":
            prop["oneOf"] = choices
        else:
            prop.update(type="array", items={"anyOf": choices})
    elif kind not in ("text", "textarea"):
        raise ValueError(f"Unsupported ACP elicitation field: {kind}.")
    return prop


class ClientInteraction:
    def __init__(self, session_id: str, capabilities: dict, request: Callable[[str, dict], dict]):
        self.session_id = session_id
        self.request = request
        elicitation = capabilities.get("elicitation")
        self.supports_forms = isinstance(elicitation, dict) and isinstance(elicitation.get("form"), dict)

    def authorize(self, call: ToolCallEnvelope) -> bool:
        result = self.request("session/request_permission", {
            "sessionId": self.session_id,
            "toolCall": {
                "toolCallId": call.call_id, "name": call.name, "title": call.name,
                "rawInput": call.arguments, "status": "pending",
            },
            "options": [
                {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                {"optionId": "reject_once", "kind": "reject_once", "name": "Reject once"},
            ],
        })
        outcome = result.get("outcome")
        if isinstance(outcome, dict):
            if outcome.get("outcome") == "cancelled":
                return False
            if outcome.get("outcome") == "selected" and outcome.get("optionId") in ("allow_once", "reject_once"):
                return outcome["optionId"] == "allow_once"
        raise ValueError("Invalid ACP permission outcome.")

    def interact(self, schema: dict) -> dict:
        if not self.supports_forms:
            raise ValueError("This client does not support ACP forms. Ask the user in your next message.")
        fields = schema["fields"]
        result = self.request("elicitation/create", {
            "sessionId": self.session_id, "mode": "form",
            "message": "\n".join(filter(None, (schema["title"], schema["description"]))),
            "requestedSchema": {
                "type": "object",
                "properties": {f["id"]: _field_schema(f) for f in fields},
                "required": [f["id"] for f in fields if f["required"]],
            },
        })
        action = result.get("action")
        request_id = uuid.uuid4().hex
        if action in ("decline", "cancel"):
            return {"id": request_id, "status": "cancelled" if action == "cancel" else "declined"}
        if action != "accept":
            raise ValueError("Invalid ACP elicitation response.")
        values = result.get("content")
        response = validate_interaction_response(schema, {"values": {} if values is None else values})
        return {"id": request_id, "status": "submitted", "response": response}
