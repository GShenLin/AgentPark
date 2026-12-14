"""Alibaba Cloud PNVS RPC API, signed with ACS3 and sent through the shared curl transport."""
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from fastapi import HTTPException

from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError


class AliyunSms:
    host = "dypnsapi.aliyuncs.com"

    def __init__(self, key: str, secret: str, sign: str, template: str):
        self.key, self.secret = key, secret
        self.sign, self.template = sign, template
        self.transport = CurlHttpTransport()

    @classmethod
    def from_environment(cls):
        keys = ("AGENTPARK_SMS_ACCESS_KEY_ID", "AGENTPARK_SMS_ACCESS_KEY_SECRET",
                "AGENTPARK_SMS_SIGN_NAME", "AGENTPARK_SMS_TEMPLATE_CODE")
        values = [os.getenv(k) for k in keys]
        if not any(values):
            return None
        if not all(values):
            raise ValueError("Missing SMS settings: " + ", ".join(k for k, v in zip(keys, values) if not v))
        return cls(*values)

    async def _rpc(self, action, params):
        query = urlencode(sorted(params.items()), quote_via=quote, safe="~")
        digest = hashlib.sha256(b"").hexdigest()
        headers = {"host": self.host, "x-acs-action": action, "x-acs-version": "2017-05-25",
                   "x-acs-content-sha256": digest, "x-acs-signature-nonce": secrets.token_hex(16),
                   "x-acs-date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        names = ";".join(sorted(headers))
        fields = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
        canonical = "\n".join(("POST", "/", query, fields, names, digest))
        algorithm = "ACS3-HMAC-SHA256"
        message = algorithm + "\n" + hashlib.sha256(canonical.encode()).hexdigest()
        signature = hmac.new(self.secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        headers["Authorization"] = f"{algorithm} Credential={self.key},SignedHeaders={names},Signature={signature}"
        try:
            response = await self.transport.request_async(url=f"https://{self.host}/?{query}", method="POST",
                headers=headers, timeout_sec=12, follow_redirects=False, max_response_bytes=32768)
            data = response.json()
        except (CurlTransportError, ValueError, OSError) as exc:
            raise HTTPException(502, "SMS service connection failed.") from exc
        if not isinstance(data, dict):
            raise HTTPException(502, "Invalid SMS service response.")
        if response.status_code != 200 or data.get("Success") is not True or data.get("Code") != "OK":
            raise HTTPException(502, f"SMS service error: {data.get('Code', response.status_code)} "
                                     f"(RequestId {data.get('RequestId', 'unknown')})")
        return data

    async def send(self, phone: str, challenge: str):
        await self._rpc("SendSmsVerifyCode", {"PhoneNumber": phone, "CountryCode": "86", "OutId": challenge,
            "SignName": self.sign, "TemplateCode": self.template,
            "TemplateParam": json.dumps({"code": "##code##", "min": "5"}), "CodeLength": "6",
            "ReturnVerifyCode": "false", "CodeType": "1", "ValidTime": "300", "DuplicatePolicy": "1", "Interval": "60"})

    async def verify(self, phone: str, code: str, challenge: str) -> bool:
        data = await self._rpc("CheckSmsVerifyCode", {"PhoneNumber": phone, "CountryCode": "86",
            "VerifyCode": code, "OutId": challenge})
        model = data.get("Model")
        if not isinstance(model, dict) or model.get("VerifyResult") not in {"PASS", "UNKNOWN"}:
            raise HTTPException(502, "Invalid SMS verification response.")
        return model["VerifyResult"] == "PASS"
