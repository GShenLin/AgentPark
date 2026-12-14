import time

from src.providers.curl_transport import CurlHttpError, CurlHttpTransport, CurlTransportError

from .codex_oauth import CodexOAuthError, CodexRecoveryError
from .credentials import resolve_provider_request_credentials
from .store import get_account


class CodexQuotaError(RuntimeError):
    pass


def _request_quota(headers: dict) -> object:
    return CurlHttpTransport().request(
        url="https://chatgpt.com/backend-api/wham/usage",
        headers={**headers, "Accept": "application/json"},
        timeout_sec=12,
        connect_timeout=8,
        follow_redirects=False,
    ).raise_for_status().json()


def _parse_quota_response(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise CodexQuotaError("上游返回了无法识别的额度数据。")

    limits = payload.get("rate_limit")
    windows = []
    if isinstance(limits, dict):
        for key in ("primary_window", "secondary_window"):
            window = limits.get(key)
            if not isinstance(window, dict):
                continue
            used = window.get("used_percent")
            duration = window.get("limit_window_seconds")
            reset = window.get("reset_at")
            if type(used) not in (int, float) or not 0 <= used <= 100:
                continue
            windows.append({
                "id": key,
                "remainingPercent": round(100 - used, 2),
                "windowSeconds": duration if type(duration) is int and duration > 0 else None,
                "resetsAt": reset if type(reset) is int and reset > 0 else None,
            })
    return {"windows": windows, "checkedAt": int(time.time())}


def read_codex_quota_for_headers(headers: dict) -> dict:
    try:
        payload = _request_quota(headers)
    except CurlHttpError as exc:
        if exc.status_code == 401:
            raise CodexQuotaError("本机 Codex 访问令牌被上游拒绝（HTTP 401），请先在 Codex 中重新登录或完成一次请求后重试。") from exc
        raise CodexQuotaError(f"上游额度查询返回 HTTP {exc.status_code}。") from exc
    except (CurlTransportError, OSError, ValueError) as exc:
        raise CodexQuotaError("无法读取上游额度，请检查连接后重试。") from exc
    return _parse_quota_response(payload)


def read_codex_quota(account_id: str) -> dict | None:
    account = get_account("openai", account_id)
    if account is None or account.kind != "oauth":
        return None
    config = {"type": "openai", "authMode": "codex", "authAccountId": account_id}
    try:
        credential = resolve_provider_request_credentials(config)
        try:
            payload = _request_quota(credential.headers)
        except CurlHttpError as exc:
            if exc.status_code != 401:
                raise
            renewed = resolve_provider_request_credentials(
                config, rejected_access_token=credential.headers["Authorization"].removeprefix("Bearer "),
            )
            payload = _request_quota(renewed.headers)
    except CodexRecoveryError as exc:
        raise CodexQuotaError(str(exc)) from exc
    except CodexOAuthError as exc:
        raise CodexQuotaError("此账号授权续期失败，请在模型供应商中重新登录该账号。") from exc
    except CurlHttpError as exc:
        if exc.status_code == 401:
            raise CodexQuotaError("此账号续期后仍被上游拒绝，请重新登录。") from exc
        raise CodexQuotaError(f"上游额度查询返回 HTTP {exc.status_code}。") from exc
    except (CurlTransportError, OSError, ValueError) as exc:
        raise CodexQuotaError("无法读取上游额度，请检查连接后重试。") from exc
    return _parse_quota_response(payload)
