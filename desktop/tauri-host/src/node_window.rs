use crate::bridges::node_window_bridge_script;
use crate::contract::{is_same_origin, stable_label, window_key, write_receipt, NodeTarget};
use crate::geometry::{fit_bounds, Rect, Size};
use crate::layout_store::{StoredLayout, WindowLayoutStore};
use crate::webview2_policy::attach_permission_policy;
use crate::win32_native::{
    get_window_physical_rect, open_external_url, window_scale_factor, work_area_dip_for_rect,
};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Mutex;
use tauri::{
    AppHandle, LogicalPosition, LogicalSize, Manager, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder, WindowEvent,
};
use url::Url;

const DEFAULT_NODE_WIDTH: i32 = 720;
const DEFAULT_NODE_HEIGHT: i32 = 640;

#[derive(Clone, Copy)]
pub(crate) struct DragSession {
    pub cursor_phys: (i32, i32),
    pub bounds_phys: Rect,
}

#[derive(Clone)]
pub(crate) struct ResizeSession {
    pub edge: String,
    pub cursor_phys: (i32, i32),
    pub bounds_phys: Rect,
    pub scale: f64,
    pub moved: bool,
}

pub(crate) struct NodeWindowContext {
    pub target: NodeTarget,
    pub minimum: Size,
    pub mode: String,
    pub bounds_dip: HashMap<String, Rect>,
    pub note_height: i32,
    pub uses_preferred_size: bool,
    pub receipts: Vec<String>,
    pub ready: bool,
    pub failure: String,
    pub full_screen_bounds: Option<Rect>,
    pub drag: Option<DragSession>,
    pub resize: Option<ResizeSession>,
}

pub struct NodeWindowManager {
    pub(crate) root: PathBuf,
    layouts: Mutex<WindowLayoutStore>,
    pub(crate) by_key: Mutex<HashMap<String, String>>,
    pub(crate) by_label: Mutex<HashMap<String, NodeWindowContext>>,
}

impl NodeWindowManager {
    pub fn new(root: PathBuf) -> Self {
        let store_path = root
            .join(".runtime")
            .join("node-window-profile")
            .join("window-layouts.json");
        Self {
            root,
            layouts: Mutex::new(WindowLayoutStore::load(store_path)),
            by_key: Mutex::new(HashMap::new()),
            by_label: Mutex::new(HashMap::new()),
        }
    }

    fn profile_dir(&self) -> PathBuf {
        self.root.join(".runtime").join("node-window-profile")
    }

