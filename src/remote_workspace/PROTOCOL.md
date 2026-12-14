# AgentPark Remote Workspace Protocol v2

## Registration and device selection

AgentParkRemote starts from saved settings in `%LOCALAPPDATA%/AgentParkRemote/settings.json`.
On Linux, settings and identity use `$XDG_CONFIG_HOME/AgentParkRemote`, defaulting to
`~/.config/AgentParkRemote`. Native Linux packaging and startup instructions are in
`deploy/remote-worker/README-linux.md`.
The settings window allows editing the device name, server address and default workspace.
`--headless` starts without the window. `--server` and `--workspace` override saved values.

For a host/IP, the worker probes `http://HOST:8788/api/remote-workers/service`.
A complete URL explicitly selects the runtime origin/port. The response must be:

```json
{"service":"agentpark-runtime","remote_protocol":2}
```

A missing endpoint (404) or unavailable connection selects the same host's HTTPS
coordinator. Its service response identifies `agentpark-coordinator`. Authentication
errors, HTTP server errors, malformed responses and unsupported protocol versions
are reported rather than silently selecting another endpoint.

There is no browser-local discovery listener or browser-IP pairing. The browser
lists registered workers from `GET /api/remote-workers`. Settings -> Device
interconnection displays this catalog; a node's LinkToRemote action stores the
selected worker ID and its own absolute WorkingPath. Offline bindings never switch
to another worker or to server-local execution.

## Runtime registration

A directly registered worker uses these HTTP endpoints:

- POST `/api/remote-workers/register`
- POST `/api/remote-workers/{worker_id}/poll`
- POST `/api/remote-workers/{worker_id}/cancellations/poll`
- POST `/api/remote-workers/{worker_id}/heartbeat`
- POST `/api/remote-workers/{worker_id}/tasks/{task_id}/result`

Registration contains `protocol_version: 2`, persistent `worker_id` and `token`,
`display_name`, `host_kind`, `workspace_path`, and `capabilities`. The response is
`{ok, worker_id, token, protocol_version}`. Tokens are never returned in device lists.
Same-identity reconnection updates connection metadata while preserving queued
and active tasks and their synchronization owner. Conflicting credentials are rejected.

## Authentication center and shared directory

Cloud workers use the existing `/connect` WebSocket endpoint with persistent
Ed25519 identity proof. First admission is confirmed in the authentication center,
just like an AgentPark runtime. Only admitted devices can publish or receive a
remote directory. Browser sessions access it through their selected AgentPark Board.

After the existing ready acknowledgement, capable devices send:

```json
{"kind":"remote_publish","remote_workers":[
  {"worker_id":"worker-id","display_name":"Workstation","host_kind":"standalone",
   "workspace_path":"D:/Projects/Game","capabilities":["read_file"],"online":true}
]}
```

A runtime publishes itself (`host_kind: runtime`) and its directly registered workers.
A standalone cloud worker publishes itself. The coordinator binds each publication to the authenticated
connection's identity and broadcasts:

```json
{"kind":"remote_directory","hosts":[
  {"peer_id":"64-hex-host-identity","remote_workers":[]}
]}
```

Directory worker IDs exposed by a runtime are `peer:HOST_ID:WORKER_ID`, preserving
host ownership even when two different hosts use the same local worker ID. All
participating devices admitted by the same center may use the published remote
execution capabilities. Paired LAN devices exchange the same `RemoteDescriptor`
list over a dedicated ordered WebRTC data channel (`agentpark.remote.directory.v1`)
on their authenticated LAN connection and expose the same `peer:HOST_ID:WORKER_ID`
identities (`connection_kind: "lan"`) without requiring a coordinator connection.
This does not grant ordinary Board access or Agent collaboration privileges; those
still require their own per-call grants, and `read_only` grants still block
`remote_workspace` execution.

Task traffic uses the existing authenticated WebRTC data channel with STUN/TURN.
The coordinator only carries discovery and signaling, not workspace file content.
A runtime's own endpoint executes through the same workspace executor as a standalone
Remote. Requests for workers registered beneath that runtime dispatch into its local
Remote broker. It must never redirect a peer request to an unrelated third host.

