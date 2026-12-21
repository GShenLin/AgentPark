use serde_json::Value;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

fn curl_binary() -> PathBuf {
    #[cfg(windows)]
    {
        if let Ok(sysroot) = env::var("SystemRoot") {
            let p = PathBuf::from(sysroot).join("System32").join("curl.exe");
            if p.is_file() {
                return p;
            }
        }
    }
    PathBuf::from("curl.exe")
}

fn base_curl(timeout_sec: u64, connect_timeout_sec: u64, trust_env: bool) -> Command {
    let mut cmd = Command::new(curl_binary());
    cmd.args([
        "--silent",
        "--show-error",
        "--connect-timeout",
        &connect_timeout_sec.to_string(),
        "--max-time",
        &timeout_sec.to_string(),
    ]);
    if !trust_env {
        cmd.args(["--noproxy", "*"]);
    }
    if let Ok(ca) = env::var("AGENTPARK_UPDATER_CA_FILE") {
        if !ca.trim().is_empty() {
            cmd.args(["--cacert", ca.trim(), "--ssl-no-revoke"]);
        }
    }
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.stdin(Stdio::null());
    cmd
}

pub fn request_json(
    url: &str,
    method: &str,
    timeout_sec: u64,
    connect_timeout_sec: u64,
    trust_env: bool,
    max_bytes: usize,
) -> Result<(u16, Value), String> {
    let mut cmd = base_curl(timeout_sec, connect_timeout_sec, trust_env);
    cmd.args(["-X", method, "--max-filesize", &max_bytes.to_string()]);
    let marker = "\n__AP_STATUS__:";
    cmd.args(["-w", &format!("{marker}%{{http_code}}"), url]);
    let output = cmd.output().map_err(|e| format!("无法调用 curl.exe: {e}"))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        return Err(if stderr.is_empty() {
            format!("HTTP 请求失败: {url}")
        } else {
            stderr
        });
    }
    let raw = output.stdout;
    let marker_bytes = marker.as_bytes();
    let idx = raw
        .windows(marker_bytes.len())
        .rposition(|w| w == marker_bytes)
        .ok_or_else(|| "无法解析 HTTP 状态码".to_string())?;
    let body = &raw[..idx];
    if body.len() > max_bytes {
        return Err(format!("响应体超过最大限制 ({max_bytes} bytes)"));
    }
    let code_str = std::str::from_utf8(&raw[idx + marker_bytes.len()..])
        .unwrap_or("")
        .trim();
    let status: u16 = code_str
        .parse()
        .map_err(|_| format!("无效 HTTP 状态码: {code_str}"))?;
    if status != 200 {
        return Ok((status, Value::Null));
    }
    let json: Value =
        serde_json::from_slice(body).map_err(|e| format!("响应 JSON 解析失败: {e}"))?;
    Ok((status, json))
}

pub fn download_to_file(
    url: &str,
    dest: &Path,
    timeout_sec: u64,
    max_bytes: u64,
) -> Result<u16, String> {
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("创建缓存目录失败: {e}"))?;
    }
    let mut cmd = base_curl(timeout_sec, 15, true);
    cmd.args([
        "--max-filesize",
        &max_bytes.to_string(),
        "-o",
        &dest.to_string_lossy(),
        "-w",
        "%{http_code}",
        url,
    ]);
    let output = cmd.output().map_err(|e| format!("无法调用 curl.exe: {e}"))?;
    if !output.status.success() {
        let _ = fs::remove_file(dest);
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        return Err(if stderr.is_empty() {
            format!("文件下载失败: {url}")
        } else {
            stderr
        });
    }
    let code_str = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let status: u16 = code_str
        .parse()
        .map_err(|_| format!("无效 HTTP 状态码: {code_str}"))?;
    Ok(status)
}
