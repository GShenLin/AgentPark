use crate::http_curl::{download_to_file, request_json};
use crate::manifest::{digest_file, verified, FileEntry, Release};
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};

pub struct ReleaseSource {
    pub location: String,
    pub remote: bool,
}

impl ReleaseSource {
    pub fn new(location: &str) -> Result<Self, String> {
        let remote = location.starts_with("https://");
        if location.contains("://") && !remote {
            return Err("Online releases require HTTPS".to_string());
        }
        if remote {
            let rest = &location["https://".len()..];
            let host_end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
            let host = &rest[..host_end];
            if host.is_empty() || location.contains('#') {
                return Err("Invalid HTTPS release URL".to_string());
            }
            Ok(Self {
                location: location.to_string(),
                remote: true,
            })
        } else {
            let resolved = fs::canonicalize(location)
                .map_err(|e| format!("找不到本地发行清单 {location}: {e}"))?;
            let clean = strip_verbatim_prefix(&resolved);
            Ok(Self {
                location: clean.to_string_lossy().into_owned(),
                remote: false,
            })
        }
    }

    pub fn load(&self) -> Result<(Value, Release), String> {
        let envelope = if self.remote {
            let (status, json) =
                request_json(&self.location, "GET", 60, 15, true, 16 * 1024 * 1024)?;
            if status != 200 {
                return Err(format!("Release manifest HTTP {status}"));
            }
            json
        } else {
            let bytes = fs::read(&self.location)
                .map_err(|e| format!("读取发行清单失败 {}: {e}", self.location))?;
            serde_json::from_slice(&bytes).map_err(|e| format!("发行清单 JSON 无效: {e}"))?
        };
        let release = verified(&envelope)?;
        Ok((envelope, release))
    }

    pub fn download(&self, entry: &FileEntry, directory: &Path) -> Result<(), String> {
        let name = &entry.sha256;
        let target = directory.join(name);
        if target.is_file() {
            if let Ok(existing) = digest_file(&target) {
                if existing == *name {
                    return Ok(());
                }
            }
        }
        let tmp = directory.join(format!("{name}.part"));
        if self.remote {
            let base = match self.location.rfind('/') {
                Some(i) => &self.location[..=i],
                None => &self.location,
            };
            let url = format!("{base}objects/{name}");
            let status = download_to_file(&url, &tmp, 1800, entry.size)?;
            if status != 200 {
                let _ = fs::remove_file(&tmp);
                return Err(format!("File download HTTP {status}: {name}"));
            }
        } else {
            let parent = Path::new(&self.location)
                .parent()
                .ok_or_else(|| "无效的本地发行清单路径".to_string())?;
            let src = parent.join("objects").join(name);
            fs::copy(&src, &tmp)
                .map_err(|e| format!("复制离线更新对象失败 {}: {e}", src.display()))?;
        }
        let meta = fs::metadata(&tmp).map_err(|e| format!("无法读取已下载文件: {e}"))?;
        if meta.len() != entry.size || digest_file(&tmp)? != *name {
            let _ = fs::remove_file(&tmp);
            return Err(format!("Downloaded file failed SHA-256 verification: {name}"));
        }
        fs::rename(&tmp, &target).map_err(|e| format!("移动缓存对象失败: {e}"))?;
        Ok(())
    }
}

pub fn strip_verbatim_prefix(path: &Path) -> PathBuf {
    let s = path.to_string_lossy();
    if let Some(stripped) = s.strip_prefix(r"\\?\") {
        PathBuf::from(stripped)
    } else {
        path.to_path_buf()
    }
}
