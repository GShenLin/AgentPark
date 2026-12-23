use crate::geometry::Rect;
use crate::webview2_policy::{attach_permission_policy, lock_zoom_factor};
use std::path::Path;
use tauri::{AppHandle, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use windows::Win32::Foundation::{GetLastError, SetLastError, HWND, WIN32_ERROR};
use windows::Win32::UI::WindowsAndMessaging::{
    GetWindowLongPtrW, IsWindow, IsWindowVisible, SetWindowDisplayAffinity, SetWindowLongPtrW,
    SetWindowPos, ShowWindow, GWL_EXSTYLE, HWND_TOPMOST, SET_WINDOW_POS_FLAGS, SHOW_WINDOW_CMD,
    SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SW_HIDE, SW_SHOWNOACTIVATE,
    WDA_EXCLUDEFROMCAPTURE, WS_EX_APPWINDOW, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
    WS_EX_TRANSPARENT,
};

#[cfg(test)]
#[path = "overlay_window_tests.rs"]
mod tests;

/// Specification for constructing a non-activating overlay window (HUD or annotation layer).
/// All non-activating / capture-exclusion invariants are fixed directly in the builder.
#[derive(Debug, Clone, PartialEq)]
pub struct OverlayWindowSpec {
    pub label: &'static str,
    pub asset_path: &'static str,
    pub allowed_url_suffix: &'static str,
    pub title: &'static str,
    pub logical_width: f64,
    pub logical_height: f64,
    pub click_through: bool,
    pub lock_zoom_factor: bool,
    pub initial_physical_bounds: Option<Rect>,
}

trait OverlayWin32Ops {
    fn is_window(&self, hwnd: HWND) -> bool;
    fn is_window_visible(&self, hwnd: HWND) -> bool;
    fn get_ex_style(&self, hwnd: HWND) -> Result<isize, String>;
    fn set_ex_style(&self, hwnd: HWND, ex_style: isize) -> Result<(), String>;
    fn set_window_pos(
        &self,
        hwnd: HWND,
        insert_after: Option<HWND>,
        x: i32,
        y: i32,
        cx: i32,
        cy: i32,
        flags: SET_WINDOW_POS_FLAGS,
    ) -> Result<(), String>;
    fn show_window(&self, hwnd: HWND, cmd: SHOW_WINDOW_CMD) -> bool;
}

struct RealWin32Ops;

impl OverlayWin32Ops for RealWin32Ops {
    fn is_window(&self, hwnd: HWND) -> bool {
        unsafe { IsWindow(Some(hwnd)).as_bool() }
    }

    fn is_window_visible(&self, hwnd: HWND) -> bool {
        unsafe { IsWindowVisible(hwnd).as_bool() }
    }

    fn get_ex_style(&self, hwnd: HWND) -> Result<isize, String> {
        unsafe {
            SetLastError(WIN32_ERROR(0));
            let value = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
            if value == 0 {
                let err = GetLastError();
                if err.0 != 0 {
                    return Err(format!("GetWindowLongPtrW(GWL_EXSTYLE) failed (code {}).", err.0));
                }
            }
            Ok(value)
        }
    }

    fn set_ex_style(&self, hwnd: HWND, ex_style: isize) -> Result<(), String> {
        unsafe {
            SetLastError(WIN32_ERROR(0));
            let prev = SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex_style);
            if prev == 0 {
                let err = GetLastError();
                if err.0 != 0 {
                    return Err(format!("SetWindowLongPtrW(GWL_EXSTYLE) failed (code {}).", err.0));
                }
            }
            Ok(())
        }
    }

    fn set_window_pos(
        &self,
        hwnd: HWND,
        insert_after: Option<HWND>,
        x: i32,
        y: i32,
        cx: i32,
        cy: i32,
        flags: SET_WINDOW_POS_FLAGS,
    ) -> Result<(), String> {
        unsafe {
            SetWindowPos(hwnd, insert_after, x, y, cx, cy, flags)
                .map_err(|e| format!("SetWindowPos failed: {e}"))
        }
    }

    fn show_window(&self, hwnd: HWND, cmd: SHOW_WINDOW_CMD) -> bool {
        unsafe { ShowWindow(hwnd, cmd).as_bool() }
    }
}

