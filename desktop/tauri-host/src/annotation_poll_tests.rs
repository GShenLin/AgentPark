use super::*;
use crate::annotation_lease::tests::{
    block, draw, fresh_lease, has, hud, put, read, FakeHostOps,
};
use crate::annotation_lease::{deliver_annotation_painted, expire_overlay_if_current};
use crate::annotations::OVERLAY_LABEL;
use crate::annotations_hud::HUD_LABEL;
use serde_json::json;

const A: &str = "1234567890abcdef1234567890abcdef";
const B: &str = "fedcba0987654321fedcba0987654321";
const C: &str = "00112233445566778899aabbccddeeff";

#[tokio::test]
async fn damaged_utf8_oversized_binary_and_directory_enter_single_terminal_fatal() {
    let cases: [(&str, Option<Vec<u8>>); 3] = [
        ("bad-utf8", Some(b"{\"id\":\"\xff\"}".to_vec())),
        ("long-bad-utf8", Some(vec![0xff; MAX_COMMAND_BYTES + 1])),
        ("command-directory", None),
    ];

    for (name, bytes) in cases {
        let state = fresh_lease(name);
        let ops = FakeHostOps::new();
        let command = state.mailbox.join("command.json");
        match &bytes {
            Some(raw) => fs::write(&command, raw).unwrap(),
            None => fs::create_dir(&command).unwrap(),
        }

        assert_eq!(
            poll_once(&state, &ops).await,
            PollStep::Stop { exit_code: 1 },
            "{name}: tick 1"
        );
        assert_eq!(
            poll_once(&state, &ops).await,
            PollStep::Stop { exit_code: 1 },
            "{name}: tick 2"
        );

        if bytes.is_none() {
            fs::remove_dir(&command).unwrap();
        }
        put(&state, &hud(B));
        assert_eq!(
            poll_once(&state, &ops).await,
            PollStep::Stop { exit_code: 1 },
            "{name}: tick 3"
        );

        assert!(has(&state, "fatal"), "{name}: fatal missing");
        assert!(!has(&state, B), "{name}: B must not execute after fatal");
        assert_eq!(
            ops.calls(),
            vec!["hide:annotation-overlay", "hide:annotation-hud", "exit(1)"],
            "{name}"
        );
        let _ = fs::remove_dir_all(&state.mailbox);
    }
}

