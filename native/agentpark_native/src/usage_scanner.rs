use std::path::{Path, PathBuf};

use memchr::memmem::Finder;
use pyo3::exceptions::PyIOError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use serde::de::{self, Deserializer, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;

use crate::jsonl_range::{read_range_with_prefix_check, split_line_spans};
use crate::jsonl_schema::OptString;

const PARALLEL_BYTES_THRESHOLD: usize = 256 * 1024;

pub type UsageRoundEntry = (String, i64, bool, Option<i64>, Option<i64>);
type IncrementalUsageResult = (bool, u64, Vec<u8>, Vec<u8>, Vec<UsageRoundEntry>);

macro_rules! ignore_non_map_values {
    () => {
        fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
        fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
        fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
        fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
        fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(Default::default()) }
        fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
        fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
            while seq.next_element::<IgnoredAny>()?.is_some() {}
            Ok(Default::default())
        }
    };
}

#[derive(Default)]
struct UsageCounts {
    input_tokens: Option<i64>,
    output_tokens: Option<i64>,
}

impl<'de> Deserialize<'de> for UsageCounts {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct UsageVisitor;
        impl<'de> Visitor<'de> for UsageVisitor {
            type Value = UsageCounts;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("usage object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = UsageCounts::default();
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "input_tokens" => out.input_tokens = map.next_value::<NonNegInt>()?.0,
                        "output_tokens" => out.output_tokens = map.next_value::<NonNegInt>()?.0,
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(out)
            }
            ignore_non_map_values!();
        }
        deserializer.deserialize_any(UsageVisitor)
    }
}

/// Strictly matches Python `type(value) is int and value >= 0`.
struct NonNegInt(Option<i64>);

impl<'de> Deserialize<'de> for NonNegInt {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct NonNegVisitor;
        impl<'de> Visitor<'de> for NonNegVisitor {
            type Value = NonNegInt;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("non-negative integer")
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                Ok(NonNegInt(if v >= 0 { Some(v) } else { None }))
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(NonNegInt(i64::try_from(v).ok()))
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(NonNegInt(None)) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(NonNegInt(None)) }
            fn visit_str<E: de::Error>(self, _: &str) -> Result<Self::Value, E> { Ok(NonNegInt(None)) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(NonNegInt(None)) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(NonNegInt(None))
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                while map.next_entry::<IgnoredAny, IgnoredAny>()?.is_some() {}
                Ok(NonNegInt(None))
            }
        }
        deserializer.deserialize_any(NonNegVisitor)
    }
}

/// Matches Python `_int_or_none(value)`: rejects bool and None, parses int/float/string.
struct CoercedInt(Option<i64>);

impl<'de> Deserialize<'de> for CoercedInt {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct CoercedVisitor;
        impl<'de> Visitor<'de> for CoercedVisitor {
            type Value = CoercedInt;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("integer-coercible value")
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> { Ok(CoercedInt(Some(v))) }
            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> { Ok(CoercedInt(i64::try_from(v).ok())) }
            fn visit_f64<E: de::Error>(self, v: f64) -> Result<Self::Value, E> {
                if v.is_finite() { Ok(CoercedInt(Some(v as i64))) } else { Ok(CoercedInt(None)) }
            }
            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                Ok(CoercedInt(v.trim().parse::<i64>().ok()))
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(CoercedInt(None)) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(CoercedInt(None)) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(CoercedInt(None))
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                while map.next_entry::<IgnoredAny, IgnoredAny>()?.is_some() {}
                Ok(CoercedInt(None))
            }
        }
        deserializer.deserialize_any(CoercedVisitor)
    }
}

#[derive(Default)]
struct RoundPayload {
    is_dict: bool,
    artifact_path: Option<String>,
    request_index: Option<i64>,
    usage: UsageCounts,
    json_str: Option<String>,
}