The peer RPC operation is `remote_workspace`, with a strictly validated `remote`
request containing `action` (`execute` or `cancel`), `worker_id`, `task_id`,
`tool_name`, `arguments`, `working_path`, and `timeout_seconds`. The recipient binds
task cancellation to the calling runtime identity. Disconnects and response
uncertainty never automatically replay a command or file mutation.

## Workspace operations

Standalone capabilities: `read_file`, `write_file`, `view_image`, `rg_list_files`,
`rg_search_text`, `apply_patch`, `execute_console_command`, `list_directories`, and
`create_directory`.
Directory browsing returns `current_path`, `parent_path`, directory-only `files`,
and filesystem `roots` from the execution host. The initiating browser renders the
shared folder picker. No remote native dialog is opened. The browser requests
`POST /api/remote-workers/directories` with `{worker_id, path}`; old workers without
this capability receive an explicit update-required error.
Directory creation uses `POST /api/remote-workers/directories/create` with
`{worker_id, parent_path, name}`. The target executes `create_directory` with
`{parent_path, name}` and returns `{path, name, type: "dir"}`. It creates exactly
one child of an existing absolute directory and rejects existing entries. Local
runtime creation uses the same operation through `POST /api/files/directories`.
The shared picker binds listing and creation to one device, enters the new
directory on success, and leaves WorkingPath unchanged until selection.
Application-hosted workers may advertise their own additional capabilities.

`search_workspace_files` is a read-only composer operation scoped to the task's
`working_path`. Its strict arguments are `query` (literal substring, at most 256
characters) and `limit` (1–50, default 30). It returns `root`, `files` (absolute
`path`, `relative_path`, `name`), `indexing`, `truncated`, `indexed_count`, and a
nullable `error`. Indexing and refresh happen on the worker; callers poll while
`indexing` is true. Dependencies/build directories and links are excluded. The
index is bounded to 100,000 files and 20,000 directories, and truncation/errors
are explicit. This capability is advertised by updated standalone and hosted
workers; callers must check capability support before dispatching.
Missing, relative or nonexistent WorkingPath values are explicit errors.

### Agent-directed workspace switching

Workers supporting run-scoped device switching advertise `inspect_workspace`.
This read-only operation accepts an existing absolute `working_path` and empty
`arguments`. Its strict JSON result contains `working_path`, `platform`, `shell`,
`timezone`, `utc_offset_seconds`, and `project_instructions` (`directory`, `paths`, `text`), all obtained
on the execution host. A worker without this capability must be updated before
the Agent can use the switch tool; no OS/path inference or alternative execution
target is substituted.

The `cross-device-workflow` skill activates `list_execution_devices`,
`inspect_execution_workspace`, and `switch_execution_device` in the initiating
AgentPark runtime. Switching validates the selected device and workspace before
atomically updating the current run's execution context and revision. The caller
provides `expected_revision`; stale revisions, active tools and active console
sessions reject the switch. A switch must occupy its own model tool batch.
Streamed tool items are deferred until the batch is complete while the switch
tool is available. Timed-out local operations retain ownership until their actual
worker exits, so they cannot release the switch barrier prematurely.

Subsequent workspace tools use the new context, including operations inside
`workspace_exec`. The next model request replaces old workspace environment and
project instructions. Node defaults, Agent memory and provider credentials stay
on the initiating runtime. Browser, MCP and skill-script tools retain their own
execution binding; files and running processes are not transferred. Selecting
`device_id: local` and a local absolute path explicitly switches back.

`workspace_exec` orchestration remains in the AgentPark runtime. Each filesystem
operation inside it goes through the remote router; server-owned task-state
operations remain on the runtime.

An HTTP task envelope is:

```json
{"task_id":"task-id","tool_name":"read_file","arguments":{"file_path":"Source/App.cpp"},
 "working_path":"D:/Projects/Game","timeout_seconds":3600}
```

The worker submits `{token, result: {ok: true, result: "tool-result-string"}}` or
`{token, result: {ok: false, error: "explicit message"}}`. Cancellation polling stays
active during tool execution. Child-process operations terminate their process tree
before returning a stopped result. A queued task that times out is removed, while
an active timed-out task receives a cancellation request.

The packaged Windows worker has no console window. It opens its connection settings
window unless `--headless` is used. Its default workspace is the executable directory.
Identity files, settings and rotating `AgentParkRemote.log` live in the state directory.
