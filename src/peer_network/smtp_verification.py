"""Deliver short-lived email verification codes over authenticated TLS SMTP."""
import asyncio
import hashlib
import hmac
import os
import secrets
import smtplib
import ssl
from email.message import EmailMessage

from fastapi import HTTPException


class SmtpVerification:
    def __init__(self, host: str, port: int, username: str, password: str, sender: str, security: str):
        if security not in {"ssl", "starttls"} or not 0 < port <= 65535:
            raise ValueError("Invalid SMTP security mode or port.")
        self.host, self.port, self.security = host, port, security
        self.username, self.password, self.sender = username, password, sender
        self.key = secrets.token_bytes(32)

    @classmethod
    def from_environment(cls):
        names = ("HOST", "USERNAME", "PASSWORD", "FROM")
        settings = {name: os.getenv("AGENTPARK_SMTP_" + name) for name in names}
        if not any(settings.values()):
            return None
        missing = [name for name, value in settings.items() if not value]
        if missing:
            raise ValueError("Missing SMTP settings: " + ", ".join(missing))
        security = os.getenv("AGENTPARK_SMTP_SECURITY", "ssl")
        port = int(os.getenv("AGENTPARK_SMTP_PORT", "465" if security == "ssl" else "587"))
        return cls(settings["HOST"], port, settings["USERNAME"], settings["PASSWORD"], settings["FROM"], security)

    def _code(self, recipient, challenge):
        # Each persisted challenge has an independent 128-bit random identifier.
        digest = hmac.digest(self.key, (challenge + "\0" + recipient).encode(), hashlib.sha256)
        return f"{int.from_bytes(digest[:8], 'big') % 1000000:06d}"

    async def send(self, recipient: str, challenge: str) -> None:
        message = EmailMessage()
        message["To"], message["From"] = recipient, self.sender
        message["Subject"] = "AgentPark 邮箱验证码"
        message.set_content(f"你的 AgentPark 验证码为 {self._code(recipient, challenge)}，5 分钟内有效。")
        try:
            await asyncio.to_thread(self._deliver, message)
        except (smtplib.SMTPException, OSError) as exc:
            # SMTP errors may include the recipient or authentication details.
            status = getattr(exc, "smtp_code", type(exc).__name__)
            raise HTTPException(502, f"Email delivery failed ({status}).") from exc

    def _deliver(self, message):
        tls = ssl.create_default_context()
        client = (smtplib.SMTP_SSL(self.host, self.port, timeout=15, context=tls) if self.security == "ssl"
                  else smtplib.SMTP(self.host, self.port, timeout=15))
        with client:
            if self.security == "starttls":
                client.starttls(context=tls)
            client.login(self.username, self.password)
            client.send_message(message)

    async def verify(self, recipient: str, code: str, challenge: str) -> bool:
        return hmac.compare_digest(code, self._code(recipient, challenge))