/// Compute the Win32 `GWL_EXSTYLE` bitmask for a non-activating overlay window.
pub fn compute_overlay_ex_style(current_ex_style: isize, click_through: bool) -> isize {
    let mut ex_style = current_ex_style;
    ex_style |= (WS_EX_NOACTIVATE.0 | WS_EX_TOOLWINDOW.0) as isize;
    ex_style &= !(WS_EX_APPWINDOW.0 as isize);
    if click_through {
        ex_style |= (WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0) as isize;
    } else {
        ex_style &= !(WS_EX_TRANSPARENT.0 as isize);
    }
    ex_style
}

fn verify_overlay_ex_style(actual_ex_style: isize, click_through: bool) -> Result<(), String> {
    let bits = actual_ex_style as u32;
    if (bits & WS_EX_NOACTIVATE.0) == 0 {
        return Err("Overlay window missing WS_EX_NOACTIVATE after style update.".to_string());
    }
    if (bits & WS_EX_TOOLWINDOW.0) == 0 {
        return Err("Overlay window missing WS_EX_TOOLWINDOW after style update.".to_string());
    }
    if (bits & WS_EX_APPWINDOW.0) != 0 {
        return Err("Overlay window retained WS_EX_APPWINDOW after style update.".to_string());
    }
    if click_through {
        if (bits & WS_EX_LAYERED.0) == 0 || (bits & WS_EX_TRANSPARENT.0) == 0 {
            return Err(
                "Click-through overlay missing WS_EX_LAYERED | WS_EX_TRANSPARENT after style update."
                    .to_string(),
            );
        }
    } else if (bits & WS_EX_TRANSPARENT.0) != 0 {
        return Err(
            "Interactive HUD window retained WS_EX_TRANSPARENT after style update.".to_string(),
        );
    }
    Ok(())
}

pub fn set_exclude_from_capture(hwnd: HWND) -> Result<(), String> {
    unsafe {
        SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
            .map_err(|e| format!("SetWindowDisplayAffinity failed: {e}"))
    }
}

fn configure_overlay_window_with(
    ops: &impl OverlayWin32Ops,
    hwnd: HWND,
    click_through: bool,
) -> Result<(), String> {
    if !ops.is_window(hwnd) {
        return Err("Overlay window handle is invalid before configuring styles.".to_string());
    }
    let current = ops.get_ex_style(hwnd)?;
    let target = compute_overlay_ex_style(current, click_through);
    ops.set_ex_style(hwnd, target)?;
    ops.set_window_pos(
        hwnd,
        Some(HWND_TOPMOST),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )?;
    let actual = ops.get_ex_style(hwnd)?;
    verify_overlay_ex_style(actual, click_through)
}

fn show_inactive_topmost_with(ops: &impl OverlayWin32Ops, hwnd: HWND) -> Result<(), String> {
    if !ops.is_window(hwnd) {
        return Err("Overlay window handle is invalid during show.".to_string());
    }
    let was_visible = ops.is_window_visible(hwnd);
    ops.set_window_pos(
        hwnd,
        Some(HWND_TOPMOST),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
    )?;
    if !was_visible {
        let _previously_visible = ops.show_window(hwnd, SW_SHOWNOACTIVATE);
    }
    if !ops.is_window_visible(hwnd) {
        return Err("Overlay window remained hidden after SW_SHOWNOACTIVATE.".to_string());
    }
    Ok(())
}

fn hide_window_native_with(ops: &impl OverlayWin32Ops, hwnd: HWND) -> Result<(), String> {
    if !ops.is_window(hwnd) {
        return Err("Overlay window handle is invalid during hide.".to_string());
    }
    let _previously_visible = ops.show_window(hwnd, SW_HIDE);
    if !ops.is_window(hwnd) {
        return Err("Overlay window handle became invalid during hide.".to_string());
    }
    if ops.is_window_visible(hwnd) {
        return Err("Overlay window remained visible after SW_HIDE.".to_string());
    }
    Ok(())
}

fn set_physical_bounds_noactivate_with(
    ops: &impl OverlayWin32Ops,
    hwnd: HWND,
    rect: Rect,
) -> Result<(), String> {
    if !ops.is_window(hwnd) {
        return Err("Overlay window handle is invalid during bounds update.".to_string());
    }
    ops.set_window_pos(
        hwnd,
        Some(HWND_TOPMOST),
        rect.x,
        rect.y,
        rect.width,
        rect.height,
        SWP_NOACTIVATE,
    )
}

