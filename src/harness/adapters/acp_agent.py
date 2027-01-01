"""Run a registered native ACP target; never route its calls through a provider."""
from dataclasses import replace
import json
from pathlib import Path

from src.agent_groups.agent_tools import build_member_group_context_prompt
from src.mcp.harness_bridge import build_acp_mcp_servers
from src.process_broker import (
    BrokerBufferGapError,
    BrokerConflictError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
    get_workspace_process_broker,
)

from ..acp_broker_attach import (
    commit_versioned_broker_state,
    record_broker_acp_ready,
    retire_desynchronized_broker_process,
    try_attach_broker_acp_session,
)
from ..contracts import AcpStatePersistError
from ..acp_client import AcpClient
from ..acp_mux_session import AcpMuxSessionClient
from ..acp_mux_pool import AcpSharedProcessPool
from ..acp_controls import (
    apply_control_value,
    configure,
    initialize,
    normalize_available_commands,
    supports_steering,
    supports_tool_call_cancel,
    supports_tool_call_cancel_reason,
)
from ..acp_events import AcpEvents
from ..acp_host import AcpClientRpcError, AcpHostCapabilities
from ..acp_permission import NodePermission
from ..acp_protocol import (
    ACP_PROTOCOL_V1,
    extract_mcp_capabilities,
    extract_prompt_capabilities,
    supports_session_load,
    supports_session_resume,
)
from ..acp_question import NodeQuestion
from ..acp_remote_host import RemoteAcpHostCapabilities, build_remote_acp_directive, inspect_remote_acp_workspace
from ..acp_session_state import AcpSessionState, load_session_meta, normalize_pending_tools
from ..acp_sessions import BRANCH_SELECTIONS_FILENAME, load_acp_branch_selections
from ..acp_targets import TARGETS
from ..acp_turn import run_acp_turn
from ..install_manager import command_argv, install_root, runtime_installations
from ..registry import AGENTPARK_ACP, UNMANAGED_INSTALLATIONS, descriptor
from .cli_session import string_field, write_json
from .resident import ResidentCliAdapter

_DEFAULT_ACP_CLIENT = AcpClient


