"""Fast-prefiltered deterministic redaction of structured and generic credentials."""
from __future__ import annotations

import re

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
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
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
