use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use url::Url;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct NodeTarget {
    pub origin: String,
    pub graph_id: String,
    pub node_id: String,
    pub receipt: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub request_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct TrayTarget {
    pub origin: String,
    pub token: String,
    pub open_workspace: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnnotationTarget {
    pub identity: String,
    pub owner_pid: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PeerBoardTarget {
    pub origin: String,
    pub peer_id: String,
    pub receipt: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LaunchTarget {
    PeerBoard(PeerBoardTarget),
    Tray(TrayTarget),
    Node(NodeTarget),
    Annotation(AnnotationTarget),
}

pub fn workspace_root() -> PathBuf {
    if let Ok(explicit) = std::env::var("AGENTPARK_WORKSPACE_ROOT") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        // Installed layout: <root>/desktop/tauri-host/bin/AgentParkDesktop.exe
        // Dev cargo target: <root>/desktop/tauri-host/target/(release|debug)/AgentParkDesktop.exe
        for ancestor in exe.ancestors() {
            if ancestor.join("desktop").is_dir() && ancestor.join("src").is_dir() {
                return ancestor.to_path_buf();
            }
            if ancestor.join("desktop").is_dir() && ancestor.join("AgentPark.exe").is_file() {
                return ancestor.to_path_buf();
            }
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

pub fn is_hex(value: &str, expected_len: usize) -> bool {
    value.len() == expected_len && value.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn read_arg<'a>(argv: &'a [String], key: &str) -> Option<&'a str> {
    let prefix = format!("--{key}=");
    argv.iter()
        .find_map(|item| item.strip_prefix(prefix.as_str()))
}

pub fn parse_origin(raw: Option<&str>) -> Result<String, String> {
    let raw = raw.ok_or_else(|| "Node windows require a loopback AgentPark origin.".to_string())?;
    let parsed = Url::parse(raw)
        .map_err(|_| "Node windows require a loopback AgentPark origin.".to_string())?;
    if parsed.scheme() != "http"
        || parsed.host_str() != Some("127.0.0.1")
        || parsed.port().is_none()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.path() != "/"
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return Err("Node windows require a loopback AgentPark origin.".to_string());
    }
    Ok(parsed.origin().ascii_serialization())
}

pub fn parse_launch(argv: &[String]) -> Result<LaunchTarget, String> {
    if let Some(peer_id) = read_arg(argv, "peer-board") {
        let receipt = read_arg(argv, "receipt").unwrap_or("");
        if !is_hex(peer_id, 64) || !is_hex(receipt, 32) {
            return Err("Invalid peer Board window target.".to_string());
        }
        return Ok(LaunchTarget::PeerBoard(PeerBoardTarget {
            origin: parse_origin(read_arg(argv, "origin"))?,
            peer_id: peer_id.to_string(),
            receipt: receipt.to_string(),
        }));
    }
    if let Some(identity) = read_arg(argv, "annotation-id") {
        if !is_hex(identity, 32) {
            return Err("Invalid annotation mailbox identity.".to_string());
        }
        let owner_pid = read_arg(argv, "owner-pid")
            .and_then(|v| v.parse::<u32>().ok())
            .filter(|&pid| pid > 0)
            .ok_or_else(|| "Missing annotation owner process.".to_string())?;
        return Ok(LaunchTarget::Annotation(AnnotationTarget {
            identity: identity.to_string(),
            owner_pid,
        }));
    }

    if argv.iter().any(|arg| arg == "--tray") {
        let token = read_arg(argv, "token").unwrap_or("");
        if !is_hex(token, 64) {
            return Err("Invalid tray capability.".to_string());
        }
        let origin = parse_origin(read_arg(argv, "origin"))?;
        let open_workspace = argv.iter().any(|arg| arg == "--open-workspace");
        return Ok(LaunchTarget::Tray(TrayTarget {
            origin,
            token: token.to_string(),
            open_workspace,
        }));
    }

    let origin = parse_origin(read_arg(argv, "origin"))?;
    let graph_id = read_arg(argv, "graph").unwrap_or("").to_string();
    let node_id = read_arg(argv, "node").unwrap_or("").to_string();
    let receipt = read_arg(argv, "receipt").unwrap_or("").to_string();
    let request_id = read_arg(argv, "interaction").map(|s| s.to_string());
    let session_id = read_arg(argv, "session").map(|s| s.to_string());

    if graph_id.is_empty() || (node_id.is_empty() && request_id.is_none()) || !is_hex(&receipt, 32) {
        return Err("Invalid node window target.".to_string());
    }
    if let Some(req) = &request_id {
        if !is_hex(req, 32) {
            return Err("Invalid interaction window target.".to_string());
        }
    }
    if let Some(sess) = &session_id {
        if request_id.is_some() || (sess != "default" && !is_hex(sess, 32)) {
            return Err("Invalid node session target.".to_string());
        }
    }

    Ok(LaunchTarget::Node(NodeTarget {
        origin,
        graph_id,
        node_id,
        receipt,
        request_id,
        session_id,
    }))
}

pub fn window_key(target: &NodeTarget) -> String {
    if let Some(req) = &target.request_id {
        serde_json::to_string(&(&target.origin, "interaction", req)).unwrap_or_default()
    } else {
        serde_json::to_string(&(&target.origin, "node", &target.graph_id, &target.node_id))
            .unwrap_or_default()
    }
}

pub fn stable_label(prefix: &str, key: &str) -> String {
    // FNV-1a 64-bit hash produces clean Tauri window labels (alphanumeric + '-').
    let mut hash: u64 = 0xcbf29ce484222325;
    for byte in key.as_bytes() {
        hash ^= *byte as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{prefix}-{hash:016x}")
}

pub fn receipt_path(root: &Path, id: &str) -> Result<PathBuf, String> {
    if !is_hex(id, 32) {
        return Err("Invalid receipt ID.".to_string());
    }
    Ok(root.join(".runtime").join("node-windows").join(format!("{id}.json")))
}

pub fn write_receipt(root: &Path, id: &str, ok: bool, error: Option<&str>) -> Result<(), String> {
    let dest = receipt_path(root, id)?;
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let payload = if ok {
        serde_json::json!({ "ok": true })
    } else {
        serde_json::json!({ "ok": false, "error": error.unwrap_or("Unknown error") })
    };
    let tmp = dest.with_extension("json.tmp");
    fs::write(&tmp, payload.to_string()).map_err(|e| e.to_string())?;
    fs::rename(&tmp, &dest).map_err(|e| e.to_string())?;
    Ok(())
}

pub fn is_same_origin(url_str: &str, expected_origin: &str) -> bool {
    Url::parse(url_str)
        .map(|u| u.origin().ascii_serialization() == expected_origin)
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn peer_board_requires_a_loopback_listener_peer_and_receipt() {
        let mut args = [
            "--origin=http://127.0.0.1:8766".into(),
            format!("--peer-board={}", "a".repeat(64)),
            format!("--receipt={}", "b".repeat(32)),
        ];
        assert!(matches!(parse_launch(&args), Ok(LaunchTarget::PeerBoard(_))));
        assert!(parse_launch(&args[..2]).is_err());
        args[0] = "--origin=http://192.0.2.5:8766".into();
        assert!(parse_launch(&args).is_err());
        args[0] = "--origin=http://127.0.0.1:8766".into();
        args[1] = "--peer-board=../".into();
        assert!(parse_launch(&args).is_err());
    }

    #[test]
    fn test_parse_tray_node_and_annotation_launches() {
        let token = "a".repeat(64);
        let receipt = "b".repeat(32);
        let tray = parse_launch(&[
            "--tray".into(),
            "--origin=http://127.0.0.1:8788".into(),
            format!("--token={token}"),
            "--open-workspace".into(),
        ])
        .unwrap();
        assert_eq!(
            tray,
            LaunchTarget::Tray(TrayTarget {
                origin: "http://127.0.0.1:8788".into(),
                token,
                open_workspace: true,
            })
        );

        let node = parse_launch(&[
            "--origin=http://127.0.0.1:8788".into(),
            "--graph=default".into(),
            "--node=Agent A".into(),
            format!("--receipt={receipt}"),
            "--session=default".into(),
        ])
        .unwrap();
        assert!(matches!(node, LaunchTarget::Node(_)));

        let ann = parse_launch(&[
            format!("--annotation-id={receipt}"),
            "--owner-pid=12345".into(),
        ])
        .unwrap();
        assert_eq!(
            ann,
            LaunchTarget::Annotation(AnnotationTarget {
                identity: receipt,
                owner_pid: 12345,
            })
        );

        assert!(parse_launch(&["--origin=https://evil.example".into()]).is_err());
    }
}

