use crate::bridges::hud_bridge_script;
use crate::geometry::Rect;
use crate::webview2_policy::attach_permission_policy;
use crate::win32_native::{
    configure_overlay_window, hide_window_native, is_window_visible_native,
    set_exclude_from_capture, set_physical_bounds_noactivate, show_inactive_topmost, DisplayInfo,
};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

pub const HUD_LABEL: &str = "annotation-hud";

pub fn emit_mailbox_signal(mailbox: &Path, seq: &AtomicU64, filename: &str, reason: &str) {
    let next = seq.fetch_add(1, Ordering::SeqCst) + 1;
    let ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let payload = json!({
        "id": format!("{ms}-{next:x}"),
        "reason": reason,
    });
    let tmp = mailbox.join(format!("{filename}.tmp"));
    let target = mailbox.join(format!("{filename}.json"));
    if fs::write(&tmp, payload.to_string()).is_err() {
        return;
    }
    for attempt in 0..6 {
        match fs::rename(&tmp, &target) {
            Ok(()) => return,
            Err(_) if attempt < 5 => std::thread::sleep(Duration::from_millis(15)),
            Err(_) => return,
        }
    }
}

pub fn hide_hud(app: &AppHandle, hud_visible: &AtomicBool) {
    if let Some(win) = app.get_webview_window(HUD_LABEL) {
        if let Ok(hwnd) = win.hwnd() {
            hide_window_native(hwnd);
        }
        let _ = win.hide();
        let still_visible = win
            .hwnd()
            .map(is_window_visible_native)
            .unwrap_or(false);
        hud_visible.store(still_visible, Ordering::SeqCst);
    } else {
        hud_visible.store(false, Ordering::SeqCst);
    }
}

pub fn ensure_hud_window(
    app: &AppHandle,
    profile_dir: &Path,
    displays: &[DisplayInfo],
) -> Result<WebviewWindow, String> {
    if let Some(win) = app.get_webview_window(HUD_LABEL) {
        return Ok(win);
    }
    let primary = displays
        .iter()
        .find(|d| d.is_primary)
        .or_else(|| displays.first());

    let (x, y, scale) = if let Some(d) = primary {
        let pill_w_phys = (460.0 * d.scale_factor).round() as i32;
        let px = d.physical_bounds.x + (d.physical_bounds.width - pill_w_phys) / 2;
        let py = d.physical_bounds.y + (14.0 * d.scale_factor).round() as i32;
        (px, py, d.scale_factor)
    } else {
        (500, 14, 1.0)
    };
    let pill_w_phys = (460.0 * scale).round() as i32;
    let pill_h_phys = (44.0 * scale).round() as i32;

    let hud = WebviewWindowBuilder::new(app, HUD_LABEL, WebviewUrl::App("hud.html".into()))
        .title("AgentPark · 桌面控制状态")
        .inner_size(460.0, 44.0)
        .decorations(false)
        .transparent(true)
        .shadow(false)
        .skip_taskbar(true)
        .resizable(false)
        .always_on_top(true)
        .visible(false)
        .data_directory(profile_dir.to_path_buf())
        .initialization_script(&hud_bridge_script())
        .on_navigation(|url| url.as_str().ends_with("/hud.html"))
        .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
        .build()
        .map_err(|e| format!("Failed to build HUD window: {e}"))?;

    attach_permission_policy(&hud, None);
    if let Ok(hwnd) = hud.hwnd() {
        set_exclude_from_capture(hwnd)?;
        configure_overlay_window(hwnd, false);
        set_physical_bounds_noactivate(
            hwnd,
            Rect {
                x,
                y,
                width: pill_w_phys,
                height: pill_h_phys,
            },
        );
    }
    Ok(hud)
}

pub fn apply_hud_command(
    app: &AppHandle,
    profile_dir: &Path,
    displays: &[DisplayInfo],
    hud_visible: &AtomicBool,
    input: &Value,
) -> Result<bool, String> {
    let visible = input.get("visible").and_then(|v| v.as_bool()).unwrap_or(false);
    if visible {
        let hud = ensure_hud_window(app, profile_dir, displays)?;
        let payload = json!({
            "text": input.get("text").and_then(|v| v.as_str()).unwrap_or("AgentPark 正在控制桌面"),
            "step": input.get("step").and_then(|v| v.as_str()).unwrap_or(""),
            "paused": input.get("paused").and_then(|v| v.as_bool()).unwrap_or(false),
        });
        let _ = hud.eval(&format!(
            "window.__apHudUpdate && window.__apHudUpdate({payload})"
        ));
        let shown = if let Ok(hwnd) = hud.hwnd() {
            show_inactive_topmost(hwnd);
            is_window_visible_native(hwnd)
        } else {
            false
        };
        hud_visible.store(shown, Ordering::SeqCst);
    } else {
        hide_hud(app, hud_visible);
    }
    Ok(hud_visible.load(Ordering::SeqCst))
}
