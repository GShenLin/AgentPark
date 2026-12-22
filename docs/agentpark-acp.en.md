# AgentPark ACP Integration (Client & Built-in Agent)

**English** · [简体中文](agentpark-acp.md)

AgentPark integrates with the [Agent Client Protocol (ACP v1)](https://agentclientprotocol.com/protocol/v1/overview) in both directions:

1. **ACP Client**: Run external ACP Agents inside AgentPark's visual board, multi-session chat, and collaboration groups across desktop, web, and Android.
2. **Built-in ACP Agent**: Run AgentPark's native Agent runtime from any external ACP-compatible editor or client over `stdio`.

---

## Using AgentPark as an ACP Agent

**AgentPark Agent** is AgentPark's built-in ACP v1 agent. It runs the native Agent execution engine over UTF-8 JSON-RPC Lines (`stdin`/`stdout`), without starting the web server or opening a port.

### Launch from Source

From the repository root with project dependencies installed:

```sh
python -m src.cli acp
```

Editors typically spawn agents with the open project as the process working directory. Use the standalone script with absolute paths so AgentPark resolves its own installation root reliably:

```json
{
  "command": "/path/to/AgentPark/.venv/bin/python",
  "args": ["-I", "-u", "/path/to/AgentPark/scripts/agentpark_acp.py"]
}
```

On Windows:

```json
{
  "command": "C:\\AgentPark\\.venv\\Scripts\\python.exe",
  "args": ["-I", "-u", "C:\\AgentPark\\scripts\\agentpark_acp.py"]
}
```

### Launch from Windows Portable Build

```json
{
  "command": "C:\\AgentPark\\AgentPark.exe",
  "args": ["acp"]
}
```

### CLI Options

- `--setup`: Runs interactive terminal setup to configure a model provider and API key alias (also advertised as ACP v1 `terminal` authentication in `authMethods`).
- `--graph <id>`: Scopes ACP session history to a specific AgentPark project (default: `default`).
- `--workspace-root <dir>`: Points to the AgentPark installation/settings directory (distinct from the client project `cwd`). Standalone `agentpark-acp` binaries default to `~/.agentpark`.
- `AGENTPARK_CONFIG_PATH`: Optional environment variable pointing to a custom local `modelProvider.json`.

### Protocol Capabilities

| Capability | Behavior |
| --- | --- |
| Initialization | Negotiates ACP v1 over UTF-8 JSON Lines (`stdout` for protocol traffic, `stderr` for diagnostics). Advertises `terminal` authentication (`--setup`) in `authMethods` and returns `-32000` (`AUTH_REQUIRED`) if no chat provider is configured yet. |
| Sessions | Supports `session/new`, `session/list` (with `cwd` filtering and cursor pagination), `session/load` (history replay), `session/resume`, `session/set_title`, `session/close`, `session/delete`, and `session/fork`. |
| Workspaces | Supports `cwd` and ordered `additionalDirectories` (absolute local paths). |
| Configuration & Modes | Exposes dynamic `configOptions` (model, collaboration mode, thinking, reasoning effort/summary, web search) via `session/set_config_option` and `session/set_mode`. |
| System Prompt | Supports `systemPrompt.mode` (`append` and `override`). |
| Prompt Content | Supports text, image, audio, embedded context, and resource links. |
| Streaming & Usage | Streams text, reasoning summaries, tool calls, plans, session updates, and token usage when provided by the upstream model. |
| Cancellation & Steering | Supports `session/cancel`, `$/cancel_request`, parallel sessions, and `_session/steering` mid-turn input. |
| Permissions & Elicitation | Uses `session/request_permission` for tool approvals and `elicitation.form` for structured user prompts. |
| Client Capabilities | Exposes `acp_read_text_file`, `acp_write_text_file`, and `acp_run_terminal` when advertised by the client and enabled on the agent. |
| MCP | Supports `stdio`, `http`, and `sse` MCP servers passed by the client. |

### Local Verification

```sh
python -m pytest -q tests/test_acp_agent_configuration.py tests/test_acp_agent_stdio.py tests/test_acp_agent_wire.py tests/test_acp_native_turn.py tests/test_acp_builtin_target.py tests/test_http_transport_boundary.py
```

---

## Using AgentPark as an ACP Client

Create an **ACP Agent** (`acp_agent_node`) on the visual board to drive external ACP v1 agents alongside AgentPark's native runtime and collaboration groups:

- **11 Pre-registered ACP Targets + Built-in AgentPark Agent**: Antigravity, OpenCode, Qwen Code, Kimi Code CLI, Kit, Codex ACP, Claude Agent ACP, DeepSeek Harness, MiniMax Code, Gemini CLI, WorkBuddy Code CLI, and the built-in AgentPark Agent.
- **Full Multi-Session Workflow**: `session/new`, `session/resume`, `session/load`, `session/list`, and `session/fork` with managed process reuse.
- **Live Controls & Slash Commands**: Dynamic `configOptions`, mode/model switching, and `availableCommands`.
- **Host Capabilities & Approvals**: Scoped `fs/read_text_file`, `fs/write_text_file`, and `terminal/*`, interactive permission dialogs (or opt-in YOLO mode), structured user questions, and built-in Git diff review.
- **Mid-Turn Steering**: Uses `_session/steering` when advertised by the agent, with automatic cancel-and-resume fallback otherwise.

See [Harnesses & ACP Technical Guide (中文)](harness.md) and [AgentPark Native ACP Guide (中文)](agentpark-acp.md) for full details.
