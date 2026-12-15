# Computer Use

Select the `computer-use` skill and a provider that supports tools and image input.
The model initially sees the skill description, current state, and entrypoint path.
`activate_skill("computer-use")` activates desktop tools for the current user turn. The next user
message starts inactive. `deactivate_skill` removes them early; shared tools remain while another
active skill or explicit node configuration needs them. Reading files does not activate skills.
Skill-owned MCP tools follow the same lifecycle; current runtime state takes precedence over history.

## Read-only collaboration (local Windows)

Start a new backend process after updating the Python modules. Enable `computer-use` on the agent.
Example user request: “我自己操作游戏。只观察这个窗口 60 秒，允许用 GPT_GSL 分析，看看菜单有没有闪烁，不要接管鼠标，也不要存盘。”

1. Discover the exact target via `list_windows`. Pass its identity to `start_window_watch`.
   With no `question`, samples stay in the in-memory ring unless read or exported. A nonempty
   question explicitly enables `GPT_GSL` / `gpt-6.1-terra` via the existing fast actor configuration.
   The required Electron HUD indicates the mode. If unavailable, install the existing desktop dependencies
   (`npm ci --prefix desktop/node-window`). The watch fails closed without its HUD or Escape monitor.
2. On the `running` result, keep the `task_id`. `read_window_watch(task_id, wait_for="review", after=0)`
   waits for a review; `finding` waits for positive evidence. `frame` waits for a sequence number greater
   than `after`. A read timeout (`ready=false`) does not stop sampling. `read_tool_task` reports progress.
3. Read a retained interval while active: `read_window_watch(task_id, seconds=5, limit=4, keyframes=true)`.
   A positive limit transfers images to the main model. Up to four ordered samples are returned. Keyframe mode
   keeps the endpoints and largest adjacent luma changes, not semantic events. With `end_seq` the interval ends
   at a particular retained sample. `export=true` writes **all retained samples in that interval** plus
   `timeline.json` as a new ZIP under the agent working directory. Only export when requested.
4. With permission, `annotate_window_watch(task_id, seq, shapes)` accepts normalized window-relative ellipses,
   arrows and text; `shapes=[]` clears. A static marker lasts 1–10 seconds; it does not track motion. Drawing
   requires unchanged bounds, foreground ownership and one containing display. Capture-excluded overlay content
   is not part of the model's screenshot. Do not present an overlay acknowledgement as verified placement.
5. `stop_tool_task(task_id)` cancels; `wait_tool_task` confirms completion. User Stop on the HUD or double-Esc
   returns `interrupted_by_user`. Check `cleanup_status`: `incomplete` means capture stopped but the review
   worker did not exit within five seconds (`review_worker_stopped=false`). Other stop paths report this as
   `cancellation_failed`. Do not assume an in-flight model request was withdrawn or start a replacement task.
   Normal expiry reports statistics and completed reviews. Buffer access ends on
   stop, expiry, skill removal or run cleanup. Explicit ZIP exports and data already returned to providers/tools
   have separate lifetimes. The watch cannot authorize input or issue an `observation_id`.

The observation task samples a single exact HWND with PrintWindow and revalidates process identity. No full-screen
fallback or activation. A session lasts 5–300 s (default 60); target rate 1–15 FPS (default 5); retention 1–60 s
(default 30), limited to 32 MiB of JPEG data, max edge 1280. Inspect `effective_fps`, `evicted`, `capture_ms`,
`encode_ms` and timestamps. PrintWindow may miss hardware-rendered content. Check for frozen or black frames.
`delta` is a thumbnail brightness difference, not a bug verdict. There is no fixed frame-rate guarantee.

One review worker sends up to four frames per request, never queues pending batches and never receives an action
tool. It waits 2–60 s (default 5) before each request and makes at most 1–12 requests (default 4). The review
reports session sequence numbers, sample times and `model_ms`. A steering revision supersedes older pending
results and wakes the reviewer immediately without resetting the call budget. A reviewer cancellation without
session cancellation or a new revision is a failure, not a retry. This is sampled image inference, not a continuous video/audio model.

