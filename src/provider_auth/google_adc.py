"""Google Cloud / Vertex AI Application Default Credentials (ADC) support."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any
import urllib.parse

from src.providers.curl_transport import CurlHttpError, CurlHttpTransport, CurlTransportError

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
DEFAULT_VERTEX_LOCATION = "us-central1"
_TOKEN_EXPIRY_MARGIN_SEC = 60.0


class GoogleAdcError(RuntimeError):
    """Raised when Google ADC discovery or OAuth token exchange fails."""


@dataclass(frozen=True)
class GoogleAdcCredentials:
    access_token: str
    expires_at: float
    quota_project_id: str
    source: str
    credential_type: str


_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: dict[tuple[str, str], GoogleAdcCredentials] = {}


def default_adc_file_path() -> Path:
    """Return the standard gcloud Application Default Credentials JSON path."""
    if os.name == "nt":
        appdata = str(os.environ.get("APPDATA") or "").strip()
        if appdata:
            return Path(appdata) / "gcloud" / "application_default_credentials.json"
        return Path.home() / "AppData" / "Roaming" / "gcloud" / "application_default_credentials.json"
    return Path.home() / ".config" / "gcloud" / "application_default_credentials.json"


def _resolve_adc_file(config: dict[str, Any] | None = None) -> Path | None:
    cfg = config if isinstance(config, dict) else {}
    explicit = str(cfg.get("googleCredentialsPath") or "").strip()
    if explicit:
        path = Path(os.path.expanduser(explicit))
        if not path.is_file():
            raise GoogleAdcError(f"Configured googleCredentialsPath does not exist: {path}")
        return path
    env_path = str(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if env_path:
        path = Path(os.path.expanduser(env_path))
        if not path.is_file():
            raise GoogleAdcError(f"GOOGLE_APPLICATION_CREDENTIALS file does not exist: {path}")
        return path
    standard = default_adc_file_path()
    return standard if standard.is_file() else None


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_service_account_jwt(private_key_pem: str, *, client_email: str, token_uri: str, scope: str) -> str:
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:
        raise GoogleAdcError(
            "Service-account ADC signing requires 'cryptography' in Python environment."
        ) from exc
    now = int(time.time())
    header = _base64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims = {
        "iss": client_email,
        "scope": scope,
        "aud": token_uri,
        "iat": now,
        "exp": now + 3600,
    }
    payload = _base64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    private_key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
    return f"{header}.{payload}.{_base64url(signature)}"


def _post_token_form(url: str, params: dict[str, str]) -> dict[str, Any]:
    body = urllib.parse.urlencode(params).encode("utf-8")
    try:
        response = CurlHttpTransport().request(
            url=url,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=body,
            timeout_sec=30.0,
        )
        response.raise_for_status()
    except CurlHttpError as exc:
        detail = exc.content.decode("utf-8", errors="replace").strip()
        raise GoogleAdcError(f"Google OAuth token exchange failed (HTTP {exc.status_code}): {detail}") from exc
    except CurlTransportError as exc:
        raise GoogleAdcError(f"Google OAuth token exchange network error: {exc}") from exc
    try:
        payload = json.loads(response.content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GoogleAdcError("Google OAuth token endpoint returned invalid JSON.") from exc
    if not isinstance(payload, dict) or not str(payload.get("access_token") or "").strip():
        raise GoogleAdcError("Google OAuth token endpoint response omitted access_token.")
    return payload


def _exchange_authorized_user(data: dict[str, Any], *, source: str) -> GoogleAdcCredentials:
    client_id = str(data.get("client_id") or "").strip()
    client_secret = str(data.get("client_secret") or "").strip()
    refresh_token = str(data.get("refresh_token") or "").strip()
    if not client_id or not client_secret or not refresh_token:
        raise GoogleAdcError(f"Authorized-user ADC file {source} is missing client_id, client_secret, or refresh_token.")
    token_uri = str(data.get("token_uri") or GOOGLE_TOKEN_URI).strip() or GOOGLE_TOKEN_URI
    token_data = _post_token_form(
        token_uri,
        {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        },
    )
    expires_in = float(token_data.get("expires_in") or 3600)
    return GoogleAdcCredentials(
        access_token=str(token_data["access_token"]).strip(),
        expires_at=time.time() + expires_in,
        quota_project_id=str(data.get("quota_project_id") or "").strip(),
        source=source,
        credential_type="authorized_user",
    )


def _exchange_service_account(data: dict[str, Any], *, source: str) -> GoogleAdcCredentials:
    client_email = str(data.get("client_email") or "").strip()
    private_key = str(data.get("private_key") or "").strip()
    if not client_email or not private_key:
        raise GoogleAdcError(f"Service-account ADC file {source} is missing client_email or private_key.")
    token_uri = str(data.get("token_uri") or GOOGLE_TOKEN_URI).strip() or GOOGLE_TOKEN_URI
    assertion = _sign_service_account_jwt(
        private_key,
        client_email=client_email,
        token_uri=token_uri,
        scope=CLOUD_PLATFORM_SCOPE,
    )
    token_data = _post_token_form(
        token_uri,
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
    )
    expires_in = float(token_data.get("expires_in") or 3600)
    project_id = str(data.get("quota_project_id") or data.get("project_id") or "").strip()
    return GoogleAdcCredentials(
        access_token=str(token_data["access_token"]).strip(),
        expires_at=time.time() + expires_in,
        quota_project_id=project_id,
        source=source,
        credential_type="service_account",
    )


def _acquire_from_gcloud_cli() -> GoogleAdcCredentials | None:
    gcloud = shutil.which("gcloud")
    if not gcloud:
        return None
    try:
        completed = subprocess.run(
            [gcloud, "auth", "application-default", "print-access-token"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    token = str(completed.stdout or "").strip()
    if completed.returncode != 0 or not token:
        return None
    return GoogleAdcCredentials(
        access_token=token,
        expires_at=time.time() + 1800.0,
        quota_project_id="",
        source="gcloud:application-default",
        credential_type="gcloud_cli",
    )


def acquire_google_adc_credentials(
    config: dict[str, Any] | None = None,
    *,
    force_refresh: bool = False,
) -> GoogleAdcCredentials:
    """Resolve a fresh Google OAuth access token from Application Default Credentials."""
    adc_file = _resolve_adc_file(config)
    if adc_file is not None:
        raw_text = adc_file.read_text(encoding="utf-8")
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise GoogleAdcError(f"Invalid Google ADC JSON file {adc_file}: {exc}") from exc
        if not isinstance(payload, dict):
            raise GoogleAdcError(f"Google ADC JSON file {adc_file} must be an object.")
        fingerprint = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]
        cache_key = (str(adc_file.resolve()), fingerprint)
        if not force_refresh:
            with _CACHE_LOCK:
                cached = _TOKEN_CACHE.get(cache_key)
                if cached and cached.expires_at - time.time() > _TOKEN_EXPIRY_MARGIN_SEC:
                    return cached
        cred_type = str(payload.get("type") or "").strip()
        if cred_type == "authorized_user":
            fresh = _exchange_authorized_user(payload, source=str(adc_file))
        elif cred_type == "service_account":
            fresh = _exchange_service_account(payload, source=str(adc_file))
        else:
            raise GoogleAdcError(
                f"Unsupported Google ADC credential type {cred_type or '<empty>'!r} in {adc_file}."
            )
        with _CACHE_LOCK:
            _TOKEN_CACHE[cache_key] = fresh
        return fresh

    cache_key = ("gcloud:application-default", "cli")
    if not force_refresh:
        with _CACHE_LOCK:
            cached = _TOKEN_CACHE.get(cache_key)
            if cached and cached.expires_at - time.time() > _TOKEN_EXPIRY_MARGIN_SEC:
                return cached
    cli_creds = _acquire_from_gcloud_cli()
    if cli_creds is not None:
        with _CACHE_LOCK:
            _TOKEN_CACHE[cache_key] = cli_creds
        return cli_creds

    raise GoogleAdcError(
        "No Google Application Default Credentials found. "
        "Run 'gcloud auth application-default login' or configure googleCredentialsPath / GOOGLE_APPLICATION_CREDENTIALS."
    )


def resolve_vertex_base_url(config: dict[str, Any], *, quota_project_id: str = "") -> str:
    """Resolve Vertex AI `publishers/google` endpoint URL from config or ADC metadata."""
    explicit = str(config.get("baseUrl") or "").strip().rstrip("/")
    if explicit:
        return explicit
    project = str(
        config.get("vertexProject")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("GCLOUD_PROJECT")
        or quota_project_id
        or ""
    ).strip()
    if not project:
        raise GoogleAdcError(
            "Vertex AI requires vertexProject (or GOOGLE_CLOUD_PROJECT / ADC quota_project_id) or an explicit baseUrl."
        )
    location = str(
        config.get("vertexLocation")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or DEFAULT_VERTEX_LOCATION
    ).strip() or DEFAULT_VERTEX_LOCATION
    if location == "global":
        return f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/publishers/google"
    return f"https://{location}-aiplatform.googleapis.com/v1/projects/{project}/locations/{location}/publishers/google"


def resolve_vertex_adc_request(
    config: dict[str, Any],
    *,
    force_refresh: bool = False,
) -> tuple[str, dict[str, str]]:
    """Return `(base_url, auth_headers)` for Vertex AI `generateContent` HTTP calls."""
    creds = acquire_google_adc_credentials(config, force_refresh=force_refresh)
    base_url = resolve_vertex_base_url(config, quota_project_id=creds.quota_project_id)
    headers = {"Authorization": f"Bearer {creds.access_token}"}
    quota_project = str(config.get("vertexProject") or creds.quota_project_id or "").strip()
    if quota_project:
        headers["x-goog-user-project"] = quota_project
    return base_url, headers


def google_adc_status(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Inspect local Google ADC availability without failing on missing credentials."""
    try:
        path = _resolve_adc_file(config)
    except GoogleAdcError as exc:
        return {"available": False, "source": "", "credentialType": "", "error": str(exc)}
    if path is not None:
        return {"available": True, "source": str(path), "credentialType": "adc_file", "error": ""}
    if shutil.which("gcloud"):
        return {"available": True, "source": "gcloud:application-default", "credentialType": "gcloud_cli", "error": ""}
    return {
        "available": False,
        "source": str(default_adc_file_path()),
        "credentialType": "",
        "error": "ADC file not found",
    }


__all__ = [
    "CLOUD_PLATFORM_SCOPE",
    "DEFAULT_VERTEX_LOCATION",
    "GOOGLE_TOKEN_URI",
    "GoogleAdcCredentials",
    "GoogleAdcError",
    "acquire_google_adc_credentials",
    "default_adc_file_path",
    "google_adc_status",
    "resolve_vertex_adc_request",
    "resolve_vertex_base_url",
]
