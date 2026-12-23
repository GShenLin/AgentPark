use crate::annotation_lease::{
    clear_overlay_ops, deliver_or_terminate_locked, hide_hud_ops, AnnotationHostOps,
    CommandCleanupState, LeaseLifecycle, LeaseState, PollStep,
};
use crate::annotations_hud::hud_update_script;
use crate::win32_native::DisplayInfo;
use serde_json::{json, Value};
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::oneshot;

#[cfg(test)]
#[path = "annotation_commands_tests.rs"]
mod tests;

struct InflightDrawGuard {
    state: Arc<LeaseState>,
    id: String,
    armed: bool,
}

impl InflightDrawGuard {
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for InflightDrawGuard {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        if let Ok(mut guard) = self.state.lifecycle.lock() {
            guard.inflight_draw_overlay_hidden = false;
            if let Ok(mut pending) = self.state.pending.lock() {
                pending.remove(&self.id);
            }
        }
    }
}

struct PendingDraw {
    rx: oneshot::Receiver<Result<(), String>>,
    display_id: String,
    duration: u64,
    cleanup: CommandCleanupState,
    inflight_guard: InflightDrawGuard,
}

enum PhaseOneOutcome {
    Done(PollStep),
    AwaitPaint(PendingDraw),
}

fn finish_command_error_locked(
    guard: &mut LeaseLifecycle,
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
    id: &str,
    is_hud: bool,
    mut err: String,
    mut cleanup: CommandCleanupState,
) -> PollStep {
    if !is_hud && !cleanup.overlay_already_hidden {
        cleanup.overlay_already_hidden = true;
        if let Err(clear_err) = clear_overlay_ops(state, ops) {
            err = format!("{err}; overlay cleanup failed: {clear_err}");
        }
    }
    deliver_or_terminate_locked(
        guard,
        state,
        ops,
        &json!({ "id": id, "ok": false, "error": err }),
        cleanup,
        1,
    )
}

fn validate_draw_request<'a>(
    ops: &impl AnnotationHostOps,
    input: &'a Value,
) -> Result<(DisplayInfo, &'a Value, u64), String> {
    let display_id = input
        .get("display_id")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "Selected display is no longer connected.".to_string())?;
    let display = ops
        .enumerate_displays()
        .into_iter()
        .find(|d| d.id == display_id)
        .ok_or_else(|| "Selected display is no longer connected.".to_string())?;
    let drawing = input
        .get("drawing")
        .ok_or_else(|| "Invalid drawing.".to_string())?;
    let shapes = drawing
        .get("shapes")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "Invalid drawing.".to_string())?;
    let duration = drawing
        .get("duration_seconds")
        .and_then(|v| v.as_u64())
        .filter(|&d| (1..=60).contains(&d))
        .ok_or_else(|| "Invalid drawing.".to_string())?;
    if shapes.len() > 12 {
        return Err("Invalid drawing.".to_string());
    }
    Ok((display, drawing, duration))
}

