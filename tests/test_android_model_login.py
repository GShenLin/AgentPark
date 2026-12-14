import http.client
import json
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from src.provider_auth import chatgpt_plan
from src.web_backend.android_model_login import LoginRequest, _Attempt


def test_callback_rejects_unrelated_state_and_accepts_one_consent(monkeypatch):
    monkeypatch.setattr(chatgpt_plan, "host_id", lambda: "urn:uuid:00000000-0000-4000-8000-000000000000")
    attempt = _Attempt(LoginRequest())
    monkeypatch.setattr(attempt, "complete", lambda params: None)
    target = urlsplit(attempt.redirect)
    params = parse_qs(urlsplit(attempt.url()).query)
    assert params["code_challenge"] == [chatgpt_plan.challenge(attempt.verifier)]
    worker = threading.Thread(target=attempt.run, daemon=True)
    worker.start()

    def callback(state):
        with_connection = http.client.HTTPConnection(target.hostname, target.port, timeout=2)
        try:
            with_connection.request("GET", target.path + "?" + urlencode({"state": state, "code": "test"}))
            return with_connection.getresponse().status
        finally:
            with_connection.close()

    assert callback("other-attempt") == 400
    assert attempt.phase == "waiting"
    assert callback(attempt.state) == 200
    worker.join(3)
    assert attempt.phase == "ready" and not worker.is_alive()


@pytest.mark.parametrize("invalid", [None, "nonce", "signature", "scope", "models"])
def test_chatgpt_validates_authority_before_storing_account(monkeypatch, tmp_path, invalid):
    from src.provider_auth import store
    monkeypatch.setattr(store, "get_workspace_root", lambda: str(tmp_path))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client, nonce = "oaiapp_test", "expected-nonce"
    claims = {"iss": chatgpt_plan.ISSUER, "aud": client, "sub": "subject",
              "nonce": "wrong" if invalid == "nonce" else nonce, "exp": int(time.time()) + 120}
    signing = rsa.generate_private_key(public_exponent=65537, key_size=2048) if invalid == "signature" else key
    id_token = jwt.encode(claims, signing, algorithm="RS256", headers={"kid": "test"})
    jwks = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))

    def response(url, *, form=None, bearer=None, timeout=25):
        if url.endswith("/token"):
            assert form["client_id"] == client and form["code_verifier"] == "verifier"
            return {"access_token": "access", "token_type": "Bearer", "refresh_token": "refresh", "id_token": id_token,
                    "scope": "openid" if invalid == "scope" else chatgpt_plan.SCOPES, "expires_in": 120}
        if url.endswith("/openid-configuration"):
            return {"issuer": chatgpt_plan.ISSUER, "jwks_uri": chatgpt_plan.ISSUER + "/keys"}
        if url.endswith("/keys"):
            return {"keys": [{**jwks, "kid": "test", "alg": "RS256"}]}
        assert url == chatgpt_plan.RESOURCE + "/models" and bearer == "access"
        return {"models": [{"slug": "available", "visibility": "hide" if invalid == "models" else "list"}]}

    monkeypatch.setattr(chatgpt_plan, "_json", response)
    args = ("code", client, "http://127.0.0.1:1234/auth/callback", "verifier", nonce, None)
    if invalid:
        with pytest.raises((ValueError, jwt.InvalidTokenError)):
            chatgpt_plan.finish(*args)
        assert not list(tmp_path.rglob("accounts.json"))
    else:
        account, models = chatgpt_plan.finish(*args)
        assert account.identity == "subject:" + client and models == ["available"]
        assert chatgpt_plan.access_token(account.id) == "access"
