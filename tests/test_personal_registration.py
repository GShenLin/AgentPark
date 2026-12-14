import re
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.peer_network import personal_accounts
from src.peer_network.personal_accounts import PersonalAccounts
from src.peer_network.signaling import create_signaling_app
from src.peer_network.smtp_verification import SmtpVerification


BASE = "https://portal.example"
HEADERS = {"origin": BASE}


@pytest.fixture
def verification_clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(personal_accounts, "time", SimpleNamespace(time=lambda: now[0]))
    return now


@pytest.mark.parametrize("channel,field,recipient,masked", [
    ("sms", "phone", "13800000000", "138****0000"),
    ("email", "email", "alice@EXAMPLE.com", "a***@example.com"),
])
def test_registration_login_and_purpose_isolation(channel, field, recipient, masked, monkeypatch, verification_clock):
    provider = SmtpVerification("localhost", 465, "test", "test", "test@example.com", "ssl")
    outbox = []
    monkeypatch.setattr(provider, "_deliver", outbox.append)
    app = create_signaling_app(**{channel: provider})
    address = {field: recipient}
    with TestClient(app, base_url=BASE) as c:
        def post(path, body):
            return c.post("/portal/api/" + path, headers=HEADERS, json=body)

        def send(purpose):
            verification_clock[0] += 61
            assert post(channel + "/" + purpose, address).status_code == 204
            code = re.search(r"\b[0-9]{6}\b", outbox[-1].get_content()).group()
            return {**address, "code": code}

        login_code = send("send")
        assert post(channel + "/login", login_code).status_code == 404
        verified = send("register-code")
        assert post(channel + "/login", verified).status_code == 401
        assert post(channel + "/register", {**verified, "code": "000000" if verified["code"] != "000000" else "999999"}).status_code == 401
        assert post(channel + "/register", verified).status_code == 204
        listing = c.get("/portal/api/devices")
        scope = listing.headers["x-agentpark-history-scope"]
        assert listing.json()["personal_account"] == masked
        assert listing.json()["administrator"] is False
        assert post(channel + "/register", verified).status_code == 401
        assert post("logout", {}).status_code == 204
        assert post(channel + "/register", send("register-code")).status_code == 409
        assert post(channel + "/login", send("send")).status_code == 204
        assert c.get("/portal/api/devices").headers["x-agentpark-history-scope"] == scope
        verification_clock[0] += 61
        assert post("profile-code", {}).status_code == 204
        code = re.search(r"\b[0-9]{6}\b", outbox[-1].get_content()).group()
        assert post("profile/delete", {"code": code}).status_code == 204


def test_old_phone_schema_migrates_with_binding(tmp_path):
    path = tmp_path / "personal-accounts.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE users(id TEXT PRIMARY KEY, phone TEXT NOT NULL UNIQUE);
        CREATE TABLE grants(user TEXT REFERENCES users(id), device TEXT, PRIMARY KEY(user,device));
        CREATE TABLE sms(id TEXT PRIMARY KEY, phone TEXT NOT NULL, address TEXT NOT NULL,
            issued INTEGER NOT NULL, ready INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0);
        INSERT INTO users VALUES ('original-id','13800000000');
        INSERT INTO grants VALUES ('original-id','shared-device');
    """)
    db.close()
    for _ in range(2):
        accounts = PersonalAccounts(path)
        assert accounts.contact("original-id").channel == "sms"
        assert accounts.members("shared-device") == [{"id": "original-id", "label": "138****0000"}]
        assert accounts.grants("original-id") == {"shared-device"}
        assert accounts.db.execute("PRAGMA foreign_key_check").fetchall() == []
        accounts.db.close()


def test_unconfigured_email_and_invalid_addresses():
    with TestClient(create_signaling_app(), base_url=BASE) as client:
        path = "/portal/api/email/register-code"
        assert client.post(path, headers=HEADERS, json={"email": "a@example.com"}).status_code == 503
        for address in ("a", "a@example.com\r\nBcc:b@example.com", "a@example.com,b@example.com"):
            assert client.post(path, headers=HEADERS, json={"email": address}).status_code == 400


def test_password_registration_login_and_removal():
    with TestClient(create_signaling_app(), base_url=BASE) as client:
        def post(path, **body):
            return client.post("/portal/api/" + path, headers=HEADERS, json=body).status_code

        credentials = {"username": "13800000000", "password": "00123456"}
        assert post("password-register", **credentials, confirmation="12345678") == 400
        assert post("password-register", username="short", password="1234567", confirmation="1234567") == 400
        assert post("password-register", **credentials, confirmation="00123456") == 204
        listing = client.get("/portal/api/devices")
        assert listing.json()["personal_account"] == credentials["username"]
        assert listing.json()["password_account"] and not listing.json()["administrator"]
        assert post("logout") == 204
        assert post("password-register", **credentials, confirmation="00123456") == 409
        assert post("password-login", username=credentials["username"], password="87654321") == 401
        assert post("password-login", **credentials) == 204
        assert client.get("/portal/api/devices").headers["x-agentpark-history-scope"] == listing.headers["x-agentpark-history-scope"]
        assert post("profile/delete", password=credentials["password"]) == 204
        assert client.get("/portal/api/devices").status_code == 401
