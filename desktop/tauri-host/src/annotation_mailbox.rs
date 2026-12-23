use crate::contract::is_hex;
use serde_json::{json, Value};
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::Path;
use std::time::Duration;

#[cfg(test)]
#[path = "annotation_mailbox_tests.rs"]
mod tests;

const RENAME_ATTEMPTS: usize = 6;
const RENAME_RETRY_DELAY: Duration = Duration::from_millis(15);

/// Explicit outcome of delivering a reply to the annotation mailbox.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReplyDelivery {
    /// Normal reply (`response-ready.json` or `response-<hex-id>.json`) written; lease stays active.
    Delivered,
    /// Terminal `response-fatal.json` written (directly or via fallback); lease must stop and exit.
    FatalDelivered { reason: String },
    /// Neither the reply nor `response-fatal.json` could be written; lease must log, clean up, and exit.
    Undelivered { error: String },
}

fn cleanup_owned_tmp<R>(tmp: &Path, stem: &str, base_err: String, remove_tmp: R) -> String
where
    R: FnOnce(&Path) -> std::io::Result<()>,
{
    match remove_tmp(tmp) {
        Ok(()) => base_err,
        Err(cleanup_err) => format!("{base_err}; failed to remove {stem}.tmp: {cleanup_err}"),
    }
}

fn write_atomic_json_with<W, R>(
    mailbox: &Path,
    stem: &str,
    retry_delay: Duration,
    write_fn: W,
    remove_tmp: R,
) -> Result<(), String>
where
    W: FnOnce(&mut File) -> std::io::Result<()>,
    R: FnOnce(&Path) -> std::io::Result<()>,
{
    let tmp = mailbox.join(format!("{stem}.tmp"));
    let target = mailbox.join(format!("{stem}.json"));

    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&tmp)
        .map_err(|e| format!("Failed to create {stem}.tmp: {e}"))?;

    let write_res = write_fn(&mut file);
    drop(file);

    if let Err(write_err) = write_res {
        let base_err = format!("Failed to write {stem}.tmp: {write_err}");
        return Err(cleanup_owned_tmp(&tmp, stem, base_err, remove_tmp));
    }

    let mut last_err = None;
    for attempt in 0..RENAME_ATTEMPTS {
        match fs::rename(&tmp, &target) {
            Ok(()) => return Ok(()),
            Err(err) => {
                last_err = Some(err);
                if attempt + 1 < RENAME_ATTEMPTS && !retry_delay.is_zero() {
                    std::thread::sleep(retry_delay);
                }
            }
        }
    }

    let rename_err = last_err
        .map(|e| e.to_string())
        .unwrap_or_else(|| "unknown rename error".to_string());
    let base_err = format!("Failed to commit {stem}.json: {rename_err}");
    Err(cleanup_owned_tmp(&tmp, stem, base_err, remove_tmp))
}

pub fn write_atomic_json(mailbox: &Path, stem: &str, payload: &str) -> Result<(), String> {
    let bytes = payload.as_bytes();
    write_atomic_json_with(
        mailbox,
        stem,
        RENAME_RETRY_DELAY,
        |file| file.write_all(bytes),
        |p| fs::remove_file(p),
    )
}

fn validate_reply_id(value: &Value) -> Result<&str, String> {
    let id = value
        .get("id")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "Reply payload is missing id.".to_string())?;
    if id != "ready" && id != "fatal" && !is_hex(id, 32) {
        return Err(format!("Invalid reply id '{id}'."));
    }
    Ok(id)
}

pub fn write_reply_file(mailbox: &Path, value: &Value) -> Result<(), String> {
    let id = validate_reply_id(value)?;
    write_atomic_json(mailbox, &format!("response-{id}"), &value.to_string())
}

fn format_delivery_failure(value: &Value, id: Option<&str>, delivery_err: &str) -> String {
    let original_error = value
        .get("error")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty());
    match (original_error, id) {
        (Some(orig), Some(id)) => {
            format!("{orig}; failed to deliver reply for '{id}': {delivery_err}")
        }
        (None, Some(id)) => format!("Failed to deliver reply for '{id}': {delivery_err}"),
        (Some(orig), None) => format!("{orig}; failed to deliver reply: {delivery_err}"),
        (None, None) => format!("Failed to deliver reply: {delivery_err}"),
    }
}

fn publish_fatal_reply<F>(
    mailbox: &Path,
    base_reason: String,
    failure_label: &str,
    prepare_fatal: F,
) -> ReplyDelivery
where
    F: FnOnce(String) -> String,
{
    let reason = prepare_fatal(base_reason);
    let fatal_payload = json!({
        "id": "fatal",
        "ok": false,
        "error": reason,
    });
    match write_reply_file(mailbox, &fatal_payload) {
        Ok(()) => ReplyDelivery::FatalDelivered { reason },
        Err(fatal_err) => ReplyDelivery::Undelivered {
            error: format!("{reason}; {failure_label}: {fatal_err}"),
        },
    }
}

/// Deliver a reply to the mailbox with one unified flow and return an explicit 3-state outcome.
///
/// - Normal reply (`ready` or 32-hex `id`):
///   attempts atomic write once. On success returns `ReplyDelivery::Delivered` without calling
///   `prepare_fatal`. On failure, preserves any original `error`, `id`, and delivery error,
///   invokes `prepare_fatal` (e.g., to perform remaining lease cleanup and append independent
///   cleanup errors), and publishes `response-fatal.json` once.
/// - Direct `fatal` reply (explicit string `id == "fatal"` only):
///   invokes `prepare_fatal` on the reason and publishes `response-fatal.json` once without
///   recursion.
/// - Malformed outbound identity (missing, non-string, or invalid string `id`):
///   never guesses `"fatal"` or uses the invalid value as a filename; preserves any original
///   `error`, identity diagnostic, and `prepare_fatal` cleanup errors, then publishes
///   `response-fatal.json` once without recursion.
pub fn deliver_reply_file_with<F>(
    mailbox: &Path,
    value: &Value,
    prepare_fatal: F,
) -> ReplyDelivery
where
    F: FnOnce(String) -> String,
{
    let id = match validate_reply_id(value) {
        Ok(id) => id,
        Err(id_err) => {
            let raw_id = value.get("id").and_then(|v| v.as_str());
            let combined = format_delivery_failure(value, raw_id, &id_err);
            return publish_fatal_reply(
                mailbox,
                combined,
                "fatal fallback delivery failed",
                prepare_fatal,
            );
        }
    };

    if id == "fatal" {
        let base_reason = value
            .get("error")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("Fatal annotation host error.")
            .to_string();
        return publish_fatal_reply(
            mailbox,
            base_reason,
            "failed to deliver reply for 'fatal'",
            prepare_fatal,
        );
    }

    match write_atomic_json(mailbox, &format!("response-{id}"), &value.to_string()) {
        Ok(()) => ReplyDelivery::Delivered,
        Err(delivery_err) => {
            let combined = format_delivery_failure(value, Some(id), &delivery_err);
            publish_fatal_reply(
                mailbox,
                combined,
                "fatal fallback delivery failed",
                prepare_fatal,
            )
        }
    }
}
