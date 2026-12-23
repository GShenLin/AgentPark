use crate::annotation_lease::tests::{
    block, draw, fresh_lease, has, hud, put, read, sample_display, FakeHostOps,
};
use crate::annotation_lease::{
    deliver_annotation_painted, expire_overlay_if_current, publish_ready_or_terminate,
    terminate_with_fatal, watch_once, LeaseState, PollStep, WatchStep,
};
use crate::annotation_poll::poll_once;
use serde_json::json;
use std::fs;
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::task::{Context, Poll, Waker};

const A: &str = "1234567890abcdef1234567890abcdef";
const B: &str = "fedcba0987654321fedcba0987654321";
const C: &str = "00000000000000000000000000000003";
const D: &str = "00000000000000000000000000000004";

fn poll_once_now<F: Future>(fut: Pin<&mut F>) -> Poll<F::Output> {
    let mut cx = Context::from_waker(Waker::noop());
    fut.poll(&mut cx)
}

async fn paint_overlay(state: &Arc<LeaseState>, ops: &FakeHostOps, id: &str) -> u64 {
    put(state, &draw(id, "replace"));
    let job = poll_once(state, ops);
    tokio::pin!(job);
    assert!(poll_once_now(job.as_mut()).is_pending());
    deliver_annotation_painted(&state.pending, id, None).unwrap();
    assert_eq!(
        poll_once_now(job.as_mut()),
        Poll::Ready(PollStep::Continue)
    );
    let reply = read(state, id);
    assert_eq!(reply["visible"], true);
    assert_eq!(reply["display_id"], "screen-a");
    let (duration, gen) = *ops.scheduled_expiries.borrow().last().unwrap();
    assert_eq!(duration, 2);
    gen
}

#[tokio::test]
async fn failed_hide_preserves_active_display_and_original_expiry_while_success_invalidates() {
    for (case, payload) in [
        ("failed-clear", json!({ "id": B, "action": "clear" })),
        ("failed-draw-clear", draw(B, "clear")),
        ("failed-preclear", draw(B, "replace")),
        ("failed-error-cleanup", json!({ "id": B, "action": "wrong" })),
    ] {
        let state = fresh_lease(case);
        let mut ops = FakeHostOps::new();
        let gen = paint_overlay(&state, &ops, A).await;

        ops.refuse_hide_overlay = true;
        put(&state, &payload);
        assert_eq!(poll_once(&state, &ops).await, PollStep::Continue, "{case}");
        assert_eq!(ops.count("hide:annotation-overlay"), 2, "{case}");
        let err_reply = read(&state, B);
        assert_eq!(err_reply["ok"], false, "{case}");
        assert_eq!(
            err_reply["error"]
                .as_str()
                .unwrap()
                .matches("injected overlay hide error")
                .count(),
            1,
            "{case}"
        );

        ops.refuse_hide_overlay = false;
        put(&state, &json!({ "id": C, "action": "ping" }));
        assert_eq!(poll_once(&state, &ops).await, PollStep::Continue, "{case}");
        let before = read(&state, C);
        assert_eq!(before["visible"], true, "{case}");
        assert_eq!(before["display_id"], "screen-a", "{case}");
        assert_eq!(state.expiry_gen.load(Ordering::SeqCst), gen, "{case}");

        expire_overlay_if_current(&state, &ops, gen);
        put(&state, &json!({ "id": D, "action": "ping" }));
        assert_eq!(poll_once(&state, &ops).await, PollStep::Continue, "{case}");
        let after = read(&state, D);
        assert_eq!(after["visible"], false, "{case}");
        assert!(after["display_id"].is_null(), "{case}");
        assert_eq!(ops.count("hide:annotation-overlay"), 3, "{case}");

        let _ = fs::remove_dir_all(&state.mailbox);
    }

    // Positive controls: replacement supersedes old timer; successful clear invalidates active timer.
    let state = fresh_lease("expiry-controls");
    let ops = FakeHostOps::new();
    let first = paint_overlay(&state, &ops, A).await;
    let second = paint_overlay(&state, &ops, B).await;
    let calls_before_stale = ops.calls();
    expire_overlay_if_current(&state, &ops, first);
    assert_eq!(ops.calls(), calls_before_stale);
    assert!(state.overlay_visible.load(Ordering::SeqCst));

    expire_overlay_if_current(&state, &ops, second);
    assert!(!state.overlay_visible.load(Ordering::SeqCst));

    let third = paint_overlay(&state, &ops, C).await;
    put(&state, &json!({ "id": D, "action": "clear" }));
    assert_eq!(poll_once(&state, &ops).await, PollStep::Continue);
    let calls_after_clear = ops.calls();
    expire_overlay_if_current(&state, &ops, third);
    assert_eq!(ops.calls(), calls_after_clear);
    let _ = fs::remove_dir_all(&state.mailbox);
}

