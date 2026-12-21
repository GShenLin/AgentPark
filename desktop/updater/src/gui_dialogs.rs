#[cfg(windows)]
use std::ffi::OsStr;
#[cfg(windows)]
use std::os::windows::ffi::OsStrExt;
#[cfg(windows)]
use windows::core::{PCWSTR, PWSTR};
#[cfg(windows)]
use windows::Win32::Foundation::HWND;
#[cfg(windows)]
use windows::Win32::System::Com::CoTaskMemFree;
#[cfg(windows)]
use windows::Win32::UI::Controls::Dialogs::{
    GetOpenFileNameW, OFN_FILEMUSTEXIST, OFN_PATHMUSTEXIST, OPENFILENAMEW,
};
#[cfg(windows)]
use windows::Win32::UI::Input::KeyboardAndMouse::EnableWindow;
#[cfg(windows)]
use windows::Win32::UI::Shell::{
    BROWSEINFOW, BIF_NEWDIALOGSTYLE, BIF_RETURNONLYFSDIRS, SHBrowseForFolderW,
    SHGetPathFromIDListW,
};
#[cfg(windows)]
use windows::Win32::UI::WindowsAndMessaging::{GetDlgItem, GetWindowTextLengthW, GetWindowTextW, SetWindowTextW};

#[cfg(windows)]
pub fn wide(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

#[cfg(windows)]
pub unsafe fn get_text(hwnd: HWND, id: i32) -> String {
    if let Ok(ctrl) = GetDlgItem(Some(hwnd), id) {
        let len = GetWindowTextLengthW(ctrl);
        if len > 0 {
            let mut buf = vec![0u16; (len + 1) as usize];
            let got = GetWindowTextW(ctrl, &mut buf);
            return String::from_utf16_lossy(&buf[..got as usize]);
        }
    }
    String::new()
}

#[cfg(windows)]
pub unsafe fn set_text(hwnd: HWND, id: i32, text: &str) {
    if let Ok(ctrl) = GetDlgItem(Some(hwnd), id) {
        let norm = text.replace('\n', "\r\n");
        let w = wide(&norm);
        let _ = SetWindowTextW(ctrl, PCWSTR(w.as_ptr()));
    }
}

#[cfg(windows)]
pub unsafe fn set_enabled(hwnd: HWND, id: i32, enabled: bool) {
    if let Ok(ctrl) = GetDlgItem(Some(hwnd), id) {
        let _ = EnableWindow(ctrl, enabled);
    }
}

#[cfg(windows)]
pub unsafe fn browse_folder(hwnd: HWND) -> Option<String> {
    let title = wide("选择含 AgentPark.exe 的目录");
    let bi = BROWSEINFOW {
        hwndOwner: hwnd,
        lpszTitle: PCWSTR(title.as_ptr()),
        ulFlags: BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE,
        ..Default::default()
    };
    let pidl = SHBrowseForFolderW(&bi);
    if pidl.is_null() {
        return None;
    }
    let mut buf = [0u16; 260];
    let ok = SHGetPathFromIDListW(pidl, &mut buf).as_bool();
    CoTaskMemFree(Some(pidl as *const _));
    if ok {
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        Some(String::from_utf16_lossy(&buf[..end]))
    } else {
        None
    }
}

#[cfg(windows)]
pub unsafe fn browse_manifest(hwnd: HWND) -> Option<String> {
    let mut file_buf = vec![0u16; 1024];
    let mut filter: Vec<u16> = Vec::new();
    filter.extend("发行清单 (*.json)\0*.json\0\0".encode_utf16());
    let title = wide("选择发行清单");
    let mut ofn = OPENFILENAMEW {
        lStructSize: std::mem::size_of::<OPENFILENAMEW>() as u32,
        hwndOwner: hwnd,
        lpstrFilter: PCWSTR(filter.as_ptr()),
        lpstrFile: PWSTR(file_buf.as_mut_ptr()),
        nMaxFile: file_buf.len() as u32,
        lpstrTitle: PCWSTR(title.as_ptr()),
        Flags: OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST,
        ..Default::default()
    };
    if GetOpenFileNameW(&mut ofn).as_bool() {
        let end = file_buf.iter().position(|&c| c == 0).unwrap_or(file_buf.len());
        Some(String::from_utf16_lossy(&file_buf[..end]))
    } else {
        None
    }
}
