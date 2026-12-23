use crate::annotation_mailbox::{deliver_reply_file_with, ReplyDelivery};
use crate::geometry::Rect;
use crate::win32_native::DisplayInfo;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;
use tokio::sync::oneshot;

#[cfg(test)]
#[path = "annotation_lease_tests.rs"]
pub(crate) mod tests;

/// Outcome of a single poll or command step on a lease.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PollStep {
    Continue,
    Stop { exit_code: i32 },
}

/// Outcome of a single watcher check on a lease.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WatchStep {
    Continue,
    Stop { exit_code: i32 },
}

/// Per-command tracking of windows already hidden without a subsequent show.
#[derive(Debug, Default, Clone, Copy)]
pub struct CommandCleanupState {
    pub overlay_already_hidden: bool,
    pub hud_already_hidden: bool,
}

#[derive(Debug, Default)]
pub struct LeaseLifecycle {
    pub(crate) terminated_exit_code: Option<i32>,
    pub(crate) executed_ids: HashSet<String>,
    /// True only while an in-flight `draw.replace` has already successfully pre-cleared the
    /// overlay and has not yet completed or re-shown it.
    pub(crate) inflight_draw_overlay_hidden: bool,
}

/// Shared state owned by one annotation/HUD host lease.
pub struct LeaseState {
    pub mailbox: PathBuf,
    pub displays: Mutex<Vec<DisplayInfo>>,
    pub drawing_display: Mutex<Option<String>>,
    pub pending: Mutex<HashMap<String, oneshot::Sender<Result<(), String>>>>,
    pub expiry_gen: AtomicU64,
    pub hud_visible: AtomicBool,
    pub overlay_visible: AtomicBool,
    pub signal_seq: AtomicU64,
    pub lifecycle: Mutex<LeaseLifecycle>,
}

impl LeaseState {
    pub fn new(mailbox: PathBuf) -> Self {
        Self {
            mailbox,
            displays: Mutex::new(Vec::new()),
            drawing_display: Mutex::new(None),
            pending: Mutex::new(HashMap::new()),
            expiry_gen: AtomicU64::new(0),
            hud_visible: AtomicBool::new(false),
            overlay_visible: AtomicBool::new(false),
            signal_seq: AtomicU64::new(0),
            lifecycle: Mutex::new(LeaseLifecycle::default()),
        }
    }

    pub fn terminated_exit_code(&self) -> Option<i32> {
        self.lifecycle.lock().unwrap().terminated_exit_code
    }
}

/// Production host boundary implemented by Tauri runtime and offline test fakes.
pub trait AnnotationHostOps {
    fn is_process_alive(&self, pid: u32) -> bool;
    fn enumerate_displays(&self) -> Vec<DisplayInfo>;
    fn has_overlay_window(&self) -> bool;
    fn ensure_hud_window(&self, displays: &[DisplayInfo]) -> Result<(), String>;
    fn eval_hud(&self, script: &str) -> Result<(), String>;
    fn show_hud(&self) -> Result<(), String>;
    fn hide_hud(&self) -> Result<(), String>;
    fn set_overlay_bounds(&self, bounds: Rect) -> Result<(), String>;
    fn eval_overlay(&self, script: &str) -> Result<(), String>;
    fn show_overlay(&self) -> Result<(), String>;
    fn hide_overlay(&self) -> Result<(), String>;
    fn schedule_overlay_expiry(&self, duration_secs: u64, gen: u64);
    fn exit(&self, code: i32);
}

pub(crate) fn clear_overlay_ops(
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
) -> Result<(), String> {
    ops.hide_overlay()?;
    state.expiry_gen.fetch_add(1, Ordering::SeqCst);
    *state.drawing_display.lock().unwrap() = None;
    state.overlay_visible.store(false, Ordering::SeqCst);
    Ok(())
}

pub(crate) fn hide_hud_ops(
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
) -> Result<(), String> {
    ops.hide_hud()?;
    state.hud_visible.store(false, Ordering::SeqCst);
    Ok(())
}

fn cleanup_remaining_windows(
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
    cleanup: CommandCleanupState,
) -> Result<(), String> {
    let overlay_res = if cleanup.overlay_already_hidden {
        Ok(())
    } else {
        clear_overlay_ops(state, ops)
    };
    let hud_res = if cleanup.hud_already_hidden {
        Ok(())
    } else {
        hide_hud_ops(state, ops)
    };
    match (overlay_res, hud_res) {
        (Ok(()), Ok(())) => Ok(()),
        (Err(err), Ok(())) => Err(format!("overlay cleanup failed: {err}")),
        (Ok(()), Err(err)) => Err(format!("HUD hide failed: {err}")),
        (Err(o_err), Err(h_err)) => {
            Err(format!("overlay cleanup failed: {o_err}; HUD hide failed: {h_err}"))
        }
    }
}

fn prepare_termination_locked(
    guard: &mut LeaseLifecycle,
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
    cleanup: CommandCleanupState,
    exit_code: i32,
) -> Result<(), String> {
    guard.terminated_exit_code = Some(exit_code);
    let effective_cleanup = CommandCleanupState {
        overlay_already_hidden: cleanup.overlay_already_hidden
            || guard.inflight_draw_overlay_hidden,
        hud_already_hidden: cleanup.hud_already_hidden,
    };
    guard.inflight_draw_overlay_hidden = false;
    state.expiry_gen.fetch_add(1, Ordering::SeqCst);
    // Drop any in-flight paint senders immediately so awaiting draw tasks wake promptly.
    state.pending.lock().unwrap().clear();
    cleanup_remaining_windows(state, ops, effective_cleanup)
}

