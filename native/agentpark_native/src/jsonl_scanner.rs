use std::collections::HashSet;

use memchr::memmem::Finder;
use pyo3::exceptions::{PyIOError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use sha2::{Digest, Sha256};

use crate::jsonl_range::{format_json_err, read_range_with_prefix_check, split_line_spans};
use crate::jsonl_schema::{IdOnlyRecord, RecordMeta, RoleOnlyRecord};

const PARALLEL_LINE_THRESHOLD: usize = 24;
const PARALLEL_USAGE_BYTES_THRESHOLD: usize = 512 * 1024;

type MessageIndexTuple = (
    u64,
    usize,
    String,
    String,
    String,
    usize,
    Option<String>,
    Option<String>,
    bool,
);

type IncrementalIndexResult = (
    bool,
    u64,
    usize,
    Vec<u8>,
    Vec<u8>,
    Vec<MessageIndexTuple>,
);

type IncrementalLinesResult = (bool, u64, Vec<u8>, Vec<u8>, Vec<String>);

fn is_dialogue_role(role: &str) -> bool {
    matches!(
        role,
        "user" | "human" | "assistant" | "agent" | "system" | "assistant_progress" | "voice"
    )
}

fn parse_message_index_line(
    raw: &[u8],
    offset: u64,
    line_number: usize,
) -> Result<Option<MessageIndexTuple>, String> {
    let text = std::str::from_utf8(raw)
        .map_err(|e| format!("invalid UTF-8 JSONL record at line {line_number}: {e}"))?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Ok(None);
    }

    let meta: RecordMeta =
        serde_json::from_str(trimmed).map_err(|e| format_json_err(line_number, e))?;

    let role = meta
        .role
        .as_deref()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "assistant".to_string());

    let digest = hex::encode(Sha256::digest(raw));
    let tool_count = meta.parts.iter().filter(|p| p.is_tool_call).count();
    let has_legacy = role == "metadata" && meta.parts.iter().any(|p| p.has_legacy_tool_reply);

    let needs_python_id = meta.id.is_none();
    let record_id = meta.id.unwrap_or_default();
    let dialogue_json = if is_dialogue_role(&role) || needs_python_id {
        Some(text.to_string())
    } else {
        None
    };
    let legacy_json = if has_legacy {
        Some(text.to_string())
    } else {
        None
    };

    Ok(Some((
        offset,
        raw.len(),
        role,
        record_id,
        digest,
        tool_count,
        dialogue_json,
        legacy_json,
        needs_python_id,
    )))
}

#[pyfunction]
#[pyo3(signature = (path, target_size=0, prev_size=0, prev_line_count=0, expected_head=None, expected_tail=None))]
pub fn index_messages_jsonl_incremental(
    py: Python<'_>,
    path: &str,
    target_size: u64,
    prev_size: u64,
    prev_line_count: usize,
    expected_head: Option<&Bound<'_, PyBytes>>,
    expected_tail: Option<&Bound<'_, PyBytes>>,
) -> PyResult<IncrementalIndexResult> {
    let head_vec = expected_head.map(|b| b.as_bytes().to_vec()).unwrap_or_default();
    let tail_vec = expected_tail.map(|b| b.as_bytes().to_vec()).unwrap_or_default();
    let path_owned = path.to_string();

    let result = py.allow_threads(move || -> Result<IncrementalIndexResult, (bool, String)> {
        let (incremental, file_len, new_head, new_tail, buf) = read_range_with_prefix_check(
            &path_owned,
            target_size,
            prev_size,
            &head_vec,
            &tail_vec,
        )
        .map_err(|e| (true, e.to_string()))?;

        let base_offset = if incremental { prev_size } else { 0 };
        let base_line = if incremental { prev_line_count } else { 0 };
        let spans = split_line_spans(&buf);
        let new_line_count = base_line + spans.len();

        let parsed: Result<Vec<Option<MessageIndexTuple>>, String> =
            if spans.len() >= PARALLEL_LINE_THRESHOLD {
                spans
                    .par_iter()
                    .enumerate()
                    .map(|(i, &(s, e))| {
                        parse_message_index_line(&buf[s..e], base_offset + s as u64, base_line + i + 1)
                    })
                    .collect()
            } else {
                spans
                    .iter()
                    .enumerate()
                    .map(|(i, &(s, e))| {
                        parse_message_index_line(&buf[s..e], base_offset + s as u64, base_line + i + 1)
                    })
                    .collect()
            };

        let records = parsed.map_err(|e| (false, e))?.into_iter().flatten().collect();
        Ok((incremental, file_len, new_line_count, new_head, new_tail, records))
    });

    match result {
        Ok(val) => Ok(val),
        Err((true, msg)) => Err(PyIOError::new_err(msg)),
        Err((false, msg)) => Err(PyValueError::new_err(msg)),
    }
}

