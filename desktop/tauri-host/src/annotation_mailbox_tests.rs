use super::*;
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

static TEST_DIR_SEQ: AtomicU64 = AtomicU64::new(0);

fn temp_mailbox(name: &str) -> PathBuf {
    let seq = TEST_DIR_SEQ.fetch_add(1, Ordering::SeqCst);
    let dir = std::env::temp_dir().join(format!(
        "agentpark-mailbox-{name}-{}-{seq}",
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    dir
}

#[test]
fn pre_existing_regular_tmp_is_never_truncated_or_removed_for_any_stem() {
    let sentinel = b"pre-existing: must survive";
    for stem in [
        "response-ready",
        "response-fatal",
        "response-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "pause",
        "stop",
    ] {
        for block_target in [false, true] {
            let dir = temp_mailbox(&format!("pre-tmp-{stem}-{block_target}"));
            let tmp = dir.join(format!("{stem}.tmp"));
            let target = dir.join(format!("{stem}.json"));
            fs::write(&tmp, sentinel).unwrap();
            if block_target {
                fs::create_dir(&target).unwrap();
            }

            let err = write_atomic_json(&dir, stem, r#"{"ok":true}"#).unwrap_err();
            assert!(err.contains(&format!("Failed to create {stem}.tmp")));
            assert_eq!(fs::read(&tmp).unwrap(), sentinel);
            assert!(!target.is_file());

            let _ = fs::remove_dir_all(&dir);
        }
    }
}

#[test]
fn consecutive_pause_signals_replace_existing_json_without_leaving_tmp() {
    let dir = temp_mailbox("consecutive-pause");
    write_atomic_json(&dir, "pause", r#"{"id":"1","reason":"hud_pause_button"}"#).unwrap();
    assert!(!dir.join("pause.tmp").exists());
    let first: Value =
        serde_json::from_str(&fs::read_to_string(dir.join("pause.json")).unwrap()).unwrap();
    assert_eq!(first["id"], "1");

    write_atomic_json(&dir, "pause", r#"{"id":"2","reason":"hud_pause_button"}"#).unwrap();
    assert!(!dir.join("pause.tmp").exists());
    let second: Value =
        serde_json::from_str(&fs::read_to_string(dir.join("pause.json")).unwrap()).unwrap();
    assert_eq!(second["id"], "2");

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn partial_write_failure_releases_handle_and_cleans_up_owned_tmp() {
    let dir = temp_mailbox("partial-write");
    let err = write_atomic_json_with(
        &dir,
        "response-ready",
        Duration::ZERO,
        |file| {
            file.write_all(b"{\"partial\":")?;
            Err(std::io::Error::new(
                std::io::ErrorKind::WriteZero,
                "simulated partial write",
            ))
        },
        |p| fs::remove_file(p),
    )
    .unwrap_err();
    assert!(err.contains("Failed to write response-ready.tmp"));
    assert!(err.contains("simulated partial write"));
    assert!(!dir.join("response-ready.tmp").exists());
    assert!(!dir.join("response-ready.json").exists());

    // Partial write failure + cleanup failure merges both errors.
    let err_both = write_atomic_json_with(
        &dir,
        "response-ready",
        Duration::ZERO,
        |file| {
            file.write_all(b"{\"partial\":")?;
            Err(std::io::Error::new(
                std::io::ErrorKind::WriteZero,
                "simulated partial write",
            ))
        },
        |_| {
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "locked partial tmp",
            ))
        },
    )
    .unwrap_err();
    assert!(err_both.contains("simulated partial write"));
    assert!(err_both.contains("failed to remove response-ready.tmp"));
    assert!(err_both.contains("locked partial tmp"));

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn blocked_tmp_dir_and_blocked_json_dir_behave_safely_and_merge_cleanup_errors() {
    let dir = temp_mailbox("blocked-dirs");
    let id_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    let blocked_tmp = dir.join(format!("response-{id_a}.tmp"));
    fs::create_dir(&blocked_tmp).unwrap();
    let err_tmp = write_reply_file(&dir, &json!({ "id": id_a, "ok": true })).unwrap_err();
    assert!(err_tmp.contains("Failed to create"));
    assert!(blocked_tmp.is_dir());
    assert!(!dir.join(format!("response-{id_a}.json")).exists());

    let id_b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    let blocked_json = dir.join(format!("response-{id_b}.json"));
    fs::create_dir(&blocked_json).unwrap();
    let err_json = write_reply_file(&dir, &json!({ "id": id_b, "ok": true })).unwrap_err();
    assert!(err_json.contains("Failed to commit"));
    assert!(blocked_json.is_dir());
    assert!(!dir.join(format!("response-{id_b}.tmp")).exists());

    let blocked_ready = dir.join("response-ready.json");
    fs::create_dir(&blocked_ready).unwrap();
    let err_cleanup = write_atomic_json_with(
        &dir,
        "response-ready",
        Duration::ZERO,
        |file| file.write_all(br#"{"id":"ready","ok":true}"#),
        |_| {
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "locked tmp",
            ))
        },
    )
    .unwrap_err();
    assert!(err_cleanup.contains("Failed to commit response-ready.json"));
    assert!(err_cleanup.contains("failed to remove response-ready.tmp"));
    assert!(err_cleanup.contains("locked tmp"));

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn deliver_reply_with_returns_distinct_three_state_outcomes_and_runs_hook_before_single_fatal() {
    // 1. Delivered (normal success & recoverable per-command error) must never invoke prepare_fatal
    let dir = temp_mailbox("three-state");
    let id1 = "0123456789abcdef0123456789abcdef";
    let id2 = "fedcba0987654321fedcba0987654321";
    assert_eq!(
        deliver_reply_file_with(
            &dir,
            &json!({ "id": id1, "ok": true, "hud_visible": true }),
            |_| panic!("prepare_fatal must not run on successful delivery"),
        ),
        ReplyDelivery::Delivered
    );
    assert_eq!(
        deliver_reply_file_with(
            &dir,
            &json!({ "id": id2, "ok": false, "error": "recoverable" }),
            |_| panic!("prepare_fatal must not run on delivered error reply"),
        ),
        ReplyDelivery::Delivered
    );
    assert!(!dir.join("response-fatal.json").exists());

    // 2. FatalDelivered via fallback invokes prepare_fatal BEFORE writing response-fatal.json once
    let id3 = "cccccccccccccccccccccccccccccccc";
    fs::create_dir(dir.join(format!("response-{id3}.json"))).unwrap();
    let mut hook_calls = 0usize;
    let fallback = deliver_reply_file_with(
        &dir,
        &json!({ "id": id3, "ok": false, "error": "SetWindowPos failed" }),
        |base| {
            hook_calls += 1;
            assert!(
                !dir.join("response-fatal.json").exists(),
                "fatal must not be written before prepare_fatal runs cleanup"
            );
            format!("{base}; overlay cleanup failed: injected")
        },
    );
    assert_eq!(hook_calls, 1);
    match fallback {
        ReplyDelivery::FatalDelivered { reason } => {
            assert!(reason.contains("SetWindowPos failed"));
            assert!(reason.contains(id3));
            assert!(reason.contains("Failed to commit"));
            assert!(reason.contains("overlay cleanup failed: injected"));
        }
        other => panic!("expected FatalDelivered, got {other:?}"),
    }
    assert!(!dir.join(format!("response-{id3}.tmp")).exists());
    let fatal: Value =
        serde_json::from_str(&fs::read_to_string(dir.join("response-fatal.json")).unwrap())
            .unwrap();
    assert_eq!(fatal["id"], "fatal");
    assert_eq!(fatal["ok"], false);
    let fatal_err = fatal["error"].as_str().unwrap();
    assert!(fatal_err.contains("SetWindowPos failed"));
    assert!(fatal_err.contains("overlay cleanup failed: injected"));

    // 3. Direct fatal Delivered runs prepare_fatal once and returns FatalDelivered
    let direct_dir = temp_mailbox("direct-fatal");
    assert_eq!(
        deliver_reply_file_with(
            &direct_dir,
            &json!({ "id": "fatal", "ok": false, "error": "display changed" }),
            |base| format!("{base}; HUD hide failed: injected"),
        ),
        ReplyDelivery::FatalDelivered {
            reason: "display changed; HUD hide failed: injected".to_string()
        }
    );

    // 4. Undelivered when mailbox unwritable or fatal blocked (preserves hook errors, no recursion)
    let missing_dir = temp_mailbox("unwritable");
    fs::remove_dir_all(&missing_dir).unwrap();
    match deliver_reply_file_with(
        &missing_dir,
        &json!({ "id": id3, "ok": false, "error": "original failure" }),
        |base| format!("{base}; overlay cleanup failed: injected"),
    ) {
        ReplyDelivery::Undelivered { error } => {
            assert!(error.contains("original failure"));
            assert!(error.contains("overlay cleanup failed: injected"));
            assert!(error.contains("fatal fallback delivery failed"));
        }
        other => panic!("expected Undelivered, got {other:?}"),
    }

    let fatal_blocked = temp_mailbox("fatal-blocked");
    fs::create_dir(fatal_blocked.join("response-fatal.json")).unwrap();
    match deliver_reply_file_with(
        &fatal_blocked,
        &json!({ "id": "fatal", "ok": false, "error": "bootstrap failed" }),
        |base| format!("{base}; HUD hide failed: injected"),
    ) {
        ReplyDelivery::Undelivered { error } => {
            assert!(error.contains("bootstrap failed"));
            assert!(error.contains("HUD hide failed: injected"));
            assert!(error.contains("Failed to commit response-fatal.json"));
            assert!(!error.contains("fatal fallback delivery failed"));
        }
        other => panic!("expected Undelivered, got {other:?}"),
    }
    assert!(!fatal_blocked.join("response-fatal.tmp").exists());

    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&direct_dir);
    let _ = fs::remove_dir_all(&fatal_blocked);
}

#[test]
fn malformed_outbound_ids_preserve_identity_and_cleanup_diagnostics_and_keep_valid_controls() {
    let valid_hex = "0123456789abcdef0123456789abcdef";
    let cases = [
        ("missing", json!({ "ok": false, "error": "operation failed" }), Some("Reply payload is missing id.")),
        ("missing-ok", json!({ "ok": true }), Some("Reply payload is missing id.")),
        ("null-id", json!({ "id": null, "ok": false, "error": "operation failed" }), Some("Reply payload is missing id.")),
        ("integer-id", json!({ "id": 42, "ok": false, "error": "operation failed" }), Some("Reply payload is missing id.")),
        ("bad-string", json!({ "id": "not-an-id", "ok": false, "error": "operation failed" }), Some("Invalid reply id 'not-an-id'.")),
        ("path-escape", json!({ "id": "../escape", "ok": false, "error": "operation failed" }), Some("Invalid reply id '../escape'.")),
        ("empty-string", json!({ "id": "", "ok": false, "error": "operation failed" }), Some("Invalid reply id ''.")),
        ("explicit-fatal", json!({ "id": "fatal", "ok": false, "error": "operation failed" }), None),
        ("ready", json!({ "id": "ready", "ok": true, "displays": [] }), None),
        ("recoverable", json!({ "id": valid_hex, "ok": false, "error": "operation failed" }), None),
    ];

    for (name, payload, expected_id_err) in cases {
        for blocked_fatal in [false, true] {
            let dir = temp_mailbox(&format!("outbound-{name}-{blocked_fatal}"));
            if blocked_fatal {
                fs::create_dir(dir.join("response-fatal.tmp")).unwrap();
            }
            let mut hook_calls = 0usize;
            let result = deliver_reply_file_with(&dir, &payload, |base| {
                hook_calls += 1;
                assert!(
                    !dir.join("response-fatal.json").exists(),
                    "{name}: fatal must not exist before prepare_fatal runs"
                );
                format!("{base}; overlay cleanup failed: injected")
            });

            if matches!(name, "ready" | "recoverable") {
                assert_eq!(result, ReplyDelivery::Delivered, "{name}-{blocked_fatal}");
                assert_eq!(hook_calls, 0, "{name}-{blocked_fatal}");
                assert!(!dir.join("response-fatal.json").exists());
                let stem = payload["id"].as_str().unwrap();
                assert!(dir.join(format!("response-{stem}.json")).is_file());
                let _ = fs::remove_dir_all(&dir);
                continue;
            }

            assert_eq!(hook_calls, 1, "{name}-{blocked_fatal}");
            assert!(!dir.join("response-not-an-id.json").exists());
            let message = match result {
                ReplyDelivery::FatalDelivered { reason } => {
                    assert!(!blocked_fatal, "{name}: cannot deliver when fatal blocked");
                    let written: Value = serde_json::from_slice(
                        &fs::read(dir.join("response-fatal.json")).unwrap(),
                    )
                    .unwrap();
                    assert_eq!(written["id"], "fatal");
                    assert_eq!(written["ok"], false);
                    assert_eq!(written["error"].as_str(), Some(reason.as_str()));
                    reason
                }
                ReplyDelivery::Undelivered { error } => {
                    assert!(blocked_fatal, "{name}: expected FatalDelivered when unblocked");
                    assert!(!dir.join("response-fatal.json").exists());
                    if name == "explicit-fatal" {
                        assert!(error.contains("failed to deliver reply for 'fatal'"));
                        assert!(!error.contains("fatal fallback delivery failed"));
                    } else {
                        assert!(error.contains("fatal fallback delivery failed"));
                    }
                    error
                }
                ReplyDelivery::Delivered => panic!("{name}: unexpected Delivered"),
            };

            assert!(message.contains("overlay cleanup failed: injected"), "{name}: {message}");
            if let Some(orig) = payload.get("error").and_then(Value::as_str) {
                assert!(message.contains(orig), "{name}: {message}");
            }
            if let Some(id_err) = expected_id_err {
                assert!(message.contains(id_err), "{name}: {message}");
                assert!(
                    !message.contains("for 'fatal'"),
                    "{name}: malformed id must not pretend to be 'fatal': {message}"
                );
            } else {
                assert!(!message.contains("missing id"), "{name}: {message}");
                assert!(!message.contains("Invalid reply id"), "{name}: {message}");
            }

            let _ = fs::remove_dir_all(&dir);
        }
    }
}
