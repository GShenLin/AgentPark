use crate::tray_channel::{TrayNodeSnapshot, TraySnapshot};
use std::collections::HashMap;
use std::time::{SystemTime, UNIX_EPOCH};
use tauri::image::Image;
use tauri::menu::{Menu, MenuBuilder, MenuItemBuilder, PredefinedMenuItem};
use tauri::AppHandle;

const TRAY_PNG_BYTES: &[u8] = include_bytes!("../icons/tray.png");
const TRAY_ICON_SIZE: u32 = 32;

pub fn decode_tray_icons() -> (Image<'static>, Image<'static>) {
    let img = image::load_from_memory(TRAY_PNG_BYTES)
        .expect("embedded tray.png must be valid PNG")
        .resize_exact(
            TRAY_ICON_SIZE,
            TRAY_ICON_SIZE,
            image::imageops::FilterType::Lanczos3,
        )
        .to_rgba8();
    let normal = Image::new_owned(img.into_raw(), TRAY_ICON_SIZE, TRAY_ICON_SIZE);
    // Windows treats a 32-bpp HICON whose alpha bytes are all zero as a legacy
    // non-alpha icon and falls back to the 1-bpp AND mask. `tray-icon`'s
    // `RgbaIcon::into_windows_icon` builds a broken AND mask (`0u8.wrapping_sub(255) == 0x01`),
    // causing an all-zero RGBA buffer to render as a solid black square.
    // A single invisible (0, 0, 0, 1) corner pixel forces Windows/WIC to use the
    // 32-bpp ARGB alpha channel so the tray slot stays transparent while keeping
    // its position and click target during unread flashing.
    let mut hidden_rgba = vec![0u8; (TRAY_ICON_SIZE * TRAY_ICON_SIZE * 4) as usize];
    hidden_rgba[3] = 1;
    let hidden = Image::new_owned(hidden_rgba, TRAY_ICON_SIZE, TRAY_ICON_SIZE);
    (normal, hidden)
}

pub fn escape_menu_label(value: &str) -> String {
    value
        .replace('&', "&&")
        .replace(['\r', '\n', '\t'], " ")
}

pub fn format_hms_local() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let local_secs = (secs + 8 * 3600) % 86400;
    format!(
        "{:02}:{:02}:{:02}",
        local_secs / 3600,
        (local_secs % 3600) / 60,
        local_secs % 60
    )
}

pub fn build_connecting_menu(app: &AppHandle, tray_id: &str) -> Result<Menu<tauri::Wry>, String> {
    let status = MenuItemBuilder::with_id(format!("{tray_id}::status"), "正在连接 AgentPark…")
        .enabled(false)
        .build(app)
        .map_err(|e| e.to_string())?;
    let quit = MenuItemBuilder::with_id(format!("{tray_id}::disconnect"), "退出托盘")
        .build(app)
        .map_err(|e| e.to_string())?;
    MenuBuilder::new(app)
        .items(&[&status, &quit])
        .build()
        .map_err(|e| e.to_string())
}

pub fn build_restarting_menu(app: &AppHandle) -> Result<Menu<tauri::Wry>, String> {
    let status = MenuItemBuilder::with_id("restarting", "重启中")
        .enabled(false)
        .build(app)
        .map_err(|e| e.to_string())?;
    MenuBuilder::new(app)
        .items(&[&status])
        .build()
        .map_err(|e| e.to_string())
}

