use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::Path;

use memchr::memchr_iter;
use pyo3::exceptions::PyIOError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

pub const FINGERPRINT_LEN: usize = 64;

pub fn read_range_with_prefix_check(
    path: &str,
    target_size: u64,
    prev_size: u64,
    expected_head: &[u8],
    expected_tail: &[u8],
) -> std::io::Result<(bool, u64, Vec<u8>, Vec<u8>, Vec<u8>)> {
    let mut file = File::open(path)?;
    let actual_len = file.metadata()?.len();
    let effective_len = if target_size > 0 {
        target_size.min(actual_len)
    } else {
        actual_len
    };
    if effective_len == 0 {
        return Ok((false, 0, Vec::new(), Vec::new(), Vec::new()));
    }

    let can_try_incremental = prev_size > 0
        && effective_len > prev_size
        && !expected_head.is_empty()
        && !expected_tail.is_empty()
        && expected_tail.ends_with(b"\n");

    if can_try_incremental {
        let mut actual_head = vec![0u8; expected_head.len()];
        file.seek(SeekFrom::Start(0))?;
        if file.read_exact(&mut actual_head).is_ok() && actual_head == expected_head {
            let tail_start = prev_size.saturating_sub(expected_tail.len() as u64);
            let mut actual_tail = vec![0u8; expected_tail.len()];
            file.seek(SeekFrom::Start(tail_start))?;
            if file.read_exact(&mut actual_tail).is_ok() && actual_tail == expected_tail {
                let delta_len = (effective_len - prev_size) as usize;
                let mut buf = Vec::with_capacity(delta_len);
                file.seek(SeekFrom::Start(prev_size))?;
                file.take(delta_len as u64).read_to_end(&mut buf)?;
                let new_tail = compute_new_tail(expected_tail, &buf);
                return Ok((true, effective_len, expected_head.to_vec(), new_tail, buf));
            }
        }
    }

    let mut buf = Vec::with_capacity(effective_len as usize);
    file.seek(SeekFrom::Start(0))?;
    file.take(effective_len).read_to_end(&mut buf)?;
    let head = buf[..buf.len().min(FINGERPRINT_LEN)].to_vec();
    let tail_start = buf.len().saturating_sub(FINGERPRINT_LEN);
    let tail = buf[tail_start..].to_vec();
    Ok((false, effective_len, head, tail, buf))
}

fn compute_new_tail(prev_tail: &[u8], delta: &[u8]) -> Vec<u8> {
    if delta.len() >= FINGERPRINT_LEN {
        return delta[delta.len() - FINGERPRINT_LEN..].to_vec();
    }
    let keep = (FINGERPRINT_LEN - delta.len()).min(prev_tail.len());
    let mut out = Vec::with_capacity(keep + delta.len());
    out.extend_from_slice(&prev_tail[prev_tail.len() - keep..]);
    out.extend_from_slice(delta);
    out
}

pub fn split_line_spans(buf: &[u8]) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    let mut start = 0usize;
    for nl in memchr_iter(b'\n', buf) {
        spans.push((start, nl + 1));
        start = nl + 1;
    }
    if start < buf.len() {
        spans.push((start, buf.len()));
    }
    spans
}

pub fn format_json_err(line_number: usize, err: serde_json::Error) -> String {
    let msg = err.to_string();
    if msg.contains("expected a JSON object") {
        format!("JSONL record at line {line_number} must be an object")
    } else {
        format!("invalid JSONL record at line {line_number}: {msg}")
    }
}

