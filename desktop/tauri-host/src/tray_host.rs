use crate::contract::{stable_label, TrayTarget};
use crate::tray_channel::{
    monitor_restart_failure, validate_snapshot, TrayChannel, TrayNodeSnapshot, TraySnapshot,
};
use crate::tray_menu::{
    build_connecting_menu, build_restarting_menu, build_snapshot_menu, decode_tray_icons,
    format_hms_local,
};
use crate::win32_native::{open_external_url, show_error_box};
use crate::workspace_window::WorkspaceManager;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::image::Image;
use tauri::tray::{MouseButton, TrayIcon, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager};

struct TrayState {
    target: TrayTarget,
    channel: TrayChannel,
    candidate: Option<TrayChannel>,
    tray: TrayIcon,
    disposed: bool,
    restarting: bool,
    restart_gen: u64,
    stop_monitor: Option<Arc<AtomicBool>>,
    unread: u64,
    working: Option<usize>,
    last_snapshot: Option<TraySnapshot>,
    last_result: String,
    menu_nodes: HashMap<String, TrayNodeSnapshot>,
    flash_stop: Option<Arc<AtomicBool>>,
    poll_stop: Arc<AtomicBool>,
}

pub struct TrayManager {
    root: PathBuf,
    quitting: Arc<AtomicBool>,
    normal_icon: Image<'static>,
    hidden_icon: Image<'static>,
    trays: Mutex<HashMap<String, Arc<Mutex<TrayState>>>>,
}

impl TrayManager {
    pub fn new(root: PathBuf, quitting: Arc<AtomicBool>) -> Self {
        let (normal_icon, hidden_icon) = decode_tray_icons();
        Self {
            root,
            quitting,
            normal_icon,
            hidden_icon,
            trays: Mutex::new(HashMap::new()),
        }
    }

    pub fn launch_tray(self: &Arc<Self>, app: &AppHandle, target: TrayTarget) -> Result<(), String> {
        let existing = self.trays.lock().unwrap().get(&target.origin).cloned();
        let mut refresh_on_ready = false;
        if let Some(prev) = existing {
            let (same_token, is_restarting) = {
                let g = prev.lock().unwrap();
                (g.target.token == target.token, g.restarting)
            };
            if same_token {
                if target.open_workspace {
                    let _ = app
                        .state::<WorkspaceManager>()
                        .open(app, &target.origin, None);
                }
                return Ok(());
            }
            if is_restarting {
                self.take_over(app, prev, target);
                return Ok(());
            }
            refresh_on_ready = true;
            self.dispose_entry(&target.origin, &prev);
        }

        let tray_id = stable_label("tray", &target.origin);
        let initial_menu = build_connecting_menu(app, &tray_id)?;

        let manager_click = Arc::clone(self);
        let origin_click = target.origin.clone();
        let app_click = app.clone();

        let manager_menu = Arc::clone(self);
        let origin_menu = target.origin.clone();
        let app_menu = app.clone();

        let tray = TrayIconBuilder::with_id(&tray_id)
            .icon(self.normal_icon.clone())
            .tooltip("AgentPark · 正在连接")
            .menu(&initial_menu)
            .show_menu_on_left_click(false)
            .on_tray_icon_event(move |_tray, event| {
                if let TrayIconEvent::DoubleClick {
                    button: MouseButton::Left,
                    ..
                } = event
                {
                    manager_click.open_workspace_action(&app_click, &origin_click);
                }
            })
            .on_menu_event(move |_app, event| {
                manager_menu.handle_menu_event(&app_menu, &origin_menu, event.id().as_ref());
            })
            .build(app)
            .map_err(|e| format!("Failed to create tray icon: {e}"))?;

        let poll_stop = Arc::new(AtomicBool::new(false));
        let origin_key = target.origin.clone();
        let entry_slot: Arc<Mutex<Option<Arc<Mutex<TrayState>>>>> = Arc::new(Mutex::new(None));
        let channel = self.create_channel(app, &origin_key, &entry_slot, target.clone());

        let state = Arc::new(Mutex::new(TrayState {
            target: target.clone(),
            channel: channel.clone(),
            candidate: None,
            tray,
            disposed: false,
            restarting: false,
            restart_gen: 0,
            stop_monitor: None,
            unread: 0,
            working: None,
            last_snapshot: None,
            last_result: String::new(),
            menu_nodes: HashMap::new(),
            flash_stop: None,
            poll_stop: poll_stop.clone(),
        }));
        *entry_slot.lock().unwrap() = Some(state.clone());

        self.trays
            .lock()
            .unwrap()
            .insert(origin_key.clone(), state.clone());

        let mgr_ready = Arc::clone(self);
        let app_ready = app.clone();
        let state_ready = state.clone();
        let open_ws = target.open_workspace;
        tauri::async_runtime::spawn(async move {
            match channel.wait_ready().await {
                Ok(()) => {
                    if state_ready.lock().unwrap().disposed {
                        return;
                    }
                    if refresh_on_ready {
                        if let Err(err) = app_ready
                            .state::<WorkspaceManager>()
                            .refresh(&app_ready, &origin_key)
                        {
                            report_error(&state_ready, &err);
                        }
                    }
                    if open_ws {
                        mgr_ready.open_workspace_action(&app_ready, &origin_key);
                    }
                    mgr_ready.refresh_snapshot(&app_ready, &state_ready).await;
                    mgr_ready.spawn_poll_loop(app_ready, state_ready, poll_stop);
                }
                Err(err) => {
                    if !state_ready.lock().unwrap().disposed && !channel.is_closed() {
                        report_error(&state_ready, &err);
                    }
                }
            }
        });

        Ok(())
    }

