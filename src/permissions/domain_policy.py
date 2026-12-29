"""WHATWG-compliant URL canonicalization and domain allowlist/denylist/SSRF policy guard."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
from urllib.parse import unquote, urlsplit, urlunsplit

_C0_AND_SPACE_RE = re.compile(r"^[\x00-\x20]+|[\x00-\x20]+$")
_INNER_TAB_NL_RE = re.compile(r"[\t\r\n]+")
_DEFAULT_ALLOWED_SCHEMES = frozenset({"http", "https"})
_IPV4_PART_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]*|[1-9][0-9]*)$", re.IGNORECASE)


@dataclass(frozen=True)
class CanonicalURL:
    scheme: str
    host: str
    port: int | None
    path: str
    url: str
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None


@dataclass(frozen=True)
class DomainDecision:
    allowed: bool
    reason: str
    canonical: CanonicalURL | None = None


def _parse_nonstandard_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Resolve WHATWG hex/octal/shorthand IPv4 literals such as 0x7f.1 or 0177.0.0.1."""
    if not host or not all(_IPV4_PART_RE.match(p) for p in host.split(".")):
        return None
    parts = host.split(".")
    if len(parts) > 4:
        return None
    nums: list[int] = []
    for part in parts:
        try:
            if part.lower().startswith("0x"):
                val = int(part, 16)
            elif len(part) > 1 and part.startswith("0"):
                val = int(part, 8)
            else:
                val = int(part, 10)
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    if any(n > 255 for n in nums[:-1]):
        return None
    last_max = 256 ** (5 - len(nums)) - 1
    if nums[-1] > last_max:
        return None
    addr = nums[-1]
    for idx, n in enumerate(nums[:-1]):
        addr += n * (256 ** (3 - idx))
    return ipaddress.IPv4Address(addr)


def canonical_host(raw_host: str) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    host = _INNER_TAB_NL_RE.sub("", str(raw_host or "").strip()).rstrip(".")
    if not host:
        return "", None
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1]
        try:
            ip6 = ipaddress.IPv6Address(inner)
            if ip6.ipv4_mapped is not None:
                return str(ip6.ipv4_mapped), ip6.ipv4_mapped
            return f"[{ip6.compressed}]", ip6
        except ValueError:
            return "", None
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                return str(ip.ipv4_mapped), ip.ipv4_mapped
            return f"[{ip.compressed}]", ip
        return str(ip), ip
    except ValueError:
        pass
    ip4 = _parse_nonstandard_ipv4(host)
    if ip4 is not None:
        return str(ip4), ip4
    try:
        import idna  # type: ignore
        ascii_host = idna.encode(host, uts46=True).decode("ascii").lower()
    except Exception:
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return "", None
    return ascii_host, None


def _normalize_dot_segments(raw_path: str) -> str:
    if not raw_path:
        return "/"
    segments: list[str] = []
    for seg in raw_path.split("/"):
        decoded = unquote(seg)
        if decoded == "." or seg == "":
            continue
        if decoded == "..":
            if segments:
                segments.pop()
            continue
        segments.append(seg)
    return "/" + "/".join(segments)


def parse_canonical_url(raw_url: str) -> CanonicalURL:
    cleaned = _C0_AND_SPACE_RE.sub("", str(raw_url or ""))
    cleaned = _INNER_TAB_NL_RE.sub("", cleaned)
    if not cleaned:
        raise ValueError("URL is empty.")
    # WHATWG special-scheme backslash normalization closes https://evil.com\@allowed.com bypasses.
    if "://" in cleaned:
        scheme_part, rest = cleaned.split("://", 1)
        if scheme_part.lower() in {"http", "https", "ws", "wss", "ftp", "file"}:
            cleaned = f"{scheme_part}://{rest.replace(chr(92), '/')}"
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if not scheme:
        raise ValueError("URL requires an explicit scheme.")
    if scheme in {"file", "javascript", "data", "vbscript"}:
        return CanonicalURL(scheme=scheme, host="", port=None, path=_normalize_dot_segments(parts.path), url=cleaned)
    host_str, ip_obj = canonical_host(parts.hostname or "")
    if not host_str:
        raise ValueError(f"URL has invalid or empty host: {raw_url!r}")
    port = parts.port
    norm_path = _normalize_dot_segments(parts.path)
    netloc = f"{host_str}:{port}" if port is not None else host_str
    rebuilt = urlunsplit((scheme, netloc, norm_path, parts.query, ""))
    return CanonicalURL(scheme=scheme, host=host_str, port=port, path=norm_path, url=rebuilt, ip=ip_obj)


