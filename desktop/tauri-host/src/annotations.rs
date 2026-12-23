use crate::annotation_lease::{
    deliver_annotation_painted, expire_overlay_if_current, publish_ready_or_terminate,
    terminate_with_fatal, watch_once, AnnotationHostOps, LeaseState, PollStep, WatchStep,
};
use crate::annotation_poll::poll_once;
use crate::annotations_hud::{
    emit_mailbox_signal, ensure_hud_window, eval_hud_window, hide_hud, show_hud_window,
};
use crate::bridges::annotation_bridge_script;
use crate::contract::AnnotationTarget;
use crate::geometry::Rect;
use crate::overlay_window::{
    build_non_activating_overlay_window, hide_overlay_window, set_overlay_physical_bounds,
    show_overlay_window, OverlayWindowSpec,
};
use crate::win32_native::{enumerate_displays, is_process_alive, DisplayInfo};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tauri::{AppHandle, Manager};

pub const OVERLAY_LABEL: &str = "annotation-overlay";

pub fn annotation_overlay_spec() -> OverlayWindowSpec {
    OverlayWindowSpec {
        label: OVERLAY_LABEL,
        asset_path: "overlay.html",
        allowed_url_suffix: "/overlay.html",
        title: "AgentPark · AI 桌面标注",
        logical_width: 400.0,
        logical_height: 300.0,
        click_through: true,
        lock_zoom_factor: true,
        initial_physical_bounds: None,
    }
}

pub struct AnnotationState {
    pub root: PathBuf,
    pub lease: Arc<LeaseState>,
}

impl AnnotationState {
    fn new(root: PathBuf, identity: &str) -> Self {
        let mailbox = root.join(".runtime").join("annotations").join(identity);
        Self {
            root,
            lease: Arc::new(LeaseState::new(mailbox)),
        }
    }

    fn profile_dir(&self) -> PathBuf {
        self.root.join(".runtime").join("annotation-profile")
    }
}

#[derive(Clone)]
struct TauriAnnotationOps {
    app: AppHandle,
    state: Arc<AnnotationState>,
}

impl AnnotationHostOps for TauriAnnotationOps {
    fn is_process_alive(&self, pid: u32) -> bool {
        is_process_alive(pid)
    }

    fn enumerate_displays(&self) -> Vec<DisplayInfo> {
        enumerate_displays()
    }

    fn has_overlay_window(&self) -> bool {
        self.app.get_webview_window(OVERLAY_LABEL).is_some()
    }

    fn ensure_hud_window(&self, displays: &[DisplayInfo]) -> Result<(), String> {
        ensure_hud_window(&self.app, &self.state.profile_dir(), displays).map(|_| ())
    }

    fn eval_hud(&self, script: &str) -> Result<(), String> {
        eval_hud_window(&self.app, script)
    }

    fn show_hud(&self) -> Result<(), String> {
        show_hud_window(&self.app)
    }

    fn hide_hud(&self) -> Result<(), String> {
        hide_hud(&self.app, &self.state.lease.hud_visible)
    }

    fn set_overlay_bounds(&self, bounds: Rect) -> Result<(), String> {
        let win = self
            .app
            .get_webview_window(OVERLAY_LABEL)
            .ok_or_else(|| "Annotation overlay window missing.".to_string())?;
        set_overlay_physical_bounds(&win, bounds)
    }

    fn eval_overlay(&self, script: &str) -> Result<(), String> {
        let win = self
            .app
            .get_webview_window(OVERLAY_LABEL)
            .ok_or_else(|| "Annotation overlay window missing.".to_string())?;
        win.eval(script).map_err(|e| e.to_string())
    }

    fn show_overlay(&self) -> Result<(), String> {
        let win = self
            .app
            .get_webview_window(OVERLAY_LABEL)
            .ok_or_else(|| "Annotation overlay window missing.".to_string())?;
        show_overlay_window(&win)
    }

    fn hide_overlay(&self) -> Result<(), String> {
        if let Some(win) = self.app.get_webview_window(OVERLAY_LABEL) {
            hide_overlay_window(&win)?;
        }
        Ok(())
    }

    fn schedule_overlay_expiry(&self, duration_secs: u64, gen: u64) {
        let ops = self.clone();
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(Duration::from_secs(duration_secs)).await;
            expire_overlay_if_current(&ops.state.lease, &ops, gen);
        });
    }

    fn exit(&self, code: i32) {
        self.app.exit(code);
    }
}

pub fn run_annotation_host(root: PathBuf, target: AnnotationTarget) -> Result<(), String> {
    let state = Arc::new(AnnotationState::new(root, &target.identity));
    let state_setup = state.clone();
    let owner_pid = target.owner_pid;

    tauri::Builder::default()
        .manage(state.clone())
        .invoke_handler(tauri::generate_handler![
            annotation_painted,
            hud_pause,
            hud_stop
        ])
        .setup(move |app| {
            let handle = app.handle().clone();
            bootstrap_overlay(&handle, &state_setup, owner_pid);
            Ok(())
        })
        .run(tauri::generate_context!())
        .map_err(|e| format!("Annotation host failed: {e}"))
}

fn bootstrap_overlay(app: &AppHandle, state: &Arc<AnnotationState>, owner_pid: u32) {
    let ops = TauriAnnotationOps {
        app: app.clone(),
        state: state.clone(),
    };
    let spec = annotation_overlay_spec();
    if let Err(err) = build_non_activating_overlay_window(
        app,
        &spec,
        &state.profile_dir(),
        &annotation_bridge_script(),
    ) {
        terminate_with_fatal(&state.lease, &ops, err, 1);
        return;
    }

    let Ok(baseline) = publish_ready_or_terminate(&state.lease, &ops) else {
        return;
    };

    let watch_ops = ops.clone();
    tauri::async_runtime::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(1)).await;
            if matches!(
                watch_once(&watch_ops.state.lease, &watch_ops, &baseline, owner_pid),
                WatchStep::Stop { .. }
            ) {
                return;
            }
        }
    });

    let poll_ops = ops;
    tauri::async_runtime::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_millis(50)).await;
            if matches!(
                poll_once(&poll_ops.state.lease, &poll_ops).await,
                PollStep::Stop { .. }
            ) {
                return;
            }
        }
    });
}

#[tauri::command]
pub fn annotation_painted(
    state: tauri::State<'_, Arc<AnnotationState>>,
    id: String,
    error: Option<String>,
) -> Result<(), String> {
    deliver_annotation_painted(&state.lease.pending, &id, error)
}

#[tauri::command]
pub fn hud_pause(state: tauri::State<'_, Arc<AnnotationState>>) -> Result<(), String> {
    emit_mailbox_signal(
        &state.lease.mailbox,
        &state.lease.signal_seq,
        "pause",
        "hud_pause_button",
    )
}

#[tauri::command]
pub fn hud_stop(
    app: AppHandle,
    state: tauri::State<'_, Arc<AnnotationState>>,
) -> Result<(), String> {
    emit_mailbox_signal(
        &state.lease.mailbox,
        &state.lease.signal_seq,
        "stop",
        "hud_stop_button",
    )?;
    hide_hud(&app, &state.lease.hud_visible)
}

#[cfg(test)]
#[path = "annotations_tests.rs"]
mod tests;
