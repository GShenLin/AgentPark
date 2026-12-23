#[cfg(windows)]
mod imp {
    use pyo3::exceptions::PyRuntimeError;
    use pyo3::prelude::*;
    use std::mem::size_of;
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT, KEYBD_EVENT_FLAGS,
        MOUSEINPUT, MOUSE_EVENT_FLAGS, VIRTUAL_KEY,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        GetSystemMetrics, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN,
        SM_YVIRTUALSCREEN,
    };

    const AGENTPARK_INPUT_SIGNATURE: usize = 0x41504355;
    const MOUSEEVENTF_MOVE: u32 = 0x0001;
    const MOUSEEVENTF_VIRTUALDESK: u32 = 0x4000;
    const MOUSEEVENTF_ABSOLUTE: u32 = 0x8000;
    const REJECTED_INPUT_ERR: &str =
        "Windows rejected input (check target elevation and desktop access).";

    #[inline]
    fn build_key_input(vk: u16, scan: u16, flags: u32) -> INPUT {
        INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: AGENTPARK_INPUT_SIGNATURE,
                },
            },
        }
    }

    #[inline]
    fn build_mouse_input(flags: u32, data: u32) -> INPUT {
        INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx: 0,
                    dy: 0,
                    mouseData: data,
                    dwFlags: MOUSE_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: AGENTPARK_INPUT_SIGNATURE,
                },
            },
        }
    }

    #[inline]
    fn build_move_relative_input(dx: i32, dy: i32) -> INPUT {
        INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: 0,
                    dwFlags: MOUSE_EVENT_FLAGS(MOUSEEVENTF_MOVE),
                    time: 0,
                    dwExtraInfo: AGENTPARK_INPUT_SIGNATURE,
                },
            },
        }
    }

    #[inline]
    fn normalize_virtual_desktop_point(
        x: i32,
        y: i32,
        vx: i32,
        vy: i32,
        vw: i32,
        vh: i32,
    ) -> (i32, i32) {
        let width = vw.max(1) as f64;
        let height = vh.max(1) as f64;
        let dx = (((x - vx) as f64 + 0.5) * 65535.0 / width)
            .round()
            .clamp(0.0, 65535.0) as i32;
        let dy = (((y - vy) as f64 + 0.5) * 65535.0 / height)
            .round()
            .clamp(0.0, 65535.0) as i32;
        (dx, dy)
    }

    #[inline]
    fn build_move_cursor_input(dx: i32, dy: i32) -> INPUT {
        INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: 0,
                    dwFlags: MOUSE_EVENT_FLAGS(
                        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                    ),
                    time: 0,
                    dwExtraInfo: AGENTPARK_INPUT_SIGNATURE,
                },
            },
        }
    }

    /// Release the Python GIL strictly across the single blocking Win32 SendInput call so
    /// in-process WH_KEYBOARD_LL / WH_MOUSE_LL Python callbacks can acquire the GIL without
    /// deadlocking against SendInput.
    #[inline]
    fn dispatch(py: Python<'_>, input: INPUT) -> PyResult<()> {
        let sent = py.allow_threads(|| unsafe { SendInput(&[input], size_of::<INPUT>() as i32) });
        if sent != 1 {
            return Err(PyRuntimeError::new_err(REJECTED_INPUT_ERR));
        }
        Ok(())
    }

    #[pyfunction]
    pub fn send_key_event(py: Python<'_>, vk: u16, scan: u16, flags: u32) -> PyResult<()> {
        dispatch(py, build_key_input(vk, scan, flags))
    }

    #[pyfunction]
    pub fn send_mouse_event(py: Python<'_>, flags: u32, data: u32) -> PyResult<()> {
        dispatch(py, build_mouse_input(flags, data))
    }

    #[pyfunction]
    pub fn send_move_relative(py: Python<'_>, dx: i32, dy: i32) -> PyResult<()> {
        dispatch(py, build_move_relative_input(dx, dy))
    }

    #[pyfunction]
    pub fn send_move_cursor(py: Python<'_>, x: i32, y: i32) -> PyResult<()> {
        let (vx, vy, vw, vh) = unsafe {
            (
                GetSystemMetrics(SM_XVIRTUALSCREEN),
                GetSystemMetrics(SM_YVIRTUALSCREEN),
                GetSystemMetrics(SM_CXVIRTUALSCREEN).max(1),
                GetSystemMetrics(SM_CYVIRTUALSCREEN).max(1),
            )
        };
        let (dx, dy) = normalize_virtual_desktop_point(x, y, vx, vy, vw, vh);
        dispatch(py, build_move_cursor_input(dx, dy))
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn key_input_preserves_signature_and_fields() {
            let input = build_key_input(0x57, 0x11, 0x0002);
            assert_eq!(input.r#type, INPUT_KEYBOARD);
            let ki = unsafe { input.Anonymous.ki };
            assert_eq!(ki.wVk, VIRTUAL_KEY(0x57));
            assert_eq!(ki.wScan, 0x11);
            assert_eq!(ki.dwFlags, KEYBD_EVENT_FLAGS(0x0002));
            assert_eq!(ki.time, 0);
            assert_eq!(ki.dwExtraInfo, AGENTPARK_INPUT_SIGNATURE);
        }

        #[test]
        fn mouse_and_relative_inputs_preserve_signature_and_flags() {
            let click = build_mouse_input(0x0002, 120);
            assert_eq!(click.r#type, INPUT_MOUSE);
            let mi = unsafe { click.Anonymous.mi };
            assert_eq!(mi.dx, 0);
            assert_eq!(mi.dy, 0);
            assert_eq!(mi.mouseData, 120);
            assert_eq!(mi.dwFlags, MOUSE_EVENT_FLAGS(0x0002));
            assert_eq!(mi.time, 0);
            assert_eq!(mi.dwExtraInfo, AGENTPARK_INPUT_SIGNATURE);

            let rel = build_move_relative_input(-42, 17);
            assert_eq!(rel.r#type, INPUT_MOUSE);
            let rmi = unsafe { rel.Anonymous.mi };
            assert_eq!(rmi.dx, -42);
            assert_eq!(rmi.dy, 17);
            assert_eq!(rmi.mouseData, 0);
            assert_eq!(rmi.dwFlags, MOUSE_EVENT_FLAGS(MOUSEEVENTF_MOVE));
            assert_eq!(rmi.time, 0);
            assert_eq!(rmi.dwExtraInfo, AGENTPARK_INPUT_SIGNATURE);
        }

        #[test]
        fn virtual_desktop_normalization_handles_offsets_and_clamping() {
            let (dx, dy) = normalize_virtual_desktop_point(-1920, 0, -1920, 0, 3840, 1080);
            assert_eq!(dx, 9);
            assert_eq!(dy, 30);

            let (min_dx, min_dy) = normalize_virtual_desktop_point(-5000, -5000, 0, 0, 1920, 1080);
            assert_eq!((min_dx, min_dy), (0, 0));

            let (max_dx, max_dy) = normalize_virtual_desktop_point(9999, 9999, 0, 0, 1920, 1080);
            assert_eq!((max_dx, max_dy), (65535, 65535));

            let (safe_dx, safe_dy) = normalize_virtual_desktop_point(0, 0, 0, 0, 0, -10);
            assert_eq!((safe_dx, safe_dy), (32768, 32768));

            let cursor = build_move_cursor_input(dx, dy);
            let cmi = unsafe { cursor.Anonymous.mi };
            assert_eq!(cursor.r#type, INPUT_MOUSE);
            assert_eq!(cmi.dx, dx);
            assert_eq!(cmi.dy, dy);
            assert_eq!(
                cmi.dwFlags,
                MOUSE_EVENT_FLAGS(
                    MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
                )
            );
            assert_eq!(cmi.dwExtraInfo, AGENTPARK_INPUT_SIGNATURE);
        }
    }
}

#[cfg(windows)]
pub use imp::{send_key_event, send_mouse_event, send_move_cursor, send_move_relative};
