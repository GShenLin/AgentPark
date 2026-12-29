import multiprocessing
import threading
import uuid

from .agent_domain import AgentDomain
from .access_api import AccessApiDomain
from .catalog_events import (
    get_catalog_event_bus,
    get_catalog_revisions,
    publish_model_list_changed,
    publish_plugins_changed,
    publish_skills_changed,
)
from .core_graph_api import GraphApiDomain
from .core_graph_runtime import GraphRuntimeDomain
from .core_node_ops import NodeOpsDomain
from .core_system_api import SystemApiDomain
from .graph_event_stream import GraphEventStreamStore
from .group_delivery import GroupDeliveryService
from .group_task_runtime import GroupTaskRuntime
from .cron_service import CronService
from .mobile_api import MobileApiDomain
from .node_cancellation import NodeCancellationRegistry
from .node_live_event_publisher import NodeLiveEventPublisher
from .node_live_output import NodeLiveOutputStore
from .node_voice import NodeVoiceApi
from .node_window_api import NodeWindowApi
from .tool_call_cancellation import ToolCallCancellationRegistry
from src.node_storage.node_config_service import RUNTIME_STATE_FIELDS
from .profile_api import ProfileApi
from .public_gateway_api import PublicGatewayApiDomain
from .provider_auth_api import ProviderAuthApiDomain
from .remote_api import RemoteApiDomain
from .peer_api import PeerApiDomain
from .remote_workspace_api import RemoteWorkspaceApiDomain
from .restart_recovery import RestartRecoveryCoordinator
from .settings_api import SettingsApiDomain
from .skills_api import SkillsApi
from .harness_api import HarnessApiDomain
from .acp_session_api import AcpSessionApiDomain
from .doubao_speech_management import DoubaoSpeechManagementDomain
from .user_interaction_api import UserInteractionApiDomain
from .undo_api import UndoApiDomain
from .turn_checkpoint_api import TurnCheckpointApi
from .workspace_bootstrap import WorkspaceBootstrapDomain
from src.channels.service import ChannelService
from src.conversation_import.resume import ImportedSessionResumeApi
from src.mcp.status_snapshot import McpStatusApi
from src.provider_limits.provider_limit_jobs import ProviderLimitJobStore
from src.runtime_events import RuntimeEventDomain
from nodes.codex_node.runtime.session_manager import CodexSessionManager
from pathlib import Path
from src.knowledge.service import KnowledgeService
from src.workspace_settings import get_workspace_root