    fn create_channel(
        self: &Arc<Self>,
        app: &AppHandle,
        origin: &str,
        entry_slot: &Arc<Mutex<Option<Arc<Mutex<TrayState>>>>>,
        target: TrayTarget,
    ) -> TrayChannel {
        let mgr_disc = Arc::clone(self);
        let app_disc = app.clone();
        let origin_disc = origin.to_string();
        let slot_disc = entry_slot.clone();

        let mgr_state = Arc::clone(self);
        let app_state = app.clone();
        let slot_state = entry_slot.clone();

        TrayChannel::spawn(
            target,
            Arc::new(move || {
                if let Some(entry) = slot_disc.lock().unwrap().clone() {
                    let should_remove = {
                        let g = entry.lock().unwrap();
                        !g.disposed && !g.restarting
                    };
                    if should_remove {
                        mgr_disc.on_disconnect(&app_disc, &origin_disc, &entry);
                    }
                }
            }),
            Arc::new(move |connected| {
                if let Some(entry) = slot_state.lock().unwrap().clone() {
                    let mut g = entry.lock().unwrap();
                    if g.disposed || g.restarting {
                        return;
                    }
                    if !connected {
                        mgr_state.set_unread_locked(&mut g, 0);
                        g.working = None;
                        let tid = stable_label("tray", &g.target.origin);
                        if let Ok(menu) = build_connecting_menu(&app_state, &tid) {
                            let _ = g.tray.set_menu(Some(menu));
                        }
                    }
                    update_tooltip_locked(&g);
                }
            }),
        )
    }

    fn on_disconnect(&self, app: &AppHandle, origin: &str, entry: &Arc<Mutex<TrayState>>) {
        let should_quit = {
            let mut trays = self.trays.lock().unwrap();
            let matches = trays
                .get(origin)
                .map(|cur| Arc::ptr_eq(cur, entry))
                .unwrap_or(false);
            if matches {
                trays.remove(origin);
            }
            trays.is_empty()
        };
        dispose_state(entry);
        if should_quit {
            self.quitting.store(true, Ordering::SeqCst);
            app.state::<WorkspaceManager>().hide_all_or_close(app);
            app.exit(0);
        }
    }

