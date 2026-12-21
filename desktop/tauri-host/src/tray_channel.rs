use crate::contract::{is_hex, TrayTarget};
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{mpsc, oneshot, watch, Mutex};
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::Message;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TrayNodeSnapshot {
    pub graph_id: String,
    pub node_id: String,
    pub name: String,
    pub note: String,
    pub state: String,
    pub saved_at_ns: Option<i64>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct TraySnapshot {
    pub recent: Vec<TrayNodeSnapshot>,
    pub working: Vec<TrayNodeSnapshot>,
}

pub fn validate_snapshot(snapshot: TraySnapshot) -> Result<TraySnapshot, String> {
    for node in snapshot.recent.iter().chain(snapshot.working.iter()) {
        if node.graph_id.is_empty() || node.node_id.is_empty() || node.name.is_empty() {
            return Err("Invalid tray node.".to_string());
        }
        if !matches!(node.state.as_str(), "idle" | "working" | "stop") {
            return Err("Invalid tray node.".to_string());
        }
        if let Some(ts) = node.saved_at_ns {
            if ts <= 0 {
                return Err("Invalid tray node.".to_string());
            }
        }
    }
    Ok(snapshot)
}

struct OutboundRequest {
    payload: String,
    id: String,
    reply: oneshot::Sender<Result<Value, String>>,
}

#[derive(Clone)]
pub struct TrayChannel {
    seq: Arc<AtomicU64>,
    connected: Arc<AtomicBool>,
    closed: Arc<AtomicBool>,
    outbound: mpsc::UnboundedSender<OutboundRequest>,
    ready_rx: watch::Receiver<Option<Result<(), String>>>,
    shutdown: mpsc::UnboundedSender<()>,
}

impl TrayChannel {
    pub fn spawn(
        target: TrayTarget,
        on_disconnect: Arc<dyn Fn() + Send + Sync>,
        on_state: Arc<dyn Fn(bool) + Send + Sync>,
    ) -> Self {
        let seq = Arc::new(AtomicU64::new(0));
        let connected = Arc::new(AtomicBool::new(false));
        let closed = Arc::new(AtomicBool::new(false));
        let (outbound, mut outbound_rx) = mpsc::unbounded_channel::<OutboundRequest>();
        let (ready_tx, ready_rx) = watch::channel::<Option<Result<(), String>>>(None);
        let (shutdown, mut shutdown_rx) = mpsc::unbounded_channel::<()>();

        let connected_task = connected.clone();
        let closed_task = closed.clone();

        tauri::async_runtime::spawn(async move {
            let mut delay_ms: u64 = 500;
            let ws_url = format!("{}/api/desktop/tray", target.origin.replace("http:", "ws:"));
            let pending: Arc<Mutex<HashMap<String, oneshot::Sender<Result<Value, String>>>>> =
                Arc::new(Mutex::new(HashMap::new()));

            loop {
                if closed_task.load(Ordering::SeqCst) {
                    break;
                }

                let mut req = match ws_url.as_str().into_client_request() {
                    Ok(r) => r,
                    Err(e) => {
                        eprintln!("Desktop tray invalid URL: {e}");
                        break;
                    }
                };
                if let Ok(origin_val) = target.origin.parse() {
                    req.headers_mut().insert("Origin", origin_val);
                }

                let connect_res = tokio::time::timeout(Duration::from_secs(10), connect_async(req)).await;
                let ws_stream = match connect_res {
                    Ok(Ok((stream, _))) => stream,
                    Ok(Err(err)) => {
                        eprintln!("Desktop tray retry in {delay_ms}ms: {err}");
                        connected_task.store(false, Ordering::SeqCst);
                        on_state(false);
                        tokio::select! {
                            _ = shutdown_rx.recv() => break,
                            _ = tokio::time::sleep(Duration::from_millis(delay_ms)) => {}
                        }
                        delay_ms = (delay_ms * 2).min(5000);
                        continue;
                    }
                    Err(_) => {
                        eprintln!("Desktop tray retry in {delay_ms}ms: connection timed out");
                        connected_task.store(false, Ordering::SeqCst);
                        on_state(false);
                        tokio::select! {
                            _ = shutdown_rx.recv() => break,
                            _ = tokio::time::sleep(Duration::from_millis(delay_ms)) => {}
                        }
                        delay_ms = (delay_ms * 2).min(5000);
                        continue;
                    }
                };

                let (mut sink, mut stream) = ws_stream.split();
                let auth = serde_json::json!({ "token": target.token }).to_string();
                if sink.send(Message::Text(auth.into())).await.is_err() {
                    connected_task.store(false, Ordering::SeqCst);
                    on_state(false);
                    tokio::time::sleep(Duration::from_millis(delay_ms)).await;
                    delay_ms = (delay_ms * 2).min(5000);
                    continue;
                }

                let mut authenticated = false;
                let mut fatal_close = false;

                loop {
                    tokio::select! {
                        _ = shutdown_rx.recv() => {
                            let _ = sink.close().await;
                            closed_task.store(true, Ordering::SeqCst);
                            fatal_close = true;
                            break;
                        }
                        maybe_req = outbound_rx.recv(), if authenticated => {
                            match maybe_req {
                                Some(out) => {
                                    pending.lock().await.insert(out.id.clone(), out.reply);
                                    if let Err(e) = sink.send(Message::Text(out.payload.into())).await {
                                        if let Some(tx) = pending.lock().await.remove(&out.id) {
                                            let _ = tx.send(Err(format!("Tray send failed: {e}")));
                                        }
                                        break;
                                    }
                                }
                                None => {
                                    fatal_close = true;
                                    break;
                                }
                            }
                        }
                        msg = stream.next() => {
                            match msg {
                                Some(Ok(Message::Text(text))) => {
                                    let parsed: Result<Value, _> = serde_json::from_str(&text);
                                    let Ok(val) = parsed else { break; };
                                    if !authenticated {
                                        if val.get("ready") == Some(&Value::Bool(true))
                                            && val.as_object().map(|m| m.len()) == Some(1)
                                        {
                                            authenticated = true;
                                            delay_ms = 500;
                                            connected_task.store(true, Ordering::SeqCst);
                                            let _ = ready_tx.send(Some(Ok(())));
                                            on_state(true);
                                            continue;
                                        } else {
                                            break;
                                        }
                                    }
                                    let id = val.get("id").and_then(|v| v.as_str()).map(|s| s.to_string());
                                    let ok = val.get("ok").and_then(|v| v.as_bool());
                                    let (Some(id), Some(ok)) = (id, ok) else { break; };
                                    if let Some(tx) = pending.lock().await.remove(&id) {
                                        if ok {
                                            let _ = tx.send(Ok(val.get("result").cloned().unwrap_or(Value::Null)));
                                        } else {
                                            let err = val.get("error").and_then(|v| v.as_str())
                                                .unwrap_or("Invalid tray error response.")
                                                .to_string();
                                            let _ = tx.send(Err(err));
                                        }
                                    }
                                }
                                Some(Ok(Message::Ping(data))) => {
                                    let _ = sink.send(Message::Pong(data)).await;
                                }
                                Some(Ok(Message::Close(frame))) => {
                                    let code = frame.as_ref().map(|f| u16::from(f.code)).unwrap_or(1006);
                                    if matches!(code, 1000 | 1001 | 1008 | 1012) {
                                        if code == 1008 {
                                            eprintln!("Desktop tray authentication rejected (1008)");
                                        }
                                        fatal_close = true;
                                    }
                                    break;
                                }
                                Some(Ok(_)) => {}
                                Some(Err(err)) => {
                                    eprintln!("Desktop tray socket error: {err}");
                                    break;
                                }
                                None => break,
                            }
                        }
                    }
                }

                connected_task.store(false, Ordering::SeqCst);
                let mut guard = pending.lock().await;
                for (_, tx) in guard.drain() {
                    let _ = tx.send(Err("AgentPark service disconnected.".to_string()));
                }
                drop(guard);

                if fatal_close || closed_task.load(Ordering::SeqCst) {
                    let was_closed = closed_task.swap(true, Ordering::SeqCst);
                    let _ = ready_tx.send(Some(Err("AgentPark service disconnected.".to_string())));
                    if !was_closed {
                        on_disconnect();
                    }
                    break;
                }

                on_state(false);
                tokio::select! {
                    _ = shutdown_rx.recv() => break,
                    _ = tokio::time::sleep(Duration::from_millis(delay_ms)) => {}
                }
                delay_ms = (delay_ms * 2).min(5000);
            }
        });

        Self {
            seq,
            connected,
            closed,
            outbound,
            ready_rx,
            shutdown,
        }
    }

    pub fn is_connected(&self) -> bool {
        self.connected.load(Ordering::SeqCst)
    }

    pub fn is_closed(&self) -> bool {
        self.closed.load(Ordering::SeqCst)
    }

    pub async fn wait_ready(&self) -> Result<(), String> {
        let mut rx = self.ready_rx.clone();
        loop {
            if let Some(res) = rx.borrow().clone() {
                return res;
            }
            rx.changed()
                .await
                .map_err(|_| "Tray closed before ready.".to_string())?;
        }
    }

    pub async fn request(&self, action: &str, extra: Value) -> Result<Value, String> {
        if !self.is_connected() {
            return Err("AgentPark service disconnected.".to_string());
        }
        let id = (self.seq.fetch_add(1, Ordering::SeqCst) + 1).to_string();
        let mut obj = serde_json::Map::new();
        obj.insert("id".to_string(), Value::String(id.clone()));
        obj.insert("action".to_string(), Value::String(action.to_string()));
        if let Value::Object(map) = extra {
            for (k, v) in map {
                obj.insert(k, v);
            }
        }
        let payload = Value::Object(obj).to_string();
        let (tx, rx) = oneshot::channel();
        self.outbound
            .send(OutboundRequest {
                payload,
                id,
                reply: tx,
            })
            .map_err(|_| "AgentPark tray channel closed.".to_string())?;
        match tokio::time::timeout(Duration::from_secs(40), rx).await {
            Ok(Ok(res)) => res,
            Ok(Err(_)) => Err("AgentPark service disconnected.".to_string()),
            Err(_) => Err(format!("AgentPark tray command timed out: {action}")),
        }
    }

    pub fn dispose(&self) {
        self.closed.store(true, Ordering::SeqCst);
        let _ = self.shutdown.send(());
    }
}

pub fn monitor_restart_failure(
    root: PathBuf,
    request_id: String,
    on_fail: Arc<dyn Fn(String) + Send + Sync>,
) -> Option<Arc<AtomicBool>> {
    if !is_hex(&request_id, 32) {
        return None;
    }
    let stop = Arc::new(AtomicBool::new(false));
    let stop_task = stop.clone();
    let marker = root.join(".runtime").join(format!("restart-failed-{request_id}"));
    tauri::async_runtime::spawn(async move {
        loop {
            if stop_task.load(Ordering::SeqCst) {
                break;
            }
            match tokio::fs::read_to_string(&marker).await {
                Ok(pid) => {
                    if !stop_task.load(Ordering::SeqCst) {
                        let pid = pid.trim();
                        let log = if !pid.is_empty() && pid.chars().all(|c| c.is_ascii_digit()) {
                            format!(".runtime/restart-worker-{pid}.log")
                        } else {
                            ".runtime".to_string()
                        };
                        on_fail(format!("重启失败，请查看 {log}"));
                    }
                    break;
                }
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                    tokio::time::sleep(Duration::from_millis(750)).await;
                }
                Err(e) => {
                    if !stop_task.load(Ordering::SeqCst) {
                        on_fail(e.to_string());
                    }
                    break;
                }
            }
        }
    });
    Some(stop)
}
