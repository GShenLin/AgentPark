use crate::bridges::workspace_bridge_script;
use crate::contract::{write_receipt, PeerBoardTarget};
use crate::win32_native::open_external_url;
use crate::workspace_window;
use std::path::PathBuf;
use tauri::{WebviewUrl, WebviewWindowBuilder};
use url::Url;

const LABEL: &str = "peer-board";

#[derive(Clone)]
pub struct PeerBoardWindow(Url);

impl PeerBoardWindow {
    fn allows_navigation(&self, url: &Url) -> bool {
        url.origin() == self.0.origin() && url.path() == self.0.path()
    }

    pub fn accepts_sender(&self, label: &str, url: &Url) -> bool {
        label == LABEL && self.allows_navigation(url)
    }
}

pub fn run(root: PathBuf, target: PeerBoardTarget) -> Result<(), String> {
    let url = Url::parse(&format!("{}/peer-board/{}", target.origin, target.peer_id))
        .map_err(|e| e.to_string())?;
    let profile = root
        .join(".runtime")
        .join("peer-board-profile")
        .join(&target.peer_id);
    let board_window = PeerBoardWindow(url.clone());
    tauri::Builder::default()
        .manage(board_window.clone())
        .invoke_handler(tauri::generate_handler![
            workspace_window::workspace_close,
            workspace_window::workspace_set_caption_tone,
        ])
        .setup(move |app| {
            let board = WebviewWindowBuilder::new(app, LABEL, WebviewUrl::External(url))
                .title("AgentPark · 远程工作区")
                .inner_size(1440.0, 960.0)
                .min_inner_size(780.0, 540.0)
                .data_directory(profile)
                // Keep WebView2's native HTML5 drag-and-drop (session/queue reordering and file drops);
                // Tauri's default Windows drag-drop handler revokes WebView2's OLE drop target.
                .disable_drag_drop_handler()
                .initialization_script(&workspace_bridge_script())
                .on_navigation(move |next| board_window.allows_navigation(next))
                .on_new_window(|next, _| {
                    if matches!(next.scheme(), "http" | "https") {
                        let _ = open_external_url(next.as_str());
                    }
                    tauri::webview::NewWindowResponse::Deny
                })
                .build();
            match board {
                Ok(_) => write_receipt(&root, &target.receipt, true, None)?,
                Err(err) => {
                    write_receipt(&root, &target.receipt, false, Some(&err.to_string()))?;
                    app.handle().exit(1);
                }
            }
            Ok(())
        })
        .run(tauri::generate_context!())
        .map_err(|e| format!("Peer Board host failed: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workspace_commands_are_bound_to_the_launched_peer_window() {
        let url = Url::parse(&format!(
            "http://127.0.0.1:8766/peer-board/{}",
            "a".repeat(64)
        ))
        .unwrap();
        let window = PeerBoardWindow(url.clone());
        assert!(window.accepts_sender(LABEL, &url));
        assert!(!window.accepts_sender("workspace", &url));
        assert!(!window.accepts_sender(LABEL, &url.join("/").unwrap()));
        assert!(!window.accepts_sender(LABEL, &url.join(&"b".repeat(64)).unwrap()));
        let mut other = url;
        other.set_port(Some(8767)).unwrap();
        assert!(!window.accepts_sender(LABEL, &other));
    }
}
