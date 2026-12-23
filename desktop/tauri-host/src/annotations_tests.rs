use super::*;
use std::collections::HashMap;
use std::sync::Mutex;
use tauri::ipc::Origin;
use tokio::sync::oneshot;

#[test]
fn annotation_overlay_ipc_acl_allows_only_exact_local_windows_and_preserves_workspace() {
    let mut context: tauri::Context<tauri::Wry> = tauri::generate_context!();
    let auth = context.runtime_authority_mut();
    let local = Origin::Local;
    let remote = Origin::Remote {
        url: "http://127.0.0.1:8788/".parse().unwrap(),
    };

    for (command, owner, other_overlay) in [
        ("hud_pause", "annotation-hud", "annotation-overlay"),
        ("hud_stop", "annotation-hud", "annotation-overlay"),
        ("annotation_painted", "annotation-overlay", "annotation-hud"),
    ] {
        assert!(
            auth.resolve_access(command, owner, owner, &local).is_some(),
            "{command} must be allowed for local {owner}"
        );
        assert!(
            auth.resolve_access(command, other_overlay, other_overlay, &local)
                .is_none(),
            "{command} must be denied for cross-overlay window {other_overlay}"
        );
        assert!(
            auth.resolve_access(command, owner, owner, &remote).is_none(),
            "{command} must be denied for remote origin on {owner}"
        );
        assert!(
            auth.resolve_access(command, "workspace", "workspace", &local)
                .is_none(),
            "{command} must be denied for local workspace window"
        );
        assert!(
            auth.resolve_access(command, "workspace", "workspace", &remote)
                .is_none(),
            "{command} must be denied for remote workspace window"
        );
        assert!(
            auth.resolve_access(command, "node-1", "node-1", &local)
                .is_none(),
            "{command} must be denied for ordinary node window"
        );
    }

    assert!(
        auth.resolve_access("workspace_close", "workspace", "workspace", &remote)
            .is_some(),
        "existing remote workspace_close permission must remain intact"
    );
    assert!(
        auth.resolve_access("workspace_close", "workspace", "workspace", &local)
            .is_some(),
        "existing local workspace_close permission must remain intact"
    );
}

#[test]
fn deliver_annotation_painted_reports_missing_or_dropped_receivers() {
    let pending = Mutex::new(HashMap::new());
    assert!(deliver_annotation_painted(&pending, "unknown", None).is_err());

    let (tx, mut rx) = oneshot::channel();
    pending.lock().unwrap().insert("req-ok".to_string(), tx);
    deliver_annotation_painted(&pending, "req-ok", None).unwrap();
    assert_eq!(rx.try_recv().unwrap(), Ok(()));

    let (tx_err, mut rx_err) = oneshot::channel();
    pending.lock().unwrap().insert("req-err".to_string(), tx_err);
    deliver_annotation_painted(&pending, "req-err", Some("boom".to_string())).unwrap();
    assert_eq!(rx_err.try_recv().unwrap(), Err("boom".to_string()));

    let (tx_drop, rx_drop) = oneshot::channel();
    drop(rx_drop);
    pending
        .lock()
        .unwrap()
        .insert("req-drop".to_string(), tx_drop);
    assert!(deliver_annotation_painted(&pending, "req-drop", None).is_err());
}