pub fn build_snapshot_menu(
    app: &AppHandle,
    tray_id: &str,
    snapshot: &TraySnapshot,
    last_result: &str,
) -> Result<(Menu<tauri::Wry>, HashMap<String, TrayNodeSnapshot>), String> {
    let mut builder = MenuBuilder::new(app);
    let mut node_map = HashMap::new();
    let mut idx: usize = 0;

    if !last_result.is_empty() {
        let item = MenuItemBuilder::with_id(
            format!("{tray_id}::result"),
            escape_menu_label(last_result),
        )
        .enabled(false)
        .build(app)
        .map_err(|e| e.to_string())?;
        builder = builder.item(&item);
    }

    let open_app = MenuItemBuilder::with_id(format!("{tray_id}::open_app"), "打开 AgentPark")
        .build(app)
        .map_err(|e| e.to_string())?;
    let new_node =
        MenuItemBuilder::with_id(format!("{tray_id}::new_node"), "New agent · 新建智能体…")
            .build(app)
            .map_err(|e| e.to_string())?;
    let sep1 = PredefinedMenuItem::separator(app).map_err(|e| e.to_string())?;
    builder = builder.item(&open_app).item(&new_node).item(&sep1);

    for (title, list, empty_text) in [
        ("Working", &snapshot.working, "暂无正在工作的智能体"),
        ("Recent", &snapshot.recent, "暂无最近保存的会话"),
    ] {
        let header = MenuItemBuilder::with_id(
            format!("{tray_id}::hdr_{title}"),
            format!("{title} ({})", list.len()),
        )
        .enabled(false)
        .build(app)
        .map_err(|e| e.to_string())?;
        builder = builder.item(&header);
        if list.is_empty() {
            let empty = MenuItemBuilder::with_id(
                format!("{tray_id}::empty_{title}"),
                format!("  {empty_text}"),
            )
            .enabled(false)
            .build(app)
            .map_err(|e| e.to_string())?;
            builder = builder.item(&empty);
        } else {
            for node in list {
                let mut parts = vec![escape_menu_label(&node.name)];
                let trimmed_note = node.note.trim();
                if !trimmed_note.is_empty() {
                    parts.push(escape_menu_label(trimmed_note));
                }
                parts.push(escape_menu_label(&node.graph_id));
                let key = format!("node:{idx}");
                idx += 1;
                let item = MenuItemBuilder::with_id(
                    format!("{tray_id}::{key}"),
                    format!("  {}", parts.join("  ·  ")),
                )
                .build(app)
                .map_err(|e| e.to_string())?;
                builder = builder.item(&item);
                node_map.insert(key, node.clone());
            }
        }
        let sep = PredefinedMenuItem::separator(app).map_err(|e| e.to_string())?;
        builder = builder.item(&sep);
    }

    let console = MenuItemBuilder::with_id(format!("{tray_id}::console"), "显示 / 隐藏控制台")
        .build(app)
        .map_err(|e| e.to_string())?;
    let restart = MenuItemBuilder::with_id(format!("{tray_id}::restart"), "重启 AgentPark")
        .build(app)
        .map_err(|e| e.to_string())?;
    let exit = MenuItemBuilder::with_id(format!("{tray_id}::exit"), "退出 AgentPark")
        .build(app)
        .map_err(|e| e.to_string())?;
    builder = builder.item(&console).item(&restart).item(&exit);

    let menu = builder.build().map_err(|e| e.to_string())?;
    Ok((menu, node_map))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hidden_tray_icon_retains_windows_alpha_channel_without_visible_pixels() {
        let (normal, hidden) = decode_tray_icons();
        assert_eq!((normal.width(), normal.height()), (TRAY_ICON_SIZE, TRAY_ICON_SIZE));
        assert_eq!((hidden.width(), hidden.height()), (TRAY_ICON_SIZE, TRAY_ICON_SIZE));

        let rgba = hidden.rgba();
        assert_eq!(rgba.len(), (TRAY_ICON_SIZE * TRAY_ICON_SIZE * 4) as usize);

        let non_zero_pixels: Vec<(usize, &[u8])> = rgba
            .chunks_exact(4)
            .enumerate()
            .filter(|(_, px)| *px != [0, 0, 0, 0])
            .collect();
        assert_eq!(non_zero_pixels, vec![(0, &[0u8, 0, 0, 1][..])]);
    }
}