class Adapter(ResidentCliAdapter):
    harness_id = 'acp_agent'
    uses_provider_gateway = False

    def launch_config(self, request, context):
        target_id, selections = request.acp_config
        target = TARGETS[target_id]
        if context.values['_leased_installation'] != target.installation:
            raise ValueError('ACP target changed during launch; retry the operation.')
        args = target.launch_args(request.approval_mode, graph_id=request.graph_id)
        return [*command_argv(target.installation), *args], (target_id, selections)

    def __init__(self):
        super().__init__()
        self.host = None
        self.session_state = None
        self.protocol_version = ACP_PROTOCOL_V1
        self.prompt_capabilities = {}
        self.steering_supported = False
        self.tool_call_cancel_supported = False
        self.tool_call_cancel_reason_supported = False
        self.state_dir = None
        self.remote_directive = ''
        self._known_tool_calls: dict[str, dict] = {}
        self._known_resumed_tools: dict[str, dict] = {}
        self._state_dirty: bool = False

    def open(self, request, argv, env, options, events):
        self._known_tool_calls = {}
        self._known_resumed_tools = {}
        self._state_dirty = False
        target_id, selections = options
        TARGETS[target_id].configure_env(env)
        self.state_dir = request.state_dir
        startup_updates: list[tuple[str, dict]] = []
        parser = AcpEvents(
            events,
            artifacts_dir=request.state_dir / 'artifacts',
            on_state_update=lambda kind, update: startup_updates.append((kind, update)),
        )
        if getattr(request, 'remote_enabled', False):
            inspection = inspect_remote_acp_workspace(
                request.remote_worker_id,
                request.remote_working_path,
                cancel_source=request.cancel_source,
            )
            self.remote_directive = build_remote_acp_directive(request.remote_working_path, inspection)
            self.host = RemoteAcpHostCapabilities(
                request.remote_worker_id,
                request.remote_working_path,
                cancel_source=request.cancel_source,
                remote_platform=inspection.platform if inspection is not None else '',
            )
        else:
            self.remote_directive = ''
            self.host = AcpHostCapabilities(request.cwd, cancel_source=request.cancel_source)

        client_capabilities = self.host.capabilities()
        if target_id == AGENTPARK_ACP.id:
            if self.remote_directive:
                # The built-in editor tools resolve paths against the local
                # placeholder. The remote_workspace MCP server owns remote I/O.
                client_capabilities = {}
            client_capabilities['elicitation'] = {'form': {}}

        pending_ctx = self._pending_context
        detach_source = pending_ctx.values.get("detach_event") if pending_ctx is not None else None
        node_directory = str(Path(pending_ctx.node_directory).resolve()) if pending_ctx is not None else str(request.state_dir.resolve())
        use_mux = (
            TARGETS[target_id].multiplex_sessions
            and AcpClient is _DEFAULT_ACP_CLIENT
            and bool(argv)
        )
        if use_mux:
            shared = AcpSharedProcessPool.instance().acquire(
                target_id=target_id,
                argv=argv,
                cwd=request.cwd,
                env=env,
                client_capabilities=client_capabilities,
                cancel_source=request.cancel_source,
            )
            ctx_vals = pending_ctx.values if pending_ctx is not None else {}
            display_node_id = (
                ctx_vals.get("node_instance_id")
                or ctx_vals.get("node_id")
                or (Path(pending_ctx.node_directory).name if pending_ctx is not None else "")
                or getattr(request, 'node_instance_id', '')
            )
            display_graph_id = ctx_vals.get("graph_id") or getattr(request, 'graph_id', 'default')
            self.client = client = AcpMuxSessionClient(
                shared,
                node_directory=node_directory,
                graph_id=display_graph_id,
                node_id=display_node_id,
                session_id=getattr(request, 'session_id', 'default'),
                on_update=parser.handle,
                on_client_request=self.host.handle_request,
                on_close=self.host.close,
                cancel_source=request.cancel_source,
                detach_source=detach_source,
            )
            capabilities = dict(shared.capabilities)
            self.protocol_version = int(getattr(shared, "protocol_version", ACP_PROTOCOL_V1) or ACP_PROTOCOL_V1)
            parser.protocol_version = self.protocol_version
            self.steering_supported = shared.steering_supported
            self.tool_call_cancel_supported = bool(getattr(shared, "tool_call_cancel_supported", self.protocol_version >= 2))
            self.tool_call_cancel_reason_supported = bool(getattr(shared, "tool_call_cancel_reason_supported", False))
            self.prompt_capabilities = dict(shared.prompt_capabilities)
        else:
            broker = get_workspace_process_broker()
            process_key = f"acp_agent:{request.state_dir.resolve()}"
            sig_hash = self.broker_signature_hash(self._pending_signature) if self._pending_signature is not None else ""
            if broker is not None:
                existing = broker.inspect(process_key=process_key)
                recovered_from_gap = False
                if existing is not None:
                    try:
                        if try_attach_broker_acp_session(
                            self, broker, existing, target_id=target_id, selections=selections,
                            sig_hash=sig_hash, request=request, events=events,
                            startup_updates=startup_updates, detach_source=detach_source,
                        ):
                            self._state_dirty = False
                            return
                    except BrokerBufferGapError as exc:
                        retire_desynchronized_broker_process(
                            self,
                            broker,
                            process_id=str(existing["process_id"]),
                            reason=exc,
                        )
                        startup_updates.clear()
                        recovered_from_gap = True
                if existing is not None and not recovered_from_gap:
                    proc_id = str(existing["process_id"])
                    observed_gen = int(existing.get("writer_generation") or 1)
                    pending_claim = getattr(self, "pending_claim", None)
                    has_pending_claim = (
                        isinstance(pending_claim, tuple)
                        and len(pending_claim) == 3
                        and str(pending_claim[0]) == proc_id
                    )
                    is_owned = self.owned_broker_process_id == proc_id and self.owned_broker_generation is not None
                    if is_owned or has_pending_claim:
                        expected_own_gen = int(pending_claim[1]) if has_pending_claim else int(self.owned_broker_generation)
                        if observed_gen != expected_own_gen:
                            self.superseded_process_id = proc_id
                            self.pending_claim = None
                            raise BrokerStaleWriterError(
                                f"Writer ownership of Broker process {proc_id} advanced from "
                                f"{expected_own_gen} to {observed_gen}."
                            )
                        target_gen = expected_own_gen
                        existing_meta = existing.get("metadata") or {}
                        if existing_meta.get("acp_ready") is False:
                            # Our own process failed before publishing acp_ready=True (e.g. transient initial disk error).
                            closed = broker.close_process(
                                process_id=proc_id,
                                writer_generation=target_gen,
                                force_admin=False,
                            )
                        else:
                            closed = broker.close_process(
                                process_id=proc_id,
                                writer_generation=target_gen,
                                force_admin=True,
                                require_idle=True,
                                require_unattached=True,
                            )
                    else:
                        closed = broker.close_process(
                            process_id=proc_id,
                            writer_generation=observed_gen,
                            force_admin=True,
                            require_idle=True,
                            require_unattached=True,
                        )
                    if not closed and existing.get("alive"):
                        raise BrokerConflictError(
                            f"Refusing to replace live Broker ACP process {proc_id} "
                            "while it is busy or owned by another control plane."
                        )
                    if closed and (is_owned or has_pending_claim):
                        self.owned_broker_process_id = ""
                        self.owned_broker_generation = None
                        self.pending_claim = None
                primary_install = TARGETS[target_id].installation
                installations = list(runtime_installations(primary_install))
                lock_paths = [
                    str(install_root(item).parent / f"{item}.lock")
                    for item in installations
                    if descriptor(item).installation not in UNMANAGED_INSTALLATIONS
                ]
                broker_node_dir = str(Path(pending_ctx.node_directory).resolve()) if pending_ctx is not None else ""
                self.client = client = AcpClient.open_broker(
                    broker,
                    process_key=process_key,
                    argv=argv,
                    cwd=request.cwd,
                    env=env,
                    signature=sig_hash,
                    metadata={
                        "harness_id": "acp_agent",
                        "installation": primary_install,
                        "acp_target_id": target_id,
                        "installations": installations,
                        "installation_lock_paths": lock_paths,
                        "state_dir": str(request.state_dir.resolve()),
                        "node_directory": broker_node_dir,
                        "graph_id": request.graph_id,
                        "node_id": request.node_instance_id,
                        "session_id": request.session_id,
                        "acp_ready": False,
                    },
                    cancel_source=request.cancel_source,
                    detach_source=detach_source,
                    on_update=parser.handle,
                    on_client_request=self.host.handle_request,
                    on_close=self.host.close,
                )
                self.owned_broker_process_id = client.broker_process_id
                self.owned_broker_generation = client.writer_generation
            else:
                self.client = client = AcpClient(
                    argv, cwd=request.cwd, env=env,
                    cancel_source=request.cancel_source, on_update=parser.handle,
                    on_client_request=self.host.handle_request, on_close=self.host.close,
                )
            init_info = initialize(client, client_capabilities=client_capabilities)
            self.protocol_version = int(init_info.get('protocolVersion') or ACP_PROTOCOL_V1)
            client.protocol_version = self.protocol_version
            parser.protocol_version = self.protocol_version
            capabilities = dict(init_info.get('agentCapabilities') or {})
            self.steering_supported = supports_steering(init_info)
            self.tool_call_cancel_supported = supports_tool_call_cancel(init_info)
            self.tool_call_cancel_reason_supported = supports_tool_call_cancel_reason(init_info)
            client.tool_call_cancel_supported = self.tool_call_cancel_supported
            client.tool_call_cancel_reason_supported = self.tool_call_cancel_reason_supported
            self.prompt_capabilities = extract_prompt_capabilities(self.protocol_version, capabilities)
        state = request.state_dir / 'session.json'
        mcp_caps = extract_mcp_capabilities(self.protocol_version, capabilities)
        mcp_servers = build_acp_mcp_servers(
            request,
            mcp_capabilities=mcp_caps,
            protocol_version=self.protocol_version,
        )
        params = {'cwd': request.cwd, 'mcpServers': mcp_servers}
        if state.exists():
            record = json.loads(state.read_text(encoding='utf-8'))
        else:
            record = None
        restored_session = record is not None and record['cwd'] == request.cwd
        saved_meta = load_session_meta(request.state_dir) if restored_session else {}
        if target_id == AGENTPARK_ACP.id:
            group_directive = build_member_group_context_prompt(
                request.group_graph_dir,
                request.group_id,
                request.node_instance_id,
                session_id=getattr(request, 'session_id', 'default'),
                active_dispatch_id=getattr(request, 'active_group_dispatch_id', ''),
                access_role=request.access_role,
            )
            instruction = '\n\n'.join(filter(None, (self.remote_directive, group_directive, request.instruction)))
            if instruction:
                params['systemPrompt'] = {'mode': 'append', 'content': [{'type': 'text', 'text': instruction}]}
            # A resumed session may have been edited by another client or
            # selected from history. Only replace it for an explicit config
            # edit (including clearing all selections) or on creation.
            if saved_meta and not isinstance(saved_meta.get('node_selections'), dict):
                raise ValueError('Missing AgentPark ACP node selections in session metadata.')
            changed = bool(saved_meta) and saved_meta['node_selections'] != selections
            if not restored_session or changed:
                seed_meta = {} if restored_session else load_acp_branch_selections(request.state_dir)
                seed_selections = (
                    dict(seed_meta['selections'])
                    if isinstance(seed_meta.get('selections'), dict) and seed_meta.get('node_selections') == selections
                    else selections
                )
                params['_meta'] = {'agentpark': {'selections': seed_selections}}
                effective_selections = seed_selections
            else:
                effective_selections = {}
        else:
            # Preserve per-session control overrides while node defaults are unchanged;
            # apply the current node config whenever the session is new, its node config
            # changed, or persisted metadata predates node_selections tracking.
            meta_for_selections = saved_meta if restored_session else load_acp_branch_selections(request.state_dir)
            saved_node_selections = meta_for_selections.get('node_selections')
            if isinstance(saved_node_selections, dict) and saved_node_selections == selections:
                saved_selections = meta_for_selections.get('selections')
                effective_selections = dict(saved_selections) if isinstance(saved_selections, dict) else dict(selections)
            else:
                effective_selections = dict(selections)
        if restored_session:
            sid = string_field(record, 'session_id')
            if supports_session_resume(self.protocol_version, capabilities):
                method = 'session/resume'
            elif supports_session_load(self.protocol_version, capabilities):
                method = 'session/load'
                # load replays persisted turns; do not project them as new chat output,
                # while still capturing control/command state updates.
                client.on_update = lambda p: self._replay_state_only(sid, p, startup_updates)
            else:
                raise RuntimeError(
                    'ACP target cannot restore this closed session (no session/resume or session/load); '
                    'create a new session to continue.'
                )
            parser.bind(sid)
            if use_mux:
                client.bind_session(sid)
            response = client.request(method, {**params, 'sessionId': sid})
        else:
            response = client.request('session/new', params)
            sid = string_field(response, 'sessionId')
            parser.bind(sid)
            if use_mux:
                client.bind_session(sid)
        if use_mux:
            client.drain_updates(timeout=0.0)
        fields = configure(client, sid, response, effective_selections, protocol_version=self.protocol_version)
        if use_mux:
            client.drain_updates(timeout=0.0)
        response_commands = (
            normalize_available_commands(response.get('availableCommands'))
            if isinstance(response.get('availableCommands'), list)
            else list(saved_meta.get('commands') or [])
        )
        self.session_id = sid
        self.session_state = AcpSessionState(
            target_id=target_id,
            session_id=sid,
            protocol_version=self.protocol_version,
            capabilities=dict(capabilities),
            steering_supported=self.steering_supported,
            controls=fields,
            commands=response_commands,
            session_info=dict(saved_meta.get('session_info') or {}),
            selections=dict(effective_selections),
            node_selections=dict(selections),
            pending_tools=normalize_pending_tools(saved_meta.get('pending_tools')) if restored_session else {},
        )
        for kind, update in startup_updates:
            self.session_state.apply_update(kind, update)
        # Setters may emit state changes before the first prompt. After opening,
        # route them to live state instead of the temporary startup buffer.
        if target_id == AGENTPARK_ACP.id:
            parser.on_state_update = self._handle_state_update
            client.on_update = parser.handle
        if getattr(client, "is_broker_backed", False):
            record_broker_acp_ready(
                client,
                session_id=sid,
                target_id=target_id,
                capabilities=capabilities,
                steering_supported=self.steering_supported,
                tool_call_cancel_supported=self.tool_call_cancel_supported,
                tool_call_cancel_reason_supported=self.tool_call_cancel_reason_supported,
                prompt_capabilities=self.prompt_capabilities,
                protocol_version=self.protocol_version,
                session_state=self.session_state,
                state_dir=request.state_dir,
                on_after_commit=lambda: write_json(state, {'session_id': sid, 'cwd': request.cwd}),
            )
            self._state_dirty = False
            (request.state_dir / BRANCH_SELECTIONS_FILENAME).unlink(missing_ok=True)
        else:
            write_json(state, {'session_id': sid, 'cwd': request.cwd})
            self.session_state.save(request.state_dir)
            (request.state_dir / BRANCH_SELECTIONS_FILENAME).unlink(missing_ok=True)

    @staticmethod
    def _replay_state_only(sid: str, params: dict, updates: list[tuple[str, dict]]) -> None:
        if not isinstance(params, dict) or params.get('sessionId') != sid:
            return
        update = params.get('update')
        if not isinstance(update, dict):
            return
        kind = update.get('sessionUpdate')
        if kind in AcpEvents.STATE_UPDATES:
            updates.append((kind, update))

    def _handle_state_update(self, kind: str, update: dict) -> None:
        if self.session_state is not None and self.session_state.apply_update(kind, update):
            self._state_dirty = True
            if self.state_dir is not None and not getattr(self.client, "is_broker_backed", False):
                try:
                    self.session_state.save(self.state_dir)
                except OSError as exc:
                    raise AcpStatePersistError(f"Failed saving ACP session metadata: {exc}") from exc

    def _handle_pending_tools_update(self, pending_tools: dict) -> None:
        if self.session_state is not None and self.session_state.set_pending_tools(pending_tools):
            self._state_dirty = True
            if self.state_dir is not None and not getattr(self.client, "is_broker_backed", False):
                try:
                    self.session_state.save(self.state_dir)
                except OSError as exc:
                    raise AcpStatePersistError(f"Failed saving ACP pending tools: {exc}") from exc

    def _commit_broker_state(self) -> None:
        commit_versioned_broker_state(self.client, self.session_state, self.state_dir)
        self._state_dirty = False

    def _checkpoint_broker_state(self) -> None:
        if self.client is None or not getattr(self.client, "is_broker_backed", False):
            return
        if self._state_dirty or int(getattr(self.client, "broker_state_version", 0) or 0) == 0:
            self._commit_broker_state()
            return
        self.client.commit_broker_progress()

    def _check_broker_transport(self) -> None:
        if self.client is None or not getattr(self.client, "is_broker_backed", False):
            return
        if getattr(self.client, "broker_superseded", False):
            raise BrokerStaleWriterError("Broker writer ownership superseded during interaction wait.")
        if getattr(self.client, "broker_stream_lost", False):
            raise BrokerStreamDisconnectedError("Broker stdout subscription disconnected during interaction wait.")

    def set_control(self, config_id: str, value: object) -> dict:
        if self.client is None or not self.client.is_alive() or self.session_state is None:
            raise RuntimeError('ACP session process is not active.')
        fields_by_id = {item['id']: dict(item) for item in self.session_state.controls}
        updated = apply_control_value(
            self.client,
            self.session_id,
            fields_by_id,
            config_id,
            value,
            protocol_version=self.protocol_version,
        )
        self.session_state.apply_control_result(list(updated.values()), config_id, value)
        self._state_dirty = True
        self._commit_broker_state()
        return self.session_state.to_dict()

    def turn(self, text, request, events):
        if self.host is not None:
            self.host.cancel_source = request.cancel_source
        effective_request = request
        group_directive = build_member_group_context_prompt(
            getattr(request, 'group_graph_dir', ''),
            getattr(request, 'group_id', ''),
            getattr(request, 'node_instance_id', ''),
            session_id=getattr(request, 'session_id', 'default'),
            active_dispatch_id=getattr(request, 'active_group_dispatch_id', ''),
            access_role=getattr(request, 'access_role', 'developer'),
        )
        combined = '\n\n'.join(filter(None, (self.remote_directive, group_directive, request.instruction)))
        if combined != request.instruction:
            effective_request = replace(request, instruction=combined)
        detach_source = getattr(self.client, "detach_source", None)
        permission = NodePermission(
            effective_request,
            events,
            self.client.is_alive,
            detach_source=detach_source,
            check_transport=self._check_broker_transport,
        )
        if effective_request.approval_mode == 'yolo':
            permission = lambda call, interrupted, _offered=None: None if interrupted() else 'allow_once'
        question = NodeQuestion(
            effective_request,
            events,
            self.client.is_alive,
            detach_source=detach_source,
            check_transport=self._check_broker_transport,
        )
        if self.session_state is not None and self.session_state.target_id == AGENTPARK_ACP.id:
            # The native agent already received these as session instructions.
            # Keep them out of user history and leave slash commands intact.
            effective_request = replace(effective_request, instruction="")

            def handle_request(method, params):
                if params.get('sessionId') != self.session_id:
                    raise AcpClientRpcError(-32002, 'Request outside the active AgentPark session.')
                if method != 'elicitation/create':
                    return self.host.handle_request(method, params)
                try:
                    return question.elicit(params, lambda: self.host.on_poll is not None and self.host.on_poll())
                except ValueError as exc:
                    raise AcpClientRpcError(-32602, str(exc)) from exc
            self.client.on_client_request = handle_request
        result = run_acp_turn(
            self.client,
            self.session_id,
            text,
            effective_request,
            events,
            on_permission=permission,
            on_question=question,
            pending_tools=self.session_state.pending_tools if self.session_state is not None else None,
            on_pending_tools_update=self._handle_pending_tools_update,
            prompt_capabilities=self.prompt_capabilities,
            artifacts_dir=request.state_dir / 'artifacts',
            on_state_update=self._handle_state_update,
            host=self.host,
            steering_supported=self.steering_supported,
            tool_call_cancel_supported=self.tool_call_cancel_supported,
            tool_call_cancel_reason_supported=self.tool_call_cancel_reason_supported,
            target_id=self.session_state.target_id if self.session_state is not None else None,
            tool_calls=self._known_tool_calls,
            resumed_tools=self._known_resumed_tools,
            on_commit_broker_state=self._commit_broker_state,
            on_checkpoint_broker_state=self._checkpoint_broker_state,
            protocol_version=self.protocol_version,
            config_path=getattr(request, 'config_path', ''),
        )
        return result
