use super::*;
use crate::annotation_poll::poll_once;
use crate::annotations::OVERLAY_LABEL;
use crate::annotations_hud::HUD_LABEL;
use std::cell::RefCell;
use std::fs;
use std::sync::Arc;

const A: &str = "1234567890abcdef1234567890abcdef";
const B: &str = "fedcba0987654321fedcba0987654321";

static LEASE_TEST_SEQ: AtomicU64 = AtomicU64::new(0);

pub(crate) fn fresh_lease(name: &str) -> Arc<LeaseState> {
    let seq = LEASE_TEST_SEQ.fetch_add(1, Ordering::SeqCst);
    let dir = std::env::temp_dir().join(format!(
        "agentpark-lease-{name}-{}-{seq}",
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    let state = Arc::new(LeaseState::new(dir));
    *state.displays.lock().unwrap() = vec![sample_display("screen-a")];
    state
}

pub(crate) fn sample_display(id: &str) -> DisplayInfo {
    DisplayInfo {
        id: id.to_string(),
        label: "stub".to_string(),
        width: 1280,
        height: 720,
        x: 0,
        y: 0,
        physical_bounds: Rect {
            x: 0,
            y: 0,
            width: 1280,
            height: 720,
        },
        dip_bounds: Rect {
            x: 0,
            y: 0,
            width: 1280,
            height: 720,
        },
        scale_factor: 1.0,
        is_primary: true,
    }
}

pub(crate) struct FakeHostOps {
    pub calls: RefCell<Vec<String>>,
    pub displays: RefCell<Vec<DisplayInfo>>,
    pub owner_alive: RefCell<bool>,
    pub refuse_show_hud: RefCell<bool>,
    pub refuse_hide_overlay: bool,
    pub refuse_hide_hud: bool,
    pub scheduled_expiries: RefCell<Vec<(u64, u64)>>,
}

impl FakeHostOps {
    pub(crate) fn new() -> Self {
        Self {
            calls: RefCell::new(Vec::new()),
            displays: RefCell::new(vec![sample_display("screen-a")]),
            owner_alive: RefCell::new(true),
            refuse_show_hud: RefCell::new(false),
            refuse_hide_overlay: false,
            refuse_hide_hud: false,
            scheduled_expiries: RefCell::new(Vec::new()),
        }
    }

    pub(crate) fn calls(&self) -> Vec<String> {
        self.calls.borrow().clone()
    }

    pub(crate) fn count(&self, key: &str) -> usize {
        self.calls.borrow().iter().filter(|v| *v == key).count()
    }
}

impl AnnotationHostOps for FakeHostOps {
    fn is_process_alive(&self, pid: u32) -> bool {
        pid != 0 && *self.owner_alive.borrow()
    }

    fn enumerate_displays(&self) -> Vec<DisplayInfo> {
        self.displays.borrow().clone()
    }

    fn has_overlay_window(&self) -> bool {
        true
    }

    fn ensure_hud_window(&self, _displays: &[DisplayInfo]) -> Result<(), String> {
        Ok(())
    }

    fn eval_hud(&self, _script: &str) -> Result<(), String> {
        self.calls.borrow_mut().push(format!("eval:{HUD_LABEL}"));
        Ok(())
    }

    fn show_hud(&self) -> Result<(), String> {
        self.calls.borrow_mut().push(format!("show:{HUD_LABEL}"));
        if *self.refuse_show_hud.borrow() {
            Err("SetWindowPos failed".to_string())
        } else {
            Ok(())
        }
    }

    fn hide_hud(&self) -> Result<(), String> {
        self.calls.borrow_mut().push(format!("hide:{HUD_LABEL}"));
        if self.refuse_hide_hud {
            Err("injected HUD hide error".to_string())
        } else {
            Ok(())
        }
    }

    fn set_overlay_bounds(&self, _bounds: Rect) -> Result<(), String> {
        self.calls
            .borrow_mut()
            .push(format!("bounds:{OVERLAY_LABEL}"));
        Ok(())
    }

    fn eval_overlay(&self, _script: &str) -> Result<(), String> {
        self.calls
            .borrow_mut()
            .push(format!("eval:{OVERLAY_LABEL}"));
        Ok(())
    }

    fn show_overlay(&self) -> Result<(), String> {
        self.calls
            .borrow_mut()
            .push(format!("show:{OVERLAY_LABEL}"));
        Ok(())
    }

    fn hide_overlay(&self) -> Result<(), String> {
        self.calls
            .borrow_mut()
            .push(format!("hide:{OVERLAY_LABEL}"));
        if self.refuse_hide_overlay {
            Err("injected overlay hide error".to_string())
        } else {
            Ok(())
        }
    }

    fn schedule_overlay_expiry(&self, duration_secs: u64, gen: u64) {
        self.scheduled_expiries
            .borrow_mut()
            .push((duration_secs, gen));
    }

    fn exit(&self, code: i32) {
        self.calls.borrow_mut().push(format!("exit({code})"));
    }
}

pub(crate) fn put(state: &LeaseState, payload: &Value) {
    fs::write(state.mailbox.join("command.json"), payload.to_string()).unwrap();
}

pub(crate) fn hud(id: &str) -> Value {
    json!({ "id": id, "action": "hud", "visible": true })
}

pub(crate) fn draw(id: &str, action: &str) -> Value {
    json!({
        "id": id,
        "action": "draw",
        "display_id": "screen-a",
        "drawing": { "action": action, "shapes": [], "duration_seconds": 2 }
    })
}

pub(crate) fn has(state: &LeaseState, id: &str) -> bool {
    state.mailbox.join(format!("response-{id}.json")).is_file()
}

pub(crate) fn read(state: &LeaseState, id: &str) -> Value {
    serde_json::from_slice(&fs::read(state.mailbox.join(format!("response-{id}.json"))).unwrap())
        .unwrap()
}

pub(crate) fn block(state: &LeaseState, id: &str, ext: &str) {
    fs::create_dir(state.mailbox.join(format!("response-{id}.{ext}"))).unwrap();
}

#[tokio::test]
async fn watcher_and_inflight_draw_share_one_terminal_outcome() {
    let state = fresh_lease("draw-display");
    let ops = FakeHostOps::new();
    let baseline = vec![sample_display("screen-a")];
    put(&state, &draw(A, "replace"));

    let sequence = async {
        assert!(state.pending.lock().unwrap().contains_key(A));
        *ops.displays.borrow_mut() = vec![sample_display("screen-b")];
        assert_eq!(
            watch_once(&state, &ops, &baseline, 42),
            WatchStep::Stop { exit_code: 0 }
        );
        assert!(has(&state, "fatal"));
        assert!(deliver_annotation_painted(&state.pending, A, None).is_err());
    };
    let (first, ()) = tokio::join!(biased; poll_once(&state, &ops), sequence);
    assert_eq!(first, PollStep::Stop { exit_code: 0 });

    put(&state, &hud(B));
    assert_eq!(
        poll_once(&state, &ops).await,
        PollStep::Stop { exit_code: 0 }
    );
    assert!(!has(&state, A));
    assert!(!has(&state, B));
    assert_eq!(ops.count("hide:annotation-overlay"), 1);
    assert_eq!(ops.count("show:annotation-overlay"), 0);
    assert_eq!(ops.count("hide:annotation-hud"), 1);
    assert_eq!(ops.count("eval:annotation-hud"), 0);
    assert_eq!(ops.count("exit(0)"), 1);

    let _ = fs::remove_dir_all(&state.mailbox);
}

#[tokio::test]
async fn renderer_already_acked_then_layout_changed_before_resume() {
    let state = fresh_lease("acked-draw-display");
    let ops = FakeHostOps::new();
    let baseline = vec![sample_display("screen-a")];
    put(&state, &draw(A, "replace"));

    let sequence = async {
        assert!(state.pending.lock().unwrap().contains_key(A));
        deliver_annotation_painted(&state.pending, A, None).unwrap();
        assert!(state.pending.lock().unwrap().is_empty());
        *ops.displays.borrow_mut() = vec![sample_display("screen-b")];
        assert_eq!(
            watch_once(&state, &ops, &baseline, 42),
            WatchStep::Stop { exit_code: 0 }
        );
        assert!(has(&state, "fatal"));
    };
    let (step, ()) = tokio::join!(biased; poll_once(&state, &ops), sequence);
    assert_eq!(step, PollStep::Stop { exit_code: 0 });
    assert!(!has(&state, A));
    assert_eq!(ops.count("hide:annotation-overlay"), 1);
    assert_eq!(ops.count("show:annotation-overlay"), 0);
    assert_eq!(ops.count("hide:annotation-hud"), 1);
    assert_eq!(ops.count("exit(0)"), 1);

    let _ = fs::remove_dir_all(&state.mailbox);
}

#[tokio::test]
async fn watcher_cannot_overwrite_existing_fatal_and_owner_exit_suppresses_queued_cmd() {
    let state = fresh_lease("fatal-display");
    let ops = FakeHostOps::new();
    *ops.refuse_show_hud.borrow_mut() = true;
    block(&state, A, "tmp");
    put(&state, &hud(A));
    assert_eq!(
        poll_once(&state, &ops).await,
        PollStep::Stop { exit_code: 1 }
    );
    let before = read(&state, "fatal");
    assert!(before["error"].as_str().unwrap().contains(A));

    let baseline = vec![sample_display("screen-a")];
    *ops.displays.borrow_mut() = vec![sample_display("screen-b")];
    assert_eq!(
        watch_once(&state, &ops, &baseline, 42),
        WatchStep::Stop { exit_code: 1 }
    );
    assert_eq!(read(&state, "fatal"), before);
    assert_eq!(ops.count("hide:annotation-overlay"), 1);
    assert_eq!(ops.count("hide:annotation-hud"), 1);
    assert_eq!(ops.count("exit(1)"), 1);
    assert_eq!(ops.count("exit(0)"), 0);
    let _ = fs::remove_dir_all(&state.mailbox);

    // Owner exit before queued HUD B is read must suppress B without emitting fatal.
    let s2 = fresh_lease("owner-stopped");
    let ops2 = FakeHostOps::new();
    put(&s2, &hud(A));
    assert_eq!(poll_once(&s2, &ops2).await, PollStep::Continue);
    put(&s2, &hud(B));
    assert_eq!(
        watch_once(&s2, &ops2, &baseline, 0),
        WatchStep::Stop { exit_code: 0 }
    );
    assert_eq!(
        poll_once(&s2, &ops2).await,
        PollStep::Stop { exit_code: 0 }
    );
    assert!(has(&s2, A));
    assert!(!has(&s2, B));
    assert!(!has(&s2, "fatal"));
    assert_eq!(ops2.count("exit(0)"), 1);
    let _ = fs::remove_dir_all(&s2.mailbox);
}

#[test]
fn ready_and_watch_controls_keep_exact_exit_and_error_semantics() {
    for case in ["ready", "ready-tmp", "ready-json", "ready-both"] {
        let state = fresh_lease(case);
        let mut ops = FakeHostOps::new();
        ops.refuse_hide_overlay = true;
        ops.refuse_hide_hud = true;
        if case != "ready" {
            block(&state, "ready", if case == "ready-json" { "json" } else { "tmp" });
        }
        if case == "ready-both" {
            block(&state, "fatal", "tmp");
        }
        let res = publish_ready_or_terminate(&state, &ops);
        if case == "ready" {
            assert!(res.is_ok() && has(&state, "ready") && !has(&state, "fatal"));
            assert!(ops.calls().is_empty());
        } else {
            assert_eq!(res, Err(1));
            assert_eq!(
                ops.calls(),
                vec!["hide:annotation-overlay", "hide:annotation-hud", "exit(1)"]
            );
            if case == "ready-both" {
                assert!(!has(&state, "fatal"));
            } else {
                let err = read(&state, "fatal")["error"].as_str().unwrap().to_string();
                assert!(err.contains("response-ready"));
                assert!(err.contains("injected overlay hide error"));
                assert!(err.contains("injected HUD hide error"));
            }
        }
        let _ = fs::remove_dir_all(&state.mailbox);
    }

    let baseline = vec![sample_display("screen-a")];
    let state_ok = fresh_lease("watch-no-change");
    let ops_ok = FakeHostOps::new();
    assert_eq!(watch_once(&state_ok, &ops_ok, &baseline, 42), WatchStep::Continue);
    assert!(ops_ok.calls().is_empty());
    let _ = fs::remove_dir_all(&state_ok.mailbox);
}
