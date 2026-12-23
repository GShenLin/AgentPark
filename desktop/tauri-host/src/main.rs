#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod annotation_commands;
mod annotation_lease;
mod annotation_mailbox;
mod annotation_poll;
mod annotations;
mod annotations_hud;
mod bridges;
mod contract;
mod geometry;
mod layout_store;
mod node_window;
mod node_window_commands;
mod overlay_window;
mod peer_board;
mod tray_channel;
mod tray_host;
mod tray_icons;
mod tray_menu;
mod webview2_policy;
mod win32_native;
mod workspace_window;

use contract::{parse_launch, workspace_root, LaunchTarget};
use node_window::NodeWindowManager;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use tauri::{AppHandle, Manager, RunEvent};
use tray_host::TrayManager;
use workspace_window::WorkspaceManager;

fn dispatch_target(app: &AppHandle, target: LaunchTarget) {
    match target {
        LaunchTarget::Tray(tray_target) => {
            let mgr = app.state::<Arc<TrayManager>>();
            if let Err(err) = mgr.launch_tray(app, tray_target) {
                eprintln!("Tray launch failed: {err}");
            }
        }
        LaunchTarget::Node(node_target) => {
            let mgr = app.state::<NodeWindowManager>();
            if let Err(err) = mgr.open(app, node_target) {
                eprintln!("Node window launch failed: {err}");
            }
        }
        LaunchTarget::Annotation(_) | LaunchTarget::PeerBoard(_) => {}
    }
}

fn main() {
    win32_native::set_app_user_model_id("AgentPark.Desktop");
    let raw_args: Vec<String> = std::env::args().skip(1).collect();
    let initial = match parse_launch(&raw_args) {
        Ok(target) => target,
        Err(err) => {
            eprintln!("AgentParkDesktop launch error: {err}");
            std::process::exit(2);
        }
    };

    let root = workspace_root();

    // A Board is a standalone host. It must not forward its launch to a retained tray process.
    if let LaunchTarget::PeerBoard(target) = initial {
        if let Err(err) = peer_board::run(root, target) {
            eprintln!("{err}");
            std::process::exit(1);
        }
        return;
    }

    if let LaunchTarget::Annotation(annotation_target) = initial {
        if let Err(err) = annotations::run_annotation_host(root, annotation_target) {
            eprintln!("{err}");
            std::process::exit(1);
        }
        return;
    }

    let quitting = Arc::new(AtomicBool::new(false));
    let workspace_mgr = WorkspaceManager::new(root.clone(), quitting.clone());
    let node_mgr = NodeWindowManager::new(root.clone());
    let tray_mgr = Arc::new(TrayManager::new(root, quitting.clone()));
    let tray_mgr_exit = tray_mgr.clone();
    let quitting_exit = quitting.clone();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            let forwarded: Vec<String> = args.into_iter().skip(1).collect();
            match parse_launch(&forwarded) {
                Ok(target) => dispatch_target(app, target),
                Err(err) => eprintln!("Ignored invalid forwarded launch: {err}"),
            }
        }))
        .manage(workspace_mgr)
        .manage(node_mgr)
        .manage(tray_mgr)
        .invoke_handler(tauri::generate_handler![
            workspace_window::workspace_close,
            workspace_window::workspace_set_caption_tone,
            node_window_commands::node_window_ready,
            node_window_commands::node_window_fail,
            node_window_commands::node_window_visibility,
            node_window_commands::node_window_set_mode,
            node_window_commands::node_window_retarget,
            node_window_commands::node_window_toggle_full_screen,
            node_window_commands::node_window_minimize,
            node_window_commands::node_window_drag_start,
            node_window_commands::node_window_drag_move,
            node_window_commands::node_window_drag_end,
            node_window_commands::node_window_resize_start,
            node_window_commands::node_window_resize_move,
            node_window_commands::node_window_resize_end,
            node_window_commands::node_window_get_always_on_top,
            node_window_commands::node_window_set_always_on_top,
            node_window_commands::node_window_copy_text,
            node_window_commands::node_window_open_in_browser,
            node_window_commands::node_window_open_in_workspace,
            node_window_commands::node_window_close,
        ])
        .setup(move |app| {
            dispatch_target(app.handle(), initial);
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("Failed to initialize AgentParkDesktop");

    app.run(move |_handle, event| match event {
        RunEvent::ExitRequested { api, .. } => {
            if !quitting_exit.load(Ordering::SeqCst) {
                api.prevent_exit();
            }
        }
        RunEvent::Exit => {
            quitting_exit.store(true, Ordering::SeqCst);
            tray_mgr_exit.dispose_all();
        }
        _ => {}
    });
}
