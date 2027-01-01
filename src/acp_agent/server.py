"""ACP v1 session lifecycle and control plane. Prompt workers never read stdin."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock, Thread
from typing import BinaryIO
from uuid import uuid4

from .auth import TERMINAL_AUTH_METHOD_ID, auth_required_error, terminal_auth_method
from .configuration import Configuration, NoChatProvidersError, native_defaults
from .execution import Attachment, COMMANDS, Prompt, local_command, prompt_journal
from .rpc import Connection, RequestId, RpcError, required_text, unknown_session
from .sessions import Sessions
from .turn import validate_mcp_servers, validate_prompt


def _directory(value: object, field: str, *, existing: bool = True) -> str:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f"ACP {field} must be an absolute path.")
    if existing and not Path(value).is_dir():
        raise ValueError(f"ACP {field} must refer to an existing directory.")
    return str(Path(value).resolve())


def _attachment(method: str, params: dict) -> Attachment:
    servers = params.get("mcpServers", [] if method in {"session/resume", "session/fork"} else None)
    validate_mcp_servers(servers)
    roots = params.get("additionalDirectories", [])
    if not isinstance(roots, list):
        raise ValueError("ACP additionalDirectories must be an array of absolute paths.")
    directories = tuple(_directory(root, "additionalDirectories entry") for root in roots)
    if method == "session/fork" and params.get("cursorId") is not None:
        raise ValueError("Only full conversation forks are supported.")
    system = params.get("systemPrompt")
    if system is None:
        return Attachment(servers, directories, "", False)
    if not isinstance(system, dict) or system.get("mode") not in ("append", "override"):
        raise ValueError("Expected systemPrompt mode append or override.")
    blocks = system.get("content")
    if not isinstance(blocks, list) or not blocks or not all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in blocks
    ):
        raise ValueError("systemPrompt.content must contain text blocks.")
    instructions = "\n".join(b["text"] for b in blocks)
    override = system["mode"] == "override"
    if override and not instructions.strip():
        raise ValueError("Overriding native Agent instructions requires nonempty text.")
    return Attachment(servers, directories, instructions, override)


class AgentServer:
    def __init__(self, output: BinaryIO, *, graph_id: str, discovery: bool = False):
        self.connection = Connection(output)
        self.sessions = Sessions(graph_id, discovery)
        self.active: dict[str, Attachment] = {}
        self.running: dict[str, Prompt] = {}
        self.client: dict | None = None
        self._guard = Lock()

    def serve(self, stream: BinaryIO) -> None:
        try:
            self.connection.read(stream, self.dispatch)
        finally:
            self.connection.disconnected.set()
            with self._guard:
                jobs = list(self.running.values())
            for job in jobs:
                job.cancel.set()
            for job in jobs:
                job.thread.join()

    def _initialize(self, params: dict) -> dict:
        version = params.get("protocolVersion")
        caps = params.get("clientCapabilities", {})
        if type(version) is not int or version < 1 or not isinstance(caps, dict):
            raise ValueError("Expected a positive protocolVersion and object clientCapabilities.")
        fs = caps.get("fs", {})
        if not isinstance(fs, dict) or not all(isinstance(v, bool) for v in (
            fs.get("readTextFile", False), fs.get("writeTextFile", False), caps.get("terminal", False)
        )):
            raise ValueError("Invalid ACP file system or terminal capabilities.")
        elicitation = caps.get("elicitation")
        if elicitation is not None and (not isinstance(elicitation, dict) or
                                        not isinstance(elicitation.get("form"), (type(None), dict))):
            raise ValueError("Invalid ACP elicitation capabilities.")
        if self.client is not None:
            raise RpcError(-32600, "Already initialized.")
        self.client = caps
        return {
            "protocolVersion": 1, "authMethods": [terminal_auth_method()],
            "agentInfo": {"name": "agentpark", "title": "AgentPark", "version": "0.1.0"},
            "agentCapabilities": {
                "loadSession": True,
                "sessionCapabilities": {"list": {}, "resume": {}, "close": {}, "title": {},
                                        "delete": {}, "fork": {}, "additionalDirectories": {},
                                        "systemPrompt": {"mode": {"override": {}}}},
                "promptCapabilities": {"image": True, "audio": True, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": True},
            },
            "_meta": {
                "steering": {"supported": True},
                "toolCallCancel": {"supported": True, "reason": True},
            },
        }

    def dispatch(self, rid: RequestId | None, method: str, params: dict) -> dict | None:
        with self._guard:
            if rid is None:
                self._notify(method, params)
                return None
            if method == "initialize":
                return self._initialize(params)
            if self.client is None:
                raise RpcError(-32600, "Initialize the ACP connection first.")
            if method == "authenticate":
                method_id = required_text(params, "methodId")
                if method_id == TERMINAL_AUTH_METHOD_ID:
                    raise RpcError(
                        -32602,
                        "Terminal authentication must be executed interactively using '--setup'.",
                    )
                raise RpcError(-32602, f"Unsupported authentication method: {method_id}")
            if method == "session/list":
                cwd = params.get("cwd")
                return self.sessions.page(_directory(cwd, "cwd", existing=False) if cwd is not None else None,
                                          params.get("cursor"))
            if method in {"session/new", "session/load", "session/resume", "session/fork"}:
                return self._open(method, params)
            if method not in {"session/close", "session/delete", "session/prompt", "session/set_title",
                              "session/set_mode", "session/set_config_option", "_session/steering",
                              "tool_call/cancel"}:
                raise RpcError(-32601, f"Unknown method: {method}")
            sid = required_text(params, "sessionId")
            job = self.running.get(sid)
            if method == "session/close":
                self.active.pop(sid, None)
                if job:
                    job.closing.append(rid)
                    job.cancel.set()
                    return None
                return {}
            if method == "session/delete":
                if job:
                    raise RpcError(-32010, "Close the running session before deleting it.")
                self.sessions.delete(sid)
                self.active.pop(sid, None)
                return {}
            if method == "session/set_title":
                title = " ".join(required_text(params, "title").split())
                with self._edit(sid) as session:
                    session.title = title
                    self.sessions.save(session)
                    if sid in self.active:
                        self.connection.update(sid, session.update())
                return {"title": title}
            if sid not in self.active:
                raise unknown_session(sid)
            if method in {"session/set_mode", "session/set_config_option"}:
                return self._set(sid, method, params)
            if method == "tool_call/cancel":
                call_id = required_text(params, "toolCallId")
                meta = params.get("_meta")
                if meta is not None and not isinstance(meta, dict):
                    raise ValueError("Expected object _meta for tool_call/cancel.")
                raw_reason = meta.get("reason") if isinstance(meta, dict) else None
                if raw_reason is not None and not isinstance(raw_reason, str):
                    raise ValueError("Expected string _meta.reason for tool_call/cancel.")
                reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
                if not job or not job.cancel_tool_call(call_id, reason=reason):
                    raise RpcError(-32602, f"Tool call is not active: {call_id}")
                return {}
            blocks = params.get("prompt")
            validate_prompt(blocks)
            if method == "_session/steering":
                if not job or job.cancel.is_set():
                    return {"outcome": "promptRequired"}
                job.steer(rid, blocks)
                return None
            if job:
                raise RpcError(-32010, "A turn is already running in this session.")
            return self._start(rid, sid, blocks)

    def _notify(self, method: str, params: dict) -> None:
        if method == "session/cancel":
            if job := self.running.get(required_text(params, "sessionId")):
                job.cancel.set()
        elif method == "$/cancel_request":
            for job in self.running.values():
                if job.rid == params.get("requestId"):
                    job.cancel.set()

    def _open(self, method: str, params: dict) -> dict:
        cwd = _directory(params.get("cwd"), "cwd")
        attachment = _attachment(method, params)
        meta = params.get("_meta")
        if meta is None:
            meta = {}
        if not isinstance(meta, dict) or not isinstance(meta.get("agentpark", {}), dict):
            raise ValueError("Expected object _meta and _meta.agentpark.")
        options = meta.get("agentpark", {})
        if "selections" in options and method not in {"session/new", "session/resume"}:
            raise ValueError("AgentPark selections require session/new or session/resume.")
        if method == "session/new":
            try:
                config = Configuration(native_defaults())
            except (FileNotFoundError, NoChatProvidersError) as exc:
                raise auth_required_error(str(exc)) from exc
            state = config.selected(options.get("selections", {}))
            description = config.describe(state)
            session = self.sessions.create(cwd, config.defaults, state, attachment.directories)
            sid = session.sid
            description["sessionId"] = sid
        else:
            sid = required_text(params, "sessionId")
            if sid in self.running:
                raise RpcError(-32010, "Cannot restore a running session.")
            with self.sessions.edit(sid) as session:
                if Path(session.cwd) != Path(cwd):
                    raise ValueError("ACP cwd differs from the stored session.")
                try:
                    config = Configuration(session.defaults)
                except (FileNotFoundError, NoChatProvidersError) as exc:
                    raise auth_required_error(str(exc)) from exc
                selected = config.selected(options["selections"]) if "selections" in options else None
                description = config.describe(session.state if selected is None else selected)
                if method == "session/fork":
                    session = self.sessions.fork(session, attachment.directories)
                    sid = session.sid
                    description["sessionId"] = sid
                elif selected is not None or session.directories != attachment.directories:
                    if selected is not None:
                        session.state = selected
                    session.directories = attachment.directories
                    self.sessions.save(session)
                if method == "session/load":
                    self.sessions.replay(sid, self.connection.update)
        self.active[sid] = attachment
        self.connection.update(sid, {"sessionUpdate": "available_commands_update", "availableCommands": COMMANDS})
        if session.title is not None:
            self.connection.update(sid, session.update())
        return description

    @contextmanager
    def _edit(self, sid: str):
        if job := self.running.get(sid):
            # The worker holds the exclusive lease and uses its own immutable
            # configuration snapshot. Changes apply starting with the next turn.
            yield job.session
        else:
            with self.sessions.edit(sid) as session:
                yield session

    def _set(self, sid: str, method: str, params: dict) -> dict:
        mode = method == "session/set_mode"
        key = "mode" if mode else required_text(params, "configId")
        value = params.get("modeId" if mode else "value")
        with self._edit(sid) as session:
            config = Configuration(session.defaults)
            state = config.change(session.state, key, value)
            result = config.describe(state)
            old_mode = session.state["mode"]
            session.state = state
            self.sessions.save(session)
            if old_mode != state["mode"]:
                self.connection.update(sid, {"sessionUpdate": "current_mode_update", "currentModeId": state["mode"]})
            options = {"configOptions": result["configOptions"]}
            self.connection.update(sid, {"sessionUpdate": "config_option_update", **options})
            return {} if mode else options

    def _start(self, rid: RequestId, sid: str, blocks: list[dict]) -> dict | None:
        if self.sessions.discovery:
            raise RpcError(-32601, "Discovery does not run prompts.")
        with ExitStack() as stack:
            session = stack.enter_context(self.sessions.edit(sid))
            session.directories = self.active[sid].directories
            directory = self.sessions.directory(sid)
            reply = local_command(session, blocks)
            if reply is not None:
                with prompt_journal(directory, self.connection, sid, blocks) as journal:
                    journal.emit({"sessionUpdate": "agent_message_chunk", "messageId": uuid4().hex,
                                  "content": {"type": "text", "text": reply}})
                self.sessions.save(session)
                return {"stopReason": "end_turn"}
            catalog = Configuration(session.defaults)
            config = catalog.resolve(
                session.state, graph_id=self.sessions.graph_id, session_id=sid, cwd=session.cwd,
            )
            if not session.title:
                text = " ".join(b["text"] for b in blocks if b["type"] == "text")
                session.title = " ".join(text.split())[:80] or "Attachment"
            self.sessions.save(session)
            self.connection.update(sid, session.update())
            job = Prompt(rid, session, self.active[sid], directory,
                         config, blocks, self.connection, self.client, stack.pop_all(),
                         discovered_model=catalog.discovered.get(session.state["model"]))
            job.thread = Thread(target=self._run, args=(job,), name="acp-" + sid)
            self.running[sid] = job
            try:
                job.thread.start()
            except BaseException:
                del self.running[sid]
                job.lease.close()
                raise

    def _run(self, job: Prompt) -> None:
        result = error = None
        try:
            result = job.execute()
        except Exception as exc:
            error = exc
        with self._guard:
            del self.running[job.session.sid]
            job.finish(result, error)