/// Unified delivery and single-shot termination gate for `ready`, normal replies, and `fatal`.
/// Must be called with `lifecycle` locked.
pub(crate) fn deliver_or_terminate_locked(
    guard: &mut LeaseLifecycle,
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
    reply: &Value,
    cleanup: CommandCleanupState,
    exit_code: i32,
) -> PollStep {
    if let Some(existing) = guard.terminated_exit_code {
        return PollStep::Stop {
            exit_code: existing,
        };
    }
    let delivery = deliver_reply_file_with(&state.mailbox, reply, |mut reason| {
        if let Err(cleanup_err) =
            prepare_termination_locked(guard, state, ops, cleanup, exit_code)
        {
            reason = format!("{reason}; {cleanup_err}");
        }
        reason
    });
    match delivery {
        ReplyDelivery::Delivered => PollStep::Continue,
        ReplyDelivery::FatalDelivered { reason } => {
            eprintln!("Annotation host terminating after fatal reply: {reason}");
            ops.exit(exit_code);
            PollStep::Stop { exit_code }
        }
        ReplyDelivery::Undelivered { error } => {
            eprintln!("Annotation host fatal reply undelivered: {error}");
            ops.exit(exit_code);
            PollStep::Stop { exit_code }
        }
    }
}

fn terminate_owner_exit_locked(
    guard: &mut LeaseLifecycle,
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
) -> PollStep {
    if let Some(existing) = guard.terminated_exit_code {
        return PollStep::Stop {
            exit_code: existing,
        };
    }
    if let Err(cleanup_err) =
        prepare_termination_locked(guard, state, ops, CommandCleanupState::default(), 0)
    {
        eprintln!("Annotation host cleanup on owner exit failed: {cleanup_err}");
    }
    ops.exit(0);
    PollStep::Stop { exit_code: 0 }
}

pub fn terminate_with_fatal(
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
    err: String,
    exit_code: i32,
) -> PollStep {
    let mut guard = state.lifecycle.lock().unwrap();
    deliver_or_terminate_locked(
        &mut guard,
        state,
        ops,
        &json!({ "id": "fatal", "ok": false, "error": err }),
        CommandCleanupState::default(),
        exit_code,
    )
}

/// Publish the initial `ready` reply or terminate the lease atomically on failure.
pub fn publish_ready_or_terminate(
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
) -> Result<Vec<DisplayInfo>, i32> {
    let mut guard = state.lifecycle.lock().unwrap();
    if let Some(code) = guard.terminated_exit_code {
        return Err(code);
    }
    let initial_displays = ops.enumerate_displays();
    *state.displays.lock().unwrap() = initial_displays.clone();
    let ready = json!({
        "id": "ready",
        "ok": true,
        "displays": initial_displays,
    });
    match deliver_or_terminate_locked(
        &mut guard,
        state,
        ops,
        &ready,
        CommandCleanupState::default(),
        1,
    ) {
        PollStep::Continue => Ok(initial_displays),
        PollStep::Stop { exit_code } => Err(exit_code),
    }
}

/// Execute one watcher tick (owner liveness + display layout stability).
pub fn watch_once(
    state: &LeaseState,
    ops: &impl AnnotationHostOps,
    baseline: &[DisplayInfo],
    owner_pid: u32,
) -> WatchStep {
    let mut guard = state.lifecycle.lock().unwrap();
    if let Some(exit_code) = guard.terminated_exit_code {
        return WatchStep::Stop { exit_code };
    }
    if !ops.is_process_alive(owner_pid) {
        let PollStep::Stop { exit_code } = terminate_owner_exit_locked(&mut guard, state, ops)
        else {
            unreachable!();
        };
        return WatchStep::Stop { exit_code };
    }
    if ops.enumerate_displays() != baseline {
        let PollStep::Stop { exit_code } = deliver_or_terminate_locked(
            &mut guard,
            state,
            ops,
            &json!({
                "id": "fatal",
                "ok": false,
                "error": "显示器布局发生变化，请重新选择标注显示器。"
            }),
            CommandCleanupState::default(),
            0,
        ) else {
            unreachable!();
        };
        return WatchStep::Stop { exit_code };
    }
    WatchStep::Continue
}

/// Hide the overlay when a scheduled expiry timer fires, unless superseded or terminated.
pub fn expire_overlay_if_current(state: &LeaseState, ops: &impl AnnotationHostOps, gen: u64) {
    let guard = state.lifecycle.lock().unwrap();
    if guard.terminated_exit_code.is_some() || state.expiry_gen.load(Ordering::SeqCst) != gen {
        return;
    }
    if let Err(err) = clear_overlay_ops(state, ops) {
        eprintln!("Annotation overlay expiry hide failed: {err}");
    }
}

pub fn deliver_annotation_painted(
    pending: &Mutex<HashMap<String, oneshot::Sender<Result<(), String>>>>,
    id: &str,
    error: Option<String>,
) -> Result<(), String> {
    let Some(tx) = pending.lock().unwrap().remove(id) else {
        return Err(format!("No pending annotation paint request for id '{id}'."));
    };
    let delivery = match error {
        Some(msg) if !msg.is_empty() => tx.send(Err(msg)),
        _ => tx.send(Ok(())),
    };
    delivery.map_err(|_| format!("Annotation paint receiver dropped for id '{id}'."))
}
