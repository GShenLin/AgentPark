# Harness runtimes

[Model settings](settings/models.md#harness) · [Platform concepts](platform-concepts.md) · [Architecture](architecture/agentpark-architecture-overview.md)

AgentPark separates the graph node boundary, Harness runtime and Provider/Model binding.
Settings → Harness manages the runtimes registered in `src/harness/registry.py`. The current adapters use the node's AgentPark Provider/Model binding while preserving native tools, conversations and permission semantics:

| Harness | Node type | Transport | Conversation storage |
| --- | --- | --- | --- |
| Codex | `codex_node` | app-server | Existing native Codex thread pointer |
| Claude Code | `claude_node` | Claude Agent SDK | Existing native Claude session pointer |
| OpenClaw | `openclaw_node` | Node-owned Gateway WebSocket | Isolated OpenClaw state directory |
| DeepSeek Harness | `deepseek_harness_node` | ACP JSON-RPC over stdio | ACP session ID and isolated DSH home |
| MiniMax Code | `minimax_code_node` | ACP JSON-RPC over stdio | ACP session ID and isolated MiniMax data directory |
| OpenCode CLI | `opencode_node` | Resident ACP | Node-owned SQLite database and session pointer |
| Antigravity CLI | `antigravity_node` | Resident stream-json | Native conversation and node resume pointer |
| Pi | `pi_node` | Resident `--mode rpc` | Explicit Pi session JSONL file |
| Hermes Agent | `hermes_agent_node` | Python AIAgent SDK in a resident subprocess | Conversation snapshot and isolated Hermes home |

## Use

1. Open Settings → Harness and check the installed runtimes.
2. Install the desired Harness, or use a detected external installation.
3. Create its node and select a conversational Provider, then one of that Provider's allowed models.
4. Set the working directory and Harness-specific options, then send a message.

An empty model uses the first configured model. An explicit model outside the Provider's allow-list fails.
Node instances may select different models from the same Provider concurrently.
Provider credentials stay behind AgentPark's local gateways. CLI configuration contains only a short-lived local lease;
it never contains the upstream API key. Authentication and protocol conversion continue to use AgentPark's existing
Responses, Chat Completions, Anthropic and Gemini dispatchers.

## Generic ACP Agent node (native accounts)

Install the desired target in **Settings → Harness**. In the canvas create **ACP Agent**, choose
the target, then choose from the model, mode and other options reported by its live ACP session.
Unlike the dedicated provider-bound nodes above, this node runs the target with its native
authentication and model configuration. Installing an adapter does not sign in to the service.
If session creation requires authentication, sign in to the corresponding CLI as the same OS
user on the execution device, then retry discovery. The node does not substitute another target
or fall back to an AgentPark Provider.

| Target | ACP executable and arguments |
| --- | --- |
| Antigravity | `agy acp --include-default-customizations=false` |
| OpenCode | `opencode acp` |
| Qwen Code | `qwen --acp` |
| Kimi CLI | `kimi acp` |
| Codex CLI (ACP adapter) | `codex-acp` |
| Claude Agent (ACP adapter) | `claude-agent-acp` |

The Codex ACP adapter uses the same default CLI as the Codex node for model discovery,
live sessions and session history. AgentPark selects the workspace-managed Codex CLI first,
then the standalone CLI on `PATH`. On Windows it resolves the official npm launcher to the
native executable. An explicit `CODEX_PATH` takes precedence for the adapter only. The
`codex_command` setting on an individual Codex node stays local to that node.

With only the adapter installed, its bundled CLI supplies the models. A broken standalone
installation reports an error. After installing or updating the shared CLI, use **刷新已安装列表**
to read the current model choices. AgentPark coordinates Codex CLI updates with both types
of resident processes and preserves each node's session and authentication settings.

Interactive approval is the default. AgentPark asks about tool calls **when the target sends
an ACP permission request**; it is not a sandbox for the target process. YOLO opts into automatic
one-time approvals (and Antigravity's native skip-permissions flag). Use it only in a trusted
working directory. Native accounts, runtime permissions and model access remain target-specific.

## Request retry ownership

Each Harness owns model-request retries, backoff, recovery and the decision to end a turn.
AgentPark's conversation gateways make one upstream attempt for each incoming request;
they do not apply Provider `maxRetries` / `retryDelaySec`, replay a rejected request after
OAuth refresh, or restart an entire Harness turn on failure. Credential resolution still
refreshes expired credentials before a request is sent.

Upstream HTTP errors retain their status, body and retry instructions (`Retry-After`,
`retry-after-ms`, `x-should-retry`). A curl transport failure without an upstream HTTP
response is reported as HTTP 502. Lazy protocol streams are opened before committing
HTTP 200, so connection failures and rate limits remain visible to the Harness. After
streaming starts, failures use the client protocol's error event; the gateway never replays
partial output. A failed request leaves the gateway lease available for the Harness's
next request. The node receives a terminal failure only when the native runtime ends
its turn unsuccessfully (or its process/protocol fails).

The shared `cli_provider_runtime` transport also serves the public API gateway, whose
callers now own transport retries. AgentPark's direct Provider agent runtimes have their
own retry policies and do not use this conversation-gateway policy.

`tests/test_harness_gateway_failures.py` checks error propagation across gateway entry
points and provider protocols. `tests/test_hermes_retry_runtime.py` exercises a real Hermes
runtime against a simulated upstream; set `AGENTPARK_TEST_HERMES_PYTHON` to its interpreter
to verify native recovery from TLS failure, rate limiting and a dropped stream.

OpenCode's `agentpark/selected` and Antigravity's internal CLI model identifier are routing/capability profiles, not the actual upstream model. The lease pins requests to the selected AgentPark model. See [OpenCode](opencode-harness.md) and [Antigravity](antigravity-harness.md).

## Node Process Lifecycle

Harness responses have explicit presentation boundaries inside a running task. The shared node emits
`node_response_started` for the initial input and whenever the native input consumer admits a follow-up batch.
Queued inputs do not change the active response. The execution trace and native session continue unchanged.
The live store separates text, thinking and tool activity by the admitted message IDs, retaining earlier Live
segments until the execution hands off to persisted history. Late tool updates keep their original segment.
Both HTTP snapshots and coalesced event frames carry these boundaries, so reconnecting or reselecting a node
reconstructs the same display. Browser, detached node windows and mobile use `MemoryMessageFeed` to insert
each Live segment after its associated user turn; only the active segment has a streaming indicator.

`src/harness/process_manager.py` owns processes by resolved node directory. A node can prepare its process without a user prompt, or start it on the first message. Normal completion retains the process for later turns. Different nodes, including nodes of the same Harness type, retain separate owners and sessions.

Closing a process preserves persisted conversation data. A later message starts a process and resumes through that adapter's native protocol. Resident adapters compare configuration signatures before reuse; changed bindings or execution options can require reopening the child. Process readiness and a successful model/tool turn are distinct checks.

Install/update coordination stops the affected type's resident processes and restores previously wanted instances after successful installation validation, without replaying messages. Installation and per-node restore failures remain visible. Manual close can cancel restore intent. Current implementation is in `process_manager.py` and `adapters/resident.py`; dated live evidence is in the [2026-10-22 lifecycle report](validation/harness-process-lifecycle-2026-10-22.md).

## Ownership and installation

AgentPark installs npm-distributed runtimes into `.runtime/harnesses/<id>/node_modules`; Antigravity uses its native installer path and Hermes uses an isolated Python installation.
New installations are workspace scoped. Upgrades replace the active installation in place, including external npm
installations; their local/global scope and original prefix are preserved. The prefix is derived from the detected
launcher and validated against its package manifest, rather than taken from npm's current default configuration.
External installations cannot be uninstalled from AgentPark. A managed installation takes precedence over an external command unless a Codex/Claude
node explicitly names a different executable.

External Codex installations also support the Android/Termux distribution `@mmmbuto/codex-cli-termux`.
On POSIX hosts, the actual launcher target selects the package; its name and declared binary are validated
against the manifest. Settings shows this package identity. Update checks and in-place upgrades use that same
package and preserve its prefix and scope, so Termux releases are never compared with or replaced by
`@openai/codex` releases. Unrecognized distributions require their original installer and do not report an
upstream npm release as an available update.

Installation, upgrade and removal run as background jobs. Errors and npm output are returned to the settings page; a successful
install is followed by an executable version probe. npm engine constraints are enforced, so an incompatible Node.js
version is an installation failure rather than an apparently successful setup. Install uses the registry's current
`latest` tag and saves the resolved version exactly.

Opening Harness settings or choosing **Check for updates** compares the installed package's SemVer version with
the npm registry's `latest` tag. Registry failures appear separately from runtime health, and can be retried with
another check. Prerelease precedence is respected; a locally newer release is never offered a downgrade.
**Upgrade** appears only when a newer release is available. The job rechecks the version under the installation
lock, installs the exact resolved release with engine constraints enforced, and verifies the package version and
executable before reporting success. **Reinstall** remains available when no update is offered.
Both managed and external npm installations use **Upgrade**. External updates do not create a workspace copy or
change installation source. Unknown native installers, linked development packages and unsupported layouts display
an explicit reason and require their original installer; they never fall back to installing a second copy.
Permissions and file-lock failures are reported by the job. Session data is preserved.
Nodes with an explicitly configured executable continue to use it; settings manages the detected default installation.

Hermes Agent uses the official NousResearch GitHub **stable release** instead of an npm package or an unrelated
PyPI name. Release discovery reads the redirect from GitHub's official `releases/latest` link, then validates
`pyproject.toml` at that exact tag. It does not call the GitHub REST API or require a GitHub token. Unexpected redirects
and network failures are reported explicitly. Release tags (calendar or semantic version) and Python package versions
are checked separately. PM releases declare `0.0.0` in the package manifest; their runtime identity comes from
the official semantic release tag and the upstream `scripts/write_install_stamp.py` tool. AgentPark records itself
as the external update owner, checks the stamp against the exact Git commit/tag, and prepares dependencies with
the release's official `pm.build_env` entry point and pinned toolchain/lock. Each candidate lives in
`.runtime/harnesses/hermes_agent/versions/<generation>/`, with a private shared PM tool store under `tools/`.
Only after source, version, interpreter and SDK-import verification does an atomic `current.json` selection activate it.
Failed builds leave the current selection untouched; previous installations are retained. Existing managed Git/venv
installations migrate through this same path. External installations must use their official installer for the PM migration.

Older releases with explicit package versions use Git and create
`.runtime/harnesses/hermes_agent/source` plus an isolated Python 3.12 `.venv` using uv. If uv is missing, a private
bootstrap environment supplies it; AgentPark's interpreter and dependencies are not modified. The SDK runtime is
imported to verify the installation. This path was tested against release `v2026.9.14` / Python package `0.21.3`.
For those older releases, upgrades retain the existing source directory and Python environment. External official Git/venv installations are
located through their launcher and upgraded in place. Dirty source trees and local commits on a tracking branch
are rejected; unfamiliar installers require their own update workflow. Managed uninstall removes only the installation,
preserving node conversation snapshots and Hermes homes.

For older releases, Android/Termux uses native Python's `venv` and `pip`, with the selected Hermes release's
`constraints-termux.txt` and Android dependency preparation script, instead of uv's desktop Python downloads.
The interpreter must satisfy that release's `requires-python`; incompatible versions fail explicitly before
creating a virtual environment or installing dependencies. For example, Hermes `0.21.3` requires
`>=3.11,<3.14`, so native Python 3.14 cannot install it. Incomplete managed installations report that
reinstallation is required. Hermes checks updates only after verifying its official source, matching the npm
backends' policy of checking releases for a verified installation identity.
For a new Android environment, AgentPark also checks installed `python3.13`, `python3.12`, and `python3.11`
commands against the release requirement. Termux users can install `tur-repo` and `python3.13` with `pkg`;
the compatible interpreter coexists with the host Python. Existing Hermes environments retain their interpreter.
New PM source releases require the official Termux APT package; AgentPark refuses a source migration on Android
before changing the existing installation.

Active turns and installation operations exclude each other through OS-backed shared/exclusive file locks, including
spawned node workers. Concurrent node turns may hold shared locks. Idle native clients in the backend close before
replacing their installation. Coordination is local to the host and is not a distributed installation service.

CLI conversation identity is stored in `<node-directory>/.harness/<id>/current-session.json`, independently of
Provider and Model. Switching either keeps the same native conversation and routes the next turn through the new
binding. Runtime configuration changes do not implicitly create a conversation. On first use after upgrading,
the exact existing binding directory is adopted in place, preserving native IDs and history. If historical
directories exist but none matches, restore the previous configuration once to adopt it; the runtime fails
explicitly instead of guessing another conversation or starting an empty one. Uninstall preserves session data.
Codex/Claude retain their existing native session browser and IDs.

For OpenClaw, Pi, DeepSeek Harness, MiniMax Code and Hermes Agent, an empty working directory creates and uses
`<node-directory>/.harness/<id>/workspace/`. It never defaults to the AgentPark source directory.
An explicitly selected working directory must already exist and is passed through unchanged. Native runtimes own
their prompt, tool and skill discovery; AgentPark does not copy its project instructions or skills into the node's
workspace. Changing a previously implicit host workspace to the node workspace starts a new native conversation,
preserving the old state on disk without replaying its host-project context.

## Boundaries

- `src/harness/contracts.py`: immutable descriptors, execution context, adapter protocol and result.
- `src/harness/registry.py`: descriptors and lazy adapter construction.
- `src/harness/node.py`: Provider/Model schema, graph envelope, channel metadata, cancellation/installation lease.
- `src/harness/provider_binding.py`: allowed-model validation without putting credentials in a public binding.
- `src/harness/responses_gateway.py`: shared Responses-facing local gateway, with a model pinned per lease.
- `src/harness/install_manager.py`, `jobs.py`: package ownership, executable resolution, lifecycle and background jobs.
- `src/harness/installation.py`: npm installation location, scope and package entry validation.
- `src/harness/hermes_installation.py`, `hermes_release.py`: isolated Python lifecycle and official release lookup.
- `src/harness/updates.py`, `npm.py`: registry queries, explicit CLI version formats, SemVer comparison and npm resolution.
- `src/harness/process.py`, `acp_client.py`: bounded subprocess IO, cancellation and strict ACP request handling.
- `src/harness/adapters/`: native runtime orchestration and protocol-specific event parsing.
- `src/web_backend/harness_api.py`: owner-only management routes and closed request schema.

The adapter boundary is a complete graph turn, not a fabricated universal session protocol. Codex app-server and
Claude SDK continue to own persistent clients and their existing event projections. Pi and OpenClaw own
their on-disk histories; DeepSeek uses ACP `session/new`, `session/resume`, `session/set_config_option`, `session/prompt`
and `session/close`. Unsupported client permission requests fail explicitly, except where the adapter resolves them
itself as described for Claude Code below. No adapter substitutes another runtime.

Hermes runs its real `AIAgent` SDK in its own interpreter. `hermes_runner.py` owns only the process wire protocol and
atomic conversation snapshot; Hermes owns inference, tools, memory and skill discovery. AgentPark supplies the current
model and a local Responses gateway lease owned by the resident adapter. Reopening a child also recreates its lease.
The importing host pins all standalone bridge sources to an immutable content-addressed generation in the node's
state directory. Editing the checkout cannot make an already-running host launch a newer bridge implementation.
The initialize/ready handshake checks an explicit protocol version before accepting a model turn. Backend changes
still require a controlled service restart; restarting only the native Hermes child does not reload host modules.
Text, reasoning and stable-ID tool callbacks project into the same live node event protocol. Failed/interrupted or
incomplete SDK results fail the node and do not overwrite the successful conversation snapshot. Background review is
disabled in this integration; the adapter does not run a Hermes messaging gateway or cron daemon.

Hermes accepts direct user follow-ups during the current node request through its native `redirect()` API,
matching the CLI's default busy-input behavior. A model request is corrected in the same conversation;
tool execution follows Hermes's native steering/yield rules. The host consumes the same direct-user queue
as the ordinary Agent node (browser, node window and mobile submissions use this queue), preserving routed
work and nondeveloper requests for separate execution. A dedicated runner input thread keeps reading while
the SDK works. Rejected boundary input and native `pending_steer` remain owned by the current request,
including while waiting for delegated work. Before emitting its final result, the runner and host exchange
`input_barrier` / `input_settled`; late admitted messages resume the request before it completes. Messages
arriving after that fence remain queued for the next node turn. This does not create a concurrent conversation
or impose an artificial timeout on tool execution.

### Input while a node is working

All capable Harness nodes opt into the shared direct-user input queue. Only direct `emit` user input
is consumed; routed work, scheduled work and requests that cannot share the active permission context
stay queued. Browser, node-window and mobile sends use that same host queue. Native conversations
remain serialized: the process manager's turn lock is never bypassed to start a concurrent conversation.

| Harness | Busy-input protocol |
| --- | --- |
| Codex | `turn/steer` with `expectedTurnId`; a typed refusal is followed by a native thread read to verify a completed-turn race before starting another turn. |
| Claude | SDK `interrupt()`, consume the terminal result, then `query()` in the same session. Only typed `aborted_streaming` / `aborted_tools` results are recognized as the requested interruption. An idle parent can receive input while its background tasks run. |
| Pi | RPC `prompt` with `streamingBehavior: "steer"`; track every prompt disposition and native `agent_settled` before completing the host request. |
| DeepSeek Harness, MiniMax Code, OpenCode | ACP v1 `session/cancel`, drain the original `session/prompt` response, then submit the new prompt to the same session. A cancellation refusal/error is never silently treated as success. |
| OpenClaw | Gateway `chat.send` with `queueMode: "steer"`; multiplex its receipt and scoped chat terminal events with the original agent RPC, including a follow-up started after a settlement race. |
| Hermes | SDK `redirect()` with the runner/host completion fence described above. |
| Antigravity CLI | The public `stream-json` protocol processes one full turn per input and exposes no busy-input steering/cancel message. Inputs remain queued; the node description states this limitation. |

Protocol tests cover active input, completion races and failure visibility. The optional
`AGENTPARK_TEST_NATIVE_HARNESSES=1` acceptance tests exercise installed Pi, DeepSeek, Codex, Claude
and OpenClaw against a gated local model server, without paid inference or touching live user nodes.

Harness settings UI state and cards belong to Harness-specific components; keep lifecycle and model-routing logic in their owning backend modules. See the [development guide](development.md) for extension boundaries.

## Unattended permissions

A Codex or Claude node turn has no terminal and no permission dialog. Codex app-server already runs with
`approvalPolicy: "never"`, so its sandbox is the only authorization boundary; the node defaults to
**Full Access** (`danger-full-access`) and its schema orders that option first.
Claude raises a native `can_use_tool` control request instead, and the SDK fails the turn with
`canUseTool callback is not provided` if one arrives unanswered. The node therefore defaults to
**Full Access** (`bypassPermissions`), which never raises the request.

Claude modes that can still raise a request — `default`, `acceptEdits` and `auto` — run with an explicit resolver in
`nodes/claude_node/runtime/permissions.py` that allows the call instead of blocking the turn.
`plan` and `dontAsk` need no resolver because Claude Code never asks in those modes.
Both nodes treat the selected mode as an authorization decision made at configuration time; neither
implements an enforced read-only sandbox. Nondeveloper access still forces Codex `read-only` and Claude `plan`.

## Current limits

- Pi, OpenClaw, DeepSeek Harness, MiniMax Code, OpenCode, Antigravity and Hermes Agent require developer access. They do not implement AgentPark's enforced read-only
  sandbox. Codex and Claude preserve their existing read-only/plan mapping for nondevelopers.

- OpenClaw now uses a node-owned Gateway WebSocket and `openclaw_progress.py` to project native progress and tool lifecycle events. Event detail depends on the native protocol; do not infer identical streams across Harnesses.
- DeepSeek uses the **published ACP interface**. The repository's newer headless `--json` documentation was ahead
  of the tested npm release and is not the adapter contract.
- The native session picker remains specific to Codex and Claude. Other Harnesses automatically resume their
  node-specific histories; browsing/importing arbitrary external sessions is not implemented.
- Inputs follow the existing node envelope-to-text/resource representation. New Harness adapters do not claim
  native audio/video ingestion or binary assistant output.
- Node.js/npm must already be available on the backend host. Tested OpenClaw 2026.9.4 requires
  `>=24.16.0 <25 || >=26.1.0`; the development host has since been upgraded to Node 24.19.0 LTS and its OpenClaw
  version probe passed. The original integration tests used an isolated temporary Node 26.1.0.

## Verification

The release versions and benchmark results below are historical records, not a rerun for this documentation revision. Newer [Provider verification](validation/harness-provider-2026-10-21.md) and [process lifecycle verification](validation/harness-process-lifecycle-2026-10-22.md) record their own environment and limits.

Unit/integration coverage includes per-lease model isolation and revocation, unsupported model rejection,
process cancellation/timeouts, strict native output parsing, workspace package ownership, active-turn exclusion,
owner-only management routes and Provider/Model selection for the then-covered node types.
Update coverage includes SemVer/prerelease ordering, registry failure isolation, stale upgrade rejection,
active-turn exclusion, exact-version verification and in-place external upgrades. Frontend tests exercise
the check/upgrade/poll/refresh flow, disabled actions while running, and failed-job feedback.

`tests/test_harness_upgrade_smoke.py` exercises real install → check → upgrade → verify → uninstall cycles in a
temporary workspace and a temporary external npm global prefix. Set `AGENTPARK_TEST_PI_UPGRADE_FROM` to an older
published Pi version (tested with `0.85.0`) to enable them. They verify session preservation and, for external upgrades,
an unchanged executable path/source and absence of a workspace copy. Existing system/workspace installations are untouched.

`tests/test_harness_cli_smoke.py` runs real CLIs against a local HTTP model stub. It verifies four consecutive turns
across a model switch, a Provider switch and a switch back, checking prior user/assistant history, selected-model
routing, Provider authentication and absence of upstream credentials in generated configs.
Set `AGENTPARK_TEST_PI_ENTRY`, `AGENTPARK_TEST_DSH_ENTRY`, `AGENTPARK_TEST_MCODE_ENTRY`, or `AGENTPARK_TEST_OPENCLAW_ENTRY` to an installed JS entry
point to enable each test. The test invokes `node` from PATH. It makes no paid model requests.
For Hermes, set `AGENTPARK_TEST_HERMES_PYTHON` to its environment's Python interpreter instead. The same test verifies
conversation continuity across binding changes and workspace isolation; `test_hermes_runtime_smoke.py` exercises an actual
file-read tool call and live event projection. `AGENTPARK_TEST_HERMES_INSTALL=1` enables the real official Git/Python
install → check → in-place upgrade → uninstall test in a temporary workspace.

Verified CLI releases: Pi 0.85.1, DeepSeek CLI 0.1.5-rc.1 (resolved ACP packages 0.1.5-rc.2), OpenClaw 2026.9.4.
The existing real Codex app-server test also passed against locally installed Codex 0.145.0, including a tool call.
Claude SDK behavior is covered with controlled SDK fixtures; real Claude model execution was not part of this run.

## MiniMax Code

Verified against the published `@minimax-ai/code@0.4.12` package on Windows with Node 24.19.0.
The adapter uses `mcode acp`, negotiates ACP v1 plus resume/close capabilities, and selects the exact
advertised model belonging to its node-owned `custom_provider:agentpark` configuration. It never uses a
managed MiniMax account as a fallback. The Responses gateway pins the current Provider and Model for every
request, including native auxiliary requests. Explicit reasoning effort is validated against the Provider,
configured in the native session, and enforced by the gateway. Provider `modelContextWindowTokens` and
`maxTokens`, when configured, also populate the native model's context/output limits; absent limits retain
MiniMax's native defaults, which must be accounted for when designing controlled comparisons.
Native background session-title generation is disabled because AgentPark owns node names; it must not
issue an extra model request after the foreground turn completes and its gateway lease is released.

The native config and SQLite data live under the node's `.harness/minimax_code/<session>/home` directory.
Each turn refreshes the local gateway lease while retaining historical model descriptors and the native
session ID. Native `session/resume` avoids replaying previous assistant text into the current output.
Text, reasoning and partial tool updates are projected with stable tool IDs, including tools first reported
as already completed. Invalid events, unfinished tools, failed/cancelled turns and empty output fail explicitly.
Clearing node memory removes this conversation data while preserving workspace files.

The node exposes MiniMax's native `permission_mode`: `default` (Ask), `auto` (the node default),
and `bypassPermissions` (Full access for trusted tasks/workspaces). Each new or resumed process selects
the exact advertised ACP `permissionMode` before prompting, so persisted settings cannot override the
node's current choice. Auto can still request confirmation for commands. Unattended command benchmarks
must explicitly select Full access, corresponding to Codex's `danger-full-access` configuration.
Interactive permission requests that remain are explicitly cancelled and reported; the adapter never
interprets an arbitrary permission request as authorization. It does not implement a permission dialog,
native binary/media output, or an enforced read-only sandbox.

Version 0.4.12's Windows SQLite backup fails when its generated backup path reaches the Win32 260-character
limit. The adapter checks this specific path before starting and reports that a shorter AgentPark workspace
or node directory is required. It does not relocate or silently reset existing conversations. Real CLI tests
use a short temporary root to exercise the published package within that limitation.

`tests/test_minimax_runtime_smoke.py` uses the actual CLI to read/write temporary files and execute a harmless
command with explicitly configured Full access, and verifies that
tool results, stream events, selected model and reasoning effort pass through the local gateway correctly.
The shared CLI smoke test covers four turns with Model and Provider switches and preserved history. These
tests use a deterministic local model stub and incur no paid inference; they establish integration correctness,
not coding-quality scores. For a Codex comparison, use the same explicit Provider, Model, reasoning effort,
fixture commit, prompt, available external capabilities and time budget, with separate fresh node/workspace
state for each attempt. The existing benchmark suite currently accepts only agent/codex runners; MiniMax
quality comparisons use `scripts/compare_minimax_codex.py`, with frozen task/verifier fixtures in
`scripts/minimax_codex_fixtures.py` and summaries produced by `scripts/report_minimax_codex.py`.
This small experiment is independent of the main benchmark suite and does not establish a general leaderboard.

## Upstream references

- [OpenClaw local agent CLI](https://docs.openclaw.ai/cli/agent)
- [Pi coding agent CLI](https://github.com/earendil-works/pi/tree/main/packages/coding-agent)
- [Pi custom model configuration](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/models.md)
- [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)
- [DeepSeek ACP implementation](https://github.com/deepseek-ai/deepseek-harness/tree/master/packages/acp/acp)
- [MiniMax Code](https://github.com/MiniMax-AI/minimax-code)
- [MiniMax ACP implementation](https://github.com/MiniMax-AI/minimax-code/tree/main/packages/tui/src/acp)
- [Hermes Agent release](https://github.com/NousResearch/hermes-agent/releases/tag/v2026.9.14)
- [Hermes Python SDK](https://github.com/NousResearch/hermes-agent/blob/v2026.9.14/run_agent.py)

Published npm package contents, rather than unshipped repository features, determine the implemented command line.