#[tokio::test]
async fn watch_interrupting_inflight_replace_shares_single_overlay_hide_and_avoids_spurious_error() {
    let baseline = vec![sample_display("screen-a")];
    for owner_exit in [false, true] {
        for ack in ["not-yet", "accepted", "rejected"] {
            let case = format!(
                "inflight-{}-{ack}",
                if owner_exit { "owner" } else { "layout" }
            );
            let state = fresh_lease(&case);
            let ops = FakeHostOps::new();
            put(&state, &draw(A, "replace"));

            let job = poll_once(&state, &ops);
            tokio::pin!(job);
            assert!(poll_once_now(job.as_mut()).is_pending(), "{case}");
            assert!(state.pending.lock().unwrap().contains_key(A), "{case}");

            if ack != "not-yet" {
                let err = (ack == "rejected").then(|| "injected paint error".to_string());
                deliver_annotation_painted(&state.pending, A, err).unwrap();
                assert!(state.pending.lock().unwrap().is_empty(), "{case}");
            }

            if !owner_exit {
                *ops.displays.borrow_mut() = vec![sample_display("screen-b")];
            }
            let pid = if owner_exit { 0 } else { 42 };
            assert_eq!(
                watch_once(&state, &ops, &baseline, pid),
                WatchStep::Stop { exit_code: 0 },
                "{case}"
            );
            assert!(state.pending.lock().unwrap().is_empty(), "{case}");
            assert_eq!(
                poll_once_now(job.as_mut()),
                Poll::Ready(PollStep::Stop { exit_code: 0 }),
                "{case}"
            );
            assert_eq!(has(&state, "fatal"), !owner_exit, "{case}");
            let fatal_before = fs::read(state.mailbox.join("response-fatal.json")).ok();

            assert_eq!(
                terminate_with_fatal(&state, &ops, "later".to_string(), 1),
                PollStep::Stop { exit_code: 0 }
            );
            assert_eq!(
                watch_once(&state, &ops, &baseline, 0),
                WatchStep::Stop { exit_code: 0 }
            );
            assert_eq!(publish_ready_or_terminate(&state, &ops), Err(0));
            put(&state, &hud(B));
            assert_eq!(
                poll_once(&state, &ops).await,
                PollStep::Stop { exit_code: 0 }
            );

            assert_eq!(
                fatal_before,
                fs::read(state.mailbox.join("response-fatal.json")).ok(),
                "{case}"
            );
            assert!(!has(&state, A) && !has(&state, B) && !has(&state, "ready"));
            assert_eq!(ops.count("hide:annotation-overlay"), 1, "{case}");
            assert_eq!(ops.count("show:annotation-overlay"), 0, "{case}");
            assert_eq!(ops.count("hide:annotation-hud"), 1, "{case}");
            assert_eq!(ops.count("exit(0)"), 1, "{case}");
            let _ = fs::remove_dir_all(&state.mailbox);
        }
    }

    // Spurious second overlay hide failure must NOT run or pollute layout fatal,
    // while independent HUD hide failure MUST remain in layout fatal.
    let state = fresh_lease("inflight-spurious-overlay");
    let draw_ops = FakeHostOps::new();
    put(&state, &draw(A, "replace"));
    let job = poll_once(&state, &draw_ops);
    tokio::pin!(job);
    assert!(poll_once_now(job.as_mut()).is_pending());
    assert_eq!(draw_ops.count("hide:annotation-overlay"), 1);

    let mut watch_ops = FakeHostOps::new();
    watch_ops.refuse_hide_overlay = true;
    watch_ops.refuse_hide_hud = true;
    *watch_ops.displays.borrow_mut() = vec![sample_display("screen-b")];
    assert_eq!(
        watch_once(&state, &watch_ops, &baseline, 42),
        WatchStep::Stop { exit_code: 0 }
    );
    assert_eq!(
        poll_once_now(job.as_mut()),
        Poll::Ready(PollStep::Stop { exit_code: 0 })
    );
    let fatal = read(&state, "fatal")["error"].as_str().unwrap().to_string();
    assert!(fatal.contains("显示器"));
    assert!(fatal.contains("injected HUD hide error"));
    assert!(!fatal.contains("injected overlay hide error"));
    assert_eq!(watch_ops.count("hide:annotation-overlay"), 0);
    assert_eq!(watch_ops.count("hide:annotation-hud"), 1);
    assert_eq!(watch_ops.count("exit(0)"), 1);
    let _ = fs::remove_dir_all(&state.mailbox);
}