    fn dispose_entry(&self, origin: &str, entry: &Arc<Mutex<TrayState>>) {
        let mut trays = self.trays.lock().unwrap();
        if trays.get(origin).map(|c| Arc::ptr_eq(c, entry)).unwrap_or(false) {
            trays.remove(origin);
        }
        drop(trays);
        dispose_state(entry);
    }

    pub fn dispose_all(&self) {
        let all: Vec<Arc<Mutex<TrayState>>> = {
            let mut trays = self.trays.lock().unwrap();
            trays.drain().map(|(_, v)| v).collect()
        };
        for entry in all {
            dispose_state(&entry);
        }
    }

    fn take_over(
        self: &Arc<Self>,
        app: &AppHandle,
        entry: Arc<Mutex<TrayState>>,
        next: TrayTarget,
    ) {
        let slot = Arc::new(Mutex::new(Some(entry.clone())));
        let link = self.create_channel(app, &next.origin, &slot, next.clone());
        {
            let mut g = entry.lock().unwrap();
            if let Some(old_cand) = g.candidate.replace(link.clone()) {
                old_cand.dispose();
            }
        }
        let mgr = Arc::clone(self);
        let app_c = app.clone();
        tauri::async_runtime::spawn(async move {
            if link.wait_ready().await.is_err() {
                let mut g = entry.lock().unwrap();
                if g.candidate.as_ref().map(|c| c.is_closed()).unwrap_or(false) {
                    g.candidate = None;
                }
                return;
            }
            let (origin, poll_stop) = {
                let mut g = entry.lock().unwrap();
                if g.disposed {
                    link.dispose();
                    return;
                }
                let prev = std::mem::replace(&mut g.channel, link.clone());
                g.candidate = None;
                g.target = next.clone();
                prev.dispose();
                g.poll_stop.store(true, Ordering::SeqCst);
                let next_poll = Arc::new(AtomicBool::new(false));
                g.poll_stop = next_poll.clone();
                finish_restart_locked(&app_c, &mut g, "succeeded");
                (next.origin.clone(), next_poll)
            };
            if let Err(err) = app_c.state::<WorkspaceManager>().refresh(&app_c, &origin) {
                report_error(&entry, &err);
            }
            mgr.refresh_snapshot(&app_c, &entry).await;
            mgr.spawn_poll_loop(app_c, entry, poll_stop);
        });
    }

    fn open_workspace_action(&self, app: &AppHandle, origin: &str) {
        let entry = self.trays.lock().unwrap().get(origin).cloned();
        if let Err(err) = app.state::<WorkspaceManager>().open(app, origin, None) {
            if let Some(ref e) = entry {
                report_error(e, &err);
            }
            return;
        }
        if let Some(e) = entry {
            let g = e.lock().unwrap();
            if !g.disposed && g.restarting {
                app.state::<WorkspaceManager>()
                    .set_restart_state(app, origin, "restarting");
            }
        }
    }

    fn handle_menu_event(self: &Arc<Self>, app: &AppHandle, origin: &str, item_id: &str) {
        let Some(entry) = self.trays.lock().unwrap().get(origin).cloned() else { return; };
        let prefix = format!("{}::", stable_label("tray", origin));
        let action = item_id.strip_prefix(&prefix).unwrap_or(item_id);

        match action {
            "open_app" => self.open_workspace_action(app, origin),
            "new_node" => {
                if let Err(err) = open_external_url(&format!("{origin}/?desktop_action=new-node")) {
                    report_error(&entry, &err);
                }
            }
            "console" | "exit" => {
                let ch = entry.lock().unwrap().channel.clone();
                let entry_c = entry.clone();
                let cmd = action.to_string();
                tauri::async_runtime::spawn(async move {
                    if let Err(err) = ch.request(&cmd, Value::Null).await {
                        report_error(&entry_c, &err);
                    }
                });
            }
            "disconnect" => self.on_disconnect(app, origin, &entry),
            "restart" => self.begin_restart(app, origin.to_string(), entry),
            other if other.starts_with("node:") => {
                let node = entry.lock().unwrap().menu_nodes.get(other).cloned();
                if let Some(node) = node {
                    let ch = entry.lock().unwrap().channel.clone();
                    let entry_c = entry.clone();
                    tauri::async_runtime::spawn(async move {
                        let payload = json!({ "graph_id": node.graph_id, "node_id": node.node_id });
                        if let Err(err) = ch.request("open-node", payload).await {
                            report_error(&entry_c, &err);
                        }
                    });
                }
            }
            _ => {}
        }
    }

