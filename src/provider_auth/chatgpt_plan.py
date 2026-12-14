"""Sign in with ChatGPT for a locally hosted agent, using its own registration."""
import base64
import hashlib
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.providers.curl_transport import CurlHttpTransport
from .store import get_account, provider_auth_dir, save_account

PROVIDER = "chatgpt-plan"
ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_refresh_lock = threading.Lock()


class ModelAuthorizationError(ValueError):
    """A user-facing authorization error containing no credential material."""


def host_id():
    path = Path(provider_auth_dir(PROVIDER)) / "host-id"
    path.parent.mkdir(parents=True, exist_ok=True)

    def read_or_create():
        if not path.exists():
            atomic_write_text(str(path), uuid.uuid4().urn)
        return uuid.UUID(path.read_text(encoding="utf-8")).urn

    return run_with_interprocess_lock(str(path) + ".lock", read_or_create)


def challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()


def _json(url, *, form=None, bearer=None, timeout=25):
    headers = {"Accept": "application/json"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    if form:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    result = CurlHttpTransport().request(url=url, method="POST" if form else "GET", headers=headers,
                                         body=urlencode(form).encode() if form else None, follow_redirects=False,
                                         timeout_sec=timeout, max_response_bytes=2_000_000)
    if result.status_code != 200:
        raise ModelAuthorizationError(f"OpenAI {url.split('/')[-1]} returned HTTP {result.status_code}.")
    return result.json()


def auth_url(redirect, state, nonce, verifier, account):
    params = {"client_id": "dynamic_agent_client", "agent_name_hint": "AgentPark",
              "ext_agent_host_id": host_id(), "redirect_uri": redirect, "response_type": "code",
              "scope": SCOPES, "resource": RESOURCE, "state": state, "nonce": nonce,
              "code_challenge": challenge(verifier), "code_challenge_method": "S256"}
    if account:
        params.pop("agent_name_hint")
        params.update(client_id=account.credential["client_id"])
    return ISSUER + "/api/accounts/authorize?" + urlencode(params)


def _credentials(tokens, client, previous=None):
    previous = previous or {}
    scope = tokens.get("scope", previous.get("scope", ""))
    if not isinstance(scope, str) or not {"resource.invoke", "chatgpt.tokens.use.direct"}.issubset(scope.split()):
        raise ModelAuthorizationError("此账号未授予 ChatGPT 套餐推理权限。")
    if (not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]
            or not (tokens.get("refresh_token") or previous.get("refresh_token"))
            or str(tokens.get("token_type", "")).lower() != "bearer"):
        raise ModelAuthorizationError("OpenAI 未返回所需的 Bearer 凭证。")
    return {**previous, **{k: tokens[k] for k in ("access_token", "refresh_token", "id_token") if tokens.get(k)},
            "scope": scope, "client_id": client, "expires_at": time.time() + int(tokens["expires_in"])}


def finish(code, client, redirect, verifier, nonce, previous):
    import jwt
    if not client or client == "dynamic_agent_client" or (previous and client != previous.credential["client_id"]):
        raise ModelAuthorizationError("OpenAI 返回的客户端注册信息缺失或不匹配。")
    tokens = _json(ISSUER + "/api/accounts/oauth/token", form={
        "grant_type": "authorization_code", "client_id": client, "code": code, "redirect_uri": redirect,
        "code_verifier": verifier, "resource": RESOURCE})
    credential = _credentials(tokens, client)
    discovery = _json(ISSUER + "/.well-known/openid-configuration")
    if discovery["issuer"] != ISSUER or not discovery["jwks_uri"].startswith(ISSUER + "/"):
        raise ModelAuthorizationError("OpenAI 返回的签发者信息不匹配。")
    keys = jwt.PyJWKSet.from_dict(_json(discovery["jwks_uri"]))
    token = credential["id_token"]
    key = keys[jwt.get_unverified_header(token)["kid"]]
    claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=client, issuer=ISSUER,
                        options={"require": ["exp", "sub", "nonce", "aud", "iss"]})
    if claims["nonce"] != nonce or (previous and previous.identity != claims["sub"] + ":" + client):
        raise ModelAuthorizationError("OpenAI 返回的登录身份与本次授权不匹配。")
    available = models(credential["access_token"])
    account = save_account(PROVIDER, kind="oauth", credential=credential, identity=claims["sub"] + ":" + client,
                           alias=claims.get("email") or "ChatGPT", activate=False)
    return account, available


def access_token(account_id):
    with _refresh_lock:
        account = get_account(PROVIDER, account_id)
        if not account:
            raise ValueError("请先在手机上授权 ChatGPT 账号。")
        creds = account.credential
        if creds["expires_at"] <= time.time() + 60:
            tokens = _json(ISSUER + "/api/accounts/oauth/token", form={"grant_type": "refresh_token",
                           "client_id": creds["client_id"], "refresh_token": creds["refresh_token"], "resource": RESOURCE})
            creds = _credentials(tokens, creds["client_id"], creds)
            save_account(PROVIDER, kind="oauth", credential=creds, identity=account.identity,
                         alias=account.alias, activate=False)
        return creds["access_token"]


def models(token, *, timeout=25):
    rows = _json(RESOURCE + "/models", bearer=token, timeout=timeout)["models"]
    available = [row["slug"] for row in rows if row["visibility"] == "list"]
    if not available:
        raise ModelAuthorizationError("此 ChatGPT 账号尚无可用于 AgentPark 的模型。")
    return available
