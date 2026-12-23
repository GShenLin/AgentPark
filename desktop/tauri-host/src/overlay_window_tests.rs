use super::*;
use std::cell::RefCell;
use windows::Win32::UI::WindowsAndMessaging::{
    WS_EX_ACCEPTFILES, WS_EX_TOPMOST, WS_EX_WINDOWEDGE,
};

#[derive(Debug, Clone, PartialEq, Eq)]
struct SetWindowPosCall {
    insert_after: Option<isize>,
    x: i32,
    y: i32,
    cx: i32,
    cy: i32,
    flags: u32,
}

struct FakeWin32Ops {
    valid_window: RefCell<bool>,
    invalidate_on_show_window: bool,
    visible: RefCell<bool>,
    ignore_show_window_visibility: bool,
    ex_style: RefCell<isize>,
    readback_mask: Option<u32>,
    readback_force_bits: u32,
    fail_get_ex_style: bool,
    fail_set_ex_style: bool,
    fail_set_window_pos: bool,
    show_calls: RefCell<Vec<SHOW_WINDOW_CMD>>,
    pos_calls: RefCell<Vec<SetWindowPosCall>>,
}

impl FakeWin32Ops {
    fn new(ex_style: u32, visible: bool) -> Self {
        Self {
            valid_window: RefCell::new(true),
            invalidate_on_show_window: false,
            visible: RefCell::new(visible),
            ignore_show_window_visibility: false,
            ex_style: RefCell::new(ex_style as isize),
            readback_mask: None,
            readback_force_bits: 0,
            fail_get_ex_style: false,
            fail_set_ex_style: false,
            fail_set_window_pos: false,
            show_calls: RefCell::new(Vec::new()),
            pos_calls: RefCell::new(Vec::new()),
        }
    }
}

impl OverlayWin32Ops for FakeWin32Ops {
    fn is_window(&self, _hwnd: HWND) -> bool {
        *self.valid_window.borrow()
    }

    fn is_window_visible(&self, _hwnd: HWND) -> bool {
        *self.visible.borrow()
    }

    fn get_ex_style(&self, _hwnd: HWND) -> Result<isize, String> {
        if self.fail_get_ex_style {
            return Err("simulated GetWindowLongPtrW failure".to_string());
        }
        Ok(*self.ex_style.borrow())
    }

    fn set_ex_style(&self, _hwnd: HWND, ex_style: isize) -> Result<(), String> {
        if self.fail_set_ex_style {
            return Err("simulated SetWindowLongPtrW failure".to_string());
        }
        let mut stored = ex_style as u32;
        if let Some(mask) = self.readback_mask {
            stored &= mask;
        }
        stored |= self.readback_force_bits;
        *self.ex_style.borrow_mut() = stored as isize;
        Ok(())
    }

    fn set_window_pos(
        &self,
        _hwnd: HWND,
        insert_after: Option<HWND>,
        x: i32,
        y: i32,
        cx: i32,
        cy: i32,
        flags: SET_WINDOW_POS_FLAGS,
    ) -> Result<(), String> {
        self.pos_calls.borrow_mut().push(SetWindowPosCall {
            insert_after: insert_after.map(|h| h.0 as isize),
            x,
            y,
            cx,
            cy,
            flags: flags.0,
        });
        if self.fail_set_window_pos {
            return Err("simulated SetWindowPos failure".to_string());
        }
        Ok(())
    }

    fn show_window(&self, _hwnd: HWND, cmd: SHOW_WINDOW_CMD) -> bool {
        self.show_calls.borrow_mut().push(cmd);
        let prev = *self.visible.borrow();
        if self.invalidate_on_show_window {
            *self.valid_window.borrow_mut() = false;
            return prev;
        }
        if !self.ignore_show_window_visibility {
            if cmd == SW_HIDE {
                *self.visible.borrow_mut() = false;
            } else if cmd == SW_SHOWNOACTIVATE {
                *self.visible.borrow_mut() = true;
            }
        }
        prev
    }
}

fn dummy_hwnd() -> HWND {
    HWND(0x1234 as *mut _)
}