impl RoundPayload {
    fn resolve(self, node_dir: &Path, canonical_root: Option<&Path>) -> Option<(i64, UsageCounts)> {
        if let Some(art_path) = self.artifact_path {
            let safe = safe_artifact_path(node_dir, canonical_root, &art_path)?;
            let bytes = std::fs::read(&safe).ok()?;
            let parsed: RoundPayload = serde_json::from_slice(&bytes).ok()?;
            return parsed.is_dict.then_some(parsed.request_index)?.map(|idx| (idx, parsed.usage));
        }
        if self.is_dict {
            return self.request_index.map(|idx| (idx, self.usage));
        }
        let raw_str = self.json_str?;
        let parsed: RoundPayload = serde_json::from_str(&raw_str).ok()?;
        parsed.is_dict.then_some(parsed.request_index)?.map(|idx| (idx, parsed.usage))
    }
}

impl<'de> Deserialize<'de> for RoundPayload {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct PayloadVisitor;
        impl<'de> Visitor<'de> for PayloadVisitor {
            type Value = RoundPayload;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("round payload or artifact ref or json string")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = RoundPayload { is_dict: true, ..Default::default() };
                let mut obj_type: Option<String> = None;
                let mut art_path: Option<String> = None;
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "type" => obj_type = map.next_value::<OptString>()?.0,
                        "artifact_path" => art_path = map.next_value::<OptString>()?.0,
                        "request_index" => out.request_index = map.next_value::<CoercedInt>()?.0,
                        "usage" => out.usage = map.next_value::<UsageCounts>()?,
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                if obj_type.as_deref() == Some("runtime_event_artifact") {
                    out.artifact_path = art_path;
                }
                Ok(out)
            }
            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                Ok(RoundPayload { json_str: Some(v.to_string()), ..Default::default() })
            }
            fn visit_string<E: de::Error>(self, v: String) -> Result<Self::Value, E> {
                Ok(RoundPayload { json_str: Some(v), ..Default::default() })
            }
            fn visit_bool<E: de::Error>(self, _: bool) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_i64<E: de::Error>(self, _: i64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_u64<E: de::Error>(self, _: u64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_f64<E: de::Error>(self, _: f64) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> { Ok(Default::default()) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
                while seq.next_element::<IgnoredAny>()?.is_some() {}
                Ok(Default::default())
            }
        }
        deserializer.deserialize_any(PayloadVisitor)
    }
}

#[derive(Default)]
struct RuntimeEventProbe {
    is_dict: bool,
    event_type: Option<String>,
    stage: Option<String>,
    message_artifact: Option<RoundPayload>,
    message: Option<RoundPayload>,
}

impl<'de> Deserialize<'de> for RuntimeEventProbe {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct EventVisitor;
        impl<'de> Visitor<'de> for EventVisitor {
            type Value = RuntimeEventProbe;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("runtime_event object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = RuntimeEventProbe { is_dict: true, ..Default::default() };
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "type" => out.event_type = map.next_value::<OptString>()?.0,
                        "stage" => out.stage = map.next_value::<OptString>()?.0,
                        "message_artifact" => out.message_artifact = Some(map.next_value::<RoundPayload>()?),
                        "message" => out.message = Some(map.next_value::<RoundPayload>()?),
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(out)
            }
            ignore_non_map_values!();
        }
        deserializer.deserialize_any(EventVisitor)
    }
}

#[derive(Default)]
struct RuntimeLogLine {
    trace_id: Option<String>,
    runtime_event: RuntimeEventProbe,
    summary_payload: Option<RoundPayload>,
    completion_payload: Option<RoundPayload>,
}

impl<'de> Deserialize<'de> for RuntimeLogLine {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct LineVisitor;
        impl<'de> Visitor<'de> for LineVisitor {
            type Value = RuntimeLogLine;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("runtime log object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = RuntimeLogLine::default();
                while let Some(key) = map.next_key::<&str>()? {
                    match key {
                        "trace_id" => {
                            let v: serde_json::Value = map.next_value()?;
                            out.trace_id = match v {
                                serde_json::Value::String(s) => Some(s),
                                serde_json::Value::Number(n) => Some(n.to_string()),
                                _ => None,
                            };
                        }
                        "runtime_event" => out.runtime_event = map.next_value::<RuntimeEventProbe>()?,
                        "provider_request_summary" => out.summary_payload = Some(map.next_value::<RoundPayload>()?),
                        "provider_request_completion" => out.completion_payload = Some(map.next_value::<RoundPayload>()?),
                        _ => {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                }
                Ok(out)
            }
        }
        deserializer.deserialize_map(LineVisitor)
    }
}

fn safe_artifact_path(node_dir: &Path, canonical_root: Option<&Path>, raw: &str) -> Option<PathBuf> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let root = canonical_root?;
    let candidate = Path::new(trimmed);
    let joined = if candidate.is_absolute() { candidate.to_path_buf() } else { node_dir.join(candidate) };
    let resolved = std::fs::canonicalize(&joined).ok()?;
    #[cfg(windows)]
    {
        let r_root = root.to_string_lossy().to_ascii_lowercase();
        let r_cand = resolved.to_string_lossy().to_ascii_lowercase();
        if r_cand == r_root || r_cand.starts_with(&(r_root + "\\")) {
            return Some(resolved);
        }
        None
    }
    #[cfg(not(windows))]
    {
        resolved.starts_with(root).then_some(resolved)
    }
}

