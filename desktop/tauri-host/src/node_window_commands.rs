use crate::contract::{is_hex, window_key, write_receipt};
use crate::geometry::{fit_bounds, is_valid_resize_edge, resize_bounds, Rect, Size};
use crate::node_window::{
    apply_bounds_dip, complete_resize, is_window_visible, window_bounds_dip, DragSession,
    NodeWindowManager, ResizeSession,
};
use crate::win32_native::{
    cursor_screen_point_physical, get_window_physical_rect, open_external_url, set_physical_bounds,
    window_scale_factor, work_area_dip_for_rect, write_clipboard_text,
};
use crate::workspace_window::{WorkspaceManager, WorkspaceNodeRequest};
use tauri::{AppHandle, WebviewWindow};
use url::Url;

#[tauri::command]
pub fn node_window_ready(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let receipts = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        ctx.ready = true;
        std::mem::take(&mut ctx.receipts)
    };
    for id in receipts {
        let _ = write_receipt(&manager.root, &id, true, None);
    }
    let _ = window.show();
    let _ = window.set_focus();
    let _ = window.eval("window.__apNodeHooks && window.__apNodeHooks.emitVisibility(true)");
    Ok(())
}

#[tauri::command]
pub fn node_window_fail(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    message: String,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let receipts = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        ctx.ready = false;
        ctx.failure = message.clone();
        std::mem::take(&mut ctx.receipts)
    };
    for id in receipts {
        let _ = write_receipt(&manager.root, &id, false, Some(&message));
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_visibility(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<bool, String> {
    manager.verify_sender(&window)?;
    Ok(is_window_visible(&window))
}

#[tauri::command]
pub fn node_window_set_mode(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    mode: String,
    width: f64,
    height: f64,
    note_height: Option<f64>,
) -> Result<bool, String> {
    let label = manager.verify_sender(&window)?;
    if (mode != "card" && mode != "conversation") || !width.is_finite() || !height.is_finite() {
        return Err("Invalid window dimensions.".to_string());
    }
    if let Some(nh) = note_height {
        if mode != "card" || !nh.is_finite() || !(0.0..=248.0).contains(&nh) {
            return Err("Invalid note height.".to_string());
        }
    }
    let current = window_bounds_dip(&window).ok_or("Unable to read window bounds")?;
    let next_rect = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        if ctx.full_screen_bounds.is_some() {
            return Ok(false);
        }
        let same_mode = ctx.mode == mode;
        if !same_mode {
            ctx.bounds_dip.insert(ctx.mode.clone(), current);
            ctx.mode = mode.clone();
        }
        let mut desired = ctx.bounds_dip.get(&mode).copied();
        if let Some(nh) = note_height {
            let nh_i = nh.round() as i32;
            let delta = if !ctx.ready && ctx.uses_preferred_size {
                0
            } else {
                nh_i - ctx.note_height
            };
            if same_mode {
                desired = Some(current);
            }
            if let Some(ref mut d) = desired {
                d.height += delta;
            }
            ctx.note_height = nh_i;
            if let Some(card) = ctx.bounds_dip.get_mut("card") {
                if let Some(d) = desired {
                    *card = d;
                }
            }
        }
        let (area, _) = work_area_dip_for_rect(Some(current));
        let candidate = desired.unwrap_or(Rect {
            x: current.x,
            y: current.y,
            width: width.round() as i32,
            height: height.round() as i32,
        });
        fit_bounds(candidate, area, ctx.minimum)
    };
    if next_rect != current {
        apply_bounds_dip(&window, next_rect);
    }
    Ok(true)
}

#[tauri::command]
pub fn node_window_retarget(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    node_id: String,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    if node_id.trim().is_empty() {
        return Err("Invalid node identity.".to_string());
    }
    let (prev_key, next_key) = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        if ctx.target.request_id.is_some() {
            return Err("Interaction window identity cannot be changed.".to_string());
        }
        let mut next = ctx.target.clone();
        next.node_id = node_id;
        let next_key = window_key(&next);
        let keys = manager.by_key.lock().unwrap();
        if let Some(existing) = keys.get(&next_key) {
            if existing != &label {
                return Err("A window for this node already exists.".to_string());
            }
        }
        let prev_key = window_key(&ctx.target);
        ctx.target = next;
        (prev_key, next_key)
    };
    manager.remember_layout(&window, &label, Some(prev_key.clone()), None);
    let mut keys = manager.by_key.lock().unwrap();
    keys.remove(&prev_key);
    keys.insert(next_key, label);
    Ok(())
}

#[tauri::command]
pub fn node_window_toggle_full_screen(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<bool, String> {
    let label = manager.verify_sender(&window)?;
    let (was_full, preferred) = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        if ctx.target.request_id.is_some() {
            return Err("Interaction windows cannot toggle full screen.".to_string());
        }
        ctx.drag = None;
        let pref = complete_resize(ctx, &window);
        if ctx.full_screen_bounds.is_some() {
            ctx.full_screen_bounds = None;
            (true, pref)
        } else {
            ctx.full_screen_bounds = window_bounds_dip(&window);
            (false, pref)
        }
    };
    if let Some(pref) = preferred {
        manager.remember_layout(&window, &label, None, Some(pref));
    }
    let next_full = !was_full;
    let _ = window.set_fullscreen(next_full);
    Ok(next_full)
}

#[tauri::command]
pub fn node_window_minimize(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let preferred = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        ctx.drag = None;
        complete_resize(ctx, &window)
    };
    if let Some(pref) = preferred {
        manager.remember_layout(&window, &label, None, Some(pref));
    }
    let _ = window.minimize();
    Ok(())
}