#[pyfunction]
#[pyo3(signature = (path, target_size=0, prev_size=0, expected_head=None, expected_tail=None))]
pub fn scan_runtime_usage_lines_incremental(
    py: Python<'_>,
    path: &str,
    target_size: u64,
    prev_size: u64,
    expected_head: Option<&Bound<'_, PyBytes>>,
    expected_tail: Option<&Bound<'_, PyBytes>>,
) -> PyResult<IncrementalLinesResult> {
    let head_vec = expected_head.map(|b| b.as_bytes().to_vec()).unwrap_or_default();
    let tail_vec = expected_tail.map(|b| b.as_bytes().to_vec()).unwrap_or_default();
    let path_owned = path.to_string();

    let result = py.allow_threads(move || -> std::io::Result<IncrementalLinesResult> {
        let (incremental, file_len, new_head, new_tail, buf) = read_range_with_prefix_check(
            &path_owned,
            target_size,
            prev_size,
            &head_vec,
            &tail_vec,
        )?;

        let spans = split_line_spans(&buf);
        let matched: Vec<String> = if buf.len() >= PARALLEL_USAGE_BYTES_THRESHOLD {
            spans
                .par_iter()
                .filter_map(|&(s, e)| {
                    let line = &buf[s..e];
                    if Finder::new(b"runtime_notice").find(line).is_none() {
                        return None;
                    }
                    if Finder::new(b"provider_request_summary").find(line).is_some()
                        || Finder::new(b"provider_request_completed").find(line).is_some()
                    {
                        std::str::from_utf8(line).ok().map(|s| s.to_string())
                    } else {
                        None
                    }
                })
                .collect()
        } else {
            let f_notice = Finder::new(b"runtime_notice");
            let f_summary = Finder::new(b"provider_request_summary");
            let f_completed = Finder::new(b"provider_request_completed");
            let mut out = Vec::new();
            for (s, e) in spans {
                let line = &buf[s..e];
                if f_notice.find(line).is_some()
                    && (f_summary.find(line).is_some() || f_completed.find(line).is_some())
                {
                    if let Ok(text) = std::str::from_utf8(line) {
                        out.push(text.to_string());
                    }
                }
            }
            out
        };
        Ok((incremental, file_len, new_head, new_tail, matched))
    });

    result.map_err(|e| PyIOError::new_err(e.to_string()))
}

#[pyfunction]
pub fn scan_record_ids(py: Python<'_>, path: &str) -> PyResult<Vec<String>> {
    let path_owned = path.to_string();
    let result = py.allow_threads(move || -> Result<Vec<String>, (bool, String)> {
        let buf = std::fs::read(&path_owned).map_err(|e| (true, e.to_string()))?;
        let spans = split_line_spans(&buf);
        let mut ids = Vec::with_capacity(spans.len());
        for (i, (s, e)) in spans.into_iter().enumerate() {
            let line_number = i + 1;
            let text = std::str::from_utf8(&buf[s..e])
                .map_err(|err| (false, format!("invalid UTF-8 JSONL record at line {line_number}: {err}")))?;
            let trimmed = text.trim();
            if trimmed.is_empty() {
                continue;
            }
            let rec: IdOnlyRecord =
                serde_json::from_str(trimmed).map_err(|err| (false, format_json_err(line_number, err)))?;
            if let Some(id) = rec.id {
                let trimmed_id = id.trim();
                if !trimmed_id.is_empty() {
                    ids.push(trimmed_id.to_string());
                }
            }
        }
        Ok(ids)
    });

    match result {
        Ok(ids) => Ok(ids),
        Err((true, msg)) => Err(PyIOError::new_err(msg)),
        Err((false, msg)) => Err(PyValueError::new_err(msg)),
    }
}

#[pyfunction]
pub fn scan_jsonl_lines_for_roles(
    py: Python<'_>,
    path: &str,
    roles: HashSet<String>,
) -> PyResult<Vec<String>> {
    let path_owned = path.to_string();
    let result = py.allow_threads(move || -> Result<Vec<String>, (bool, String)> {
        let buf = std::fs::read(&path_owned).map_err(|e| (true, e.to_string()))?;
        let spans = split_line_spans(&buf);
        let mut out = Vec::new();
        for (i, (s, e)) in spans.into_iter().enumerate() {
            let line_number = i + 1;
            let raw = &buf[s..e];
            if let Some(sniffed) = sniff_role_prefix(raw) {
                if !roles.contains(sniffed) {
                    continue;
                }
            }
            let text = std::str::from_utf8(raw)
                .map_err(|err| (false, format!("invalid UTF-8 JSONL record at line {line_number}: {err}")))?;
            let trimmed = text.trim();
            if trimmed.is_empty() {
                continue;
            }
            let rec: RoleOnlyRecord =
                serde_json::from_str(trimmed).map_err(|err| (false, format_json_err(line_number, err)))?;
            let role = rec
                .role
                .as_deref()
                .map(|r| r.trim().to_ascii_lowercase())
                .filter(|r| !r.is_empty())
                .unwrap_or_else(|| "assistant".to_string());
            if roles.contains(&role) {
                out.push(text.to_string());
            }
        }
        Ok(out)
    });

    match result {
        Ok(lines) => Ok(lines),
        Err((true, msg)) => Err(PyIOError::new_err(msg)),
        Err((false, msg)) => Err(PyValueError::new_err(msg)),
    }
}

fn sniff_role_prefix(raw: &[u8]) -> Option<&str> {
    let slice = &raw[..raw.len().min(256)];
    let mut idx = 0usize;
    while idx < slice.len() && slice[idx].is_ascii_whitespace() {
        idx += 1;
    }
    if slice.get(idx) != Some(&b'{') {
        return None;
    }
    let pos = Finder::new(b"\"role\"").find(&slice[idx + 1..])? + idx + 1;
    let between = &slice[idx + 1..pos];
    if between.iter().any(|&b| b == b'{' || b == b'[') {
        return None;
    }
    let after = &slice[pos + 6..];
    let colon = after.iter().position(|&b| b == b':')?;
    let mut rest = &after[colon + 1..];
    while let Some(&b) = rest.first() {
        if b.is_ascii_whitespace() {
            rest = &rest[1..];
        } else {
            break;
        }
    }
    if rest.first() != Some(&b'"') {
        return None;
    }
    rest = &rest[1..];
    let end = rest.iter().position(|&b| b == b'"')?;
    let candidate = &rest[..end];
    if candidate.is_empty() || !candidate.iter().all(|b| b.is_ascii_lowercase() || *b == b'_') {
        return None;
    }
    std::str::from_utf8(candidate).ok()
}
