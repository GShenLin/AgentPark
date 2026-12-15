# Real-time Computer Use

Activate the [Computer Use skill](computer-use.md) before requesting a bounded desktop task.

## Realtime sessions (Windows)

`start_realtime_session` leases one exact foreground HWND and a fresh, unmarked `window` screenshot.
Choose `crisp` for small prompts or `fast` for large controls. A reference can contain up to 8 MiB
of encoded binary data, and the service retains at most 48 MiB of references. An oversized or
evicted reference gives an explicit error when a local plan requires it. Coordinates are screenshot
pixels. This example uses a high-contrast template on the authorized screenshot of a test board.

```json
{"target":{"x":32,"y":48,"width":64,"height":64},
 "search":{"x":120,"y":20,"width":400,"height":160},
 "zone":{"x":200,"y":40,"width":120,"height":110},
 "anchor":{"x":32,"y":48,"width":64,"height":64},
 "control":"space","max_actions":6,"scales":[1.0],
 "tuning":{"paused":true,"threshold":0.92,"confirmations":2,"cooldown_ms":400,"hold_ms":100}}
```

The reference may be outside search. Track the strongest grayscale normalized correlation across up to
five explicit scales; require the center inside zone, optional fixed anchor, optional physical player hold,
and consecutive consistent detections. Repetitive textures, changing viewpoint and overlays can fool this
detector. It is not a semantic object classifier. Use only for harmless bounded actions. Mouse down is
at the CURRENT shared pointer in search, not at match center. No mouse warping or background input.
As with all shared input, another physical press of the same control can interfere. No text controls.

Optional `approach: {"key":"w","max_ms":2500,"overlap_ms":80}` allows a single movement segment
on a visibly clear path. It requires a fixed scene anchor, a direction distinct from the action
and player hold, and fresh control evidence. The default overlap of zero releases movement and
checks the action within the same tick. Positive overlap keeps movement active only during a
successful pulse and within both deadlines. The maximum is 500 ms. A confirmed cue at the start
skips movement. Missing or stale evidence, a revision change or the movement deadline abort an
active approach. A failed handoff releases movement. Read `movement_inputs`, `approach_aborted`,
`recent_inputs` and `handoff_gap_ms`. A negative gap gives the actual duration of simultaneous
input, and null means there was no movement-to-action handoff.

On a visibly clear diagonal approach, add a perpendicular direction for the first part of the walk.
For example, `{"key":"w","max_ms":1400,"diagonal":{"key":"a","duration_ms":210},"overlap_ms":80}`
starts W and A together. A releases after 210 ms or at confirmation, whichever comes first.
Only W can overlap the interaction. Both directions are part of one approach and require separate
authorization from the player hold and interaction. Any conflict before starting prevents movement.
The handoff metric uses the primary key release. The journal records both directions.

For keyboard interactions, optional `approach.turn` steers during the same walk and cue search.
Supply `area` (verified viewport), `dx`, `dy` (total relative movement), `duration_ms` and optional
`at_ms` from movement onset. Use screenshot coordinates for the area, crop-local for the gameplay
actor. The actor must have `move_relative` permission. The turn shares the timed path's ~125 Hz
sampling and catch-up, not a separate input writer. Confirmation discards remaining motion before
the interaction, even when movement overlaps it. `turn` reports dispatched dx/dy, samples and
coalesced points; these are not camera angles or proof of interaction.

A prompt that appears only on arrival can be calibrated in advance. Supply `remember_cue=true`
with a paused policy when the target is visible, then inspect live scores and the search crop.
Only the target and anchor templates (each up to 256×256 grayscale pixels) and their binding
metadata remain in the in-memory cue bank. End that session. Use the opaque `cue_id` with a **new**
foreground observation and the original target box, anchor box, control, agent, window, process,
root identity, bounds and profile. The current reference must still match the anchor. The search
and activation zone can change. Every input requires fresh live confirmations. Never reuse an
ambiguous icon for a different interaction. The bank holds 16 pairs for up to 15 minutes per pair.
Skill deactivation forgets the owner's pairs. Configure `finish_on_cap=true` to finish as soon
as all authorized pulses and any overlapping movement have released.

WGC exact handle → latest BGRA slot → local OpenCV + control context → latest decision → guarded pulse.
WGC is hardware-backed capture. A CPU copy survives the callback. Encoding and remote reviews run
outside dispatch. All local action, control probe, hook and capture timestamps share the high-resolution
`perf_counter` clock. `dispatch_age_ms` starts at the last qualifying callback. The first-match
metric includes confirmation but neither measures render, application processing or user-visible outcome.
`compositor_to_dispatch_ms` includes the delay before callback arrival, using the WGC timestamp (capped
at callback time). `stale_frames` counts late callbacks discarded before copying, `max_capture_delay_ms`
includes those drops, and `expired_evaluations` counts frames too old after detection. One late frame
does not end the session. Two seconds without a fresh evaluation still stops it. Frames captured before
a policy change cannot confirm it. Holds can end early on missing/stale (>80 ms from compositor)
evidence, revision, loss of focus or cancellation. The tool
reports progress until `duration_sec` elapses (default 15 seconds). By default reaching the action cap leaves
sampling active for feedback. A foreground or capture fault terminates the session.

