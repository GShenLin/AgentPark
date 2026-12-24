"""Fast-prefiltered deterministic & encoding-aware redaction of credentials and secrets."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import html
import json
import re
from urllib.parse import quote, quote_plus

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_CREDS_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]{1,15}://[^/\s:@\"'<>]+:)[^/\s@\"'<>]+(@)")
_QUERY_SECRET_RE = re.compile(
    r'(?i)([?&](?:token|key|api_key|apikey|access_token|refresh_token|signature|sig|secret|password|passwd)=)[^&\s"<>]+'
)
_AUTH_SCHEME_RE = re.compile(r"(?i)(\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{8,}")
_COOKIE_HEADER_RE = re.compile(r"(?im)^((?:set-)?cookie\s*:\s*).+$")

# Vendor & structured token prefixes guarded by fast substring prefilters.
_PREFIXED_PATTERNS: tuple[tuple[tuple[str, ...], re.Pattern[str]], ...] = (
    (("sk-",), re.compile(r"\b(?:sk-ant-(?:api|admin)\d{0,2}-|sk-proj-|sk-svcacct-|sk-)[A-Za-z0-9_-]{12,}")),
    (("sk_live_", "sk_test_", "rk_live_", "rk_test_"), re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    (("AKIA", "ASIA"), re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"), re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{22,})")),
    (("glpat-",), re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}")),
    (("xox",), re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}")),
    (("AIza",), re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (("hf_",), re.compile(r"\bhf_[A-Za-z0-9]{24,}")),
    (("eyJ",), re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
)

_GENERIC_ASSIGN_RE = re.compile(
    r"""(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|API_KEY|APIKEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY)[A-Z0-9_]*\s*[:=]\s*)(?:"([^"\r\n]{8,})"|'([^'\r\n]{8,})'|([^\s"'`,;)}\]]{8,}))"""
)
_GENERIC_HINTS = ("password", "passwd", "secret", "api_key", "apikey", "access_token", "auth_token", "private_key")
_PLACEHOLDER_VALUES = frozenset({"[redacted]", "redacted", "changeme", "placeholder", "your_api_key", "example", "none", "null", "true", "false"})
_SHORT_SECRET_LEN = 4


def _base64_alignment_cores(raw: bytes) -> tuple[str, ...]:
    """Generate invariant inner base64 substrings across all 3 byte-alignment offsets."""
    if len(raw) < 6:
        return ()
    cores: list[str] = []
    for offset in (0, 1, 2):
        # Pad prefix by `offset` bytes so raw starts at every mod-3 boundary, then trim boundary chars.
        encoded = base64.b64encode((b"\x00" * offset) + raw).decode("ascii")
        # Offset 0 starts cleanly at char 0; offset 1/2 bleed into first 2/3 chars -> skip 4 chars.
        start = 0 if offset == 0 else 4
        # Trim trailing padding & partial final quartet.
        rem = (offset + len(raw)) % 3
        end = len(encoded) if rem == 0 else len(encoded) - 4
        core = encoded[start:end]
        if len(core) >= 6 and core not in cores:
            cores.append(core)
        # Also include exact full base64 without trailing '=' for offset 0.
        if offset == 0:
            exact = encoded.rstrip("=")
            if len(exact) >= 6 and exact not in cores:
                cores.append(exact)
    return tuple(cores)


@dataclass(frozen=True)
class CompiledSecretRedactor:
    literals: tuple[str, ...]
    short_patterns: tuple[re.Pattern[str], ...]

    def redact(self, text: str) -> str:
        if not text:
            return text
        for form in self.literals:
            if form in text:
                text = text.replace(form, "[REDACTED]")
        for pattern in self.short_patterns:
            text = pattern.sub("[REDACTED]", text)
        return text


def compile_secret_forms(secrets: tuple[str, ...] | list[str]) -> CompiledSecretRedactor:
    """Precompute raw, JSON, HTML, URL, hex, reversed, and 3-offset base64 forms of secrets."""
    literals: list[str] = []
    seen: set[str] = set()
    short_patterns: list[re.Pattern[str]] = []

    def _add(form: str) -> None:
        if len(form) >= _SHORT_SECRET_LEN and form not in seen:
            seen.add(form)
            literals.append(form)

    for raw_secret in secrets:
        s = str(raw_secret or "")
        if not s:
            continue
        if len(s) < _SHORT_SECRET_LEN:
            short_patterns.append(re.compile(rf"(?<!\w){re.escape(s)}(?!\w)"))
            continue
        _add(s)
        _add(json.dumps(s)[1:-1])
        _add(html.escape(s, quote=True))
        _add(quote(s, safe=""))
        _add(quote_plus(s))
        raw_bytes = s.encode("utf-8")
        if len(raw_bytes) >= 6:
            _add(raw_bytes.hex())
            _add(raw_bytes.hex().upper())
            for core in _base64_alignment_cores(raw_bytes):
                _add(core)
        if len(s) >= 8:
            _add(s[::-1])

    # Longest forms first so full encodings are replaced before shorter inner cores.
    literals.sort(key=len, reverse=True)
    return CompiledSecretRedactor(literals=tuple(literals), short_patterns=tuple(short_patterns))


def _redact_generic_match(match: re.Match[str]) -> str:
    prefix = match.group(1)
    value = match.group(2) or match.group(3) or match.group(4) or ""
    if value.casefold() in _PLACEHOLDER_VALUES or value.startswith("${") or value.startswith("$"):
        return match.group(0)
    if match.group(2) is not None:
        return f'{prefix}"[REDACTED]"'
    if match.group(3) is not None:
        return f"{prefix}'[REDACTED]'"
    return f"{prefix}[REDACTED]"


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    if not text:
        return text
    if secrets:
        text = compile_secret_forms(secrets).redact(text)
    if "PRIVATE KEY-----" in text:
        text = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    if "://" in text and "@" in text:
        text = _URL_CREDS_RE.sub(r"\1[REDACTED]\2", text)
    if "=" in text and ("?" in text or "&" in text):
        text = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", text)
    lower = text.casefold()
    if "bearer " in lower or "basic " in lower:
        text = _AUTH_SCHEME_RE.sub(r"\1[REDACTED]", text)
    if "cookie:" in lower or "cookie :" in lower:
        text = _COOKIE_HEADER_RE.sub(r"\1[REDACTED]", text)
    for needles, pattern in _PREFIXED_PATTERNS:
        if any(needle in text for needle in needles):
            text = pattern.sub("[REDACTED]", text)
    if ("=" in text or ":" in text) and any(hint in lower for hint in _GENERIC_HINTS):
        text = _GENERIC_ASSIGN_RE.sub(_redact_generic_match, text)
    return text


__all__ = ["CompiledSecretRedactor", "compile_secret_forms", "redact"]
