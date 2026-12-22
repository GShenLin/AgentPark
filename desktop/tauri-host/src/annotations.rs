use crate::annotations_hud::{apply_hud_command, emit_mailbox_signal, hide_hud};
use crate::bridges::annotation_bridge_script;
use crate::contract::{is_hex, AnnotationTarget};
use crate::webview2_policy::{attach_permission_policy, lock_zoom_factor};
use crate::win32_native::{
    configure_overlay_window, enumerate_displays, hide_window_native, is_process_alive,
    is_window_visible_native, set_exclude_from_capture, set_physical_bounds_noactivate,
    show_inactive_topmost, DisplayInfo,
};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindowBuilder};
use tokio::sync::oneshot;

const OVERLAY_LABEL: &str = "annotation-overlay";

pub struct AnnotationState {
    pub root: PathBuf,
    pub mailbox: PathBuf,
    pub displays: Mutex<Vec<DisplayInfo>>,
    pub drawing_display: Mutex<Option<String>>,
    pub pending: Mutex<HashMap<String, oneshot::Sender<Result<(), String>>>>,
    pub expiry_gen: AtomicU64,
    pub hud_visible: AtomicBool,
    pub overlay_visible: AtomicBool,
    pub signal_seq: AtomicU64,
}

impl AnnotationState {
    fn new(root: PathBuf, identity: &str) -> Self {
        let mailbox = root.join(".runtime").join("annotations").join(identity);
        Self {
            root,
            mailbox,
            displays: Mutex::new(Vec::new()),
            drawing_display: Mutex::new(None),
            pending: Mutex::new(HashMap::new()),
            expiry_gen: AtomicU64::new(0),
            hud_visible: AtomicBool::new(false),
            overlay_visible: AtomicBool::new(false),
            signal_seq: AtomicU64::new(0),
        }
    }

    fn profile_dir(&self) -> PathBuf {
        self.root.join(".runtime").join("annotation-profile")
    }

    pub fn write_reply(&self, value: Value) {
        let id = value.get("id").and_then(|v| v.as_str()).unwrap_or("fatal");
        if id != "ready" && id != "fatal" && !is_hex(id, 32) {
            return;
        }
        let base = self.mailbox.join(format!("response-{id}"));
        let tmp = PathBuf::from(format!("{}.tmp", base.display()));
        let target = PathBuf::from(format!("{}.json", base.display()));
        if fs::write(&tmp, value.to_string()).is_ok() {
            let _ = fs::rename(&tmp, &target);
        }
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
            if let Err(err) = bootstrap_overlay(&handle, &state_setup, owner_pid) {
                state_setup.write_reply(json!({ "id": "fatal", "ok": false, "error": err }));
                handle.exit(1);
            }
            Ok(())
        })
        .run(tauri::generate_context!())
        .map_err(|e| format!("Annotation host failed: {e}"))
}