class BackendCore:
    def __init__(self, tool_names: list[str] | None = None) -> None:
        self.tool_names = tool_names
        self.runtime_owner_id = uuid.uuid4().hex
        self.node_runs = {}
        self.mp_ctx = multiprocessing.get_context("spawn")
        self.default_graph_id = "default"
        self.graph_runners: dict[str, dict] = {}
        self.graph_runners_lock = threading.Lock()
        self.timer_scheduler_thread: threading.Thread | None = None
        self.timer_scheduler_stop: threading.Event | None = None
        self.timer_scheduler_lock = threading.Lock()
        self.timer_trigger_last_fired: dict[str, str] = {}
        self.node_cancellations = NodeCancellationRegistry()
        self.tool_call_cancellations = ToolCallCancellationRegistry()
        self.graph_events = GraphEventStreamStore()
        self.node_live_event_publisher = NodeLiveEventPublisher(self.graph_events)
        self.node_live_outputs = NodeLiveOutputStore(on_change=self.node_live_event_publisher.publish)
        self.session_live_outputs = NodeLiveOutputStore()
        self.provider_limit_jobs = ProviderLimitJobStore()
        self.reserved_node_fields = {
            "node_id",
            "type_id",
            "name",
            "DisplayName",
            "graph_id",
            "private",
            "ui",
            "schema",
            "input_num",
            "output_num",
            *RUNTIME_STATE_FIELDS,
        }

        self.graph_runtime = GraphRuntimeDomain(self)
        self.restart_recovery = RestartRecoveryCoordinator(self)
        self.access_api = AccessApiDomain()
        self.channel_service = ChannelService(self)
        self.agent_domain = AgentDomain(self, self.graph_runtime)
        self.node_ops = NodeOpsDomain(self, self.graph_runtime)
        self.node_voice = NodeVoiceApi(self)
        self.node_windows = NodeWindowApi(self)
        self.group_delivery = GroupDeliveryService(self)
        self.group_tasks = GroupTaskRuntime(self)
        self.cron_service = CronService(self)
        self.graph_api = GraphApiDomain(self, self.graph_runtime)
        self.profile_api = ProfileApi(self)
        self.node_sync_service = None
        self.provider_auth_api = ProviderAuthApiDomain(self)
        self.mobile_api = MobileApiDomain(self, self.graph_runtime)
        self.remote_api = RemoteApiDomain(self)
        self.peer_api = PeerApiDomain(self)
        self.public_gateway_api = PublicGatewayApiDomain(peer_service=lambda: self.peer_api.started_service)
        self.remote_workspace_api = RemoteWorkspaceApiDomain(self.peer_api)
        self.settings_api = SettingsApiDomain(self)
        self.skills_api = SkillsApi()
        self.harness_api = HarnessApiDomain(self)
        self.acp_session_api = AcpSessionApiDomain(self)
        self.knowledge_service = KnowledgeService(Path(get_workspace_root()))
        self.doubao_speech_management = DoubaoSpeechManagementDomain(self)
        self.user_interaction_api = UserInteractionApiDomain(self)
        self.undo_api = UndoApiDomain(self, self.graph_runtime)
        self.turn_checkpoint_api = TurnCheckpointApi(self)
        self.mcp_status_api = McpStatusApi(self)
        self.imported_session_resume_api = ImportedSessionResumeApi(self)
        self.workspace_bootstrap = WorkspaceBootstrapDomain(self)
        self.runtime_events = RuntimeEventDomain(self)
        self.system_api = SystemApiDomain(self, self.agent_domain)
        self._catalog_stream_unsub = get_catalog_event_bus().attach_graph_event_stream(
            self.graph_events, graph_id=self.default_graph_id,
        )
        codex_manager = CodexSessionManager.instance()
        subscribe_catalog = getattr(codex_manager, "subscribe_catalog_updates", None)
        self._codex_catalog_unsub = (
            subscribe_catalog(self._on_codex_catalog_update)
            if callable(subscribe_catalog)
            else None
        )

    @staticmethod
    def _on_codex_catalog_update(method: str, payload: dict) -> None:
        normalized = str(method or "").strip().lower()
        inner = payload.get("params") if isinstance(payload.get("params"), dict) else payload
        provider_id = str(
            payload.get("modelProvider")
            or payload.get("model_provider")
            or inner.get("modelProvider")
            or inner.get("model_provider")
            or ""
        ).strip() or None
        if normalized == "model/list/changed":
            publish_model_list_changed(provider_id=provider_id, reason="codex_app_server", payload=payload)
        elif normalized == "skills/changed":
            publish_skills_changed(provider_id=provider_id, reason="codex_app_server", payload=payload)
        elif normalized.startswith("plugin/"):
            plugin_payload = {**payload, "harness_id": payload.get("harness_id") or "codex"}
            publish_plugins_changed(provider_id=provider_id, reason=normalized, payload=plugin_payload)

    def get_catalog_revisions(self) -> dict:
        return {"revisions": get_catalog_revisions()}

    def close_catalog_subscriptions(self) -> None:
        for attr in ("_codex_catalog_unsub", "_catalog_stream_unsub"):
            unsub = getattr(self, attr, None)
            if callable(unsub):
                setattr(self, attr, None)
                unsub()

__all__ = ["BackendCore"]
