"""Proxy-first connection policy for the device coordinator only."""
from __future__ import annotations

import logging
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidProxyStatus, ProxyError
from websockets.proxy import get_proxy
from websockets.uri import parse_uri

from .coordinator_tls import coordinator_ws_options
from .device_installation import DEVICE_ACCOUNTS_CHAT_PROTOCOL, DEVICE_ACCOUNTS_PROTOCOL


LOGGER = logging.getLogger(__name__)


def failure_summary(error: BaseException) -> str:
    """Describe transport failures without exposing proxy URLs or credentials."""
    detail = type(error).__name__
    if isinstance(error, OSError):
        winerror = getattr(error, "winerror", None)
        if winerror is not None:
            detail += f" (WinError {winerror})"
        elif error.errno is not None:
            detail += f" (errno {error.errno})"
    if isinstance(error, InvalidProxyStatus):
        detail += f" (HTTP {error.response.status_code})"
    if isinstance(error, ConnectionClosed):
        detail += f" (received={error.rcvd.code if error.rcvd else None}, sent={error.sent.code if error.sent else None})"
    return detail


class CoordinatorConnectionError(ConnectionError):
    def __init__(self, proxy_error: Exception, direct_error: Exception):
        self.proxy_error = proxy_error
        self.direct_error = direct_error
        super().__init__(f"代理连接失败：{failure_summary(proxy_error)}；"
                         f"直连也失败：{failure_summary(direct_error)}")


def reconnect_message(error: Exception) -> str:
    cause = error.direct_error if isinstance(error, CoordinatorConnectionError) else error
    if isinstance(cause, ssl.SSLCertVerificationError):
        return (
            "授权服务器 TLS 证书不受本机信任（证书验证失败），正在自动重连。"
            "请核对服务器地址、系统时间，或改用公网可信域名 / 配置根证书与公钥指纹。"
        )
    if isinstance(cause, TimeoutError):
        return "授权服务器连接超时，正在自动重连。请检查网络和代理设置。"
    if isinstance(cause, ConnectionRefusedError):
        return "授权服务器拒绝连接，正在自动重连。请核对服务器 IP 并确认服务已启动。"
    return "设备连接已断开，正在自动重连。"


@asynccontextmanager
async def coordinator_connection(url: str, *, tls: ssl.SSLContext | None = None,
                                 chat_protocol: str | None = None) -> AsyncIterator[ClientConnection]:
    # Resolve on every connection cycle, preserving the library's system/env
    # precedence and bypass rules. A restored proxy is preferred next time.
    proxy = get_proxy(parse_uri(url))
    tls_options = coordinator_ws_options(url, tls)
    tls_options["subprotocols"] = (
        [DEVICE_ACCOUNTS_CHAT_PROTOCOL, DEVICE_ACCOUNTS_PROTOCOL, chat_protocol] if chat_protocol
        else [DEVICE_ACCOUNTS_PROTOCOL]
    )
    max_size = 1000000  # Up to 1,000 admitted devices in the pairing directory.
    try:
        connection = await connect(url, proxy=proxy, max_size=max_size, ping_interval=20,
                                   ping_timeout=20, open_timeout=10, close_timeout=5, **tls_options)
    except ssl.SSLError:
        # Certificate / TLS failures aren't a reason to change routes.
        raise
    except (OSError, ProxyError) as proxy_error:
        if proxy is None:
            raise
        LOGGER.warning("Coordinator connection through proxy failed (%s); trying direct once",
                       failure_summary(proxy_error))
        try:
            connection = await connect(url, proxy=None, max_size=max_size, ping_interval=20,
                                   ping_timeout=20, open_timeout=10, close_timeout=5, **tls_options)
        except Exception as direct_error:
            raise CoordinatorConnectionError(proxy_error, direct_error) from direct_error
        LOGGER.warning("Coordinator connected directly after proxy connection failure")

    # Keep authentication and subsequent traffic outside the retry boundary:
    # an error after opening must never replay the session over another route.
    try:
        yield connection
    finally:
        await connection.close()
