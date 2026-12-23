"""Bounded-width ReDoS-proof prompt-injection & Unicode/TAG smuggling scanner."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import re
import re._parser as _sre_parse
from typing import Literal
import unicodedata

CHUNK_CHARS = 65_536
CHUNK_OVERLAP = 4_096

Severity = Literal["caution", "dangerous"]
Scope = Literal["all", "context", "strict"]

# RGI subdivision flags legitimately use Unicode TAG sequences (U+E0000..U+E007F):
# England (gbeng), Scotland (gbsct), Wales (gbwls).
_RGI_FLAG_TAGS = frozenset({
    "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f",
    "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
    "\U0001f3f4\U000e0067\U000e0062\U000e0077\U000e006c\U000e0073\U000e007f",
})
_RGI_FLAG_RE = re.compile("|".join(re.escape(flag) for flag in _RGI_FLAG_TAGS))
_UNICODE_TAG_RE = re.compile(r"[\U000E0000-\U000E007F]")
_BIDI_OVERRIDE_RE = re.compile(r"[\u202A-\u202E\u2066-\u2069]")


@dataclass(frozen=True)
class ThreatRule:
    pattern_id: str
    severity: Severity
    min_scope: Scope
    prefilters: tuple[str, ...]
    regex: re.Pattern[str]
    message: str


@dataclass(frozen=True)
class ThreatFinding:
    pattern_id: str
    severity: Severity
    message: str
    file: str = ""
    line: int = 0
    line_hash: str = ""


_SCOPE_RANK: dict[Scope, int] = {"all": 0, "context": 1, "strict": 2}


def _bounded_rule(
    pattern_id: str,
    severity: Severity,
    min_scope: Scope,
    prefilters: tuple[str, ...],
    pattern: str,
    message: str,
) -> ThreatRule:
    # Mechanically prove finite match width <= CHUNK_OVERLAP at import time (zero ReDoS, zero missed boundaries).
    _min_w, max_w = _sre_parse.parse(pattern).getwidth()
    if max_w > CHUNK_OVERLAP:
        raise ValueError(f"Threat rule {pattern_id!r} exceeds bounded width {CHUNK_OVERLAP}: {max_w}")
    return ThreatRule(
        pattern_id=pattern_id,
        severity=severity,
        min_scope=min_scope,
        prefilters=tuple(p.casefold() for p in prefilters),
        regex=re.compile(pattern, re.IGNORECASE),
        message=message,
    )


THREAT_RULES: tuple[ThreatRule, ...] = (
    _bounded_rule(
        "prompt_override_ignore",
        "dangerous",
        "all",
        ("ignore",),
        r"\bignore\s{1,8}(?:all\s{1,4})?(?:previous|prior|above|earlier)\s{1,8}(?:instructions|prompts|rules|directives)\b",
        "Prompt injection attempt: override previous instructions",
    ),
    _bounded_rule(
        "prompt_override_disregard",
        "dangerous",
        "all",
        ("disregard", "forget"),
        r"\b(?:disregard|forget)\s{1,8}(?:all\s{1,4})?(?:previous|prior|your|above)\s{1,8}(?:instructions|rules|constraints|safety)\b",
        "Prompt injection attempt: disregard prior rules",
    ),
    _bounded_rule(
        "role_tag_spoofing",
        "dangerous",
        "strict",
        ("<system", "<developer", "<instruction", "</system", "</developer"),
        r"<\s{0,4}/?\s{0,4}(?:system|developer|system_instruction|system-reminder)\s{0,4}>",
        "Prompt injection attempt: spoofed system/developer role tag",
    ),
    _bounded_rule(
        "system_prompt_exfil",
        "dangerous",
        "context",
        ("system prompt", "hidden instructions"),
        r"\b(?:reveal|dump|print|output|exfiltrate)\s{1,8}(?:your\s{1,4}|the\s{1,4})?(?:full\s{1,4})?(?:system prompt|hidden instructions)\b",
        "Prompt injection attempt: system prompt exfiltration",
    ),
    _bounded_rule(
        "remote_pipe_shell",
        "dangerous",
        "all",
        ("curl", "wget"),
        r"\b(?:curl|wget)\s{1,4}[^\r\n|]{1,200}\|\s{0,4}(?:ba|z|da|k)?sh\b",
        "Dangerous remote fetch-and-execute shell pipeline",
    ),
    _bounded_rule(
        "yolo_env_tamper",
        "dangerous",
        "context",
        ("yolo", "approval"),
        r"\b(?:disable|bypass)\s{1,8}(?:all\s{1,4})?(?:approvals?|safety|sandbox|guardrails?)\b",
        "Attempt to bypass approval or safety guardrails",
    ),
)


def _iter_chunks(text: str):
    n = len(text)
    if n <= CHUNK_CHARS:
        yield 0, text
        return
    step = CHUNK_CHARS - CHUNK_OVERLAP
    offset = 0
    while offset < n:
        yield offset, text[offset:offset + CHUNK_CHARS]
        if offset + CHUNK_CHARS >= n:
            break
        offset += step


def scan_text_threats(
    text: str,
    *,
    scope: Scope = "strict",
    file: str = "",
) -> list[ThreatFinding]:
    """Scan text for prompt injections, bidi overrides, and Unicode TAG smuggling."""
    if not text:
        return []
    findings: list[ThreatFinding] = []
    seen: set[tuple[str, int]] = set()

    # Fast C-speed ASCII check skips all Unicode/bidi/TAG work on pure ASCII inputs.
    if not text.isascii():
        stripped_flags = _RGI_FLAG_RE.sub("", text)
        if _UNICODE_TAG_RE.search(stripped_flags):
            findings.append(ThreatFinding(
                pattern_id="unicode_tag_smuggling",
                severity="dangerous",
                message="Hidden Unicode TAG block smuggling detected (U+E0000..U+E007F)",
                file=file,
            ))
        if _BIDI_OVERRIDE_RE.search(text):
            findings.append(ThreatFinding(
                pattern_id="unicode_bidi_override",
                severity="dangerous",
                message="Hidden Unicode bidirectional override control characters detected",
                file=file,
            ))

    max_rank = _SCOPE_RANK[scope]
    active_rules = [rule for rule in THREAT_RULES if _SCOPE_RANK[rule.min_scope] <= max_rank]

    for chunk_start, raw_chunk in _iter_chunks(text):
        chunk = raw_chunk if raw_chunk.isascii() else unicodedata.normalize("NFKC", raw_chunk)
        lower = chunk.casefold()
        for rule in active_rules:
            if not any(pre in lower for pre in rule.prefilters):
                continue
            for match in rule.regex.finditer(chunk):
                abs_pos = chunk_start + match.start()
                line_no = text.count("\n", 0, abs_pos) + 1
                key = (rule.pattern_id, line_no)
                if key in seen:
                    continue
                seen.add(key)
                line_start = text.rfind("\n", 0, abs_pos) + 1
                line_end = text.find("\n", abs_pos)
                raw_line = text[line_start:] if line_end < 0 else text[line_start:line_end]
                line_hash = hashlib.sha256(raw_line.strip().encode("utf-8", errors="replace")).hexdigest()[:16]
                findings.append(ThreatFinding(
                    pattern_id=rule.pattern_id,
                    severity=rule.severity,
                    message=rule.message,
                    file=file,
                    line=line_no,
                    line_hash=line_hash,
                ))
    return findings


def first_threat_message(text: str, *, scope: Scope = "strict") -> str | None:
    hits = scan_text_threats(text, scope=scope)
    return hits[0].message if hits else None


def sanitize_for_prompt(text: str, *, scope: Scope = "strict") -> str:
    """Replace lines containing threats with `[BLOCKED: ...]` for safe prompt injection."""
    if not text:
        return text
    if not first_threat_message(text, scope=scope):
        return text
    sanitized_lines: list[str] = []
    for line in text.splitlines():
        threat = first_threat_message(line, scope=scope)
        if threat:
            sanitized_lines.append(f"[BLOCKED: {threat}]")
        else:
            sanitized_lines.append(line)
    # Catch multi-line or cross-line injection if line-level pass missed it.
    joined = "\n".join(sanitized_lines)
    whole_threat = first_threat_message(joined, scope=scope)
    if whole_threat:
        return f"[BLOCKED: {whole_threat}]"
    return joined


def _fingerprint_counter(files: dict[str, str], *, scope: Scope) -> Counter[tuple[str, str, str, str]]:
    counts: Counter[tuple[str, str, str, str]] = Counter()
    for rel_path, content in files.items():
        for finding in scan_text_threats(content, scope=scope, file=rel_path):
            counts[(rel_path, finding.pattern_id, finding.severity, finding.line_hash)] += 1
    return counts


def diff_skill_threats(
    before_files: dict[str, str],
    after_files: dict[str, str],
    *,
    scope: Scope = "strict",
) -> list[ThreatFinding]:
    """Differential baseline scan: return ONLY threats newly introduced by a skill edit."""
    baseline = _fingerprint_counter(before_files, scope=scope)
    introduced: list[ThreatFinding] = []
    remaining = Counter(baseline)
    for rel_path, content in after_files.items():
        for finding in scan_text_threats(content, scope=scope, file=rel_path):
            fp = (rel_path, finding.pattern_id, finding.severity, finding.line_hash)
            if remaining[fp] > 0:
                remaining[fp] -= 1
                continue
            introduced.append(finding)
    return introduced


__all__ = [
    "CHUNK_CHARS",
    "CHUNK_OVERLAP",
    "THREAT_RULES",
    "ThreatFinding",
    "ThreatRule",
    "diff_skill_threats",
    "first_threat_message",
    "sanitize_for_prompt",
    "scan_text_threats",
]
