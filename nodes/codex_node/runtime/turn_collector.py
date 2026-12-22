"""Collect one native root turn and its automatic subagent continuations."""
from __future__ import annotations

from src.runtime_cancellation import CancellationRequested


class CodexTurnCollector:
    def __init__(self, thread_id: str, turn_id: str, error_type):
        self.thread_id = thread_id
        self.root_turn = turn_id
        self.turns = {turn_id}
        self.active_turn: str | None = turn_id
        self.children: set[str] = set()
        self.pending_report = False
        self.text = ""
        self._completed_message_ids: set[str] = set()
        self.error_type = error_type

    def accepts(self, event: dict) -> bool:
        params = event.get("params", {})
        thread_id = params.get("threadId")
        turn = params.get("turn", {})
        turn_id = params.get("turnId") or turn.get("id")
        if thread_id and thread_id != self.thread_id:
            return False
        if event.get("method") == "turn/started" and turn.get("rootTurnId") == self.root_turn:
            self.turns.add(turn["id"])
            self.active_turn = turn["id"]
            self.text = ""
        return not turn_id or turn_id in self.turns

    def handle(self, event: dict, *, interrupted: bool) -> str | None:
        method, params = event.get("method"), event.get("params", {})
        if method == "item/agentMessage/delta":
            item_id = str(params.get("itemId") or "").strip()
            if item_id and item_id in self._completed_message_ids:
                return None
            self.text += str(params.get("delta") or "")
        elif method == "rawResponseItem/completed" and params.get("item", {}).get("type") == "agent_message":
            self.pending_report = False  # The native conversation has consumed its mailbox entry.
        elif method == "item/completed":
            item = params.get("item", {})
            if item.get("type") == "agentMessage":
                item_id = str(item.get("id") or "").strip()
                if item_id:
                    self._completed_message_ids.add(item_id)
                self.text = str(item.get("text") or self.text)
            elif item.get("type") == "subAgentActivity":
                child = item.get("agentThreadId")
                if not isinstance(child, str) or not child:
                    raise self.error_type("Codex subagent activity requires an agentThreadId.")
                if item.get("kind") == "started":
                    self.children.add(child)
                elif item.get("kind") == "completed":
                    if child in self.children:
                        self.children.remove(child)
                        self.pending_report = True
                elif item.get("kind") not in {"interacted", "interrupted"}:
                    raise self.error_type("Unsupported Codex subagent activity: " + str(item.get("kind")))
        elif method == "turn/completed":
            turn = params.get("turn", {})
            status = turn.get("status")
            self.active_turn = None
            if status == "failed":
                raise self.error_type(f"Codex turn failed: {turn.get('error')}")
            if interrupted or status == "interrupted":
                raise CancellationRequested("Codex turn cancelled.")
            if status != "completed":
                raise self.error_type(f"Codex turn completed with unsupported status: {status or '<empty>'}")
            if not self.children and not self.pending_report:
                return self.text
        return None

    def resume_ready(self, client) -> None:
        if self.active_turn is not None or self.children or not self.pending_report:
            return
        result = client.request("turn/start", {"threadId": self.thread_id, "input": [],
            "rootTurnId": self.root_turn, "parentTurnId": self.root_turn,
            "turnTrigger": "subagent_completion"}, timeout=30.0)
        turn = result.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
            raise self.error_type("Codex did not accept the background continuation.")
        self.active_turn = turn["id"]
        self.turns.add(turn["id"])
        self.text = ""
        self.pending_report = False

    def start_user_turn(self, client, text: str) -> None:
        result = client.request("turn/start", {"threadId": self.thread_id,
            "input": [{"type": "text", "text": text}], "rootTurnId": self.root_turn,
            "parentTurnId": self.root_turn}, timeout=30.0)
        turn = result.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
            raise self.error_type("Codex did not accept additional user input.")
        self.active_turn = turn["id"]
        self.turns.add(turn["id"])
        self.text = ""
        self.pending_report = False

    def interrupt(self, client) -> None:
        # A parent can be idle while its children work. Interrupt the exact live
        # native turns rather than sending an interrupt to the settled parent.
        targets = []
        if self.active_turn:
            targets.append((self.thread_id, self.active_turn))
        for child_id in self.children:
            child = client.read_thread(child_id)
            for turn in child["turns"]:
                if turn["status"] == "inProgress":
                    targets.append((child_id, turn["id"]))
        for thread_id, turn_id in targets:
            client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=10.0)
