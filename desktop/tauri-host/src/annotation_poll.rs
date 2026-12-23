use crate::annotation_commands::execute_command_and_reply;
use crate::annotation_lease::{
    terminate_with_fatal, AnnotationHostOps, LeaseState, PollStep,
};
use crate::contract::is_hex;
use serde_json::Value;
use std::fs::{self, File};
use std::io::{ErrorKind, Read};
use std::path::Path;
use std::sync::Arc;

#[cfg(test)]
#[path = "annotation_poll_tests.rs"]
mod tests;

pub const MAX_COMMAND_BYTES: usize = 20_000;

enum CommandRead {
    Missing,
    Content(String),
    Fatal(String),
}

fn is_transient_sharing_error(err: &std::io::Error) -> bool {
    // Windows ERROR_SHARING_VIOLATION (32) / ERROR_LOCK_VIOLATION (33) during atomic replace.
    matches!(err.raw_os_error(), Some(32 | 33))
}

fn read_command_file(mailbox: &Path) -> CommandRead {
    let path = mailbox.join("command.json");
    let meta = match fs::metadata(&path) {
        Ok(meta) => meta,
        Err(e) if e.kind() == ErrorKind::NotFound => return CommandRead::Missing,
        Err(e) if is_transient_sharing_error(&e) => return CommandRead::Missing,
        Err(e) => return CommandRead::Fatal(format!("Failed to inspect command.json: {e}")),
    };
    if !meta.is_file() {
        return CommandRead::Fatal("Annotation command path is not a regular file.".to_string());
    }
    let file = match File::open(&path) {
        Ok(file) => file,
        Err(e) if e.kind() == ErrorKind::NotFound => return CommandRead::Missing,
        Err(e) if is_transient_sharing_error(&e) => return CommandRead::Missing,
        Err(e) => return CommandRead::Fatal(format!("Failed to open command.json: {e}")),
    };

    let mut buf = Vec::new();
    let limit = (MAX_COMMAND_BYTES + 1) as u64;
    if let Err(e) = file.take(limit).read_to_end(&mut buf) {
        if is_transient_sharing_error(&e) {
            return CommandRead::Missing;
        }
        return CommandRead::Fatal(format!("Failed to read command.json: {e}"));
    }
    if buf.len() > MAX_COMMAND_BYTES {
        return CommandRead::Fatal("Annotation command is too large.".to_string());
    }
    match String::from_utf8(buf) {
        Ok(text) => CommandRead::Content(text),
        Err(e) => CommandRead::Fatal(format!("Annotation command is not valid UTF-8: {e}")),
    }
}

/// Execute one mailbox poll tick against the shared lease state.
pub async fn poll_once(state: &Arc<LeaseState>, ops: &impl AnnotationHostOps) -> PollStep {
    if let Some(exit_code) = state.terminated_exit_code() {
        return PollStep::Stop { exit_code };
    }

    let text = match read_command_file(&state.mailbox) {
        CommandRead::Missing => return PollStep::Continue,
        CommandRead::Content(text) => text,
        CommandRead::Fatal(err) => return terminate_with_fatal(state, ops, err, 1),
    };

    let input: Value = match serde_json::from_str(&text) {
        Ok(v) => v,
        Err(parse_err) => return terminate_with_fatal(state, ops, parse_err.to_string(), 1),
    };

    let Some(id) = input
        .get("id")
        .and_then(|v| v.as_str())
        .filter(|s| is_hex(s, 32))
    else {
        return terminate_with_fatal(
            state,
            ops,
            "Invalid annotation command identity.".to_string(),
            1,
        );
    };

    execute_command_and_reply(state, ops, id, &input).await
}
