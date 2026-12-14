"""Verified contact identities and delivery channels for personal accounts."""
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from fastapi import HTTPException

Channel = Literal["sms", "email"]


class VerificationProvider(Protocol):
    async def send(self, recipient: str, challenge: str) -> None: ...
    async def verify(self, recipient: str, code: str, challenge: str) -> bool: ...


@dataclass(frozen=True)
class Contact:
    channel: Channel
    value: str

    @classmethod
    def parse(cls, channel: Channel, raw: str):
        value = raw.strip()
        if channel == "sms":
            if not re.fullmatch(r"1[0-9]{10}", value):
                raise HTTPException(400, "Enter a mainland China mobile number.")
        else:
            local, sep, domain = value.rpartition("@")
            try:
                domain = domain.encode("idna").decode("ascii").lower()
            except UnicodeError as exc:
                raise HTTPException(400, "Invalid email domain.") from exc
            atom = r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+"
            label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            if not (sep and len(local) <= 64 and re.fullmatch(atom + r"(?:\." + atom + ")*", local)
                    and re.fullmatch(label + r"(?:\." + label + ")+", domain)
                    and len(local) + 1 + len(domain) <= 254):
                raise HTTPException(400, "Enter a valid email address.")
            value = local + "@" + domain
        return cls(channel, value)

    def masked(self):
        if self.channel == "sms":
            return self.value[:3] + "****" + self.value[-4:]
        local, domain = self.value.rsplit("@", 1)
        return local[0] + "***@" + domain