#[test]
fn configure_hud_and_annotation_styles_apply_swp_noactivate_and_verify_readback() {
    let initial = WS_EX_WINDOWEDGE.0
        | WS_EX_ACCEPTFILES.0
        | WS_EX_APPWINDOW.0
        | WS_EX_TOPMOST.0
        | WS_EX_TRANSPARENT.0;
    let hud_ops = FakeWin32Ops::new(initial, false);
    configure_overlay_window_with(&hud_ops, dummy_hwnd(), false).unwrap();

    let hud_style = *hud_ops.ex_style.borrow() as u32;
    assert_ne!(hud_style & WS_EX_NOACTIVATE.0, 0);
    assert_ne!(hud_style & WS_EX_TOOLWINDOW.0, 0);
    assert_eq!(hud_style & WS_EX_APPWINDOW.0, 0);
    assert_eq!(hud_style & WS_EX_TRANSPARENT.0, 0);
    assert_eq!(hud_style & WS_EX_LAYERED.0, 0);
    let pos_calls = hud_ops.pos_calls.borrow();
    assert_eq!(pos_calls.len(), 1);
    assert_eq!(pos_calls[0].insert_after, Some(HWND_TOPMOST.0 as isize));
    assert_ne!(pos_calls[0].flags & SWP_NOACTIVATE.0, 0);
    assert_ne!(pos_calls[0].flags & SWP_FRAMECHANGED.0, 0);

    let overlay_ops = FakeWin32Ops::new(WS_EX_APPWINDOW.0 | WS_EX_TOPMOST.0, false);
    configure_overlay_window_with(&overlay_ops, dummy_hwnd(), true).unwrap();
    let overlay_style = *overlay_ops.ex_style.borrow() as u32;
    assert_ne!(overlay_style & WS_EX_NOACTIVATE.0, 0);
    assert_ne!(overlay_style & WS_EX_TOOLWINDOW.0, 0);
    assert_ne!(overlay_style & WS_EX_LAYERED.0, 0);
    assert_ne!(overlay_style & WS_EX_TRANSPARENT.0, 0);
    assert_eq!(overlay_style & WS_EX_APPWINDOW.0, 0);
}

#[test]
fn configure_overlay_fails_on_os_error_or_unapplied_noactivate_or_click_through() {
    let mut get_fail = FakeWin32Ops::new(0, false);
    get_fail.fail_get_ex_style = true;
    assert!(configure_overlay_window_with(&get_fail, dummy_hwnd(), false).is_err());

    let mut set_fail = FakeWin32Ops::new(0, false);
    set_fail.fail_set_ex_style = true;
    assert!(configure_overlay_window_with(&set_fail, dummy_hwnd(), false).is_err());

    let mut pos_fail = FakeWin32Ops::new(0, false);
    pos_fail.fail_set_window_pos = true;
    assert!(configure_overlay_window_with(&pos_fail, dummy_hwnd(), false).is_err());

    let mut dropped_noactivate = FakeWin32Ops::new(0, false);
    dropped_noactivate.readback_mask = Some(!WS_EX_NOACTIVATE.0);
    let err = configure_overlay_window_with(&dropped_noactivate, dummy_hwnd(), false).unwrap_err();
    assert!(err.contains("WS_EX_NOACTIVATE"));

    let mut dropped_transparent = FakeWin32Ops::new(0, false);
    dropped_transparent.readback_mask = Some(!WS_EX_TRANSPARENT.0);
    let err = configure_overlay_window_with(&dropped_transparent, dummy_hwnd(), true).unwrap_err();
    assert!(err.contains("WS_EX_TRANSPARENT"));

    let mut forced_transparent_on_hud = FakeWin32Ops::new(0, false);
    forced_transparent_on_hud.readback_force_bits = WS_EX_TRANSPARENT.0;
    let err =
        configure_overlay_window_with(&forced_transparent_on_hud, dummy_hwnd(), false).unwrap_err();
    assert!(err.contains("WS_EX_TRANSPARENT"));
}

#[test]
fn show_inactive_topmost_accepts_show_window_false_on_first_show_and_skips_redundant_show() {
    let ops = FakeWin32Ops::new(WS_EX_NOACTIVATE.0, false);
    // First show: ShowWindow returns false (previously hidden) — must succeed.
    show_inactive_topmost_with(&ops, dummy_hwnd()).unwrap();
    assert_eq!(*ops.show_calls.borrow(), vec![SW_SHOWNOACTIVATE]);
    assert!(*ops.visible.borrow());
    {
        let pos = ops.pos_calls.borrow();
        assert_eq!(pos.len(), 1);
        assert_eq!(pos[0].insert_after, Some(HWND_TOPMOST.0 as isize));
        assert_ne!(pos[0].flags & SWP_NOACTIVATE.0, 0);
        assert_ne!(pos[0].flags & SWP_NOMOVE.0, 0);
        assert_ne!(pos[0].flags & SWP_NOSIZE.0, 0);
    }

    // Second call while already visible: skips redundant ShowWindow, keeps SWP_NOACTIVATE topmost.
    show_inactive_topmost_with(&ops, dummy_hwnd()).unwrap();
    assert_eq!(ops.show_calls.borrow().len(), 1);
    assert_eq!(ops.pos_calls.borrow().len(), 2);
    assert_ne!(ops.pos_calls.borrow()[1].flags & SWP_NOACTIVATE.0, 0);
}