    pub fn open(&self, app: &AppHandle, target: NodeTarget) -> Result<(), String> {
        let key = window_key(&target);
        if let Some(existing_label) = self.by_key.lock().unwrap().get(&key).cloned() {
            if let Some(win) = app.get_webview_window(&existing_label) {
                let (receipts_to_ack, ack_state) = {
                    let mut guard = self.by_label.lock().unwrap();
                    if let Some(ctx) = guard.get_mut(&existing_label) {
                        if let Some(sess) = &target.session_id {
                            ctx.target.session_id = Some(sess.clone());
                            if let Ok(encoded) = serde_json::to_string(sess) {
                                let _ = win.eval(&format!(
                                    "window.__apNodeHooks && window.__apNodeHooks.emitSession({encoded})"
                                ));
                            }
                        }
                        ctx.receipts.push(target.receipt.clone());
                        if !ctx.failure.is_empty() {
                            (
                                std::mem::take(&mut ctx.receipts),
                                Some(Err(ctx.failure.clone())),
                            )
                        } else if ctx.ready {
                            (std::mem::take(&mut ctx.receipts), Some(Ok(())))
                        } else {
                            (Vec::new(), None)
                        }
                    } else {
                        (Vec::new(), None)
                    }
                };
                if let Some(state) = ack_state {
                    for id in receipts_to_ack {
                        match &state {
                            Ok(()) => {
                                let _ = write_receipt(&self.root, &id, true, None);
                            }
                            Err(msg) => {
                                let _ = write_receipt(&self.root, &id, false, Some(msg));
                            }
                        }
                    }
                }
                let _ = win.unminimize();
                let _ = win.show();
                let _ = win.set_focus();
                return Ok(());
            } else {
                self.by_key.lock().unwrap().remove(&key);
                self.by_label.lock().unwrap().remove(&existing_label);
            }
        }

        let is_interaction = target.request_id.is_some();
        let (saved, preferred_size) = if is_interaction {
            (None, None)
        } else {
            let store = self.layouts.lock().unwrap();
            (store.get(&key), store.preferred_size())
        };
        let minimum = if is_interaction {
            Size { width: 340, height: 280 }
        } else {
            Size { width: 240, height: 180 }
        };

        let initial_bounds = compute_initial_bounds(is_interaction, saved.as_ref(), preferred_size, minimum);
        let label = stable_label("node", &key);
        let initial_target_obj = serde_json::json!({
            "graphId": target.graph_id,
            "nodeId": target.node_id,
            "sessionId": target.session_id,
            "requestId": target.request_id,
        });
        let target_json = strip_null_fields(initial_target_obj).to_string();
        let init_script = node_window_bridge_script(&target_json, is_interaction);

        let url = Url::parse(&format!("{}/", target.origin)).map_err(|e| e.to_string())?;
        let origin_nav = target.origin.clone();

        let builder = WebviewWindowBuilder::new(app, &label, WebviewUrl::External(url))
            .title("AgentPark · 小 Agent")
            .position(initial_bounds.x as f64, initial_bounds.y as f64)
            .inner_size(initial_bounds.width as f64, initial_bounds.height as f64)
            .min_inner_size(minimum.width as f64, minimum.height as f64)
            .decorations(false)
            .transparent(true)
            .shadow(false)
            .always_on_top(is_interaction)
            .resizable(is_interaction)
            .visible(false)
            .data_directory(self.profile_dir())
            // Keep WebView2's native HTML5 drag-and-drop (session/queue reordering and file drops);
            // Tauri's default Windows drag-drop handler revokes WebView2's OLE drop target.
            .disable_drag_drop_handler()
            .initialization_script(&init_script)
            .on_navigation(move |nav_url| is_same_origin(nav_url.as_str(), &origin_nav))
            .on_new_window(move |new_url, _| {
                let _ = open_external_url(new_url.as_str());
                tauri::webview::NewWindowResponse::Deny
            });

        let win = builder.build().map_err(|e| {
            let msg = format!("Failed to open node window: {e}");
            let _ = write_receipt(&self.root, &target.receipt, false, Some(&msg));
            msg
        })?;
        attach_permission_policy(&win, Some(target.origin.clone()));

        let ctx = NodeWindowContext {
            target: target.clone(),
            minimum,
            mode: "card".to_string(),
            bounds_dip: saved.as_ref().map(|s| s.bounds.clone()).unwrap_or_default(),
            note_height: saved.as_ref().map(|s| s.note_height).unwrap_or(0),
            uses_preferred_size: preferred_size.is_some(),
            receipts: vec![target.receipt.clone()],
            ready: false,
            failure: String::new(),
            full_screen_bounds: None,
            drag: None,
            resize: None,
        };
        self.by_key.lock().unwrap().insert(key, label.clone());
        self.by_label.lock().unwrap().insert(label.clone(), ctx);

        let app_ev = app.clone();
        let win_ev = win.clone();
        let label_ev = label.clone();
        win.on_window_event(move |event| match event {
            WindowEvent::Focused(false) => {
                if let Some(mgr) = app_ev.try_state::<NodeWindowManager>() {
                    mgr.on_blur(&win_ev, &label_ev);
                }
            }
            WindowEvent::CloseRequested { .. } => {
                if let Some(mgr) = app_ev.try_state::<NodeWindowManager>() {
                    mgr.remember_on_close(&win_ev, &label_ev);
                }
            }
            WindowEvent::Destroyed => {
                if let Some(mgr) = app_ev.try_state::<NodeWindowManager>() {
                    mgr.on_destroyed(&label_ev);
                }
            }
            WindowEvent::Resized(_) => {
                let visible = is_window_visible(&win_ev);
                let _ = win_ev.eval(&format!(
                    "window.__apNodeHooks && window.__apNodeHooks.emitVisibility({visible})"
                ));
            }
            _ => {}
        });

        Ok(())
    }

    fn on_blur(&self, win: &WebviewWindow, label: &str) {
        let preferred = {
            let mut guard = self.by_label.lock().unwrap();
            let Some(ctx) = guard.get_mut(label) else { return; };
            ctx.drag = None;
            complete_resize(ctx, win)
        };
        if let Some(pref) = preferred {
            self.remember_layout(win, label, None, Some(pref));
        }
    }

    fn remember_on_close(&self, win: &WebviewWindow, label: &str) {
        let preferred = {
            let mut guard = self.by_label.lock().unwrap();
            let Some(ctx) = guard.get_mut(label) else { return; };
            ctx.drag = None;
            complete_resize(ctx, win)
        };
        self.remember_layout(win, label, None, preferred);
    }

    fn on_destroyed(&self, label: &str) {
        let removed = self.by_label.lock().unwrap().remove(label);
        if let Some(ctx) = removed {
            let key = window_key(&ctx.target);
            let mut keys = self.by_key.lock().unwrap();
            if keys.get(&key).map(|s| s.as_str()) == Some(label) {
                keys.remove(&key);
            }
            for id in ctx.receipts {
                let _ = write_receipt(&self.root, &id, false, Some("Node window closed before readiness."));
            }
        }
    }

