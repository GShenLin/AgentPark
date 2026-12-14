"""Byte tunnels for CurlHttpTransport, using its existing proxy policy.

Only proxy negotiation happens here. The caller owns destination validation and
TLS to the destination. Configured proxies are trusted to resolve hostnames,
just as they are for ordinary curl requests; direct sockets use a checked IP.
"""
import asyncio
import base64
from ipaddress import ip_address, ip_network
import os
import ssl
from urllib.parse import unquote, urlsplit


def _bypasses_proxy(host: str) -> bool:
    # Like curl, prefer a nonempty lowercase value, then try the uppercase one.
    rules = os.environ.get("no_proxy") or os.environ.get("NO_PROXY", "")
    if rules.strip() == "*":
        return True
    host = host.lower().rstrip(".")
    for rule in rules.split(","):
        rule = rule.strip().lower().lstrip(".").rstrip(".")
        if not rule:
            continue
        if host == rule or host.endswith("." + rule):
            return True
        try:
            if ip_address(host) in ip_network(rule, strict=False):
                return True
        except ValueError:
            continue
    return False


async def _http_connect(reader, writer, address, port, proxy):
    authority = f"[{address}]:{port}" if ":" in address else f"{address}:{port}"
    headers = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
    if proxy.username is not None:
        credentials = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
        token = base64.b64encode(credentials.encode()).decode("ascii")
        headers.append("Proxy-Authorization: Basic " + token)
    writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
    await writer.drain()
    # StreamReader's limit bounds the proxy headers. readuntil leaves any
    # following tunnel bytes in the buffer, including coalesced TLS records.
    for _ in range(5):
        head = await reader.readuntil(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].split()
        if len(status) < 2 or status[0] not in {b"HTTP/1.0", b"HTTP/1.1"}:
            raise OSError("Invalid HTTP proxy CONNECT response.")
        if len(status[1]) != 3 or not status[1].isdigit():
            raise OSError("Invalid HTTP proxy CONNECT status.")
        code = int(status[1])
        if 200 <= code < 300:
            return
        if not 100 <= code < 200:
            # Never include proxy response text or credentials in diagnostics.
            raise OSError(f"HTTP proxy CONNECT failed (status {code}).")
    raise OSError("Too many informational HTTP proxy responses.")


async def _socks_connect(reader, writer, address, hostname, port, proxy):
    ip = ip_address(address)
    username = unquote(proxy.username or "").encode()
    password = unquote(proxy.password or "").encode()
    if proxy.scheme in {"socks4", "socks4a"}:
        if (proxy.scheme == "socks4" and ip.version != 4) or b"\x00" in username:
            raise OSError("SOCKS4 requires IPv4 and a valid user ID.")
        destination = b"\x00\x00\x00\x01" if proxy.scheme == "socks4a" else ip.packed
        request = b"\x04\x01" + port.to_bytes(2, "big") + destination + username + b"\x00"
        if proxy.scheme == "socks4a":
            request += hostname.encode("idna") + b"\x00"
        writer.write(request)
        await writer.drain()
        response = await reader.readexactly(8)
        if response[:2] != b"\x00\x5a":
            raise OSError("SOCKS4 proxy CONNECT failed.")
        return
    authenticated = proxy.username is not None
    if len(username) > 255 or len(password) > 255:
        raise OSError("SOCKS5 credentials exceed the protocol limit.")
    writer.write(b"\x05\x02\x00\x02" if authenticated else b"\x05\x01\x00")
    await writer.drain()
    version, method = await reader.readexactly(2)
    if version != 5 or method not in ({0, 2} if authenticated else {0}):
        raise OSError("SOCKS5 proxy rejected authentication methods.")
    if method == 2:
        writer.write(b"\x01" + bytes([len(username)]) + username + bytes([len(password)]) + password)
        await writer.drain()
        if await reader.readexactly(2) != b"\x01\x00":
            raise OSError("SOCKS5 proxy authentication failed.")
    if proxy.scheme == "socks5h":
        encoded_host = hostname.encode("idna")
        destination = b"\x03" + bytes([len(encoded_host)]) + encoded_host
    else:
        destination = bytes([1 if ip.version == 4 else 4]) + ip.packed
    writer.write(b"\x05\x01\x00" + destination + port.to_bytes(2, "big"))
    await writer.drain()
    version, result, reserved, kind = await reader.readexactly(4)
    if (version, result, reserved) != (5, 0, 0):
        raise OSError("SOCKS5 proxy CONNECT failed.")
    if kind == 1:
        size = 4
    elif kind == 4:
        size = 16
    elif kind == 3:
        size = (await reader.readexactly(1))[0]
    else:
        raise OSError("Invalid SOCKS5 proxy address type.")
    await reader.readexactly(size + 2)


class CurlTunnelMixin:
    @classmethod
    def _tunnel_proxy_url(cls, url: str) -> str:
        if cls._url_is_loopback(url) or _bypasses_proxy(urlsplit(url).hostname or ""):
            return ""
        args = cls._curl_proxy_args(url)
        if "--proxy" in args:
            return args[args.index("--proxy") + 1]
        # Like curl, HTTPS uses https_proxy/HTTPS_PROXY, then all_proxy/ALL_PROXY.
        # HTTP_PROXY is not a proxy for an HTTPS destination.
        return next((os.environ[key].strip() for key in
                     ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
                     if os.environ.get(key, "").strip()), "")

    async def open_tcp_tunnel(self, *, url: str, address: str, family: int,
                              connect_timeout: float) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to an HTTPS endpoint without terminating destination TLS.

        Honor the same environment/system proxy as curl. Failed proxy setup is
        an error, never permission to bypass that proxy with a direct socket.
        HTTP CONNECT, SOCKS4a and SOCKS5h delegate DNS to that trusted proxy;
        direct connections and local-DNS SOCKS modes use the checked address.
        """
        target = urlsplit(url)
        if (target.scheme != "https" or not target.hostname or target.port not in (None, 443)
                or target.username is not None or target.password is not None):
            raise ValueError("TCP tunnels require an HTTPS destination on port 443.")
        address = str(ip_address(address))
        proxy_url = self._tunnel_proxy_url(url)
        writer = None
        try:
            async with asyncio.timeout(connect_timeout):
                if not proxy_url:
                    return await asyncio.open_connection(address, 443, family=family)
                proxy = urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
                if proxy.scheme not in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}:
                    raise OSError("Unsupported egress proxy scheme.")
                if not proxy.hostname:
                    raise OSError("Invalid egress proxy address.")
                default_port = 443 if proxy.scheme == "https" else 1080
                tls = ssl.create_default_context() if proxy.scheme == "https" else None
                reader, writer = await asyncio.open_connection(
                    proxy.hostname, proxy.port or default_port, ssl=tls,
                )
                if proxy.scheme in {"http", "https"}:
                    await _http_connect(reader, writer, target.hostname.encode("idna").decode("ascii"), 443, proxy)
                else:
                    await _socks_connect(reader, writer, address, target.hostname, 443, proxy)
                return reader, writer
        except BaseException as exc:
            if writer is not None:
                writer.close()
                # Abort as well: cancellation must not leave an HTTPS proxy
                # waiting for its outer TLS close_notify handshake.
                writer.transport.abort()
            if isinstance(exc, ssl.SSLError):
                raise
            if isinstance(exc, (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError)):
                raise OSError("Invalid or incomplete egress proxy handshake.") from None
            raise
