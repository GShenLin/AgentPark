use crate::contract::{write_receipt, PeerBoardTarget};
use crate::win32_native::open_external_url;
use std::path::PathBuf;
use tauri::{WebviewUrl, WebviewWindowBuilder};
use url::Url;

pub fn run(root: PathBuf, target: PeerBoardTarget) -> Result<(), String> {
    let url = Url::parse(&format!("{}/peer-board/{}", target.origin, target.peer_id))
        .map_err(|e| e.to_string())?;
    let profile = root
        .join(".runtime")
        .join("peer-board-profile")
        .join(&target.peer_id);
    tauri::Builder::default()
        .setup(move |app| {
            let board =
                WebviewWindowBuilder::new(app, "peer-board", WebviewUrl::External(url.clone()))
                    .title("AgentPark · 远程工作区")
                    .inner_size(1440.0, 960.0)
                    .min_inner_size(780.0, 540.0)
                    .data_directory(profile)
                    .on_navigation(move |next| {
                        next.origin() == url.origin() && next.path() == url.path()
                    })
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