#[tokio::test]
async fn max_bytes_empty_mailbox_and_invalid_identities_follow_exact_contract() {
    // Empty mailbox waits, exact 20,000-byte JSON succeeds, 20,001 fails once.
    let state = fresh_lease("max-bytes");
    let ops = FakeHostOps::new();
    assert_eq!(poll_once(&state, &ops).await, PollStep::Continue);

    let max_payload = format!("{:20000}", hud(A).to_string());
    assert_eq!(max_payload.len(), MAX_COMMAND_BYTES);
    fs::write(state.mailbox.join("command.json"), &max_payload).unwrap();
    assert_eq!(poll_once(&state, &ops).await, PollStep::Continue);
    assert!(has(&state, A));
    assert!(!has(&state, "fatal"));
    assert_eq!(ops.count("eval:annotation-hud"), 1);
    let _ = fs::remove_dir_all(&state.mailbox);

    let oversized = format!("{:20001}", hud(A).to_string());
    for (name, body) in [
        ("oversized-json", oversized.as_str()),
        ("malformed-json", "{.."),
        ("missing-id", r#"{"action":"ping"}"#),
        ("empty-id", r#"{"id":"","action":"ping"}"#),
        ("null-id", r#"{"id":null,"action":"ping"}"#),
        ("invalid-id", r#"{"id":"bad","action":"ping"}"#),
        (
            "uppercase-id",
            r#"{"id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","action":"ping"}"#,
        ),
    ] {
        let s = fresh_lease(name);
        let o = FakeHostOps::new();
        fs::write(s.mailbox.join("command.json"), body).unwrap();
        for _ in 0..3 {
            assert_eq!(poll_once(&s, &o).await, PollStep::Stop { exit_code: 1 });
        }
        assert!(has(&s, "fatal"), "{name}");
        assert_eq!(o.calls(), vec!["hide:annotation-overlay", "hide:annotation-hud", "exit(1)"]);
        let _ = fs::remove_dir_all(&s.mailbox);
    }
}

#[tokio::test]
async fn nonadjacent_id_replay_preserves_first_receipt_and_ignores_foreign_files() {
    // A, A, B, A must only execute A once and B once.
    let state = fresh_lease("nonadjacent");
    let ops = FakeHostOps::new();
    for id in [A, A, B, A] {
        put(&state, &hud(id));
        assert_eq!(poll_once(&state, &ops).await, PollStep::Continue);
    }
    assert_eq!(ops.count("eval:annotation-hud"), 2);
    let _ = fs::remove_dir_all(&state.mailbox);

    // Failed A -> succeeded B -> re-sent A must keep A's original error receipt.
    let s2 = fresh_lease("repeat-error");
    let ops2 = FakeHostOps::new();
    *ops2.refuse_show_hud.borrow_mut() = true;
    put(&s2, &hud(A));
    assert_eq!(poll_once(&s2, &ops2).await, PollStep::Continue);
    let before = read(&s2, A);
    assert_eq!(before["ok"], false);

    *ops2.refuse_show_hud.borrow_mut() = false;
    for id in [B, A] {
        put(&s2, &hud(id));
        assert_eq!(poll_once(&s2, &ops2).await, PollStep::Continue);
    }
    assert_eq!(read(&s2, A), before);
    assert_eq!(read(&s2, B)["ok"], true);
    assert_eq!(ops2.count("eval:annotation-hud"), 2);

    // Pre-existing foreign response-C.json on disk must NOT trick lease into skipping C.
    fs::write(
        s2.mailbox.join(format!("response-{C}.json")),
        r#"{"id":"foreign","ok":false}"#,
    )
    .unwrap();
    put(&s2, &hud(C));
    assert_eq!(poll_once(&s2, &ops2).await, PollStep::Continue);
    assert_eq!(ops2.count("eval:annotation-hud"), 3);
    assert_eq!(read(&s2, C)["ok"], true);

    let _ = fs::remove_dir_all(&s2.mailbox);
}

#[tokio::test]
async fn cleanup_counts_have_zero_duplicate_hides_and_preserve_new_overlay_rehide() {
    for (case, payload, refuse_overlay, blocked, label) in [
        ("clear-blocked", json!({ "action": "clear", "id": A }), false, true, OVERLAY_LABEL),
        ("clear-failed", json!({ "action": "clear", "id": A }), true, false, OVERLAY_LABEL),
        ("clear-failed-blocked", json!({ "action": "clear", "id": A }), true, true, OVERLAY_LABEL),
        ("hud-hide-blocked", json!({ "action": "hud", "id": A, "visible": false }), false, true, HUD_LABEL),
        ("draw-clear-blocked", draw(A, "clear"), false, true, OVERLAY_LABEL),
        ("draw-invalid", draw(A, "invalid"), false, false, OVERLAY_LABEL),
    ] {
        let state = fresh_lease(case);
        let mut ops = FakeHostOps::new();
        ops.refuse_hide_overlay = refuse_overlay;
        if blocked {
            block(&state, A, "tmp");
        }
        put(&state, &payload);
        let step = poll_once(&state, &ops).await;
        assert_eq!(
            step,
            if blocked {
                PollStep::Stop { exit_code: 1 }
            } else {
                PollStep::Continue
            },
            "{case}"
        );
        assert_eq!(
            ops.count(&format!("hide:{label}")),
            1,
            "{case}: calls={:?}",
            ops.calls()
        );
        if case == "clear-failed" {
            let err = read(&state, A)["error"].as_str().unwrap().to_string();
            assert_eq!(err, "injected overlay hide error");
        }
        let _ = fs::remove_dir_all(&state.mailbox);
    }

    // Positive control: draw.replace shows new overlay, then blocked reply MUST hide it again.
    for (case, blocked) in [("painted-ok", false), ("painted-blocked", true)] {
        let state = fresh_lease(case);
        let ops = FakeHostOps::new();
        if blocked {
            block(&state, A, "tmp");
        }
        put(&state, &draw(A, "replace"));
        let ack = async {
            deliver_annotation_painted(&state.pending, A, None).unwrap();
        };
        let (step, ()) = tokio::join!(biased; poll_once(&state, &ops), ack);
        assert_eq!(has(&state, "fatal"), blocked);
        assert_eq!(has(&state, A), !blocked);
        assert_eq!(
            step,
            if blocked {
                PollStep::Stop { exit_code: 1 }
            } else {
                PollStep::Continue
            }
        );
        let mut expected = vec![
            "hide:annotation-overlay",
            "bounds:annotation-overlay",
            "eval:annotation-overlay",
            "show:annotation-overlay",
        ];
        if blocked {
            expected.extend(["hide:annotation-overlay", "hide:annotation-hud", "exit(1)"]);
        }
        assert_eq!(ops.calls(), expected);
        // Expiry after termination must be a no-op.
        if blocked {
            let (_, gen) = ops.scheduled_expiries.borrow()[0];
            expire_overlay_if_current(&state, &ops, gen);
            assert_eq!(ops.calls(), expected);
        }
        let _ = fs::remove_dir_all(&state.mailbox);
    }
}
