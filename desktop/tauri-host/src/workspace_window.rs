use crate::bridges::workspace_bridge_script;
use crate::contract::{is_same_origin, stable_label};
use crate::peer_board::PeerBoardWindow;
use crate::webview2_policy::attach_permission_policy;
use crate::win32_native::{open_external_url, set_titlebar_dark_mode};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};
use url::Url;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceNodeRequest {
    pub graph_id: String,
    pub node_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

struct WorkspaceEntry {
    label: String,
    origin: String,
    restart_state: String,
}

pub struct WorkspaceManager {
    root: PathBuf,
    quitting: Arc<AtomicBool>,
    entries: Mutex<HashMap<String, WorkspaceEntry>>,
}

impl WorkspaceManager {
    pub fn new(root: PathBuf, quitting: Arc<AtomicBool>) -> Self {
        Self {
            root,
            quitting,
            entries: Mutex::new(HashMap::new()),
        }
    }

    pub fn profile_dir(&self) -> PathBuf {
        self.root.join(".runtime").join("node-window-profile")
    }

    pub fn origin_for_label(&self, label: &str) -> Option<String> {
        let guard = self.entries.lock().unwrap();
        guard
            .values()
            .find(|e| e.label == label)
            .map(|e| e.origin.clone())
    }

    pub fn open(
        &self,
        app: &AppHandle,
        origin: &str,
        node_target: Option<WorkspaceNodeRequest>,
    ) -> Result<(), String> {
        let label = stable_label("workspace", origin);
        if let Some(win) = app.get_webview_window(&label) {
            if let Some(req) = node_target {
                let current_url = win.url().map(|u| u.to_string()).unwrap_or_default();
                if !is_same_origin(&current_url, origin) {
                    return Err("工作台来源已变更。".to_string());
                }
                push_node_request(&win, &req);
            }
            foreground(&win);
            return Ok(());
        }

        let target_url = Url::parse(&format!("{origin}/")).map_err(|e| e.to_string())?;
        let origin_nav = origin.to_string();
        let origin_new = origin.to_string();
        let quitting = self.quitting.clone();
        let label_close = label.clone();

        let builder = WebviewWindowBuilder::new(app, &label, WebviewUrl::External(target_url))
            .title("AgentPark")
            .inner_size(1440.0, 960.0)
            .min_inner_size(760.0, 540.0)
            .resizable(true)
            .maximizable(true)
            .minimizable(true)
            .decorations(true)
            .visible(true)
            .data_directory(self.profile_dir())
            // Keep WebView2's native HTML5 drag-and-drop (session/queue reordering and file drops);
            // Tauri's default Windows drag-drop handler revokes WebView2's OLE drop target.
            .disable_drag_drop_handler()
            .initialization_script(&workspace_bridge_script())
            .on_navigation(move |url| {
                let url_str = url.as_str();
                if is_same_origin(url_str, &origin_nav) {
                    true
                } else {
                    let _ = open_external_url(url_str);
                    false
                }
            })
            .on_new_window(move |url, _features| {
                let url_str = url.as_str();
                if !is_same_origin(url_str, &origin_new) {
                    let _ = open_external_url(url_str);
                } else {
                    let _ = open_external_url(url_str);
                }
                tauri::webview::NewWindowResponse::Deny
            });

        let win = builder.build().map_err(|e| format!("Failed to open workspace window: {e}"))?;
        attach_permission_policy(&win, Some(origin.to_string()));

        let app_for_event = app.clone();
        let win_for_event = win.clone();
        let origin_for_event = origin.to_string();
        win.on_window_event(move |event| match event {
            WindowEvent::CloseRequested { api, .. } => {
                if !quitting.load(Ordering::SeqCst) {
                    api.prevent_close();
                    let _ = win_for_event.hide();
                }
            }
            WindowEvent::Destroyed => {
                if let Some(mgr) = app_for_event.try_state::<WorkspaceManager>() {
                    let mut guard = mgr.entries.lock().unwrap();
                    if guard.get(&origin_for_event).map(|e| e.label.as_str()) == Some(&label_close) {
                        guard.remove(&origin_for_event);
                    }
                }
            }
            _ => {}
        });

        let restart_state = {
            let mut guard = self.entries.lock().unwrap();
            let prev_state = guard
                .get(origin)
                .map(|e| e.restart_state.clone())
                .unwrap_or_else(|| "idle".to_string());
            guard.insert(
                origin.to_string(),
                WorkspaceEntry {
                    label: label.clone(),
                    origin: origin.to_string(),
                    restart_state: prev_state.clone(),
                },
            );
            prev_state
        };

        if restart_state != "idle" {
            push_restart_state(&win, &restart_state);
        }
        if let Some(req) = node_target {
            push_node_request(&win, &req);
        }
        foreground(&win);
        Ok(())
    }

    pub fn set_restart_state(&self, app: &AppHandle, origin: &str, state: &str) {
        let label = {
            let mut guard = self.entries.lock().unwrap();
            if let Some(entry) = guard.get_mut(origin) {
                entry.restart_state = state.to_string();
                Some(entry.label.clone())
            } else {
                None
            }
        };
        if let Some(label) = label {
            if let Some(win) = app.get_webview_window(&label) {
                push_restart_state(&win, state);
            }
        }
    }

    pub fn refresh(&self, app: &AppHandle, origin: &str) -> Result<(), String> {
        let label = stable_label("workspace", origin);
        let Some(win) = app.get_webview_window(&label) else {
            return Ok(());
        };
        let current = win.url().map(|u| u.to_string()).unwrap_or_default();
        if !is_same_origin(&current, origin) {
            return Err("工作台来源已变更。".to_string());
        }
        let _ = win.eval("window.location.reload()");
        Ok(())
    }

    pub fn hide_all_or_close(&self, app: &AppHandle) {
        let labels: Vec<String> = {
            let guard = self.entries.lock().unwrap();
            guard.values().map(|e| e.label.clone()).collect()
        };
        for label in labels {
            if let Some(win) = app.get_webview_window(&label) {
                let _ = win.destroy();
            }
        }
    }
}

fn foreground(win: &WebviewWindow) {
    let _ = win.unminimize();
    let _ = win.show();
    let _ = win.set_focus();
}

fn push_restart_state(win: &WebviewWindow, state: &str) {
    if let Ok(encoded) = serde_json::to_string(state) {
        let _ = win.eval(&format!(
            "window.__apWorkspaceHooks && window.__apWorkspaceHooks.emitRestart({encoded})"
        ));
    }
}

fn push_node_request(win: &WebviewWindow, req: &WorkspaceNodeRequest) {
    if let Ok(encoded) = serde_json::to_string(req) {
        let _ = win.eval(&format!(
            "window.__apWorkspaceHooks && window.__apWorkspaceHooks.emitNode({encoded})"
        ));
    }
}

fn verify_workspace_sender(window: &WebviewWindow) -> Result<(), String> {
    let current = window.url().map_err(|e| e.to_string())?;
    let trusted = if let Some(board) = window.try_state::<PeerBoardWindow>() {
        board.accepts_sender(window.label(), &current)
    } else {
        window
            .try_state::<WorkspaceManager>()
            .and_then(|manager| manager.origin_for_label(window.label()))
            .is_some_and(|origin| is_same_origin(current.as_str(), &origin))
    };
    if !trusted {
        return Err("Untrusted workspace window sender.".to_string());
    }
    Ok(())
}

#[tauri::command]
pub fn workspace_close(window: WebviewWindow) -> Result<(), String> {
    verify_workspace_sender(&window)?;
    if window.is_focused().map_err(|e| e.to_string())? {
        // Follow the caption close path: the tray retains its workspace, standalone boards exit.
        window.close().map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
pub fn workspace_set_caption_tone(
    window: WebviewWindow,
    tone: String,
) -> Result<(), String> {
    verify_workspace_sender(&window)?;
    if tone != "dark" && tone != "light" {
        return Ok(());
    }
    if let Ok(hwnd) = window.hwnd() {
        set_titlebar_dark_mode(hwnd, tone == "dark");
    }
    Ok(())
}