### Interruptible control

The input monitor must start before the control HUD. `run_desktop_task` refuses to proceed if either cannot
start or the HUD cannot confirm visibility. A failed monitor also blocks direct input, launch and activation.

`run_desktop_task(background=true)` reports its task ID before completion. Use `steer_desktop_task(task_id,
instruction)` for a user correction, or `stop_tool_task` to cancel. A steering change invalidates the old decision,
interrupts remaining steps cooperatively and requests fresh state. Already dispatched input cannot be undone.
`turn_timings` measures observation, decision and execution (including post-input refresh). Voice steering uses
the same revision mechanism. Chat corrections need to reach the agent and be relayed; they are not a hardware
emergency stop. Background mode is **not** a virtual input device. The service excludes control while watching;
this is a process-local policy, not a lock against unrelated applications or other AgentPark processes.

`python -X utf8 scripts/check_window_watch.py` exercises a disposable non-activating counter window and history.
Add `--live` to send a single batch of **synthetic** window samples through the configured GPT_GSL provider.

## Observe and act

1. `list_apps` / `list_windows`: discover applications and select an exact window.
2. `get_window` reacquires its identity; `activate_window` restores/focuses it and returns a fresh state.
3. `get_window_state`: inspect the PNG screenshot and, with `include_text=true`,
   UI Automation controls, focus, supported control values and selected text.
4. Call one of `click`, `drag`, `scroll`, `press_key`, `type_text`, `set_value`,
   or `perform_secondary_action`, passing the returned window and observation ID.
5. Inspect the fresh screenshots/state returned by that same action call before
   choosing another action. Use the new observation ID; a separate observation call
   is needed only when the returned snapshot is insufficient or has become stale.

`get_window_state` options persist through automatic post-action refreshes.
`settle_ms` defaults to 200 (range 0–3000), is cancellable, and applies before each
snapshot. This delay allows ordinary UI updates but does not certify animation or
background loading completion (`render_complete_verified=false`). It is an AgentPark
policy, not a reproduced or verified Codex timing constant.

If refresh fails after input, the result reports `phase=post_action_observation`,
`input_dispatched=true`, `observation_available=false`, and the actual error.
Do not replay the input merely because the refresh failed. Reacquire/observe the
window to determine what happened. Failed input and refresh invalidate old IDs.

Window discovery includes untitled popups. Identities also include descriptive class,
owner, GUI thread, enabled, foreground, tool-window and non-activating-window fields;
these descriptive fields are refreshed, not used as process identity credentials.
Every observation reports native input-queue focus and `related_windows` from the
same process. `include_related=true` also captures at most three transient windows
with a native owner relation or tool windows in the same GUI thread. `screenshots`
contains up to four images, each with exact window identity, local bounds, a screenshot
ID and observation ID. `related_states` carries per-window focus/accessibility.
Use those per-window credentials for input; a main-window ID does not authorize a
popup click. Any input consumes the entire prior snapshot group. Clicking a popup
observed with its parent refreshes the original parent, including when the popup closes.
Uncaptured related windows remain discovery hints, not implicit input targets.
Omitted window IDs and per-popup observation errors are explicitly returned.

For a primary tool window unsupported by PrintWindow, explicitly request
`capture_mode="visible_region"`. This captures the selected window's on-screen
rectangle, including anything covering it. It does not activate the window or
automatically replace a failed PrintWindow capture. With `include_related=true`, related tool
windows use this visible-region mode by contract, without first attempting PrintWindow.
Other related windows use the selected capture mode. Coordinate hit checks still reject
clicks covered by another window. Non-activating popups may receive pointer input
while their own GUI thread is foreground; keyboard input must still belong to the
selected window. Activation preserves the child focus of an already active window
and waits for native foreground activation to complete when switching windows.