#[tokio::test]
async fn blocked_reply_includes_independent_cleanup_errors_in_single_fatal_and_keeps_controls() {
    // 1. HUD show failure + blocked reply + both overlay/HUD cleanup failures -> single fatal has all 4.
    let state = fresh_lease("triple-error");
    let mut ops = FakeHostOps::new();
    *ops.refuse_show_hud.borrow_mut() = true;
    ops.refuse_hide_overlay = true;
    ops.refuse_hide_hud = true;
    put(&state, &hud(A));
    block(&state, A, "tmp");

    assert_eq!(
        poll_once(&state, &ops).await,
        PollStep::Stop { exit_code: 1 }
    );
    assert_eq!(ops.count("hide:annotation-overlay"), 1);
    assert_eq!(ops.count("hide:annotation-hud"), 1);
    assert_eq!(ops.count("exit(1)"), 1);
    let reason = read(&state, "fatal")["error"].as_str().unwrap().to_string();
    assert!(reason.contains("SetWindowPos failed"));
    assert!(reason.contains(A));
    assert!(reason.contains("Failed to create"));
    assert!(reason.contains("injected overlay hide error"));
    assert!(reason.contains("injected HUD hide error"));
    let _ = fs::remove_dir_all(&state.mailbox);

    // 2. clear failed + blocked reply + HUD hide failed -> no second overlay hide, HUD error included.
    let s2 = fresh_lease("clear-failed-blocked-hud-err");
    let mut ops2 = FakeHostOps::new();
    ops2.refuse_hide_overlay = true;
    ops2.refuse_hide_hud = true;
    put(&s2, &json!({ "id": A, "action": "clear" }));
    block(&s2, A, "tmp");
    assert_eq!(
        poll_once(&s2, &ops2).await,
        PollStep::Stop { exit_code: 1 }
    );
    assert_eq!(ops2.count("hide:annotation-overlay"), 1);
    assert_eq!(ops2.count("hide:annotation-hud"), 1);
    assert_eq!(ops2.count("exit(1)"), 1);
    let reason2 = read(&s2, "fatal")["error"].as_str().unwrap().to_string();
    assert_eq!(reason2.matches("injected overlay hide error").count(), 1);
    assert!(reason2.contains("injected HUD hide error"));
    let _ = fs::remove_dir_all(&s2.mailbox);

    // 3. Both normal reply and fatal blocked -> terminates once with cleanup and no recursion.
    let s3 = fresh_lease("both-blocked-cleanup");
    let mut ops3 = FakeHostOps::new();
    *ops3.refuse_show_hud.borrow_mut() = true;
    ops3.refuse_hide_overlay = true;
    ops3.refuse_hide_hud = true;
    put(&s3, &hud(A));
    block(&s3, A, "tmp");
    block(&s3, "fatal", "tmp");
    assert_eq!(
        poll_once(&s3, &ops3).await,
        PollStep::Stop { exit_code: 1 }
    );
    assert!(!has(&s3, A) && !has(&s3, "fatal"));
    assert_eq!(ops3.count("hide:annotation-overlay"), 1);
    assert_eq!(ops3.count("hide:annotation-hud"), 1);
    assert_eq!(ops3.count("exit(1)"), 1);
    put(&s3, &hud(B));
    assert_eq!(
        poll_once(&s3, &ops3).await,
        PollStep::Stop { exit_code: 1 }
    );
    assert!(!has(&s3, B));
    let _ = fs::remove_dir_all(&s3.mailbox);

    // 4. Recoverable error control: unblocked mailbox delivers error and continues accepting next command.
    let s4 = fresh_lease("recoverable-control");
    let ops4 = FakeHostOps::new();
    *ops4.refuse_show_hud.borrow_mut() = true;
    put(&s4, &hud(A));
    assert_eq!(poll_once(&s4, &ops4).await, PollStep::Continue);
    assert_eq!(read(&s4, A)["ok"], false);
    *ops4.refuse_show_hud.borrow_mut() = false;
    put(&s4, &hud(B));
    assert_eq!(poll_once(&s4, &ops4).await, PollStep::Continue);
    assert_eq!(read(&s4, B)["ok"], true);
    assert!(!has(&s4, "fatal"));
    let _ = fs::remove_dir_all(&s4.mailbox);
}