fn parse_usage_line(
    raw: &[u8],
    node_dir: &Path,
    canonical_root: Option<&Path>,
) -> Option<UsageRoundEntry> {
    if Finder::new(b"runtime_notice").find(raw).is_none() {
        return None;
    }
    if Finder::new(b"provider_request_summary").find(raw).is_none()
        && Finder::new(b"provider_request_completed").find(raw).is_none()
    {
        return None;
    }
    let line: RuntimeLogLine = serde_json::from_slice(raw).ok()?;
    if !line.runtime_event.is_dict || line.runtime_event.event_type.as_deref() != Some("runtime_notice") {
        return None;
    }
    let is_completed = match line.runtime_event.stage.as_deref() {
        Some("provider_request_completed") => true,
        Some("provider_request_summary") => false,
        _ => return None,
    };
    let trace_id = line.trace_id.as_deref().map(str::trim).unwrap_or("");
    if trace_id.is_empty() {
        return None;
    }
    let primary = if is_completed { line.completion_payload } else { line.summary_payload };
    let (request_index, usage) = primary
        .and_then(|p| p.resolve(node_dir, canonical_root))
        .or_else(|| {
            line.runtime_event
                .message_artifact
                .or(line.runtime_event.message)
                .and_then(|p| p.resolve(node_dir, canonical_root))
        })?;
    if is_completed {
        Some((trace_id.to_string(), request_index, true, usage.input_tokens, usage.output_tokens))
    } else {
        Some((trace_id.to_string(), request_index, false, None, None))
    }
}

#[pyfunction]
#[pyo3(signature = (path, target_size=0, prev_size=0, expected_head=None, expected_tail=None))]
pub fn extract_runtime_usage_incremental(
    py: Python<'_>,
    path: &str,
    target_size: u64,
    prev_size: u64,
    expected_head: Option<&Bound<'_, PyBytes>>,
    expected_tail: Option<&Bound<'_, PyBytes>>,
) -> PyResult<IncrementalUsageResult> {
    let head_vec = expected_head.map(|b| b.as_bytes().to_vec()).unwrap_or_default();
    let tail_vec = expected_tail.map(|b| b.as_bytes().to_vec()).unwrap_or_default();
    let path_owned = path.to_string();

    let result = py.allow_threads(move || -> std::io::Result<IncrementalUsageResult> {
        let (incremental, file_len, new_head, new_tail, buf) = read_range_with_prefix_check(
            &path_owned,
            target_size,
            prev_size,
            &head_vec,
            &tail_vec,
        )?;
        let node_dir = Path::new(&path_owned).parent().unwrap_or_else(|| Path::new("."));
        let canonical_root = std::fs::canonicalize(node_dir).ok();
        let spans = split_line_spans(&buf);

        let entries: Vec<UsageRoundEntry> = if buf.len() >= PARALLEL_BYTES_THRESHOLD {
            spans
                .par_iter()
                .filter_map(|&(s, e)| parse_usage_line(&buf[s..e], node_dir, canonical_root.as_deref()))
                .collect()
        } else {
            spans
                .iter()
                .filter_map(|&(s, e)| parse_usage_line(&buf[s..e], node_dir, canonical_root.as_deref()))
                .collect()
        };
        Ok((incremental, file_len, new_head, new_tail, entries))
    });

    result.map_err(|e| PyIOError::new_err(e.to_string()))
}