    pub(crate) fn remember_layout(
        &self,
        win: &WebviewWindow,
        label: &str,
        previous_key: Option<String>,
        preferred_size: Option<Size>,
    ) {
        let snapshot = {
            let guard = self.by_label.lock().unwrap();
            let Some(ctx) = guard.get(label) else { return; };
            if ctx.target.request_id.is_some() || !ctx.ready {
                return;
            }
            let current = ctx.full_screen_bounds.or_else(|| window_bounds_dip(win));
            let Some(current) = current else { return; };
            let mut bounds = ctx.bounds_dip.clone();
            bounds.insert(ctx.mode.clone(), current);
            if !bounds.contains_key("card") {
                return;
            }
            (
                window_key(&ctx.target),
                StoredLayout {
                    bounds,
                    note_height: ctx.note_height.clamp(0, 248),
                },
            )
        };
        let mut store = self.layouts.lock().unwrap();
        let _ = store.save(snapshot.0, snapshot.1, previous_key.as_deref(), preferred_size);
    }

    pub(crate) fn verify_sender(&self, window: &WebviewWindow) -> Result<String, String> {
        let label = window.label().to_string();
        let expected_origin = {
            let guard = self.by_label.lock().unwrap();
            guard
                .get(&label)
                .map(|c| c.target.origin.clone())
                .ok_or_else(|| "Untrusted node window sender.".to_string())?
        };
        let current = window.url().map(|u| u.to_string()).unwrap_or_default();
        if !is_same_origin(&current, &expected_origin) {
            return Err("Untrusted node window sender.".to_string());
        }
        Ok(label)
    }
}

fn compute_initial_bounds(
    is_interaction: bool,
    saved: Option<&StoredLayout>,
    preferred_size: Option<Size>,
    minimum: Size,
) -> Rect {
    if is_interaction {
        let (area, _) = work_area_dip_for_rect(None);
        return fit_bounds(
            Rect {
                x: area.x + (area.width - 500) / 2,
                y: area.y + (area.height - 650) / 2,
                width: 500,
                height: 650,
            },
            area,
            minimum,
        );
    }
    let placement = saved.and_then(|s| s.bounds.get("card")).copied();
    let (area, _) = work_area_dip_for_rect(placement);
    let width = preferred_size
        .map(|s| s.width)
        .or_else(|| placement.map(|r| r.width))
        .unwrap_or(DEFAULT_NODE_WIDTH);
    let height = preferred_size
        .map(|s| s.height)
        .or_else(|| placement.map(|r| r.height))
        .unwrap_or(DEFAULT_NODE_HEIGHT);
    let x = placement
        .map(|r| r.x)
        .unwrap_or_else(|| area.x + (area.width - width) / 2);
    let y = placement
        .map(|r| r.y)
        .unwrap_or_else(|| area.y + (area.height - height) / 2);
    fit_bounds(Rect { x, y, width, height }, area, minimum)
}

fn strip_null_fields(mut value: serde_json::Value) -> serde_json::Value {
    if let Some(map) = value.as_object_mut() {
        map.retain(|_, v| !v.is_null());
    }
    value
}

pub(crate) fn is_window_visible(win: &WebviewWindow) -> bool {
    win.is_visible().unwrap_or(false) && !win.is_minimized().unwrap_or(false)
}

pub(crate) fn window_bounds_dip(win: &WebviewWindow) -> Option<Rect> {
    let hwnd = win.hwnd().ok()?;
    let phys = get_window_physical_rect(hwnd)?;
    let scale = window_scale_factor(hwnd);
    Some(Rect {
        x: (phys.x as f64 / scale).round() as i32,
        y: (phys.y as f64 / scale).round() as i32,
        width: (phys.width as f64 / scale).round() as i32,
        height: (phys.height as f64 / scale).round() as i32,
    })
}

pub(crate) fn apply_bounds_dip(win: &WebviewWindow, rect: Rect) {
    let _ = win.set_position(LogicalPosition::new(rect.x as f64, rect.y as f64));
    let _ = win.set_size(LogicalSize::new(rect.width as f64, rect.height as f64));
}

pub(crate) fn complete_resize(ctx: &mut NodeWindowContext, win: &WebviewWindow) -> Option<Size> {
    let session = ctx.resize.take()?;
    if !session.moved
        || ctx.target.request_id.is_some()
        || ctx.full_screen_bounds.is_some()
        || ctx.mode != "card"
    {
        return None;
    }
    let current = window_bounds_dip(win)?;
    let start_w = (session.bounds_phys.width as f64 / session.scale).round() as i32;
    let start_h = (session.bounds_phys.height as f64 / session.scale).round() as i32;
    if current.width != start_w || current.height != start_h {
        Some(Size {
            width: current.width,
            height: current.height,
        })
    } else {
        None
    }
}
