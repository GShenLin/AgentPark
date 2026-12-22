use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tauri::image::Image;
use tauri::tray::TrayIcon;
use tray_icon::Icon;
use windows::Win32::UI::WindowsAndMessaging::{CreateIcon, HICON};

const TRAY_PNG_BYTES: &[u8] = include_bytes!("../icons/tray.png");
const SIZE: usize = 32;
const FLASH_INTERVAL: Duration = Duration::from_millis(600);

pub fn normal_icon() -> Image<'static> {
    let size = SIZE as u32;
    let img = image::load_from_memory(TRAY_PNG_BYTES)
        .expect("embedded tray.png must be valid PNG")
        .resize_exact(size, size, image::imageops::FilterType::Lanczos3)
        .to_rgba8();
    Image::new_owned(img.into_raw(), size, size)
}

fn transparent_icon() -> windows::core::Result<HICON> {
    // With zero alpha everywhere Windows uses the legacy mask. tray-icon's
    // RGBA conversion emits one byte per pixel instead of one packed bit.
    // Preserve every background pixel: (background AND 1) XOR 0.
    const AND_STRIDE: usize = SIZE.div_ceil(16) * 2;
    let and_mask = [0xff; AND_STRIDE * SIZE];
    let xor_pixels = [0; SIZE * SIZE * 4];
    // SAFETY: CreateIcon copies the word-aligned rows and 32-bit color plane.
    unsafe {
        CreateIcon(
            None,
            SIZE as i32,
            SIZE as i32,
            1,
            32,
            and_mask.as_ptr(),
            xor_pixels.as_ptr(),
        )
    }
}

pub struct TrayFlash {
    stopped: Arc<AtomicBool>,
}

impl TrayFlash {
    pub fn start(tray: TrayIcon, normal: Image<'static>) -> Result<Self, String> {
        let normal = Icon::try_from(normal).map_err(|e| e.to_string())?;
        let handle = transparent_icon().map_err(|e| e.to_string())?;
        // Icon owns the HICON and destroys it when the last clone is dropped.
        let hidden = Icon::from_handle(handle.0 as isize);
        let stopped = Arc::new(AtomicBool::new(false));
        let flash = Self {
            stopped: stopped.clone(),
        };
        tauri::async_runtime::spawn(async move {
            let mut visible = false;
            while !stopped.load(Ordering::SeqCst) {
                let frame = if visible {
                    normal.clone()
                } else {
                    hidden.clone()
                };
                let cancelled = stopped.clone();
                let result = tray.with_inner_tray_icon(move |inner| {
                    // A read receipt may have restored the icon while this frame was queued.
                    if cancelled.load(Ordering::SeqCst) {
                        return Ok(());
                    }
                    inner.set_icon(Some(frame))
                });
                match result {
                    Ok(Ok(())) => {}
                    Ok(Err(err)) => eprintln!("Desktop tray frame: {err}"),
                    Err(err) => {
                        eprintln!("Desktop tray dispatch: {err}");
                        break;
                    }
                }
                visible = !visible;
                tokio::time::sleep(FLASH_INTERVAL).await;
            }
        });
        Ok(flash)
    }
}

impl Drop for TrayFlash {
    fn drop(&mut self) {
        self.stopped.store(true, Ordering::SeqCst);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::Graphics::Gdi::{
        CreateBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetPixel, PatBlt, SelectObject,
        BLACKNESS, WHITENESS,
    };
    use windows::Win32::UI::WindowsAndMessaging::{DestroyIcon, DrawIconEx, DI_NORMAL};

    #[test]
    fn hidden_frame_preserves_the_background_at_tray_scales() {
        let icon = transparent_icon().unwrap();
        unsafe {
            let dc = CreateCompatibleDC(None);
            assert!(!dc.is_invalid());
            let bitmap = CreateBitmap(48, 48, 1, 32, None);
            assert!(!bitmap.is_invalid());
            let previous = SelectObject(dc, bitmap.into());
            for size in [16, 20, 24, 32, 48] {
                for (fill, expected) in [(WHITENESS, 0xffffff), (BLACKNESS, 0)] {
                    assert!(PatBlt(dc, 0, 0, size, size, fill).as_bool());
                    DrawIconEx(dc, 0, 0, icon, size, size, 0, None, DI_NORMAL).unwrap();
                    for y in 0..size {
                        for x in 0..size {
                            assert_eq!(GetPixel(dc, x, y).0, expected, "{size}px at ({x}, {y})");
                        }
                    }
                }
            }
            SelectObject(dc, previous);
            assert!(DeleteObject(bitmap.into()).as_bool());
            assert!(DeleteDC(dc).as_bool());
            DestroyIcon(icon).unwrap();
        }
    }
}