fn bootstrap_overlay(
    app: &AppHandle,
    state: &Arc<AnnotationState>,
    owner_pid: u32,
) -> Result<(), String> {
    let overlay = WebviewWindowBuilder::new(
        app,
        OVERLAY_LABEL,
        WebviewUrl::App("overlay.html".into()),
    )
    .title("AgentPark · AI 桌面标注")
    .inner_size(400.0, 300.0)
    .decorations(false)
    .transparent(true)
    .shadow(false)
    .skip_taskbar(true)
    .resizable(false)
    .always_on_top(true)
    .visible(false)
    .data_directory(state.profile_dir())
    .initialization_script(&annotation_bridge_script())
    .on_navigation(|url| url.as_str().ends_with("/overlay.html"))
    .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
    .build()
    .map_err(|e| format!("Failed to build overlay window: {e}"))?;

    attach_permission_policy(&overlay, None);
    lock_zoom_factor(&overlay);
    if let Ok(hwnd) = overlay.hwnd() {
        set_exclude_from_capture(hwnd)?;
        configure_overlay_window(hwnd, true);
    }

    let initial_displays = enumerate_displays();
    *state.displays.lock().unwrap() = initial_displays.clone();
    state.write_reply(json!({
        "id": "ready",
        "ok": true,
        "displays": initial_displays,
    }));

    let app_watch = app.clone();
    let state_watch = state.clone();
    let baseline = initial_displays;
    tauri::async_runtime::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(1)).await;
            if !is_process_alive(owner_pid) {
                clear_overlay(&app_watch, &state_watch);
                hide_hud(&app_watch, &state_watch.hud_visible);
                app_watch.exit(0);
                return;
            }
            if enumerate_displays() != baseline {
                state_watch.write_reply(json!({
                    "id": "fatal",
                    "ok": false,
                    "error": "显示器布局发生变化，请重新选择标注显示器。"
                }));
                clear_overlay(&app_watch, &state_watch);
                hide_hud(&app_watch, &state_watch.hud_visible);
                app_watch.exit(0);
                return;
            }
        }
    });

    let app_poll = app.clone();
    let state_poll = state.clone();
    tauri::async_runtime::spawn(async move {
        let mut last_id = String::new();
        loop {
            tokio::time::sleep(Duration::from_millis(50)).await;
            let file = state_poll.mailbox.join("command.json");
            if !file.is_file() { continue; }
            let Ok(text) = fs::read_to_string(&file) else { continue; };
            if text.len() > 20_000 {
                clear_overlay(&app_poll, &state_poll);
                state_poll.write_reply(json!({ "id": "fatal", "ok": false, "error": "Annotation command is too large." }));
                continue;
            }
            let input: Value = match serde_json::from_str(&text) {
                Ok(v) => v,
                Err(err) => {
                    clear_overlay(&app_poll, &state_poll);
                    state_poll.write_reply(json!({ "id": "fatal", "ok": false, "error": err.to_string() }));
                    continue;
                }
            };
            let id = input.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
            if id == last_id { continue; }
            last_id = id.clone();
            if let Err(err) = handle_command(&app_poll, &state_poll, &input).await {
                clear_overlay(&app_poll, &state_poll);
                let reply_id = if is_hex(&id, 32) { id } else { "fatal".to_string() };
                state_poll.write_reply(json!({ "id": reply_id, "ok": false, "error": err }));
            }
        }
    });

    Ok(())
}

fn clear_overlay(app: &AppHandle, state: &AnnotationState) {
    state.expiry_gen.fetch_add(1, Ordering::SeqCst);
    *state.drawing_display.lock().unwrap() = None;
    if let Some(win) = app.get_webview_window(OVERLAY_LABEL) {
        if let Ok(hwnd) = win.hwnd() {
            hide_window_native(hwnd);
        }
        let _ = win.hide();
        let still_visible = win
            .hwnd()
            .map(is_window_visible_native)
            .unwrap_or(false);
        state.overlay_visible.store(still_visible, Ordering::SeqCst);
    } else {
        state.overlay_visible.store(false, Ordering::SeqCst);
    }
}

