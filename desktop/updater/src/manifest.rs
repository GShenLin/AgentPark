use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use ed25519_dalek::{Signature, Verifier, VerifyingKey};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

pub const PUBLIC_KEY_HEX: &str =
    "ec7bcae29c688e40acb8708da170dea9f9ab3e0afc7d11975963536770b14f9d";
pub const MAIN: &str = "AgentPark.exe";
pub const UPDATER: &str = "AgentParkUpdater.exe";

const ROOT_FILES: &[&str] = &[
    MAIN,
    UPDATER,
    "AgentParkRemote.exe",
    "IDENTITY.md",
    "SOUL.md",
];

const TREES: &[&str] = &[
    "desktop",
    "functions",
    "nodes",
    "plugins",
    "docs",
    "agent",
    "theme",
    "prompt",
    "instruction",
    "config",
    "deploy",
];

const RESERVED_NAMES: &[&str] = &[
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8",
    "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
];

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileEntry {
    pub sha256: String,
    pub size: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct LegacyRelease {
    pub version: i64,
    pub files: BTreeMap<String, FileEntry>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Release {
    pub format: i64,
    pub version: i64,
    pub notes: String,
    pub files: BTreeMap<String, FileEntry>,
    pub legacy: Vec<LegacyRelease>,
}

fn is_reserved_windows_name(part: &str) -> bool {
    let stem = part.split('.').next().unwrap_or(part).to_ascii_uppercase();
    RESERVED_NAMES.contains(&stem.as_str())
}

pub fn release_path(name: &str) -> Result<&str, String> {
    if name.is_empty() {
        return Err("Missing release path".to_string());
    }
    let parts: Vec<&str> = name.split('/').collect();
    for &part in &parts {
        if part.is_empty()
            || part == "."
            || part == ".."
            || part.ends_with(' ')
            || part.ends_with('.')
            || is_reserved_windows_name(part)
            || part
                .bytes()
                .any(|b| b < 0x20 || matches!(b, b'<' | b'>' | b':' | b'"' | b'\\' | b'|' | b'?' | b'*'))
        {
            return Err(format!("Invalid Windows release path: {name:?}"));
        }
    }
    let allowed = ROOT_FILES.contains(&name)
        || (parts.len() >= 2 && TREES.contains(&parts[0]))
        || name.starts_with(".agents/skills/");
    if !allowed {
        return Err(format!("Outside release ownership: {name}"));
    }
    Ok(name)
}

#[cfg(windows)]
fn is_reparse_point(path: &Path) -> bool {
    use std::os::windows::fs::MetadataExt;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
    match fs::symlink_metadata(path) {
        Ok(meta) => (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 || meta.file_type().is_symlink(),
        Err(_) => false,
    }
}

#[cfg(not(windows))]
fn is_reparse_point(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
}

pub fn safe_path(root: &Path, name: &str) -> Result<PathBuf, String> {
    let mut path = root.to_path_buf();
    for part in name.split('/') {
        path.push(part);
        if is_reparse_point(&path) {
            return Err(format!("Linked path in installation: {}", path.display()));
        }
    }
    Ok(path)
}

pub fn digest_file(path: &Path) -> Result<String, String> {
    let mut file = File::open(path).map_err(|e| format!("无法读取文件 {}: {e}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| format!("读取文件失败 {}: {e}", path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

/// Canonical JSON matching Python's `json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))`.
pub fn canonical_encode(value: &Value) -> Vec<u8> {
    serde_json::to_vec(value).expect("serde_json serialization failed")
}

pub fn atomic_json<T: Serialize>(path: &Path, value: &T) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("创建目录失败 {}: {e}", parent.display()))?;
    }
    let val = serde_json::to_value(value).map_err(|e| format!("JSON 序列化失败: {e}"))?;
    let bytes = canonical_encode(&val);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp_name = format!(
        ".{}.{}.{}.tmp",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("json"),
        std::process::id(),
        nanos
    );
    let tmp = path.with_file_name(tmp_name);
    {
        let mut f = File::create(&tmp).map_err(|e| format!("创建临时文件失败 {}: {e}", tmp.display()))?;
        f.write_all(&bytes).map_err(|e| format!("写入临时文件失败: {e}"))?;
        f.sync_all().map_err(|e| format!("刷盘失败: {e}"))?;
    }
    fs::rename(&tmp, path).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        format!("原子替换文件失败 {}: {e}", path.display())
    })
}

fn is_valid_sha256(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn validate_index(files: &BTreeMap<String, FileEntry>) -> Result<(), String> {
    let mut seen = HashSet::with_capacity(files.len());
    for (name, entry) in files {
        release_path(name)?;
        let folded = name.to_lowercase();
        if !seen.insert(folded) || !is_valid_sha256(&entry.sha256) {
            return Err(format!("Invalid release entry: {name}"));
        }
    }
    if !files.contains_key(MAIN) {
        return Err("Missing AgentPark.exe in release".to_string());
    }
    Ok(())
}

pub fn verified(envelope: &Value) -> Result<Release, String> {
    let key_bytes = hex::decode(PUBLIC_KEY_HEX).map_err(|_| "Invalid embedded public key".to_string())?;
    let key_arr: [u8; 32] = key_bytes
        .try_into()
        .map_err(|_| "Invalid embedded public key length".to_string())?;
    verified_with_key(envelope, &key_arr)
}

pub fn verified_with_key(envelope: &Value, pub_key_bytes: &[u8; 32]) -> Result<Release, String> {
    let release_val = envelope
        .get("release")
        .ok_or_else(|| "Unsupported Windows release manifest".to_string())?;
    let sig_b64 = envelope
        .get("signature")
        .and_then(Value::as_str)
        .ok_or_else(|| "Missing manifest signature".to_string())?;
    let sig_bytes = STANDARD
        .decode(sig_b64)
        .map_err(|_| "Invalid signature base64".to_string())?;
    let sig_arr: [u8; 64] = sig_bytes
        .try_into()
        .map_err(|_| "Invalid Ed25519 signature length".to_string())?;
    let signature = Signature::from_bytes(&sig_arr);

    let verifying_key =
        VerifyingKey::from_bytes(pub_key_bytes).map_err(|_| "Invalid Ed25519 public key".to_string())?;

    let encoded = canonical_encode(release_val);
    verifying_key
        .verify(&encoded, &signature)
        .map_err(|_| "发行清单签名验证失败".to_string())?;

    let release: Release = serde_json::from_value(release_val.clone())
        .map_err(|e| format!("Unsupported Windows release manifest: {e}"))?;
    if release.format != 1 {
        return Err("Unsupported Windows release manifest".to_string());
    }
    validate_index(&release.files)?;
    if !release.files.contains_key(UPDATER) {
        return Err("Release has no updater".to_string());
    }
    for base in &release.legacy {
        validate_index(&base.files)?;
        if base.version >= release.version {
            return Err("Invalid legacy build number".to_string());
        }
    }
    Ok(release)
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};
    use serde_json::json;

    #[test]
    fn release_path_rules_match_python() {
        assert!(release_path("AgentPark.exe").is_ok());
        assert!(release_path("AgentParkUpdater.exe").is_ok());
        assert!(release_path("desktop/tauri-host/bin/AgentParkDesktop.exe").is_ok());
        assert!(release_path(".agents/skills/demo/SKILL.md").is_ok());
        assert!(release_path("../evil.exe").is_err());
        assert!(release_path("CON.txt").is_err());
        assert!(release_path("random_root.txt").is_err());
        assert!(release_path("config/file ").is_err());
    }

    #[test]
    fn canonical_encode_and_ed25519_verify_roundtrip() {
        let signing = SigningKey::from_bytes(&[7u8; 32]);
        let verifying = signing.verifying_key();
        let sha = "a".repeat(64);
        let release = json!({
            "version": 2026122101i64,
            "notes": "中文更新说明 & test",
            "format": 1,
            "legacy": [],
            "files": {
                "AgentPark.exe": {"size": 123, "sha256": sha},
                "AgentParkUpdater.exe": {"size": 456, "sha256": sha},
            }
        });
        let encoded = canonical_encode(&release);
        let text = std::str::from_utf8(&encoded).unwrap();
        assert!(text.contains("\"notes\":\"中文更新说明 & test\""));
        assert!(text.starts_with("{\"files\":{"));

        let sig = signing.sign(&encoded);
        let env = json!({
            "release": release,
            "signature": STANDARD.encode(sig.to_bytes()),
        });
        let parsed = verified_with_key(&env, verifying.as_bytes()).unwrap();
        assert_eq!(parsed.version, 2026122101);

        let mut tampered = env.clone();
        tampered["release"]["notes"] = json!("tampered");
        assert!(verified_with_key(&tampered, verifying.as_bytes()).is_err());
    }
}
