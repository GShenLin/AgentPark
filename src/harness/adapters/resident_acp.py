"""Tool state for dedicated CLI adapters with one ACP session per resident child."""
from __future__ import annotations

from src.harness.acp_protocol import ACP_PROTOCOL_V1
from src.harness.acp_session_state import AcpSessionState
from src.harness.acp_turn import run_acp_turn
from .resident import ResidentCliAdapter


class ResidentAcpAdapter(ResidentCliAdapter):
    def __init__(self):
        super().__init__()
        self.protocol_version = ACP_PROTOCOL_V1

    @property
    def session_id(self) -> str:
        return self._acp_session.session_id

    @session_id.setter
    def session_id(self, session_id: str) -> None:
        # Native conversation IDs can survive a process replacement. Live terminals
        # belong to the child that opened them, so start fresh on each open.
        self._acp_session = AcpSessionState(
            self.harness_id, session_id, protocol_version=self.protocol_version,
        )

    def turn(self, text, request, events):
        return run_acp_turn(
            self.client,
            self.session_id,
            text,
            request,
            events,
            pending_tools=self._acp_session.pending_tools,
            on_pending_tools_update=self._acp_session.set_pending_tools,
            protocol_version=self.protocol_version,
            config_path=getattr(request, "config_path", ""),
        )