async fn handle_command(
    app: &AppHandle,
    state: &Arc<AnnotationState>,
    input: &Value,
) -> Result<(), String> {
    let id = input
        .get("id")
        .and_then(|v| v.as_str())
        .filter(|s| is_hex(s, 32))
        .ok_or_else(|| "Invalid annotation command identity.".to_string())?;
    let action = input
        .get("action")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "Unknown annotation command.".to_string())?;
    if !matches!(action, "ping" | "clear" | "draw" | "hud") {
        return Err("Unknown annotation command.".to_string());
    }

    if action == "clear" {
        clear_overlay(app, state);
    }

    if action == "hud" {
        let displays = state.displays.lock().unwrap().clone();
        let hud_visible = apply_hud_command(
            app,
            &state.profile_dir(),
            &displays,
            &state.hud_visible,
            input,
        )?;
        state.write_reply(json!({ "id": id, "ok": true, "hud_visible": hud_visible }));
        return Ok(());
    }

    if action == "draw" {
        let display_id = input
            .get("display_id")
            .and_then(|v| v.as_str())
            .ok_or_else(|| "Selected display is no longer connected.".to_string())?;
        let display = enumerate_displays()
            .into_iter()
            .find(|d| d.id == display_id)
            .ok_or_else(|| "Selected display is no longer connected.".to_string())?;
        let drawing = input.get("drawing").ok_or_else(|| "Invalid drawing.".to_string())?;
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

        clear_overlay(app, state);
        let draw_action = drawing.get("action").and_then(|v| v.as_str()).unwrap_or("");
        if draw_action == "replace" {
            let win = app
                .get_webview_window(OVERLAY_LABEL)
                .ok_or_else(|| "Annotation overlay window missing.".to_string())?;
            if let Ok(hwnd) = win.hwnd() {
                set_physical_bounds_noactivate(hwnd, display.physical_bounds);
            }
            let viewport = json!({
                "width": display.dip_bounds.width,
                "height": display.dip_bounds.height,
            });
            let (tx, rx) = oneshot::channel::<Result<(), String>>();
            state.pending.lock().unwrap().insert(id.to_string(), tx);
            let msg = json!({ "id": id, "drawing": drawing, "viewport": viewport });
            let _ = win.eval(&format!(
                "window.__apAnnotationReceive && window.__apAnnotationReceive({msg})"
            ));

            match tokio::time::timeout(Duration::from_secs(3), rx).await {
                Ok(Ok(Ok(()))) => {}
                Ok(Ok(Err(err))) => return Err(err),
                Ok(Err(_)) => return Err("Desktop renderer did not acknowledge drawing.".to_string()),
                Err(_) => {
                    state.pending.lock().unwrap().remove(id);
                    return Err("Desktop renderer did not acknowledge drawing.".to_string());
                }
            }

            let shown = if let Ok(hwnd) = win.hwnd() {
                show_inactive_topmost(hwnd);
                is_window_visible_native(hwnd)
            } else {
                false
            };
            state.overlay_visible.store(shown, Ordering::SeqCst);
            *state.drawing_display.lock().unwrap() = Some(display.id.clone());

            let gen = state.expiry_gen.fetch_add(1, Ordering::SeqCst) + 1;
            let app_exp = app.clone();
            let state_exp = state.clone();
            tauri::async_runtime::spawn(async move {
                tokio::time::sleep(Duration::from_secs(duration)).await;
                if state_exp.expiry_gen.load(Ordering::SeqCst) == gen {
                    clear_overlay(&app_exp, &state_exp);
                }
            });
        } else if draw_action != "clear" {
            return Err("Invalid drawing action.".to_string());
        }
    }

    let disp = state.drawing_display.lock().unwrap().clone();
    state.write_reply(json!({
        "id": id,
        "ok": true,
        "visible": state.overlay_visible.load(Ordering::SeqCst),
        "display_id": disp,
    }));
    Ok(())
}

#[tauri::command]
pub fn annotation_painted(
    state: tauri::State<'_, Arc<AnnotationState>>,
    id: String,
    error: Option<String>,
) {
    if let Some(tx) = state.pending.lock().unwrap().remove(&id) {
        let _ = match error {
            Some(msg) if !msg.is_empty() => tx.send(Err(msg)),
            _ => tx.send(Ok(())),
        };
    }
}

#[tauri::command]
pub fn hud_pause(state: tauri::State<'_, Arc<AnnotationState>>) {
    emit_mailbox_signal(&state.mailbox, &state.signal_seq, "pause", "hud_pause_button");
}

#[tauri::command]
pub fn hud_stop(app: AppHandle, state: tauri::State<'_, Arc<AnnotationState>>) {
    emit_mailbox_signal(&state.mailbox, &state.signal_seq, "stop", "hud_stop_button");
    hide_hud(&app, &state.hud_visible);
}
