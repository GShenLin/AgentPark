# Open-Source Acknowledgments & Engineering Inspirations

**English** · [中文版](ACKNOWLEDGMENTS.zh.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/agentpark-10-repo-evolution-en.png" />
    <source media="(prefers-color-scheme: light)" srcset="assets/agentpark-10-repo-evolution-en-light.png" />
    <img src="assets/agentpark-10-repo-evolution-en-light.png" alt="AgentPark 10-Repo Open-Source Architecture Evolution Scorecard" width="100%" />
  </picture>
  <br />
  <sub>
    HD Posters: <a href="assets/agentpark-10-repo-evolution-en-light.png">English Light</a> ·
    <a href="assets/agentpark-10-repo-evolution-en.png">English Dark</a> ·
    <a href="assets/agentpark-10-repo-evolution-light.png">中文浅色版</a> ·
    <a href="assets/agentpark-10-repo-evolution.png">中文深色版</a>
  </sub>
</p>

AgentPark's engineering evolution draws inspiration from outstanding open-source work across the AI Agent and Coding Harness ecosystem. We performed forensic code-level audits and head-to-head local benchmarks on ten flagship projects, absorbing only their highest-ROI architectural patterns through **clean-room, independent re-implementations** tailored to AgentPark's cross-platform runtime (Windows / Linux / Android) and strict performance contracts.

We extend our sincere gratitude to the authors and maintainers of every project listed below.

> **Clean-Room & Attribution Notice**: Every module listed in AgentPark below was independently designed and implemented against AgentPark's own interfaces and contracts without copying upstream source code. Attribution reflects high-level architectural concepts, protocol patterns, and engineering trade-offs.

---

## 1. OpenAI Codex (`openai/codex`)

- **Repository**: https://github.com/openai/codex
- **License**: Apache-2.0
- **Engineering Inspirations**:
  - **Thread-scoped dynamic tool protocol** (inspired by TypeScript SDK dynamic tools PR `#70272`): immutable tool schemas per thread, `callId` deduplication and idempotency, sanitized exception isolation (never leaking host tracebacks to the model), JSON-RPC nesting depth caps and lone UTF-16 surrogate guards, plus per-`callId` cancellation on `item/completed` and turn exit.
- **AgentPark Clean-Room Implementation**:
  - `nodes/codex_node/runtime/dynamic_tools.py`
  - `nodes/codex_node/runtime/server_requests.py`, `app_server_client.py`, `active_turn.py`, `session_manager.py`

---

## 2. Claude-Mem (`thedotmack/claude-mem`)

- **Repository**: https://github.com/thedotmack/claude-mem
- **License**: Apache-2.0
- **Engineering Inspirations**:
  - **Three-tier progressive memory disclosure (`Search → Timeline → Batch Read`)**: return compact indexes first, then expand temporal context and full entries on demand to prevent context bloat.
  - **Pre-write secret redaction**: intercept API keys, JWTs, private keys, and Bearer/Basic credentials before persistence.
- **AgentPark Clean-Room Evolution**:
  - Built zero-daemon on native SQLite FTS5 dual-indexing (`unicode61` BM25 + `trigram` CJK/substring) with `stat`-signature zero-read incremental sync and prefiltered redaction, achieving **62×–64× end-to-end speedup** (**263×–415× SQL core**) and lifting multi-word recall from `0% → 100%`.
  - `src/long_term_memory/fts_index.py`, `privacy.py`, `sources.py`, `retrieval.py`, `tools.py`

---

## 3. OpenViking (`volcengine/OpenViking`)

- **Repository**: https://github.com/volcengine/OpenViking
- **License**: AGPL-3.0
- **Engineering Inspirations**:
  - **Tiered context summarization (`L0 / L1 / L2`)**: adapt retrieval detail levels to the remaining token budget so breadth and depth stay balanced.
- **AgentPark Clean-Room Evolution**:
  - Independently designed a zero-LLM breadth-first-then-depth token budgeter (`full → overview → abstract → ref`) with a cross-turn `RecallLedger`, lock-free inode-cached SQLite reads, and batch SQL hydration — cutting Top-20 injected prompt tokens by **83.6%** while nearly halving latency.
  - `src/knowledge/context_budget.py`, `database.py`, `retrieval.py`, `contracts.py`

---

## 4. Pi (`earendil-works/pi`)

- **Repository**: https://github.com/earendil-works/pi
- **License**: MIT
- **Engineering Inspirations**:
  - **Bounded streaming I/O and spill-to-disk**: stream large files in bounded chunks and cap process output buffers in O(1) memory with temp-file overflow.
  - **Exact-first, unique-fuzzy-fallback patch matching** preserving original CRLF/LF line endings and BOM.
  - **Append-only Tree JSONL session branching**: branch in place from any historical node, switch branches, store branch summaries, apply branch-local context edits, and attach navigation labels.
- **AgentPark Clean-Room Evolution**:
  - Added deadlock-free sorted canonical file mutation locks, transactional cross-process locking with atomic persistence, an O(1) adjacency index (**1,098.7× faster** child lookup on 5,000 nodes), **523× lower RAM** on 30 MB minified file reads, **279× lower RAM** on 40 MB console bursts, and full REST APIs.
  - `functions/file_read_tools.py`, `console_output_accumulator.py`, `file_mutation_lock.py`, `patch_matching.py`
  - `src/node_storage/session_tree_model.py`, `src/node_storage/session_tree.py`, `src/web_backend/node_session_tree_api.py`

---

## 5. OpenCode (`anomalyco/opencode`)

- **Repository**: https://github.com/anomalyco/opencode
- **License**: MIT
- **Engineering Inspirations**:
  - **Shadow Git object-store snapshots**: capture restorable workspace checkpoints without polluting user `git status` or commit history.
  - **Algebraic permission policy (`deny > ask > allow`)** and smart patch-miss diagnostics.
  - **Deterministic context-overflow degradation (`flattenAndDropOldest`)**: degrade oldest exchanges deterministically on context-window overflow instead of crashing.
- **AgentPark Clean-Room Evolution**:
  - Built an `objects/info/alternates` shadow Git store with zero-spawn clean turns, surgical `restore()`, and TTL/max-count GC; replaced regex wildcards with a two-pointer linear matcher (**1,865× faster**, zero ReDoS) with strict `override` vs `fallback` precedence; implemented a 5-level CJK-aware deterministic overflow degrader preserving atomic `tool_call`/`tool_result` pairs.
  - `src/workspace_git/shadow_snapshot.py`, `src/permissions/policy.py`, `src/conversation_context/overflow_degradation.py`, `functions/patch_matching.py`

---

## 6. Hermes Agent (`NousResearch/hermes-agent`)

- **Repository**: https://github.com/NousResearch/hermes-agent
- **License**: MIT
- **Engineering Inspirations**:
  - **Prompt-injection & Unicode smuggling scanning** plus differential baseline threat checks for skill changes.
  - **Programmatic Tool Calling (PTC)**: orchestrate multiple host tool calls inside a constrained Python runtime to slash LLM round-trips and intermediate context tokens.
  - **Prompt-cache-invariant memory snapshots, write circuit breakers, and guarded skill self-evolution** (`ContextVar` read-before-write + `pending` staging queue).
- **AgentPark Clean-Room Evolution**:
  - Proved bounded regex width at import time (`getwidth() <= 4096`) with an ASCII C-speed fast path (**347.8× faster** than Hermes on 1 MB clean text, zero ReDoS); upgraded short-lived execution into a persistent authenticated PTC kernel with env scrubbing, `_CellAuthority` retirement, Windows parent-death watchdog, and hot-reload module staleness detection (**20 host RPC calls in 113.65 ms**).
  - `src/permissions/threat_scanner.py`, `src/ptc/env_policy.py`, `kernel_worker.py`, `code_kernel.py`
  - `src/long_term_memory/store.py`, `retrieval.py`, `service.py`, `tools.py`, `src/skills/evolution_gate.py`

---

## 7. Superpowers (`obra/superpowers`)

- **Repository**: https://github.com/obra/superpowers
- **License**: MIT
- **Engineering Inspirations**:
  - **Prompt KV-cache prefix stability & worker session isolation**: avoid mutating message index 0 when toggling skills mid-conversation, and suppress interactive controller skills in worker sub-sessions.
  - **Structural skill hygiene linting & anti-spoiler descriptions**: enforce `SKILL.md` size limits against post-compaction truncation, ban dev/test artifacts inside live bundles, verify relative links, and warn against workflow spoilers in trigger descriptions.
  - **Untrusted transcript boundaries (`Evidence, not instructions`) and bounded dual-verdict multi-agent review**: enforce `Spec + Quality` reviews, explicit `base..head` diff handoffs, and rework circuit breakers.
- **AgentPark Clean-Room Evolution**:
  - Replaced shell scripts with a pure-Python linter wired into `doctor` and the Skill Evolution Gate (**52.7 ms** full workspace scan), raised mid-turn skill-toggle KV prefix hit rate from **0% → 100%**, and persisted strongly-typed `ReviewVerdict` and rework limits natively in SQLite.
  - `nodes/agent_skill_activation.py`, `nodes/agent_node.py`, `src/skills/lint.py`, `src/skills/evolution_gate.py`, `src/cli_commands/doctor.py`
  - `src/agent_groups/review_contracts.py`, `contracts.py`, `delegation.py`, `delegation_results.py`

---

## 8. DeerFlow (`bytedance/deer-flow`)

- **Repository**: https://github.com/bytedance/deer-flow
- **License**: MIT
- **Engineering Inspirations**:
  - **Request-time self-healing for dangling `tool_call` / orphan `tool_result` histories** after cancellations, crashes, or branch switches.
  - **Safety & output-length `finish_reason` / `stop_reason` guard** preventing execution of truncated tool calls and empty refusal cascades.
  - **Multi-layer tool loop & stagnation detection** (write-epoch invalidation, period-2/3 ping-pong error cycles, argument-jitter stagnation, warn → hard-stop).
  - **Deferred MCP tool schema discovery (`tool_search`)**, workspace **Read-Before-Write hash gate**, and outbound **superseded `write_file` payload elision**.
- **AgentPark Clean-Room Evolution**:
  - Zero LangGraph/LangChain dependencies and zero 61-middleware chain overhead: cut 40-tool MCP initial schema payload by **96.1%**, cut 20-turn coding history write payloads by **74.9% in 0.791 ms**, and secured `tool_search` regexes with compile-time bounded widths.
  - `src/providers/tool_turn_protocol.py`, `finish_reason_guard.py`, `tool_loop_guard.py`, `write_payload_elision.py`, `openai_chat_runtime.py`, `claude_chat_runtime.py`, `tool_call_runtime.py`
  - `src/tool/deferred_tool_search.py`, `base_tool.py`, `nodes/agent_mcp_loader.py`, `functions/file_read_guard.py`, `file_read_tools.py`, `file_write_tools.py`

---

## 9. Browser-Use (`browser-use/browser-use`)

- **Repository**: https://github.com/browser-use/browser-use
- **License**: MIT
- **Engineering Inspirations**:
  - **Batch hysteresis image pruning**: preserve desktop screenshots in place until `PRUNE_IMAGES_AT` is exceeded, then prune in one sweep down to `KEEP_IMAGE_RESULTS` to protect Prompt KV Cache prefixes.
  - **Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)** for atomic subprocess-tree cleanup.
  - **Interactive UIA compaction, `*` new-control diff markers, and 80/20 head-tail truncation** so dialog footer buttons are never clipped.
  - **Encoding-aware secret redaction** (JSON/HTML/URL/Hex/reversed/3-offset Base64 cores), **strict vision image normalization** (`I;16`, `P`/`PA`, `MPO`, RGBA-on-white JPEG), and **WHATWG URL/domain guardrails**.