Read metrics and up to four historical search crops with `read_realtime_session`. Local ROI history
evicts after 8 seconds or 24 MiB. `update_realtime_policy` uses revision compare-and-swap; patch only
tuning fields. Changing target, action, time or action budget requires stopping and observing again.
Free-text steering pauses; double Esc, Stop HUD, skill close and tool cancellation end the task.
Explicit `stop_if` permits up to eight asynchronous GPT_GSL reviews of up to three ROI samples each.
A finding pauses, never enables or changes an input. Delayed reviews can miss events. If cleanup is
incomplete, report the remaining workers or held input; do not retry automatically.

`python scripts/check_realtime_windows.py` is an opt-in real-input test. Leave the disposable board in
the foreground. It checks twelve visual transitions against the board's keydown and keyup messages.
Paint-to-keydown begins at the redraw request, not monitor scanout. `probe_skips` counts evaluations
with a control probe older than 100 ms. The controller reports `conflicts` per skipped decision when
the same key/button is already down, a requested player hold ended, or Ctrl/Alt/Win would combine with
the action. Shift, unrelated mouse buttons and motion are compatible with other inputs. A conflict
does not end a realtime session. The focus guard still prevents dispatch into a different window.

## Fast actor and local motion

The main agent selects the authorized goal, viewport and controls. FastDesktopActor makes visual
decisions. The shared `ReflexEngine` samples WGC frames, verifies player controls and runs the
controller. Only the thread owning the desktop lease can send input. It releases outstanding holds
before waiting for reporting or inference workers.

For a game inside an editor, inspect a clean foreground window image first. Pass `gameplay` to
`run_desktop_task` with the exact `window` and `observation_id` from that observation. Omit
`window_hint`. The following example shows the additional scope fields for a hypothetical viewport.
Measure them on the actual screenshot and include only controls authorized by the user.

```json
{
  "area": {"x": 20, "y": 80, "width": 1000, "height": 600},
  "anchor": {"x": 35, "y": 95, "width": 32, "height": 32},
  "threshold": 0.91,
  "controls": ["w", "a", "d", "f", "move_relative"],
  "max_ms": 4500
}
```

The model receives the crop with a local origin, the goal, steering and recent plan summaries.
Neither window lists, accessibility data nor the player journal go into this prompt. Keep the
area inside the game and select a distinctive HUD anchor that disappears outside it. The anchor
checks the selected scene, but cannot prove that overlays inside the game contain no private
information. A changing window or missing anchor prevents sharing. Callbacks and final results
carry historical crops without input credentials. Obtain another clean observation for direct input.

An optional `gameplay.cue_id` binds a previously calibrated E or F interaction. Its target and anchor
must lie within the crop and the control must be authorized. Include the intended interaction in
the goal. The model sees the crop-local target box and key. The opaque ID and saved templates
remain local. In this mode timed steps cannot press E or F. A reflex must use the bound control
and exact target. A permanent HUD icon matching that template inside the activation zone rejects
the plan. Exclude unrelated icons when selecting search and zone.

The optional controls `mouse_left` and `mouse_right` authorize timed gameplay button pulses.
Only enable known bindings. The scoped actor supplies the button and a duration of at least 50 ms,
and the host supplies the fixed viewport. The actor cannot replace that area or append a
button to a navigation continuation. A pulse can overlap a turn and movement in one batch.

The optional `gameplay.max_ms` limits a plan only when supplied. Otherwise a timed batch
runs to its last scheduled action. A reflex can specify `timeout_ms` to stop waiting for a cue.
Without a separate deadline it inherits the gameplay budget or the enclosing task deadline.
The task deadline (`timeout_sec`, default 90 seconds) applies across decisions and execution.

The actor has three ways to execute a plan.

* A timed batch overlaps holds and turns on one clock. In gameplay mode a missing anchor stops motion.
* A `reflex` plan specifies a visible target, search, zone, anchor, control and timeout. It may include
  the same bounded approach and overlap as a standalone session. The next decision uses a fresh frame.
* A timed batch with `continuation` starts a visual review on a frame captured during movement.
  The initial decision fixes the anchor, allowed controls, total `max_ms` and `review_at_ms` relative
  to the first directional press. The review can stop, finish at the planned boundary or append once.
  An identical direction across that boundary stays held. Other keys retain separate edges.
  Both segments must finish within the declared `continuation.max_ms`. A missing or late decision cannot extend
  the original release deadline. A new steering revision cancels both the review and remaining motion.

The review counts against `max_steps`. Reserve calls for visual confirmation. Inspect
`turn_timings[].reflex` for frame rate, stop reason, `carried` directions, `headroom_ms`
(time remaining at proposal arrival) and continuation outcome. Request time can exceed the
available motion budget. Never infer completion from a dispatched plan.
