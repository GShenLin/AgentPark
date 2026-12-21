use crate::http_curl::request_json;
use crate::manifest::MAIN;
use crate::source::strip_verbatim_prefix;
use crate::win32_proc::{
    collect_descendants, pid_listens_on, process_exe_path, snapshot_parent_map, terminate_pid,
    wait_pids_exit,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs::{self, OpenOptions};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ListenerState {
    pub pid: u32,
    #[serde(default)]
    pub parent_pid: Option<u32>,
    pub host: String,
    pub port: u16,
    pub workspace_root: String,
    pub kind: String,
}

pub fn local_host(host: &str) -> String {
    if host == "0.0.0.0" || host.is_empty() {
        "127.0.0.1".to_string()
    } else if host == "::" {
        "[::1]".to_string()
    } else if host.contains(':') {
        format!("[{host}]")
    } else {
        host.to_string()
    }
}

pub fn api(state: &ListenerState, path: &str, method: &str) -> Result<Value, String> {
    let host = local_host(&state.host);
    let url = format!("http://{host}:{}{path}", state.port);
    let (status, json) = request_json(&url, method, 5, 2, false, 8 * 1024 * 1024)?;
    if status != 200 {
        return Err(format!("HTTP {status} for {path}"));
    }
    Ok(json)
}

fn percent_encode(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn normalize_path_cmp(path: &Path) -> String {
    let p = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    strip_verbatim_prefix(&p).to_string_lossy().to_lowercase()
}

pub fn running(root: &Path) -> Result<Option<ListenerState>, String> {
    let pidfile = root.join(".runtime").join("agentpark-server.pid");
    let raw = match fs::read(&pidfile) {
        Ok(b) => b,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("读取 PID 文件失败: {e}")),
    };
    let state: ListenerState =
        serde_json::from_slice(&raw).map_err(|e| format!("PID 文件格式无效: {e}"))?;
    let exe = match process_exe_path(state.pid) {
        Some(p) => p,
        None => return Ok(None),
    };
    if normalize_path_cmp(&exe) != normalize_path_cmp(&root.join(MAIN)) {
        return Ok(None);
    }
    if normalize_path_cmp(Path::new(&state.workspace_root)) != normalize_path_cmp(root)
        || state.kind != "fast_api_server"
    {
        return Err("PID record does not match selected installation".to_string());
    }
    if !pid_listens_on(state.pid, &state.host, state.port) {
        return Err("Server is starting or its listener changed".to_string());
    }
    let info = api(&state, "/api/system/status", "GET")?;
    let ok = info.get("ok").and_then(Value::as_bool).unwrap_or(false);
    let reported_pid = info.get("pid").and_then(Value::as_u64).unwrap_or(0) as u32;
    if !ok || reported_pid != state.pid {
        return Err("Listener identity changed".to_string());
    }
    Ok(Some(state))
}

pub fn graph_busy(state: &ListenerState) -> Result<bool, String> {
    let graphs = api(state, "/api/graphs", "GET")?;
    let list = graphs
        .get("graphs")
        .and_then(Value::as_array)
        .ok_or_else(|| "Invalid /api/graphs response".to_string())?;
    for g in list {
        let gid = g.get("id").and_then(Value::as_str).unwrap_or("");
        let enc = percent_encode(gid);
        let status = api(state, &format!("/api/graphs/{enc}/runner/status"), "GET")?;
        let running_cnt = status
            .get("running_node_count")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        let pending_cnt = status
            .get("ready_pending_count")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        if running_cnt > 0 || pending_cnt > 0 {
            return Ok(true);
        }
        let nodes = api(
            state,
            &format!("/api/nodes/instances/configs?view=board&graph_id={enc}"),
            "GET",
        )?;
        if let Some(arr) = nodes.get("nodes").and_then(Value::as_array) {
            for node in arr {
                let st = node.get("state").and_then(Value::as_str).unwrap_or("");
                let inflight = node
                    .get("inflight_sessions")
                    .and_then(Value::as_array)
                    .map(|a| !a.is_empty())
                    .unwrap_or(false);
                if st == "working" || inflight {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

pub fn stop(
    root: &Path,
    when_idle: bool,
    cancel: Option<&AtomicBool>,
) -> Result<Option<ListenerState>, String> {
    let mut state = running(root)?;
    while let Some(ref st) = state {
        if !when_idle || !graph_busy(st)? {
            break;
        }
        for _ in 0..10 {
            if let Some(flag) = cancel {
                if flag.load(Ordering::Relaxed) {
                    return Err("已取消等待，服务继续运行".to_string());
                }
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        state = running(root)?;
    }
    if let Some(flag) = cancel {
        if flag.load(Ordering::Relaxed) {
            return Err("已取消等待，服务继续运行".to_string());
        }
    }
    if let Some(ref st) = state {
        let mut waits = vec![st.pid];
        let parents = snapshot_parent_map();
        if let Some(&ppid) = parents.get(&st.pid) {
            if let Some(pexe) = process_exe_path(ppid) {
                if normalize_path_cmp(&pexe) == normalize_path_cmp(&root.join(MAIN)) {
                    waits.push(ppid);
                }
            }
        }
        let resp = api(st, "/api/system/exit", "POST")?;
        if !resp.get("ok").and_then(Value::as_bool).unwrap_or(false) {
            return Err("Server refused shutdown".to_string());
        }
        if !wait_pids_exit(&waits, Duration::from_secs(45)) {
            return Err("Waiting for AgentPark to exit".to_string());
        }
    }
    Ok(state)
}

pub fn launch(
    root: &Path,
    listener: Option<&ListenerState>,
    expected_version: Option<i64>,
) -> Result<ListenerState, String> {
    let logs = root.join(".agentpark-update").join("startup.log");
    if let Some(parent) = logs.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let log_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&logs)
        .map_err(|e| format!("无法打开启动日志: {e}"))?;
    let log_err = log_file
        .try_clone()
        .map_err(|e| format!("复制日志句柄失败: {e}"))?;

    let mut cmd = Command::new(root.join(MAIN));
    cmd.arg("--no-browser")
        .current_dir(root)
        .env("PYINSTALLER_RESET_ENVIRONMENT", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_err));
    if let Some(l) = listener {
        cmd.env("AGENTPARK_RESTART_LISTENER", "1")
            .env("AGENTPARK_SERVER_HOST", &l.host)
            .env("AGENTPARK_SERVER_PORT", l.port.to_string())
            .args(["--host", &l.host, "--port", &l.port.to_string()]);
    }
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动 AgentPark.exe 失败: {e}"))?;
    let child_pid = child.id();
    let deadline = Instant::now() + Duration::from_secs(120);

    let mut verify = || -> Result<ListenerState, String> {
        while Instant::now() < deadline {
            if child.try_wait().ok().flatten().is_some() {
                break;
            }
            if let Ok(Some(state)) = running(root) {
                if state.parent_pid == Some(child_pid) {
                    if let Some(l) = listener {
                        if state.host != l.host || state.port != l.port {
                            return Err("New service changed listener".to_string());
                        }
                    }
                    if let Some(exp) = expected_version {
                        let upd = api(&state, "/api/system/update", "GET")?;
                        if upd.get("version").and_then(Value::as_i64) != Some(exp) {
                            return Err("New server returned the wrong build".to_string());
                        }
                    }
                    return Ok(state);
                }
            }
            std::thread::sleep(Duration::from_millis(350));
        }
        Err(format!("AgentPark did not become ready. See {}", logs.display()))
    };

    match verify() {
        Ok(state) => Ok(state),
        Err(err) => {
            if child.try_wait().ok().flatten().is_none() {
                let desc = collect_descendants(child_pid);
                for &pid in desc.iter().rev() {
                    terminate_pid(pid);
                }
                let _ = child.kill();
                let _ = wait_pids_exit(&[child_pid], Duration::from_secs(15));
                let _ = wait_pids_exit(&desc, Duration::from_secs(10));
            }
            Err(err)
        }
    }
}
