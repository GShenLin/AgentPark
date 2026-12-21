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

    #[inline]
    fn dispatch(input: INPUT) -> PyResult<()> {
        let sent = unsafe { SendInput(&[input], size_of::<INPUT>() as i32) };
        if sent != 1 {
            return Err(PyRuntimeError::new_err(
                "Windows rejected input (check target elevation and desktop access).",
            ));
        }
        Ok(())
    }

    #[pyfunction]
    pub fn send_key_event(vk: u16, scan: u16, flags: u32) -> PyResult<()> {
        dispatch(INPUT {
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
        })
    }

    #[pyfunction]
    pub fn send_mouse_event(flags: u32, data: u32) -> PyResult<()> {
        dispatch(INPUT {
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
        })
    }

    #[pyfunction]
    pub fn send_move_relative(dx: i32, dy: i32) -> PyResult<()> {
        dispatch(INPUT {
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
        })
    }

    #[pyfunction]
    pub fn send_move_cursor(x: i32, y: i32) -> PyResult<()> {
        let (vx, vy, vw, vh) = unsafe {
            (
                GetSystemMetrics(SM_XVIRTUALSCREEN),
                GetSystemMetrics(SM_YVIRTUALSCREEN),
                GetSystemMetrics(SM_CXVIRTUALSCREEN).max(1),
                GetSystemMetrics(SM_CYVIRTUALSCREEN).max(1),
            )
        };
        let dx = (((x - vx) as f64 + 0.5) * 65535.0 / vw as f64)
            .round()
            .clamp(0.0, 65535.0) as i32;
        let dy = (((y - vy) as f64 + 0.5) * 65535.0 / vh as f64)
            .round()
            .clamp(0.0, 65535.0) as i32;
        dispatch(INPUT {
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
        })
    }
}

#[cfg(windows)]
pub use imp::{send_key_event, send_mouse_event, send_move_cursor, send_move_relative};
