"""Minimal, dependency-free reader/writer for DeepSeek Harness .credentials.yaml (version 1)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from src.file_transaction import atomic_write_text

DEEPSEEK_ACCOUNT_KEY = "deepseek-account-platform/default"
DEFAULT_DEEPSEEK_ISSUER = "https://platform.deepseek.com"

_KEY_VALUE_RE = re.compile(r"^(?P<indent>[ ]*)(?P<key>[^:#\n]+?):(?P<rest>.*)$")


class DshCredentialsError(RuntimeError):
    """Raised when a DeepSeek Harness .credentials.yaml document is invalid."""


def resolve_dsh_home(env: dict[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = str(source.get("DSH_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".dsh").resolve()


def dsh_credentials_path(env: dict[str, str] | None = None) -> Path:
    return resolve_dsh_home(env) / ".credentials.yaml"


def _unquote_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text or text in {"null", "~"}:
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if text[0] == '"' and text[-1] == '"' and len(text) >= 2:
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise DshCredentialsError(f"Invalid double-quoted YAML scalar: {exc}") from exc
    if text[0] == "'" and text[-1] == "'" and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    if (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return text


def _quote_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if not text or re.search(r"[:#\[\]{},&*!?|>'\"%@`\n\r\t]", text) or text != text.strip():
        return json.dumps(text, ensure_ascii=False)
    if text in {"true", "false", "null", "~"} or re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", text):
        return json.dumps(text, ensure_ascii=False)
    return text


def _strip_key_quotes(raw_key: str) -> str:
    key = raw_key.strip()
    if len(key) >= 2 and key[0] == '"' and key[-1] == '"':
        return str(json.loads(key))
    if len(key) >= 2 and key[0] == "'" and key[-1] == "'":
        return key[1:-1].replace("''", "'")
    return key


def parse_dsh_credentials_yaml(text: str) -> dict[str, Any]:
    """Parse DSH's version-1 YAML mapping (version, refs, records) into Python dicts."""
    lines = text.splitlines()
    root: dict[str, Any] = {}
    # Stack of (indent, dict_obj)
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped in {"---", "..."}:
            continue
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise DshCredentialsError(f"Line {line_no}: tabs are not allowed in YAML indentation.")
        match = _KEY_VALUE_RE.match(raw_line)
        if not match:
            raise DshCredentialsError(f"Line {line_no}: unsupported YAML entry in .credentials.yaml.")
        indent = len(match.group("indent"))
        key = _strip_key_quotes(match.group("key"))
        rest = match.group("rest").strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if not rest or rest.startswith("#"):
            child: dict[str, Any] = {}
            container[key] = child
            stack.append((indent, child))
        else:
            # Strip trailing inline comment when not inside quotes.
            if rest[0] not in {'"', "'"} and " #" in rest:
                rest = rest.split(" #", 1)[0].strip()
            container[key] = _unquote_scalar(rest)

    if not root:
        return {"version": 1, "refs": {}, "records": {}}
    if root.get("version") != 1:
        raise DshCredentialsError(
            f"Unsupported .credentials.yaml version: {root.get('version')!r} (expected 1)."
        )
    refs = root.get("refs")
    records = root.get("records")
    if refs is not None and not isinstance(refs, dict):
        raise DshCredentialsError(".credentials.yaml 'refs' must be a mapping.")
    if records is not None and not isinstance(records, dict):
        raise DshCredentialsError(".credentials.yaml 'records' must be a mapping.")
    return {
        **root,
        "version": 1,
        "refs": dict(refs or {}),
        "records": dict(records or {}),
    }


def _dump_mapping(mapping: dict[str, Any], indent: int = 0) -> list[str]:
    lines: list[str] = []
    prefix = " " * indent
    for key, value in mapping.items():
        rendered_key = _quote_scalar(key) if any(ch in str(key) for ch in ": #\"'") else str(key)
        if isinstance(value, dict):
            if not value:
                lines.append(f"{prefix}{rendered_key}: {{}}")
            else:
                lines.append(f"{prefix}{rendered_key}:")
                lines.extend(_dump_mapping(value, indent + 2))
        else:
            lines.append(f"{prefix}{rendered_key}: {_quote_scalar(value)}")
    return lines


def dump_dsh_credentials_yaml(doc: dict[str, Any]) -> str:
    ordered: dict[str, Any] = {"version": 1}
    refs = doc.get("refs")
    if isinstance(refs, dict) and refs:
        ordered["refs"] = refs
    records = doc.get("records")
    if isinstance(records, dict) and records:
        ordered["records"] = records
    for key, value in doc.items():
        if key not in {"version", "refs", "records"}:
            ordered[key] = value
    return "\n".join(_dump_mapping(ordered)) + "\n"


def read_dsh_credentials(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "refs": {}, "records": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise DshCredentialsError(f"Failed to read {path}: {exc}") from exc
    return parse_dsh_credentials_yaml(raw)


def write_dsh_credentials(path: Path, doc: dict[str, Any]) -> None:
    rendered = dump_dsh_credentials_yaml(doc)
    atomic_write_text(str(path), rendered, encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)


def extract_deepseek_account_grant(doc: dict[str, Any]) -> dict[str, str] | None:
    records = doc.get("records")
    if not isinstance(records, dict):
        return None
    entry = records.get(DEEPSEEK_ACCOUNT_KEY)
    if not isinstance(entry, dict) or entry.get("kind") != "grant":
        return None
    payload = entry.get("payload")
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    token = str(payload.get("token") or "").strip()
    issuer = str(payload.get("issuer") or DEFAULT_DEEPSEEK_ISSUER).strip().rstrip("/")
    if not token:
        return None
    return {"token": token, "issuer": issuer}


__all__ = [
    "DEEPSEEK_ACCOUNT_KEY",
    "DEFAULT_DEEPSEEK_ISSUER",
    "DshCredentialsError",
    "dsh_credentials_path",
    "dump_dsh_credentials_yaml",
    "extract_deepseek_account_grant",
    "parse_dsh_credentials_yaml",
    "read_dsh_credentials",
    "resolve_dsh_home",
    "write_dsh_credentials",
]
