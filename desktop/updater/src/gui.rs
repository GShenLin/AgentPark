use crate::install::{install, lock_installation, plan_update, prepare, recover, STATE};
use crate::manifest::atomic_json;
use crate::source::ReleaseSource;
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

#[cfg(windows)]
mod win_ui {
    use super::*;
    use crate::gui_dialogs::{browse_folder, browse_manifest, get_text, set_enabled, set_text, wide};
    use windows::core::{w, PCWSTR};
    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        CreateFontW, GetStockObject, DEFAULT_GUI_FONT, FONT_CHARSET, FONT_CLIP_PRECISION,
        FONT_OUTPUT_PRECISION, FONT_QUALITY, HBRUSH, HFONT, WHITE_BRUSH,
    };
    use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::*;

    const ID_EDIT_ROOT: i32 = 101;
    const ID_BTN_BROWSE_ROOT: i32 = 102;
    const ID_EDIT_SOURCE: i32 = 103;
    const ID_BTN_BROWSE_SOURCE: i32 = 104;
    const ID_EDIT_INFO: i32 = 105;
    const ID_BTN_CHECK: i32 = 106;
    const ID_BTN_DOWNLOAD: i32 = 107;
    const ID_BTN_INSTALL: i32 = 108;
    const ID_BTN_IDLE: i32 = 109;
    const ID_BTN_CANCEL: i32 = 110;
    const ID_LABEL_STATUS: i32 = 111;
    const WM_APP_UPDATE: u32 = WM_APP + 1;

    struct Selection {
        envelope: Option<Value>,
        available: bool,
        prepared: bool,
    }

    enum UiEvent {
        Progress(String),
        Done {
            envelope: Option<Value>,
            available: bool,
            prepared: bool,
            message: String,
        },
        Error(String),
    }

    struct AppState {
        pending: bool,
        selection: Selection,
        cancel_wait: Arc<AtomicBool>,
        events: Arc<Mutex<Vec<UiEvent>>>,
    }

    unsafe fn update_controls(hwnd: HWND, st: &AppState) {
        let p = st.pending;
        for id in [ID_EDIT_ROOT, ID_BTN_BROWSE_ROOT, ID_EDIT_SOURCE, ID_BTN_BROWSE_SOURCE] {
            set_enabled(hwnd, id, !p);
        }
        set_enabled(hwnd, ID_BTN_CHECK, !p);
        set_enabled(hwnd, ID_BTN_DOWNLOAD, !p && st.selection.available);
        set_enabled(hwnd, ID_BTN_INSTALL, !p && st.selection.prepared);
        set_enabled(hwnd, ID_BTN_IDLE, !p && st.selection.prepared);
        if let Ok(cancel_btn) = GetDlgItem(Some(hwnd), ID_BTN_CANCEL) {
            let _ = ShowWindow(cancel_btn, if p && st.selection.prepared { SW_SHOW } else { SW_HIDE });
        }
    }

    unsafe fn start_action(hwnd: HWND, st: &mut AppState, action: &'static str) {
        let folder = get_text(hwnd, ID_EDIT_ROOT).trim().to_string();
        let address = get_text(hwnd, ID_EDIT_SOURCE).trim().to_string();
        if folder.is_empty() || address.is_empty() {
            set_text(hwnd, ID_LABEL_STATUS, "请选择安装目录和更新源");
            return;
        }
        let target = PathBuf::from(&folder);
        let selected_env = st.selection.envelope.clone();
        st.pending = true;
        st.cancel_wait.store(false, Ordering::Relaxed);
        update_controls(hwnd, st);

        let events = Arc::clone(&st.events);
        let cancel = Arc::clone(&st.cancel_wait);
        let hwnd_raw = hwnd.0 as isize;
        let post = move |ev: UiEvent| {
            if let Ok(mut q) = events.lock() {
                q.push(ev);
            }
            let _ = PostMessageW(Some(HWND(hwnd_raw as *mut _)), WM_APP_UPDATE, WPARAM(0), LPARAM(0));
        };

        thread::spawn(move || {
            let res: Result<UiEvent, String> = (|| {
                let source = ReleaseSource::new(&address)?;
                if action == "check" {
                    let (envelope, release) = source.load()?;
                    let lock = lock_installation(&target)?;
                    recover(&target, &lock.state)?;
                    let plan = plan_update(&target, &release)?;
                    atomic_json(&lock.state.join("source.json"), &source.location)?;
                    let available = plan.version > plan.previous;
                    let desc = plan.describe();
                    let mib = (desc.bytes as f64) / (1024.0 * 1024.0);
                    let mut summary = if available {
                        format!(
                            "当前版本 {} → 发行版本 {}\n{}\n更新文件 {:.1} MiB",
                            plan.previous, plan.version, release.notes, mib
                        )
                    } else {
                        format!("已是最新版本 {}。\n{}", plan.version, release.notes)
                    };
                    if !plan.conflicts.is_empty() {
                        summary.push_str("\n保留本机修改：");
                        summary.push_str(&plan.conflicts.join("、"));
                    }
                    Ok(UiEvent::Done {
                        envelope: Some(envelope),
                        available,
                        prepared: false,
                        message: summary,
                    })
                } else if action == "download" {
                    let env = selected_env.ok_or_else(|| "请先检查更新".to_string())?;
                    let release = crate::manifest::verified(&env)?;
                    let _lock = lock_installation(&target)?;
                    prepare(&target, &release, &source, |p| post(UiEvent::Progress(p.display_zh())))?;
                    Ok(UiEvent::Done {
                        envelope: Some(env),
                        available: true,
                        prepared: true,
                        message: "下载与校验完成，可选择何时重启。".to_string(),
                    })
                } else {
                    let env = selected_env.ok_or_else(|| "请先下载更新".to_string())?;
                    let when_idle = action == "idle";
                    let result = install(
                        &target,
                        &env,
                        &source,
                        when_idle,
                        |p| post(UiEvent::Progress(p.display_zh())),
                        if when_idle { Some(cancel.as_ref()) } else { None },
                    )?;
                    let mut summary = format!("已更新至 {}。", result.version);
                    if !result.conflicts.is_empty() {
                        summary.push_str("\n保留的本地修改：");
                        summary.push_str(&result.conflicts.join("、"));
                        summary.push_str(&format!(
                            "\n新版文件位于 {}",
                            target.join(STATE).join("conflicts").display()
                        ));
                    }
                    Ok(UiEvent::Done {
                        envelope: None,
                        available: false,
                        prepared: false,
                        message: summary,
                    })
                }
            })();
            match res {
                Ok(ev) => post(ev),
                Err(err) => post(UiEvent::Error(err)),
            }
        });
    }

    unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut AppState;
        match msg {
            WM_COMMAND => {
                let id = (wparam.0 & 0xFFFF) as i32;
                let code = ((wparam.0 >> 16) & 0xFFFF) as u32;
                if !ptr.is_null() {
                    let st = &mut *ptr;
                    if code == EN_CHANGE && (id == ID_EDIT_ROOT || id == ID_EDIT_SOURCE) && !st.pending {
                        st.selection = Selection {
                            envelope: None,
                            available: false,
                            prepared: false,
                        };
                        update_controls(hwnd, st);
                    } else if code == BN_CLICKED {
                        match id {
                            ID_BTN_BROWSE_ROOT => {
                                if let Some(dir) = browse_folder(hwnd) {
                                    set_text(hwnd, ID_EDIT_ROOT, &dir);
                                    let saved = Path::new(&dir).join(STATE).join("source.json");
                                    if saved.is_file() && get_text(hwnd, ID_EDIT_SOURCE).trim().is_empty() {
                                        if let Ok(raw) = std::fs::read(&saved) {
                                            if let Ok(s) = serde_json::from_slice::<String>(&raw) {
                                                set_text(hwnd, ID_EDIT_SOURCE, &s);
                                            }
                                        }
                                    }
                                }
                            }
                            ID_BTN_BROWSE_SOURCE => {
                                if let Some(file) = browse_manifest(hwnd) {
                                    set_text(hwnd, ID_EDIT_SOURCE, &file);
                                }
                            }
                            ID_BTN_CHECK => start_action(hwnd, st, "check"),
                            ID_BTN_DOWNLOAD => start_action(hwnd, st, "download"),
                            ID_BTN_INSTALL => start_action(hwnd, st, "install"),
                            ID_BTN_IDLE => start_action(hwnd, st, "idle"),
                            ID_BTN_CANCEL => st.cancel_wait.store(true, Ordering::Relaxed),
                            _ => {}
                        }
                    }
                }
                LRESULT(0)
            }
            WM_APP_UPDATE => {
                if !ptr.is_null() {
                    let st = &mut *ptr;
                    let drained: Vec<UiEvent> = st.events.lock().map(|mut q| q.drain(..).collect()).unwrap_or_default();
                    for ev in drained {
                        match ev {
                            UiEvent::Progress(msg) => set_text(hwnd, ID_LABEL_STATUS, &msg),
                            UiEvent::Done {
                                envelope,
                                available,
                                prepared,
                                message,
                            } => {
                                set_text(hwnd, ID_LABEL_STATUS, "");
                                set_text(hwnd, ID_EDIT_INFO, &message);
                                st.selection = Selection {
                                    envelope,
                                    available,
                                    prepared,
                                };
                                st.pending = false;
                                update_controls(hwnd, st);
                            }
                            UiEvent::Error(err) => {
                                set_text(hwnd, ID_LABEL_STATUS, "");
                                set_text(hwnd, ID_EDIT_INFO, &err);
                                st.selection = Selection {
                                    envelope: None,
                                    available: false,
                                    prepared: false,
                                };
                                st.pending = false;
                                update_controls(hwnd, st);
                            }
                        }
                    }
                }
                LRESULT(0)
            }
            WM_CLOSE => {
                if !ptr.is_null() && (*ptr).pending {
                    set_text(hwnd, ID_LABEL_STATUS, "更新操作进行中");
                    return LRESULT(0);
                }
                let _ = DestroyWindow(hwnd);
                LRESULT(0)
            }
            WM_DESTROY => {
                if !ptr.is_null() {
                    let boxed = Box::from_raw(ptr);
                    SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
                    drop(boxed);
                }
                PostQuitMessage(0);
                LRESULT(0)
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    pub fn run(root: Option<&Path>, source: &str) {
        unsafe {
            let _ = CoInitializeEx(None, COINIT_APARTMENTTHREADED);
            let hinst = GetModuleHandleW(None).unwrap_or_default();
            let cls = w!("AgentParkUpdaterWindow");
            let wc = WNDCLASSW {
                lpfnWndProc: Some(wnd_proc),
                hInstance: hinst.into(),
                lpszClassName: cls,
                hbrBackground: HBRUSH(GetStockObject(WHITE_BRUSH).0),
                hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
                ..Default::default()
            };
            RegisterClassW(&wc);

            let hwnd = CreateWindowExW(
                WINDOW_EX_STYLE(0),
                cls,
                w!("AgentPark 软件更新"),
                WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_VISIBLE,
                CW_USEDEFAULT,
                CW_USEDEFAULT,
                720,
                390,
                None,
                None,
                Some(hinst.into()),
                None,
            )
            .expect("create updater window");

            let font = CreateFontW(
                -15,
                0,
                0,
                0,
                400,
                0,
                0,
                0,
                FONT_CHARSET(1),
                FONT_OUTPUT_PRECISION(0),
                FONT_CLIP_PRECISION(0),
                FONT_QUALITY(5),
                0,
                w!("Segoe UI"),
            );
            let fallback_font = HFONT(GetStockObject(DEFAULT_GUI_FONT).0);
            let use_font = if font.is_invalid() { fallback_font } else { font };

            let add = |class: PCWSTR, text: &str, style: WINDOW_STYLE, ex: WINDOW_EX_STYLE, x: i32, y: i32, w: i32, h: i32, id: i32| {
                let wt = wide(text);
                if let Ok(c) = CreateWindowExW(
                    ex,
                    class,
                    PCWSTR(wt.as_ptr()),
                    WS_CHILD | WS_VISIBLE | style,
                    x, y, w, h,
                    Some(hwnd),
                    Some(HMENU(id as isize as *mut _)),
                    Some(hinst.into()),
                    None,
                ) {
                    SendMessageW(c, WM_SETFONT, Some(WPARAM(use_font.0 as usize)), Some(LPARAM(1)));
                }
            };

            let root_str = root.map(|p| p.to_string_lossy().into_owned()).unwrap_or_default();
            add(w!("STATIC"), "安装目录", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 20, 22, 72, 24, 0);
            add(w!("EDIT"), &root_str, WINDOW_STYLE(ES_AUTOHSCROLL as u32), WS_EX_CLIENTEDGE, 98, 18, 500, 26, ID_EDIT_ROOT);
            add(w!("BUTTON"), "浏览…", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 608, 18, 80, 26, ID_BTN_BROWSE_ROOT);

            add(w!("STATIC"), "更新源", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 20, 58, 72, 24, 0);
            add(w!("EDIT"), source, WINDOW_STYLE(ES_AUTOHSCROLL as u32), WS_EX_CLIENTEDGE, 98, 54, 500, 26, ID_EDIT_SOURCE);
            add(w!("BUTTON"), "浏览…", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 608, 54, 80, 26, ID_BTN_BROWSE_SOURCE);

            add(w!("STATIC"), "可填写 HTTPS 发行清单地址，或选择离线更新包里的 latest.json。", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 98, 86, 580, 20, 0);
            add(w!("EDIT"), "", WINDOW_STYLE((ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL) as u32) | WS_VSCROLL, WS_EX_CLIENTEDGE, 20, 114, 668, 150, ID_EDIT_INFO);

            add(w!("BUTTON"), "检查更新", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 20, 278, 92, 30, ID_BTN_CHECK);
            add(w!("BUTTON"), "下载更新", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 120, 278, 92, 30, ID_BTN_DOWNLOAD);
            add(w!("BUTTON"), "立即重启更新", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 220, 278, 116, 30, ID_BTN_INSTALL);
            add(w!("BUTTON"), "图任务结束后更新", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 344, 278, 136, 30, ID_BTN_IDLE);
            add(w!("BUTTON"), "取消等待", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 488, 278, 86, 30, ID_BTN_CANCEL);
            add(w!("STATIC"), "", WINDOW_STYLE(0), WINDOW_EX_STYLE(0), 20, 318, 668, 24, ID_LABEL_STATUS);

            let state = Box::new(AppState {
                pending: false,
                selection: Selection {
                    envelope: None,
                    available: false,
                    prepared: false,
                },
                cancel_wait: Arc::new(AtomicBool::new(false)),
                events: Arc::new(Mutex::new(Vec::new())),
            });
            update_controls(hwnd, &state);
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, Box::into_raw(state) as isize);

            let mut msg = MSG::default();
            while GetMessageW(&mut msg, None, 0, 0).into() {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            CoUninitialize();
        }
    }
}

pub fn show(root: Option<&Path>, source: &str) {
    #[cfg(windows)]
    win_ui::run(root, source);
    #[cfg(not(windows))]
    {
        let _ = (root, source);
        eprintln!("GUI mode is only supported on Windows.");
    }
}
