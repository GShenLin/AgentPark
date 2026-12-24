use super::*;

impl TrayManager {
    pub(super) fn spawn_poll_loop(
        self: &Arc<Self>,
        app: AppHandle,
        entry: Arc<Mutex<TrayState>>,
        poll_stop: Arc<AtomicBool>,
    ) {
        let mgr = Arc::clone(self);
        tauri::async_runtime::spawn(async move {
            let mut tick: u64 = 0;
            let mut poll_failed = false;
            loop {
                tokio::time::sleep(Duration::from_millis(1200)).await;
                if poll_stop.load(Ordering::SeqCst) { break; }
                let (channel, disposed, restarting, generation) = {
                    let g = entry.lock().unwrap();
                    (g.channel.clone(), g.disposed, g.restarting, g.ownership.active())
                };
                if disposed || channel.is_closed() { break; }
                if !channel.is_connected() || restarting { continue; }
                match channel.request("device-chat-unread", Value::Null).await {
                    Ok(state) => {
                        if let Some(count) = state.get("unread").and_then(|v| v.as_u64()) {
                            let mut g = entry.lock().unwrap();
                            if !g.disposed && g.ownership.owns_events(generation) {
                                mgr.set_unread_locked(&mut g, count);
                            }
                            poll_failed = false;
                        }
                    }
                    Err(err) => {
                        if !poll_failed {
                            eprintln!("Desktop tray unread: {err}");
                            poll_failed = true;
                        }
                    }
                }
                tick += 1;
                if tick % 2 == 0 {
                    mgr.refresh_snapshot(&app, &entry).await;
                }
            }
        });
    }

    pub(super) async fn refresh_snapshot(&self, app: &AppHandle, entry: &Arc<Mutex<TrayState>>) {
        let (channel, generation) = {
            let g = entry.lock().unwrap();
            if g.disposed || g.restarting || !g.channel.is_connected() { return; }
            (g.channel.clone(), g.ownership.active())
        };
        let Ok(raw) = channel.request("snapshot", Value::Null).await else { return; };
        let Ok(parsed) = serde_json::from_value::<TraySnapshot>(raw) else { return; };
        let Ok(snapshot) = validate_snapshot(parsed) else { return; };
        let mut g = entry.lock().unwrap();
        if g.disposed || g.restarting || !g.ownership.owns_events(generation) { return; }
        g.working = Some(snapshot.working.len());
        update_tooltip_locked(&g);
        let unchanged = g.last_snapshot.as_ref().map(|prev| {
            serde_json::to_string(prev).ok() == serde_json::to_string(&snapshot).ok()
        }) == Some(true);
        if !unchanged {
            let tray_id = stable_label("tray", &g.target.origin);
            if let Ok((menu, node_map)) = build_snapshot_menu(app, &tray_id, &snapshot, &g.last_result) {
                let _ = g.tray.set_menu(Some(menu));
                g.menu_nodes = node_map;
                g.last_snapshot = Some(snapshot);
            }
        }
    }

    pub(super) fn set_unread_locked(&self, g: &mut TrayState, count: u64) {
        if g.unread == count { return; }
        g.unread = count;
        update_tooltip_locked(g);
        if count > 0 && g.flash.is_none() {
            match TrayFlash::start(g.tray.clone(), self.normal_icon.clone()) {
                Ok(flash) => g.flash = Some(flash),
                Err(err) => eprintln!("Desktop tray flash: {err}"),
            }
        } else if count == 0 {
            g.flash = None;
            if let Err(err) = g.tray.set_icon(Some(self.normal_icon.clone())) {
                eprintln!("Desktop tray restore: {err}");
            }
        }
    }
}
