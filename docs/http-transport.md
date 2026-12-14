# HTTP transport

Project-owned HTTP/HTTPS requests use the existing
`src.providers.curl_transport.CurlHttpTransport`. There is one public transport;
`curl_stream.py` contains its SSE process loop and `curl_types.py` its shared
response/error contracts. Do not add another HTTP client or compatibility shim.

`request` accepts explicit method, byte body, headers, connection/total timeouts,
redirect policy, proxy policy, optional cookie file and response-size bound.
An explicit `ca_file` supplies a PEM trust bundle for an HTTPS request through
curl's `--cacert`; it never installs certificates into the operating system.
Responses expose `content` bytes, UTF-8 `body`, lowercase headers, status and
`json()`. HTTP error responses remain available; call `raise_for_status()` where
the caller wants an exception. Requests are not automatically retried. Existing
provider JSON/SSE entry points remain on this same transport.

`request_async` runs the same exchange and cancels/reaps its curl process before
returning cancellation. Portal sessions use private temporary cookie files and
serialize exchanges. Cookie selection for WebSocket upgrades respects domain,
path, expiration and Secure. WebSockets and WebRTC retain their own transports.

TLS chain and hostname verification stay enabled. On Windows, the private-CA
portal explicitly requests curl's `--ssl-revoke-best-effort`: its CA has no CRL
distribution point. This tolerates missing revocation information while retaining
certificate validation and checks of available revocation information. Other
HTTP calls retain curl's default revocation policy. No `--insecure` fallback is
used. See https://curl.se/docs/manpage.html#--ssl-revoke-best-effort.

HTTP requests ignore curl configuration files; loopback and explicit
`trust_env=False` calls bypass proxies. SSE calls retain provider concurrency,
stream inactivity timeout and cancellation behavior. Ordinary exchanges have a
total deadline; active SSE streams use an inactivity deadline instead.

SSE callers may additionally pass `first_byte_timeout_sec` to limit the initial
wait for response body bytes independently of the stream's inactivity deadline.
Provider `firstByteTimeoutMs` configures this for OpenAI Responses and the
CLI/public gateway. Queue time is excluded. Once the first body bytes arrive,
only the original stream inactivity deadline applies; this is not a total
generation deadline. Diagnostics record initial expiry as `first_byte_timeout`.

Before client output or tool execution begins, native curl timeout (exit 28)
and application-enforced first-byte, stream-idle and request deadlines trigger
the same alternate-device routing as overloads. Timeouts retain an explicit
typed phase rather than being inferred from error text. Each peer is tried at
most once; a timeout on one peer advances to the next available peer. Once
output/tool execution starts, partial responses are not automatically replayed.
`GET /api/gateway/egress` is readable without a local/owner permission gate so
LAN and remote viewers can inspect routing devices and outcomes.

Peer exits are ordered by their latest confirmed forwarding result: completed
requests are preferred, untested exits follow, and connection/unavailable or
overload failures are demoted. Consecutive failures break ties among demoted
exits. Demoted exits remain eligible and a subsequent success promotes them
again. Ranking is reconstructed from the persistent egress journal at startup
and updated after each terminal result; routing reads an in-memory snapshot.
Cancellation, restart and ambiguous delivery do not count as an exit failure.
The routing panel shows each exit's priority, latest result and failure streak.

`open_tcp_tunnel` supplies the peer egress byte connection through this same
transport. `curl_proxy.py` retains the existing Windows/environment proxy policy;
`curl_tunnel.py` negotiates HTTP/HTTPS CONNECT or SOCKS4/5 without terminating
destination TLS. HTTPS destinations use `https_proxy`/`HTTPS_PROXY`, then
`all_proxy`/`ALL_PROXY`, or the existing Windows user proxy fallback, and respect
`no_proxy`/`NO_PROXY`. Proxy failures never trigger a direct-connection fallback.
The peer validates every local DNS result as public before connecting. Direct
connections and `socks4`/`socks5` use a checked numeric address; HTTP/HTTPS
CONNECT and `socks4a`/`socks5h` pass the original hostname to the configured proxy,
matching curl's DNS and domain-routing behavior. Origin curl still verifies the original hostname,
SNI and certificate through the byte tunnel. An HTTPS proxy also verifies its
own outer TLS certificate. No model timeout or retry trigger changes here.

Configured proxies are part of the trusted local network configuration: when
they resolve a hostname, the final address cannot be pinned or independently
checked by AgentPark. The local public-address precheck still rejects private,
mixed public/private and mapped answers before contacting any proxy, but cannot
guarantee the proxy's DNS returns the same address. No external DNS service is
added. This deliberately matches ordinary model requests, including proxies
whose domain routing differs from routing a numeric CONNECT destination.

`tests/test_http_transport_boundary.py` rejects alternate HTTP client imports in
project runtime and deployment code. URL parsing/file-URI conversion, test
clients and third-party SDK internals are outside this boundary. SDKs such as
MCP can still install/use httpx internally.

Run transport integration tests with:

```
python -m pytest tests/test_http_transport_boundary.py tests/test_curl_http_integration.py tests/test_curl_transport.py tests/test_curl_tunnel.py tests/test_peer_egress.py -q
```

These tests use loopback servers and cover binary payloads, HTTP errors,
redirects, cookies, proxy bypass, response bounds, cancellation and SSE behavior.
