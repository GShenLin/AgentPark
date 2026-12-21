use std::fs::File;
use std::io::{Read, Seek, SeekFrom};

use memchr::memchr_iter;
use pyo3::exceptions::PyIOError;
use pyo3::prelude::*;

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