`input_dispatched=true` and `result_verified=false` mean only that the input was
sent. Inspect the returned observation to verify the application result. A custom-drawn
application may expose only a root UIA window, which cannot identify its internal
search field versus canvas. Native focus detects HWND changes, not private widget
changes inside one HWND; visual verification remains necessary.

Example arguments (copy the actual window and IDs from tool results):

```json
{"window": {"id": 123, "app": "process:C:\\Example\\editor.exe", "pid": 456, "process_started": "copy actual timestamp"}, "include_text": true}
```

Window identity includes HWND, process executable, PID and process creation time.
Coordinates are relative to the returned window image; the backend adds its actual
screen origin, including negative coordinates on secondary monitors. Scroll uses
Windows wheel units: 120 is one notch; positive Y is down and positive X is right.

Observations expire after 60 seconds, belong to one Agent instance, and are consumed
by input attempts. Refreshing replaces the owner's previous snapshot group even when
the refresh fails. Window movement, process replacement, changed keyboard focus,
and controls that moved or disappeared require another observation. Coordinate
actions require a screenshot. UIA actions resolve runtime identities, not a fresh
enumeration with potentially changed indices. Screenshots use PrintWindow with the exact
HWND for ordinary windows; capture errors are surfaced without automatically switching
capture modes. Image results are extracted into an ordered `images` tuple in the tool
execution protocol. All provider paths forward every image in order, and base64 payloads
are redacted from textual tool output; screenshot metadata identifies the images.

## Pointer feedback on action screenshots

After successful click/scroll/drag dispatch, the backend returns typed `PointerFeedback`
containing the exact screen coordinates passed to native input (including UIA-resolved
click points). The observation renderer draws X markers on a copy of each returned frame,
with local coordinate labels, cyan drag start and orange drag end. A two-axis 50 px ruler
has ticks exactly 10 native image pixels apart. PNG dimensions and input coordinates
are unchanged. This only annotates returned images; it does not draw over the live app.

`dispatched_pointer_points` retains the screen coordinates in the receipt, even if the
subsequent observation fails or screenshots were disabled. Each screenshot's
`action_overlay` reports local coordinates, visibility and ruler metadata. Mapping uses
the post-action frame origin, including negative desktop origins and parent refresh after
a popup closes. Out-of-frame points are reported without edge clamping; windows smaller
than 100 px on either axis omit the ruler explicitly. No overlays persist to an independent
`get_window_state` or non-pointer action. No pointer position is invented for keyboard
input or UIA semantic actions. Failed/partial input does not claim a completed annotation.

An X is a historical dispatched coordinate, not measured hit accuracy. Moving content,
scrolling and menus can change what lies under that coordinate. Compare targets in the
new frame; do not blindly compensate using an old layout. The skill teaches this distinction
and checking both drag endpoints. Image labels identify overlays as tool feedback.

## Configuration and runtime

Requires an interactive Windows desktop and the dependencies in `pyproject.toml`:
`comtypes`, `pywin32`, `Pillow`, and their
native dependencies. Install with
`python -m pip install -e .`. The backend imports lazily, allowing other AgentPark
features to run on other platforms. Computer Use itself reports unsupported there.

UI Automation calls go directly through `comtypes` to Windows `UIAutomationCore.dll`.
`windows_uia_native.py` owns COM initialization, pattern interfaces, property decoding
and cleanup; `windows_uia_runtime.py` runs those operations on one dedicated MTA
thread and checks that only plain data crosses back to callers. `windows_uia.py`
owns observation traversal, identity/focus checks and guarded actions. COM pointers
and original worker tracebacks must never escape that thread. The comtypes library
is imported on the requesting thread before starting the explicitly initialized MTA.

This path does not import `pywinauto` or Pythonwin's `win32ui`. The latter's static
type initialization raced with another thread's garbage collection in the
2026-10-31 backend crash. Removing that import path addresses the observed cause;
GC is not disabled and there is no legacy backend fallback. The frozen executable
also excludes both retired modules. Unsupported UIA patterns are reported explicitly;
provider disconnection, timeout and interface-contract failures remain errors.