#[test]
fn show_inactive_topmost_reports_invalid_handle_pos_failure_or_unshown_window() {
    let invalid = FakeWin32Ops::new(0, false);
    *invalid.valid_window.borrow_mut() = false;
    assert!(show_inactive_topmost_with(&invalid, dummy_hwnd()).is_err());

    // Initially hidden + SetWindowPos fails: must return Err without leaving window visible.
    let mut first_show_pos_fail = FakeWin32Ops::new(WS_EX_NOACTIVATE.0, false);
    first_show_pos_fail.fail_set_window_pos = true;
    assert!(show_inactive_topmost_with(&first_show_pos_fail, dummy_hwnd()).is_err());
    assert!(!*first_show_pos_fail.visible.borrow());
    assert!(first_show_pos_fail.show_calls.borrow().is_empty());

    // Already visible + SetWindowPos fails (update): must return Err without hiding existing window.
    let mut update_pos_fail = FakeWin32Ops::new(WS_EX_NOACTIVATE.0, true);
    update_pos_fail.fail_set_window_pos = true;
    assert!(show_inactive_topmost_with(&update_pos_fail, dummy_hwnd()).is_err());
    assert!(*update_pos_fail.visible.borrow());
    assert!(update_pos_fail.show_calls.borrow().is_empty());

    let mut stuck_hidden = FakeWin32Ops::new(0, false);
    stuck_hidden.ignore_show_window_visibility = true;
    let err = show_inactive_topmost_with(&stuck_hidden, dummy_hwnd()).unwrap_err();
    assert!(err.contains("remained hidden"));
}

#[test]
fn hide_window_native_is_idempotent_when_hidden_and_errors_on_failure() {
    let visible_ops = FakeWin32Ops::new(WS_EX_NOACTIVATE.0, true);
    hide_window_native_with(&visible_ops, dummy_hwnd()).unwrap();
    assert_eq!(*visible_ops.show_calls.borrow(), vec![SW_HIDE]);
    assert!(!*visible_ops.visible.borrow());

    // Already hidden: ShowWindow returns false (previously hidden) — must still succeed.
    hide_window_native_with(&visible_ops, dummy_hwnd()).unwrap();
    assert_eq!(visible_ops.show_calls.borrow().len(), 2);

    let invalid = FakeWin32Ops::new(0, false);
    *invalid.valid_window.borrow_mut() = false;
    assert!(hide_window_native_with(&invalid, dummy_hwnd()).is_err());

    let mut invalidated = FakeWin32Ops::new(0, true);
    invalidated.invalidate_on_show_window = true;
    assert!(hide_window_native_with(&invalidated, dummy_hwnd()).is_err());

    let mut stuck_visible = FakeWin32Ops::new(0, true);
    stuck_visible.ignore_show_window_visibility = true;
    let err = hide_window_native_with(&stuck_visible, dummy_hwnd()).unwrap_err();
    assert!(err.contains("remained visible"));
}

#[test]
fn set_physical_bounds_requires_swp_noactivate_and_propagates_errors() {
    let rect = Rect {
        x: 100,
        y: 20,
        width: 460,
        height: 44,
    };
    let ops = FakeWin32Ops::new(WS_EX_NOACTIVATE.0, false);
    set_physical_bounds_noactivate_with(&ops, dummy_hwnd(), rect).unwrap();
    let calls = ops.pos_calls.borrow();
    assert_eq!(calls.len(), 1);
    assert_eq!(
        calls[0],
        SetWindowPosCall {
            insert_after: Some(HWND_TOPMOST.0 as isize),
            x: 100,
            y: 20,
            cx: 460,
            cy: 44,
            flags: SWP_NOACTIVATE.0,
        }
    );

    let mut pos_fail = FakeWin32Ops::new(0, false);
    pos_fail.fail_set_window_pos = true;
    assert!(set_physical_bounds_noactivate_with(&pos_fail, dummy_hwnd(), rect).is_err());
}

#[test]
fn cleanup_failure_is_never_masked_by_primary_error() {
    let ok_msg = combine_cleanup_error("annotation-hud", "style failed".to_string(), Ok(()));
    assert_eq!(ok_msg, "style failed");

    let both_msg = combine_cleanup_error(
        "annotation-hud",
        "style failed".to_string(),
        Err("destroy failed".to_string()),
    );
    assert!(both_msg.contains("style failed"));
    assert!(both_msg.contains("destroy failed"));
    assert!(both_msg.contains("annotation-hud"));
}
