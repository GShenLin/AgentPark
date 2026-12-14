"""Windows Credential Manager storage for Antigravity's native login and workspace copies."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
import re

from src.workspace_settings import get_workspace_root

NATIVE_TARGET = 'gemini:antigravity'


@dataclass(frozen=True)
class Credential:
    email: str | None
    blob: bytes = field(repr=False)
    username: str
    persist: int

    @property
    def id(self) -> str:
        if not self.email:
            raise RuntimeError('Cannot save this native account: its credential has no email.')
        return sha256(self.email.casefold().encode()).hexdigest()

    @classmethod
    def decode(cls, raw: dict) -> Credential:
        try:
            blob = raw['CredentialBlob']
            record = json.loads(blob)
        except (KeyError, ValueError, TypeError) as exc:
            raise RuntimeError('Invalid Antigravity credential format.') from exc
        if not isinstance(record, dict) or not isinstance(record.get('token'), dict) or not record['token']:
            raise RuntimeError('Invalid Antigravity native credential.')
        email = record.get('id_token_email')
        if email is not None and (not isinstance(email, str) or not re.fullmatch(r'[^\s@]+@[^\s@]+', email)):
            raise RuntimeError('Invalid Antigravity account email.')
        return cls(email, blob, raw['UserName'], raw['Persist'])


class NativeVault:
    def __init__(self) -> None:
        workspace = os.path.normcase(os.path.realpath(get_workspace_root()))
        self.prefix = 'AgentPark:Antigravity:' + sha256(workspace.encode()).hexdigest() + ':'

    def target(self, account_id: str) -> str:
        if not re.fullmatch('[a-f0-9]{64}', account_id):
            raise ValueError('Invalid account ID.')
        return self.prefix + account_id

    @staticmethod
    def read(target: str) -> Credential | None:
        import win32cred
        from pywintypes import error

        try:
            raw = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC)
        except error as exc:
            if exc.winerror == 1168:
                return None
            raise RuntimeError(f'Windows credential lookup failed (error {exc.winerror}).') from exc
        return Credential.decode(raw)

    @staticmethod
    def write(target: str, credential: Credential) -> None:
        from .windows_credential_write import write_generic

        write_generic(target, credential.blob, credential.username, credential.persist)

    def accounts(self) -> dict[str, str]:
        import win32cred
        from pywintypes import error

        try:
            records = win32cred.CredEnumerate(self.prefix + '*', 0)
        except error as exc:
            if exc.winerror == 1168:
                return {}
            raise RuntimeError(f'Windows credential enumeration failed (error {exc.winerror}).') from exc
        accounts = {}
        for raw in records:
            credential = Credential.decode(raw)
            if raw['TargetName'] != self.target(credential.id):
                raise RuntimeError('Saved Antigravity account identity does not match its key.')
            accounts[credential.id] = credential.email
        return accounts

    def remove(self, account_id: str) -> None:
        import win32cred
        from pywintypes import error

        try:
            win32cred.CredDelete(self.target(account_id), win32cred.CRED_TYPE_GENERIC)
        except error as exc:
            raise RuntimeError(f'Windows credential removal failed (error {exc.winerror}).') from exc
