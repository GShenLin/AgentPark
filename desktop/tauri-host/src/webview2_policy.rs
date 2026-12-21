use crate::contract::is_same_origin;
use tauri::WebviewWindow;
use webview2_com::Microsoft::Web::WebView2::Win32::{
    ICoreWebView2, ICoreWebView2PermissionRequestedEventArgs,
    COREWEBVIEW2_PERMISSION_KIND_CLIPBOARD_READ, COREWEBVIEW2_PERMISSION_KIND_MICROPHONE,
    COREWEBVIEW2_PERMISSION_STATE_ALLOW, COREWEBVIEW2_PERMISSION_STATE_DENY,
};
use webview2_com::PermissionRequestedEventHandler;
use windows_core::PWSTR;

/// Attach WebView2 permission policy: allow microphone and clipboard only on the
/// exact expected AgentPark loopback origin; deny everything else.
pub fn attach_permission_policy(window: &WebviewWindow, expected_origin: Option<String>) {
    let _ = window.with_webview(move |platform_webview| unsafe {
        let controller = platform_webview.controller();
        let Ok(core) = controller.CoreWebView2() else {
            return;
        };

        let handler = PermissionRequestedEventHandler::create(Box::new(
            move |_webview: Option<ICoreWebView2>,
                  args: Option<ICoreWebView2PermissionRequestedEventArgs>| {
                let Some(args) = args else {
                    return Ok(());
                };
                let mut kind = Default::default();
                let _ = args.PermissionKind(&mut kind);
                let mut uri_ptr = PWSTR::null();
                let _ = args.Uri(&mut uri_ptr);
                let uri = if uri_ptr.is_null() {
                    String::new()
                } else {
                    let s = uri_ptr.to_string().unwrap_or_default();
                    windows::Win32::System::Com::CoTaskMemFree(Some(uri_ptr.0 as *const _));
                    s
                };

                let allowed = match &expected_origin {
                    Some(origin) => {
                        is_same_origin(&uri, origin)
                            && (kind == COREWEBVIEW2_PERMISSION_KIND_MICROPHONE
                                || kind == COREWEBVIEW2_PERMISSION_KIND_CLIPBOARD_READ)
                    }
                    None => false,
                };
                let state = if allowed {
                    COREWEBVIEW2_PERMISSION_STATE_ALLOW
                } else {
                    COREWEBVIEW2_PERMISSION_STATE_DENY
                };
                let _ = args.SetState(state);
                Ok(())
            },
        ));
        let mut token = 0i64;
        let _ = core.add_PermissionRequested(&handler, &mut token);
    });
}

/// Lock zoom factor to 1.0 (used by the screen-annotations overlay).
pub fn lock_zoom_factor(window: &WebviewWindow) {
    let _ = window.with_webview(|platform_webview| unsafe {
        let controller = platform_webview.controller();
        let _ = controller.SetZoomFactor(1.0);
    });
}