fn combine_cleanup_error(
    label: &str,
    primary_err: String,
    cleanup_result: Result<(), String>,
) -> String {
    match cleanup_result {
        Ok(()) => primary_err,
        Err(cleanup_err) => {
            format!("{primary_err}; failed to destroy {label} window: {cleanup_err}")
        }
    }
}

/// Build an overlay or HUD window with non-activating flags fixed at creation time.
///
/// Setting `visible(false)`, `focused(false)`, `focusable(false)`, and
/// `content_protected(true)` before `.build()` ensures:
/// - tao creates the HWND hidden with `WS_EX_NOACTIVATE | WS_EX_TOPMOST` at `CreateWindowExW`
///   and applies `WDA_EXCLUDEFROMCAPTURE` during `WM_CREATE`, before WebView2 initializes;
/// - wry receives `attributes.focused = false` and skips the initial
///   `ICoreWebView2Controller::MoveFocus(PROGRAMMATIC)` during WebView2 init.
pub fn build_non_activating_overlay_window(
    app: &AppHandle,
    spec: &OverlayWindowSpec,
    profile_dir: &Path,
    init_script: &str,
) -> Result<WebviewWindow, String> {
    let allowed_suffix = spec.allowed_url_suffix.to_string();
    let window = WebviewWindowBuilder::new(
        app,
        spec.label,
        WebviewUrl::App(spec.asset_path.into()),
    )
    .title(spec.title)
    .inner_size(spec.logical_width, spec.logical_height)
    .decorations(false)
    .transparent(true)
    .shadow(false)
    .skip_taskbar(true)
    .resizable(false)
    .always_on_top(true)
    .visible(false)
    .focused(false)
    .focusable(false)
    .content_protected(true)
    .data_directory(profile_dir.to_path_buf())
    .initialization_script(init_script)
    .on_navigation(move |url| url.as_str().ends_with(&allowed_suffix))
    .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
    .build()
    .map_err(|e| format!("Failed to build {} window: {e}", spec.label))?;

    attach_permission_policy(&window, None);
    if spec.lock_zoom_factor {
        lock_zoom_factor(&window);
    }

    let setup_res = (|| -> Result<(), String> {
        let hwnd = window
            .hwnd()
            .map_err(|e| format!("Failed to resolve HWND for {}: {e}", spec.label))?;
        configure_overlay_window_with(&RealWin32Ops, hwnd, spec.click_through)?;
        set_exclude_from_capture(hwnd)?;
        if let Some(bounds) = spec.initial_physical_bounds {
            set_physical_bounds_noactivate_with(&RealWin32Ops, hwnd, bounds)?;
        }
        Ok(())
    })();

    if let Err(primary_err) = setup_res {
        let cleanup_res = window.destroy().map_err(|e| e.to_string());
        return Err(combine_cleanup_error(spec.label, primary_err, cleanup_res));
    }

    Ok(window)
}

pub fn set_overlay_physical_bounds(window: &WebviewWindow, rect: Rect) -> Result<(), String> {
    let hwnd = window
        .hwnd()
        .map_err(|e| format!("Failed to resolve HWND for {}: {e}", window.label()))?;
    set_physical_bounds_noactivate_with(&RealWin32Ops, hwnd, rect)
}

/// Show an overlay window topmost without activation.
pub fn show_overlay_window(window: &WebviewWindow) -> Result<(), String> {
    let hwnd = window
        .hwnd()
        .map_err(|e| format!("Failed to resolve HWND for {}: {e}", window.label()))?;
    show_inactive_topmost_with(&RealWin32Ops, hwnd)
}

/// Hide an overlay window directly via Win32 without routing through tao's
/// `set_visible`, which would overwrite custom `GWL_EXSTYLE` bits on flag diff.
pub fn hide_overlay_window(window: &WebviewWindow) -> Result<(), String> {
    let hwnd = window
        .hwnd()
        .map_err(|e| format!("Failed to resolve HWND for {}: {e}", window.label()))?;
    hide_window_native_with(&RealWin32Ops, hwnd)
}