/// Returns up to `limit` non-empty trimmed lines from the end of `path`, ordered newest-first.
#[pyfunction]
pub fn read_jsonl_tail_lines(py: Python<'_>, path: &str, limit: usize) -> PyResult<Vec<String>> {
    if limit == 0 {
        return Ok(Vec::new());
    }
    let path_owned = path.to_string();
    let result = py.allow_threads(move || -> std::io::Result<Vec<String>> {
        let mut file = File::open(&path_owned)?;
        let mut pos = file.metadata()?.len();
        let chunk_size: u64 = 64 * 1024;
        let mut remainder: Vec<u8> = Vec::new();
        let mut reversed_lines: Vec<String> = Vec::with_capacity(limit);

        while pos > 0 && reversed_lines.len() < limit {
            let read_len = chunk_size.min(pos);
            pos -= read_len;
            file.seek(SeekFrom::Start(pos))?;
            let mut chunk = vec![0u8; read_len as usize];
            file.read_exact(&mut chunk)?;
            chunk.extend_from_slice(&remainder);

            let mut cut_end = chunk.len();
            let mut first_nl = None;
            for nl in memchr_iter(b'\n', &chunk).rev() {
                let line = &chunk[nl + 1..cut_end];
                if let Ok(s) = std::str::from_utf8(line) {
                    let trimmed = s.trim();
                    if !trimmed.is_empty() {
                        reversed_lines.push(trimmed.to_string());
                        if reversed_lines.len() >= limit {
                            break;
                        }
                    }
                }
                cut_end = nl;
                first_nl = Some(nl);
            }
            remainder = match first_nl {
                Some(_) => chunk[..cut_end].to_vec(),
                None => chunk,
            };
        }

        if reversed_lines.len() < limit && !remainder.is_empty() {
            if let Ok(s) = std::str::from_utf8(&remainder) {
                let trimmed = s.trim();
                if !trimmed.is_empty() {
                    reversed_lines.push(trimmed.to_string());
                }
            }
        }
        Ok(reversed_lines)
    });

    result.map_err(|e| PyIOError::new_err(e.to_string()))
}

fn rotate_file_backups(path: &str, backup_count: usize) -> std::io::Result<()> {
    if backup_count == 0 {
        let _ = std::fs::remove_file(path);
        return Ok(());
    }
    let oldest = format!("{path}.{backup_count}");
    if Path::new(&oldest).exists() {
        let _ = std::fs::remove_file(&oldest);
    }
    for idx in (1..backup_count).rev() {
        let src = format!("{path}.{idx}");
        let dst = format!("{path}.{}", idx + 1);
        if Path::new(&src).exists() {
            let _ = std::fs::remove_file(&dst);
            std::fs::rename(&src, &dst)?;
        }
    }
    let first = format!("{path}.1");
    if Path::new(path).exists() {
        let _ = std::fs::remove_file(&first);
        std::fs::rename(path, &first)?;
    }
    Ok(())
}

/// Appends a pre-serialized UTF-8 JSONL batch, rotating `path -> path.1..path.<backup_count>`
/// when `current_size > 0 && current_size + payload.len() > max_bytes`.
#[pyfunction]
#[pyo3(signature = (path, payload, max_bytes=20971520, backup_count=3))]
pub fn append_jsonl_batch_rotating(
    py: Python<'_>,
    path: &str,
    payload: &Bound<'_, PyBytes>,
    max_bytes: u64,
    backup_count: usize,
) -> PyResult<bool> {
    let data = payload.as_bytes().to_vec();
    if data.is_empty() {
        return Ok(false);
    }
    let path_owned = path.to_string();
    let result = py.allow_threads(move || -> std::io::Result<bool> {
        if let Some(parent) = Path::new(&path_owned).parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }
        let mut rotated = false;
        if max_bytes > 0 {
            if let Ok(meta) = std::fs::metadata(&path_owned) {
                let current_len = meta.len();
                if current_len > 0 && current_len.saturating_add(data.len() as u64) > max_bytes {
                    rotate_file_backups(&path_owned, backup_count)?;
                    rotated = true;
                }
            }
        }
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&path_owned)?;
        file.write_all(&data)?;
        Ok(rotated)
    });
    result.map_err(|e| PyIOError::new_err(e.to_string()))
}