- **AgentPark Clean-Room Evolution**:
  - Lifted 20-turn desktop vision KV-cache prefix hit rate from **0% → 94.7%**, reduced 1080p resized screenshot payload by **3.8×**, and eliminated Windows PTC grandchild leaks with pure `ctypes` Job Objects.
  - `src/providers/tool_image_input.py`, `src/ptc/kernel_worker.py`, `code_kernel.py`, `src/computer_use/windows_uia.py`, `fast_actor/prompt.py`
  - `src/long_term_memory/privacy.py`, `src/tool/tool_result_processing.py`, `src/permissions/domain_policy.py`

---

## 10. Pydantic AI (`pydantic/pydantic-ai`)

- **Repository**: https://github.com/pydantic/pydantic-ai
- **License**: MIT
- **Engineering Inspirations**:
  - **Cross-provider JSON Schema transformation pipeline**: bounded `$defs`/`$ref` inlining with cycle detection, RFC 6901 local pointer resolution, Gemini nullable type-list normalization and constraint folding, plus OpenAI strict mode and Claude normalization.
  - **Unified HTTP retry scheduling**: strict retryable status-code gating (never retrying deterministic 400/401/403/404), `Retry-After` / `x-should-retry: false` compliance, and jittered capped backoff.
  - **JSON-Schema tool argument validation with `ModelRetry` self-correction**: empty `referencing.Registry()` anti-SSRF guard, `pydantic_core` Rust linear regex anti-ReDoS engine, double-encoded JSON coercion for weaker models, and per-tool retry caps.
  - **Barrier-aware `sequential` tool execution & non-mutating `prepare_tools` hooks**.
- **AgentPark Clean-Room Evolution**:
  - Preserved AgentPark's `CurlHttpTransport` boundary with zero SDK bloat: fixed active Gemini `["string", "null"]` crashes and 4xx retry bugs across Claude/Gemini/ModelRecovery at **45 µs/call** schema transform and **51 µs/call** Rust-regex validation.
  - `src/providers/tool_schema_transform.py`, `gemini_function_runtime.py`, `openai_chat_runtime.py`, `claude_chat_runtime.py`
  - `src/providers/provider_errors.py`, `http_retry_advice.py`, `claude_stream_runtime.py`, `gemini_agent.py`, `model_recovery.py`
  - `src/tool/tool_arg_validation.py`, `tool_execution_result.py`, `base_tool.py`, `src/providers/tool_call_execution.py`

---

> This document is maintained continuously as AgentPark's architecture evolves.
