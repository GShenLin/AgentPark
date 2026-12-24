use super::*;

impl TrayManager {
    pub(super) fn create_channel(
        self: &Arc<Self>,
        app: &AppHandle,
        origin: &str,
        entry_slot: &Arc<Mutex<Option<Arc<Mutex<TrayState>>>>>,
        target: TrayTarget,
        generation: u64,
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
                let entry = slot_disc.lock().unwrap().clone();
                if let Some(entry) = entry {
                    mgr_disc.disconnect_owned(&app_disc, &origin_disc, &entry, Some(generation));
                }
            }),
            Arc::new(move |connected| {
                let entry = slot_state.lock().unwrap().clone();
                if let Some(entry) = entry {
                    let mut g = entry.lock().unwrap();
                    if g.disposed || g.restarting || !g.ownership.owns_events(generation) {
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

    pub(super) fn on_disconnect(&self, app: &AppHandle, origin: &str, entry: &Arc<Mutex<TrayState>>) {
        self.disconnect_owned(app, origin, entry, None);
    }

    fn disconnect_owned(
        &self,
        app: &AppHandle,
        origin: &str,
        entry: &Arc<Mutex<TrayState>>,
        generation: Option<u64>,
    ) {
        let should_quit = {
            let mut trays = self.trays.lock().unwrap();
            if !trays.get(origin).is_some_and(|cur| Arc::ptr_eq(cur, entry)) {
                return;
            }
            let mut g = entry.lock().unwrap();
            if g.disposed || generation.is_some_and(|gen| {
                g.restarting || !g.ownership.owns_events(gen)
            }) {
                return;
            }
            // Ownership validation and disposal must be atomic with promotion.
            dispose_locked(&mut g);
            trays.remove(origin);
            let _ = app.remove_tray_by_id(&stable_label("tray", origin));
            trays.is_empty()
        };
        if should_quit {
            self.quitting.store(true, Ordering::SeqCst);
            app.state::<WorkspaceManager>().hide_all_or_close(app);
            app.exit(0);
        }
    }

    pub fn dispose_all(&self) {
        let all: Vec<Arc<Mutex<TrayState>>> = {
            let mut trays = self.trays.lock().unwrap();
            trays.drain().map(|(_, v)| v).collect()
        };
        for entry in all {
            dispose_locked(&mut entry.lock().unwrap());
        }
    }

    pub(super) fn take_over(
        self: &Arc<Self>,
        app: &AppHandle,
        entry: Arc<Mutex<TrayState>>,
        next: TrayTarget,
    ) {
        let slot = Arc::new(Mutex::new(Some(entry.clone())));
        let (link, generation) = {
            let mut g = entry.lock().unwrap();
            if g.disposed { return; }
            let generation = g.ownership.begin_handoff();
            let link = self.create_channel(app, &next.origin, &slot, next.clone(), generation);
            if let Some(old_cand) = g.candidate.replace(link.clone()) {
                old_cand.dispose();
            }
            (link, generation)
        };
        let mgr = Arc::clone(self);
        let app_c = app.clone();
        tauri::async_runtime::spawn(async move {
            if let Err(err) = link.wait_ready().await {
                let failed_active = {
                    let mut g = entry.lock().unwrap();
                    if g.disposed || !g.ownership.is_candidate(generation) { return; }
                    eprintln!("Desktop tray replacement failed: {err}");
                    g.ownership.cancel_handoff();
                    if let Some(candidate) = g.candidate.take() { candidate.dispose(); }
                    if g.channel.is_closed() { Some(g.ownership.active()) } else { None }
                };
                if let Some(active) = failed_active {
                    mgr.disconnect_owned(&app_c, &next.origin, &entry, Some(active));
                }
                return;
            }
            let (origin, poll_stop) = {
                let mut g = entry.lock().unwrap();
                if g.disposed || !g.ownership.promote(generation) {
                    link.dispose();
                    return;
                }
                let was_restarting = g.restarting;
                let prev = std::mem::replace(&mut g.channel, link.clone());
                g.candidate = None;
                g.target = next.clone();
                prev.dispose();
                g.poll_stop.store(true, Ordering::SeqCst);
                let next_poll = Arc::new(AtomicBool::new(false));
                g.poll_stop = next_poll.clone();
                if was_restarting {
                    finish_restart_locked(&app_c, &mut g, "succeeded");
                } else {
                    g.last_snapshot = None;
                    update_tooltip_locked(&g);
                }
                (next.origin.clone(), next_poll)
            };
            // A peer may close immediately after sending ready, before promotion.
            if link.is_closed() {
                mgr.disconnect_owned(&app_c, &origin, &entry, Some(generation));
                return;
            }
            if next.open_workspace {
                let _ = app_c.state::<WorkspaceManager>().open(&app_c, &origin, None);
            } else if let Err(err) = app_c.state::<WorkspaceManager>().refresh(&app_c, &origin) {
                report_error(&entry, &err);
            }
            mgr.refresh_snapshot(&app_c, &entry).await;
            mgr.spawn_poll_loop(app_c, entry, poll_stop);
        });
    }
}

fn dispose_locked(g: &mut TrayState) {
    g.disposed = true;
    g.ownership.cancel_handoff();
    g.poll_stop.store(true, Ordering::SeqCst);
    if let Some(stop) = g.stop_monitor.take() { stop.store(true, Ordering::SeqCst); }
    g.flash = None;
    if let Some(cand) = g.candidate.take() { cand.dispose(); }
    g.channel.dispose();
    let _ = g.tray.set_visible(false);
}