#[tauri::command]
pub fn node_window_drag_start(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let hwnd = window.hwnd().map_err(|e| e.to_string())?;
    let Some(bounds_phys) = get_window_physical_rect(hwnd) else { return Ok(()); };
    let preferred = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        if ctx.full_screen_bounds.is_some() {
            return Ok(());
        }
        let pref = complete_resize(ctx, &window);
        if ctx.mode == "card" {
            ctx.drag = Some(DragSession {
                cursor_phys: cursor_screen_point_physical(),
                bounds_phys,
            });
        }
        pref
    };
    if let Some(pref) = preferred {
        manager.remember_layout(&window, &label, None, Some(pref));
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_drag_move(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let drag = {
        let guard = manager.by_label.lock().unwrap();
        guard.get(&label).and_then(|c| c.drag)
    };
    let Some(drag) = drag else { return Ok(()); };
    let (cx, cy) = cursor_screen_point_physical();
    let next = Rect {
        x: drag.bounds_phys.x + cx - drag.cursor_phys.0,
        y: drag.bounds_phys.y + cy - drag.cursor_phys.1,
        width: drag.bounds_phys.width,
        height: drag.bounds_phys.height,
    };
    if let Ok(hwnd) = window.hwnd() {
        set_physical_bounds(hwnd, next);
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_drag_end(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    if let Some(ctx) = manager.by_label.lock().unwrap().get_mut(&label) {
        ctx.drag = None;
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_resize_start(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    edge: String,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    if !is_valid_resize_edge(&edge) {
        return Err("Invalid window resize edge.".to_string());
    }
    let hwnd = window.hwnd().map_err(|e| e.to_string())?;
    let Some(bounds_phys) = get_window_physical_rect(hwnd) else { return Ok(()); };
    let scale = window_scale_factor(hwnd);
    let preferred = {
        let mut guard = manager.by_label.lock().unwrap();
        let ctx = guard.get_mut(&label).ok_or("Window missing")?;
        if ctx.full_screen_bounds.is_some() {
            return Ok(());
        }
        let pref = complete_resize(ctx, &window);
        ctx.drag = None;
        ctx.resize = Some(ResizeSession {
            edge,
            cursor_phys: cursor_screen_point_physical(),
            bounds_phys,
            scale,
            moved: false,
        });
        pref
    };
    if let Some(pref) = preferred {
        manager.remember_layout(&window, &label, None, Some(pref));
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_resize_move(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let next = {
        let mut guard = manager.by_label.lock().unwrap();
        let Some(ctx) = guard.get_mut(&label) else { return Ok(()); };
        let Some(session) = ctx.resize.as_mut() else { return Ok(()); };
        let (cx, cy) = cursor_screen_point_physical();
        let min_phys = Size {
            width: (ctx.minimum.width as f64 * session.scale).round() as i32,
            height: (ctx.minimum.height as f64 * session.scale).round() as i32,
        };
        let bounds = resize_bounds(
            session.bounds_phys,
            &session.edge,
            cx - session.cursor_phys.0,
            cy - session.cursor_phys.1,
            min_phys,
        )?;
        if bounds.width != session.bounds_phys.width || bounds.height != session.bounds_phys.height {
            session.moved = true;
        }
        bounds
    };
    if let Ok(hwnd) = window.hwnd() {
        set_physical_bounds(hwnd, next);
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_resize_end(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let preferred = {
        let mut guard = manager.by_label.lock().unwrap();
        let Some(ctx) = guard.get_mut(&label) else { return Ok(()); };
        complete_resize(ctx, &window)
    };
    if let Some(pref) = preferred {
        manager.remember_layout(&window, &label, None, Some(pref));
    }
    Ok(())
}

#[tauri::command]
pub fn node_window_get_always_on_top(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<bool, String> {
    manager.verify_sender(&window)?;
    window.is_always_on_top().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn node_window_set_always_on_top(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    enabled: bool,
) -> Result<bool, String> {
    manager.verify_sender(&window)?;
    window.set_always_on_top(enabled).map_err(|e| e.to_string())?;
    window.is_always_on_top().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn node_window_copy_text(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    text: String,
) -> Result<(), String> {
    manager.verify_sender(&window)?;
    write_clipboard_text(&text)
}

#[tauri::command]
pub fn node_window_open_in_browser(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let target = {
        let guard = manager.by_label.lock().unwrap();
        guard.get(&label).ok_or("Window missing")?.target.clone()
    };
    let mut url = Url::parse(&format!("{}/", target.origin)).map_err(|e| e.to_string())?;
    url.query_pairs_mut()
        .append_pair("graph", &target.graph_id)
        .append_pair("node", &target.node_id);
    open_external_url(url.as_str())
}

#[tauri::command]
pub fn node_window_open_in_workspace(
    app: AppHandle,
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
    workspace: tauri::State<'_, WorkspaceManager>,
    session_id: Option<String>,
) -> Result<(), String> {
    let label = manager.verify_sender(&window)?;
    let target = {
        let guard = manager.by_label.lock().unwrap();
        guard.get(&label).ok_or("Window missing")?.target.clone()
    };
    if target.request_id.is_some() {
        return Err("Interaction windows have no workspace conversation.".to_string());
    }
    if let Some(ref s) = session_id {
        if s != "default" && !is_hex(s, 32) {
            return Err("Invalid node session target.".to_string());
        }
    }
    workspace.open(
        &app,
        &target.origin,
        Some(WorkspaceNodeRequest {
            graph_id: target.graph_id,
            node_id: target.node_id,
            session_id,
        }),
    )
}

#[tauri::command]
pub fn node_window_close(
    window: WebviewWindow,
    manager: tauri::State<'_, NodeWindowManager>,
) -> Result<(), String> {
    manager.verify_sender(&window)?;
    let _ = window.close();
    Ok(())
}
