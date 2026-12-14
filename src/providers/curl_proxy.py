"""The shared curl environment and Windows user proxy policy."""
import os
from urllib.parse import urlparse


class CurlProxyPolicy:
    _WINDOWS_PROXY_CACHE: str | None = None

    @classmethod
    def _curl_proxy_args(cls, url: str) -> list[str]:
        if cls._url_is_loopback(url):
            return ["--noproxy", "*"]
        proxy_url = cls.system_proxy_if_unconfigured()
        return ["--proxy", proxy_url] if proxy_url else []

    @staticmethod
    def _url_is_loopback(url: str) -> bool:
        try:
            host = (urlparse(str(url or "")).hostname or "").strip().lower()
        except Exception:
            host = ""
        if not host:
            return False
        return host == "localhost" or host == "::1" or host.startswith("127.")

    @classmethod
    def system_proxy_if_unconfigured(cls) -> str:
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
            value = str(os.environ.get(name) or "").strip()
            if value:
                return ""
        if os.name != "nt":
            return ""
        if cls._WINDOWS_PROXY_CACHE is not None:
            return cls._WINDOWS_PROXY_CACHE
        cls._WINDOWS_PROXY_CACHE = cls._read_windows_user_proxy()
        return cls._WINDOWS_PROXY_CACHE

    @staticmethod
    def _read_windows_user_proxy() -> str:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
                proxy_enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0] or 0)
                if not proxy_enabled:
                    return ""
                raw_proxy = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "").strip()
        except Exception:
            return ""
        return CurlProxyPolicy._normalize_windows_proxy(raw_proxy)

    @staticmethod
    def _normalize_windows_proxy(raw_proxy: str) -> str:
        text = str(raw_proxy or "").strip()
        if not text:
            return ""
        selected = ""
        if ";" in text or "=" in text:
            parts = [part.strip() for part in text.split(";") if part.strip()]
            parsed: dict[str, str] = {}
            for part in parts:
                if "=" not in part:
                    continue
                key, value = part.split("=", 1)
                parsed[key.strip().lower()] = value.strip()
            selected = parsed.get("https") or parsed.get("http") or parsed.get("socks") or ""
        else:
            selected = text
        if not selected:
            return ""
        if "://" not in selected:
            selected = f"http://{selected}"
        return selected
