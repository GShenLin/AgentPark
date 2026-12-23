use crate::annotation_mailbox::write_atomic_json;
use crate::bridges::hud_bridge_script;
use crate::geometry::Rect;
use crate::overlay_window::{
    build_non_activating_overlay_window, hide_overlay_window, show_overlay_window,
    OverlayWindowSpec,
};
use crate::win32_native::DisplayInfo;
use serde_json::{json, Value};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Manager, WebviewWindow};

pub const HUD_LABEL: &str = "annotation-hud";
const HUD_LOGICAL_WIDTH: f64 = 460.0;
const HUD_LOGICAL_HEIGHT: f64 = 44.0;
const HUD_TOP_MARGIN_LOGICAL: f64 = 14.0;

pub fn emit_mailbox_signal(
    mailbox: &Path,
    seq: &AtomicU64,
    filename: &str,
    reason: &str,
) -> Result<(), String> {
    let next = seq.fetch_add(1, Ordering::SeqCst) + 1;
    let ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let payload = json!({
        "id": format!("{ms}-{next:x}"),
        "reason": reason,
    });
    write_atomic_json(mailbox, filename, &payload.to_string())
}

pub fn compute_hud_physical_rect(displays: &[DisplayInfo]) -> Rect {
    let primary = displays
        .iter()
        .find(|d| d.is_primary)
        .or_else(|| displays.first());

    let (x, y, scale) = if let Some(d) = primary {
        let pill_w_phys = (HUD_LOGICAL_WIDTH * d.scale_factor).round() as i32;
        let px = d.physical_bounds.x + (d.physical_bounds.width - pill_w_phys) / 2;
        let py = d.physical_bounds.y + (HUD_TOP_MARGIN_LOGICAL * d.scale_factor).round() as i32;
        (px, py, d.scale_factor)
    } else {
        (500, HUD_TOP_MARGIN_LOGICAL as i32, 1.0)
    };
    Rect {
        x,
        y,
        width: (HUD_LOGICAL_WIDTH * scale).round() as i32,
        height: (HUD_LOGICAL_HEIGHT * scale).round() as i32,
    }
}

pub fn hud_window_spec(displays: &[DisplayInfo]) -> OverlayWindowSpec {
    OverlayWindowSpec {
        label: HUD_LABEL,
        asset_path: "hud.html",
        allowed_url_suffix: "/hud.html",
        title: "AgentPark · 桌面控制状态",
        logical_width: HUD_LOGICAL_WIDTH,
        logical_height: HUD_LOGICAL_HEIGHT,
        click_through: false,
        lock_zoom_factor: false,
        initial_physical_bounds: Some(compute_hud_physical_rect(displays)),
    }
}

pub fn hide_hud(app: &AppHandle, hud_visible: &AtomicBool) -> Result<(), String> {
    if let Some(win) = app.get_webview_window(HUD_LABEL) {
        hide_overlay_window(&win)?;
    }
    hud_visible.store(false, Ordering::SeqCst);
    Ok(())
}

pub fn hud_update_script(input: &Value) -> String {
    let payload = json!({
        "text": input.get("text").and_then(|v| v.as_str()).unwrap_or("AgentPark 正在控制桌面"),
        "step": input.get("step").and_then(|v| v.as_str()).unwrap_or(""),
        "paused": input.get("paused").and_then(|v| v.as_bool()).unwrap_or(false),
    });
    format!("window.__apHudUpdate && window.__apHudUpdate({payload})")
}

pub fn ensure_hud_window(
    app: &AppHandle,
    profile_dir: &Path,
    displays: &[DisplayInfo],
) -> Result<WebviewWindow, String> {
    if let Some(win) = app.get_webview_window(HUD_LABEL) {
        return Ok(win);
    }
    let spec = hud_window_spec(displays);
    build_non_activating_overlay_window(app, &spec, profile_dir, &hud_bridge_script())
}

pub fn eval_hud_window(app: &AppHandle, script: &str) -> Result<(), String> {
    let hud = app
        .get_webview_window(HUD_LABEL)
        .ok_or_else(|| "HUD window missing.".to_string())?;
    hud.eval(script)
        .map_err(|e| format!("Failed to update HUD view: {e}"))
}

pub fn show_hud_window(app: &AppHandle) -> Result<(), String> {
    let hud = app
        .get_webview_window(HUD_LABEL)
        .ok_or_else(|| "HUD window missing.".to_string())?;
    show_overlay_window(&hud)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_display(is_primary: bool, x: i32, width: i32, scale: f64) -> DisplayInfo {
        DisplayInfo {
            id: if is_primary { "1" } else { "2" }.to_string(),
            label: "Display".to_string(),
            width,
            height: 1080,
            x,
            y: 0,
            physical_bounds: Rect {
                x,
                y: 0,
                width,
                height: 1080,
            },
            dip_bounds: Rect {
                x: (x as f64 / scale).round() as i32,
                y: 0,
                width: (width as f64 / scale).round() as i32,
                height: (1080.0 / scale).round() as i32,
            },
            scale_factor: scale,
            is_primary,
        }
    }

    #[test]
    fn hud_spec_computes_primary_bounds_and_keeps_clicks_enabled() {
        let displays = vec![sample_display(true, 0, 1920, 1.5)];
        let spec = hud_window_spec(&displays);
        assert_eq!(spec.label, HUD_LABEL);
        assert!(!spec.click_through);
        assert_eq!(
            spec.initial_physical_bounds,
            Some(Rect {
                x: (1920 - 690) / 2,
                y: 21,
                width: 690,
                height: 66,
            })
        );
        assert_eq!(
            compute_hud_physical_rect(&[]),
            Rect {
                x: 500,
                y: 14,
                width: 460,
                height: 44,
            }
        );
    }

    #[test]
    fn emit_mailbox_signal_writes_json_and_errors_on_unwritable_mailbox() {
        let base = std::env::temp_dir().join(format!(
            "agentpark-hud-signal-test-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();

        let seq = AtomicU64::new(0);
        emit_mailbox_signal(&base, &seq, "pause", "hud_pause_button").unwrap();
        let raw = std::fs::read_to_string(base.join("pause.json")).unwrap();
        let parsed: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(parsed["reason"], "hud_pause_button");
        assert!(parsed["id"].as_str().unwrap_or("").ends_with("-1"));

        // Second consecutive pause signal must cleanly replace existing pause.json.
        emit_mailbox_signal(&base, &seq, "pause", "hud_pause_button").unwrap();
        let raw2 = std::fs::read_to_string(base.join("pause.json")).unwrap();
        let parsed2: Value = serde_json::from_str(&raw2).unwrap();
        assert_eq!(parsed2["reason"], "hud_pause_button");
        assert!(parsed2["id"].as_str().unwrap_or("").ends_with("-2"));
        assert!(!base.join("pause.tmp").exists());

        let missing = base.join("does-not-exist");
        let err = emit_mailbox_signal(&missing, &seq, "stop", "hud_stop_button").unwrap_err();
        assert!(err.contains("stop"));

        let _ = std::fs::remove_dir_all(&base);
    }
}