Computer Use can access all applications discoverable by the Windows backend.
Use `aumid:` IDs returned by `list_apps` to launch installed applications, or a
`process:` ID containing an existing absolute `.exe` path. Resulting windows use
`process:` IDs.

All AgentPark processes in a Windows session share a desktop input mutex and an
observation epoch. One input invalidates older observations in other processes.
This serializes AgentPark operations; it does not prevent a person or unrelated
automation program from using the desktop. Foreground, bounds, and hit-target
checks run during native input. Unicode input uses UTF-16 SendInput, including
Chinese and surrogate pairs. Keyboard and mouse buttons are released in cleanup.

These tools use cooperative cancellation. Tool reporting intervals do not cancel a task.
A Windows/UIA call blocked inside another application can delay completion.
PrintWindow acquisition requests a progress report after eight seconds; UIA traversal has
element, depth, text and time budgets, reported with `truncated` when reached.
Individual external COM calls cannot be forcibly interrupted by those budgets.
Password controls are excluded from text and semantic input operations. Elevated,
protected, minimized, or unavailable windows can require activation or reject access.

## Codex alignment boundary

The alignment is in the interaction contract: ordinary Agent tool orchestration,
explicit apps/windows, window observations, optional UIA text, screenshot/control
targeting, native Unicode input, and observable results for the next model step.
The implementation in `src/computer_use/` is independent. It does not embed Codex's
installed proprietary native backend, reproduce its Guardian service, or implement
its browser CUA REPL. `observation_id`, one-action invalidation, and wheel-unit scrolling
are explicit local contract differences.
The adopted interaction design is one action plus immediate observation in a single
model-facing call, bounded multi-image observations, and explicit recovery after failure.

## Validation

`python -m pytest tests/test_computer_use_service.py -q` checks stale observation
rejection, process identity, application discovery and launch, image forwarding,
cancellation, configured timeout cleanup and cross-service observation invalidation.

`python -X utf8 scripts/check_computer_use_windows.py` creates a disposable native
window and exercises actual PrintWindow, UIA and SendInput through registered tools. It
closes only its own fixture window. This is opt-in because it moves focus/cursor.
It does not claim coverage of every external application or multiple-monitor DPI.
It additionally checks UIA document/selection text, password masking, toggle,
list selection and combo-box expansion/collapse, and rejects retired backend imports.
If Windows denies foreground activation, use `--wait-for-activation` and activate
the disposable fixture within 60 seconds. This only coordinates the test; it does
not bypass or relax the production foreground guards.
It also verifies automatic action refresh, a multi-image observation containing an
untitled non-activating popup, and clicking/closing that popup followed by parent refresh.
`tests/test_computer_use_observation_loop.py` covers these contracts with deterministic
scenes, including refresh errors, cancellation, image forwarding and capture bounds.

`python -X utf8 scripts/check_uia_gc_stress.py --output .runtime/uia-gc-stress.json`
starts ten fresh Python processes. Each performs twenty MTA initialization/cleanup
cycles and 160 queries while another thread collects garbage. Four pooled callers
race their first request and must share one runtime. Import hooks reject
`pywinauto`/`win32ui`; the probe also checks the native DLL is absent and UIA worker
threads have exited. It does not move focus or manipulate user windows. This is
a bounded regression for the identified race, not proof against every native crash.

Validated on 2026-10-31 with Windows x64, CPython 3.12.8, comtypes 1.4.16 and
pywin32 312: the complete disposable-window smoke test passed, and all ten cold
GC-stress processes exited normally (200 MTA lifecycles, 1,600 queries). The
computer-use and tool-reporting suites passed 108 tests; the HTTP transport
boundary check passed separately. The installed pywin32 files were not patched.
The frozen build exclusion is configured here but a full frozen executable was
not built as part of this validation.