fn start_command_locked(
    guard: &mut LeaseLifecycle,
    state: &Arc<LeaseState>,
    ops: &impl AnnotationHostOps,
    id: &str,
    input: &Value,
) -> PhaseOneOutcome {
    if let Some(exit_code) = guard.terminated_exit_code {
        return PhaseOneOutcome::Done(PollStep::Stop { exit_code });
    }
    if !guard.executed_ids.insert(id.to_string()) {
        return PhaseOneOutcome::Done(PollStep::Continue);
    }

    let action = match input.get("action").and_then(|v| v.as_str()) {
        Some(a) if matches!(a, "ping" | "clear" | "draw" | "hud") => a,
        _ => {
            return PhaseOneOutcome::Done(finish_command_error_locked(
                guard,
                state,
                ops,
                id,
                false,
                "Unknown annotation command.".to_string(),
                CommandCleanupState::default(),
            ));
        }
    };

    let mut cleanup = CommandCleanupState::default();

    if action == "hud" {
        let visible = input.get("visible").and_then(|v| v.as_bool()).unwrap_or(false);
        let res = if visible {
            let displays = state.displays.lock().unwrap().clone();
            ops.ensure_hud_window(&displays)
                .and_then(|()| ops.eval_hud(&hud_update_script(input)))
                .and_then(|()| ops.show_hud())
                .map(|()| {
                    state.hud_visible.store(true, Ordering::SeqCst);
                    true
                })
        } else {
            cleanup.hud_already_hidden = true;
            hide_hud_ops(state, ops).map(|()| false)
        };
        return PhaseOneOutcome::Done(match res {
            Ok(hud_visible) => deliver_or_terminate_locked(
                guard,
                state,
                ops,
                &json!({ "id": id, "ok": true, "hud_visible": hud_visible }),
                cleanup,
                1,
            ),
            Err(err) => finish_command_error_locked(guard, state, ops, id, true, err, cleanup),
        });
    }

    if action == "clear" {
        cleanup.overlay_already_hidden = true;
        if let Err(err) = clear_overlay_ops(state, ops) {
            return PhaseOneOutcome::Done(finish_command_error_locked(
                guard, state, ops, id, false, err, cleanup,
            ));
        }
    }

    if action == "draw" {
        let (display, drawing, duration) = match validate_draw_request(ops, input) {
            Ok(v) => v,
            Err(err) => {
                return PhaseOneOutcome::Done(finish_command_error_locked(
                    guard, state, ops, id, false, err, cleanup,
                ));
            }
        };
        cleanup.overlay_already_hidden = true;
        if let Err(err) = clear_overlay_ops(state, ops) {
            return PhaseOneOutcome::Done(finish_command_error_locked(
                guard, state, ops, id, false, err, cleanup,
            ));
        }
        let draw_action = drawing.get("action").and_then(|v| v.as_str()).unwrap_or("");
        if draw_action == "replace" {
            if !ops.has_overlay_window() {
                return PhaseOneOutcome::Done(finish_command_error_locked(
                    guard,
                    state,
                    ops,
                    id,
                    false,
                    "Annotation overlay window missing.".to_string(),
                    cleanup,
                ));
            }
            if let Err(err) = ops.set_overlay_bounds(display.physical_bounds) {
                return PhaseOneOutcome::Done(finish_command_error_locked(
                    guard, state, ops, id, false, err, cleanup,
                ));
            }
            let viewport = json!({
                "width": display.dip_bounds.width,
                "height": display.dip_bounds.height,
            });
            let (tx, rx) = oneshot::channel::<Result<(), String>>();
            state.pending.lock().unwrap().insert(id.to_string(), tx);
            let msg = json!({ "id": id, "drawing": drawing, "viewport": viewport });
            let script =
                format!("window.__apAnnotationReceive && window.__apAnnotationReceive({msg})");
            if let Err(err) = ops.eval_overlay(&script) {
                state.pending.lock().unwrap().remove(id);
                return PhaseOneOutcome::Done(finish_command_error_locked(
                    guard,
                    state,
                    ops,
                    id,
                    false,
                    format!("Failed to dispatch annotation drawing: {err}"),
                    cleanup,
                ));
            }
            guard.inflight_draw_overlay_hidden = true;
            return PhaseOneOutcome::AwaitPaint(PendingDraw {
                rx,
                display_id: display.id,
                duration,
                cleanup,
                inflight_guard: InflightDrawGuard {
                    state: state.clone(),
                    id: id.to_string(),
                    armed: true,
                },
            });
        } else if draw_action != "clear" {
            return PhaseOneOutcome::Done(finish_command_error_locked(
                guard,
                state,
                ops,
                id,
                false,
                "Invalid drawing action.".to_string(),
                cleanup,
            ));
        }
    }

    let disp = state.drawing_display.lock().unwrap().clone();
    PhaseOneOutcome::Done(deliver_or_terminate_locked(
        guard,
        state,
        ops,
        &json!({
            "id": id,
            "ok": true,
            "visible": state.overlay_visible.load(Ordering::SeqCst),
            "display_id": disp,
        }),
        cleanup,
        1,
    ))
}

/// Execute a validated command and deliver its reply atomically with respect to lease termination.
/// Never holds `state.lifecycle` across `.await`.
pub async fn execute_command_and_reply(
    state: &Arc<LeaseState>,
    ops: &impl AnnotationHostOps,
    id: &str,
    input: &Value,
) -> PollStep {
    let PendingDraw {
        rx,
        display_id,
        duration,
        mut cleanup,
        mut inflight_guard,
    } = {
        let mut guard = state.lifecycle.lock().unwrap();
        match start_command_locked(&mut guard, state, ops, id, input) {
            PhaseOneOutcome::Done(step) => return step,
            PhaseOneOutcome::AwaitPaint(pending) => pending,
        }
    };

    let paint_result = tokio::time::timeout(Duration::from_secs(3), rx).await;

    let mut guard = state.lifecycle.lock().unwrap();
    inflight_guard.disarm();
    if let Some(exit_code) = guard.terminated_exit_code {
        // Lease terminated while awaiting or after paint ack; never show or reply.
        return PollStep::Stop { exit_code };
    }
    guard.inflight_draw_overlay_hidden = false;

    let paint_ok = match paint_result {
        Ok(Ok(Ok(()))) => Ok(()),
        Ok(Ok(Err(err))) => Err(err),
        Ok(Err(_)) => Err("Desktop renderer did not acknowledge drawing.".to_string()),
        Err(_) => {
            state.pending.lock().unwrap().remove(id);
            Err("Desktop renderer did not acknowledge drawing.".to_string())
        }
    };

    if let Err(err) = paint_ok {
        return finish_command_error_locked(&mut guard, state, ops, id, false, err, cleanup);
    }

    if let Err(err) = ops.show_overlay() {
        return finish_command_error_locked(&mut guard, state, ops, id, false, err, cleanup);
    }
    cleanup.overlay_already_hidden = false;
    state.overlay_visible.store(true, Ordering::SeqCst);
    *state.drawing_display.lock().unwrap() = Some(display_id.clone());
    let gen = state.expiry_gen.fetch_add(1, Ordering::SeqCst) + 1;
    ops.schedule_overlay_expiry(duration, gen);

    deliver_or_terminate_locked(
        &mut guard,
        state,
        ops,
        &json!({
            "id": id,
            "ok": true,
            "visible": true,
            "display_id": Some(display_id),
        }),
        cleanup,
        1,
    )
}