def _pattern_matches(pattern: str, url: CanonicalURL) -> bool:
    pat = str(pattern or "").strip().lower()
    if not pat:
        return False
    pat_scheme = ""
    pat_port: int | None = None
    path_prefix = ""
    if "://" in pat:
        p_parts = urlsplit(pat)
        pat_scheme = p_parts.scheme.lower()
        pat_host = p_parts.hostname or ""
        try:
            pat_port = p_parts.port
        except ValueError:
            return False
        path_prefix = _normalize_dot_segments(p_parts.path) if p_parts.path else ""
    else:
        host_part = pat
        if "/" in pat:
            host_part, path_part = pat.split("/", 1)
            path_prefix = _normalize_dot_segments("/" + path_part)
        if not host_part.startswith("[") and host_part.count(":") == 1:
            h_only, p_str = host_part.rsplit(":", 1)
            if p_str.isdigit():
                host_part = h_only
                pat_port = int(p_str)
        pat_host = host_part

    if pat_scheme and url.scheme != pat_scheme:
        return False
    if pat_port is not None and url.port != pat_port:
        return False

    host_ok = False
    if pat_host.startswith("*."):
        suffix, _ = canonical_host(pat_host[2:])
        host_ok = bool(suffix) and (url.host == suffix or url.host.endswith("." + suffix))
    else:
        pat_canon, _ = canonical_host(pat_host)
        host_ok = bool(pat_canon) and url.host == pat_canon

    if not host_ok:
        return False
    if path_prefix and path_prefix != "/":
        return url.path == path_prefix or url.path.startswith(path_prefix.rstrip("/") + "/")
    return True


class DomainPolicy:
    """Fail-closed WHATWG URL/domain guardrail (deny > private-IP block > allow)."""

    def __init__(
        self,
        *,
        allowed_domains: tuple[str, ...] | list[str] = (),
        prohibited_domains: tuple[str, ...] | list[str] = (),
        allowed_schemes: frozenset[str] = _DEFAULT_ALLOWED_SCHEMES,
        block_private_ips: bool = False,
        block_ip_addresses: bool = False,
    ) -> None:
        self.allowed_domains = tuple(allowed_domains)
        self.prohibited_domains = tuple(prohibited_domains)
        self.allowed_schemes = frozenset(s.lower() for s in allowed_schemes)
        self.block_private_ips = bool(block_private_ips)
        self.block_ip_addresses = bool(block_ip_addresses)

    def evaluate(self, raw_url: str) -> DomainDecision:
        try:
            canon = parse_canonical_url(raw_url)
        except ValueError as exc:
            return DomainDecision(False, f"Invalid URL: {exc}", None)
        if canon.scheme not in self.allowed_schemes:
            return DomainDecision(False, f"Scheme {canon.scheme!r} is not allowed.", canon)
        if canon.ip is not None:
            if self.block_ip_addresses:
                return DomainDecision(False, f"Direct IP access ({canon.host}) is prohibited.", canon)
            if self.block_private_ips and (not canon.ip.is_global or canon.ip.is_multicast):
                return DomainDecision(False, f"Private/loopback IP ({canon.host}) is prohibited.", canon)
        elif self.block_private_ips and (canon.host == "localhost" or canon.host.endswith(".localhost")):
            return DomainDecision(False, f"Private/loopback host ({canon.host}) is prohibited.", canon)
        if any(_pattern_matches(p, canon) for p in self.prohibited_domains):
            return DomainDecision(False, f"Target {canon.url} matches prohibited domain policy.", canon)
        if self.allowed_domains and not any(_pattern_matches(p, canon) for p in self.allowed_domains):
            return DomainDecision(False, f"Target {canon.host} is not in allowed_domains.", canon)
        return DomainDecision(True, "allowed", canon)


__all__ = ["CanonicalURL", "DomainDecision", "DomainPolicy", "canonical_host", "parse_canonical_url"]