    fn begin_restart(self: &Arc<Self>, app: &AppHandle, origin: String, entry: Arc<Mutex<TrayState>>) {
        let (channel, gen) = {
            let mut g = entry.lock().unwrap();
            if g.disposed || g.restarting { return; }
            g.restarting = true;
            g.restart_gen += 1;
            if let Ok(menu) = build_restarting_menu(app) {
                let _ = g.tray.set_menu(Some(menu));
            }
            update_tooltip_locked(&g);
            (g.channel.clone(), g.restart_gen)
        };
        app.state::<WorkspaceManager>()
            .set_restart_state(app, &origin, "restarting");

        let (mgr_to, app_to, entry_to, origin_to) =
            (Arc::clone(self), app.clone(), entry.clone(), origin.clone());
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(Duration::from_secs(300)).await;
            let disconnected = {
                let mut g = entry_to.lock().unwrap();
                if g.disposed || !g.restarting || g.restart_gen != gen { return; }
                finish_restart_locked(&app_to, &mut g, "failed");
                g.channel.is_closed()
            };
            report_error(&entry_to, "重启超时，请检查 .runtime 下的重启日志。");
            if disconnected {
                mgr_to.on_disconnect(&app_to, &origin_to, &entry_to);
            }
        });

        let (mgr_req, app_req, entry_req, root) =
            (Arc::clone(self), app.clone(), entry.clone(), self.root.clone());
        tauri::async_runtime::spawn(async move {
            match channel.request("restart", Value::Null).await {
                Ok(res) => {
                    if let Some(req_id) = res.get("restart_request").and_then(|v| v.as_str()) {
                        let (mgr_f, app_f, entry_f, origin_f) =
                            (Arc::clone(&mgr_req), app_req.clone(), entry_req.clone(), origin.clone());
                        let monitor = monitor_restart_failure(
                            root,
                            req_id.to_string(),
                            Arc::new(move |err| {
                                let disconnected = {
                                    let mut g = entry_f.lock().unwrap();
                                    if g.disposed || !g.restarting || g.restart_gen != gen { return; }
                                    finish_restart_locked(&app_f, &mut g, "failed");
                                    g.channel.is_closed()
                                };
                                report_error(&entry_f, &err);
                                if disconnected {
                                    mgr_f.on_disconnect(&app_f, &origin_f, &entry_f);
                                }
                            }),
                        );
                        let mut g = entry_req.lock().unwrap();
                        if !g.disposed && g.restarting && g.restart_gen == gen {
                            g.stop_monitor = monitor;
                        } else if let Some(stop) = monitor {
                            stop.store(true, Ordering::SeqCst);
                        }
                    }
                }
                Err(err) => {
                    let mut g = entry_req.lock().unwrap();
                    if g.disposed || g.channel.is_closed() || !g.restarting || g.restart_gen != gen {
                        return;
                    }
                    finish_restart_locked(&app_req, &mut g, "failed");
                    drop(g);
                    report_error(&entry_req, &err);
                }
            }
        });
    }

    fn spawn_poll_loop(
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
                let (channel, disposed, restarting) = {
                    let g = entry.lock().unwrap();
                    (g.channel.clone(), g.disposed, g.restarting)
                };
                if disposed || channel.is_closed() { break; }
                if !channel.is_connected() || restarting { continue; }
                match channel.request("device-chat-unread", Value::Null).await {
                    Ok(state) => {
                        if let Some(count) = state.get("unread").and_then(|v| v.as_u64()) {
                            let mut g = entry.lock().unwrap();
                            if !g.disposed {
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

    async fn refresh_snapshot(&self, app: &AppHandle, entry: &Arc<Mutex<TrayState>>) {
        let channel = {
            let g = entry.lock().unwrap();
            if g.disposed || g.restarting || !g.channel.is_connected() { return; }
            g.channel.clone()
        };
        let Ok(raw) = channel.request("snapshot", Value::Null).await else { return; };
        let Ok(parsed) = serde_json::from_value::<TraySnapshot>(raw) else { return; };
        let Ok(snapshot) = validate_snapshot(parsed) else { return; };
        let mut g = entry.lock().unwrap();
        if g.disposed || g.restarting { return; }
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

    fn set_unread_locked(&self, g: &mut TrayState, count: u64) {
        if g.unread == count { return; }
        g.unread = count;
        update_tooltip_locked(g);
        if count > 0 && g.flash_stop.is_none() {
            let stop = Arc::new(AtomicBool::new(false));
            g.flash_stop = Some(stop.clone());
            let (tray, normal, hidden) = (g.tray.clone(), self.normal_icon.clone(), self.hidden_icon.clone());
            let _ = tray.set_icon(Some(hidden.clone()));
            tauri::async_runtime::spawn(async move {
                let mut visible = false;
                loop {
                    tokio::time::sleep(Duration::from_millis(600)).await;
                    if stop.load(Ordering::SeqCst) { break; }
                    visible = !visible;
                    let _ = tray.set_icon(Some(if visible { normal.clone() } else { hidden.clone() }));
                }
            });
        } else if count == 0 {
            if let Some(stop) = g.flash_stop.take() {
                stop.store(true, Ordering::SeqCst);
            }
            let _ = g.tray.set_icon(Some(self.normal_icon.clone()));
        }
    }
}

fn finish_restart_locked(app: &AppHandle, g: &mut TrayState, state: &str) {
    if let Some(stop) = g.stop_monitor.take() { stop.store(true, Ordering::SeqCst); }
    g.restarting = false;
    if let Some(cand) = g.candidate.take() { cand.dispose(); }
    let label = if state == "succeeded" { "重启成功" } else { "重启失败" };
    g.last_result = format!("{label} · {}", format_hms_local());
    g.last_snapshot = None;
    app.state::<WorkspaceManager>()
        .set_restart_state(app, &g.target.origin, state);
    update_tooltip_locked(g);
}

fn update_tooltip_locked(g: &TrayState) {
    let tip = if g.restarting {
        "AgentPark · 重启中".to_string()
    } else if !g.channel.is_connected() {
        "AgentPark · 正在重新连接".to_string()
    } else {
        let mut s = "AgentPark · 运行中".to_string();
        if let Some(w) = g.working { s.push_str(&format!(" · Working {w}")); }
        if g.unread > 0 { s.push_str(&format!(" · {} 条未读设备消息", g.unread)); }
        if !g.last_result.is_empty() { s.push_str(&format!(" · {}", g.last_result)); }
        s
    };
    let _ = g.tray.set_tooltip(Some(tip));
}

fn dispose_state(entry: &Arc<Mutex<TrayState>>) {
    let mut g = entry.lock().unwrap();
    g.disposed = true;
    g.poll_stop.store(true, Ordering::SeqCst);
    if let Some(stop) = g.stop_monitor.take() { stop.store(true, Ordering::SeqCst); }
    if let Some(stop) = g.flash_stop.take() { stop.store(true, Ordering::SeqCst); }
    if let Some(cand) = g.candidate.take() { cand.dispose(); }
    g.channel.dispose();
    let _ = g.tray.set_visible(false);
}

fn report_error(entry: &Arc<Mutex<TrayState>>, message: &str) {
    eprintln!("Desktop tray: {message}");
    if !entry.lock().unwrap().disposed {
        let msg = message.to_string();
        std::thread::spawn(move || show_error_box("AgentPark", &msg));
    }
}
