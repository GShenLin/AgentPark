"""Manage the host-wide native login; never return a credential blob to a caller."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from threading import Lock, Thread
from typing_extensions import TypedDict

from .antigravity_environment import configure_native_environment
from .antigravity_vault import NATIVE_TARGET, NativeVault
from .install_manager import command_argv


class SavedAccount(TypedDict):
    id: str
    email: str


class AccountStatus(TypedDict):
    credentialPresent: bool
    email: str | None
    accounts: list[SavedAccount]
    activeAccountId: str | None
    loginRunning: bool
    loginError: str | None


class NativeAccount:
    def __init__(self) -> None:
        self._lock = Lock()
        self._vault = NativeVault()
        self._login_running = False
        self._login_error: str | None = None

    @staticmethod
    def _require_windows() -> None:
        if sys.platform != 'win32':
            raise NotImplementedError('Native account management requires a Windows backend.')

    def _require_idle(self) -> None:
        self._require_windows()
        if self._login_running:
            raise RuntimeError('Antigravity login is already running on this computer.')

    def status(self) -> AccountStatus:
        self._require_windows()
        with self._lock:
            current = self._vault.read(NATIVE_TARGET)
            saved = self._vault.accounts()
            active = current.id if current and current.email and current.id in saved else None
            return AccountStatus(credentialPresent=current is not None, email=current.email if current else None,
                                 activeAccountId=active, accounts=[SavedAccount(id=k, email=v) for k, v in
                                     sorted(saved.items(), key=lambda item: item[1].casefold())],
                                 loginRunning=self._login_running, loginError=self._login_error)

    def _save_local(self, *, allow_new: bool) -> None:
        current = self._vault.read(NATIVE_TARGET)
        if not current:
            raise RuntimeError('No local Antigravity login found.')
        target = self._vault.target(current.id)
        if not allow_new and not self._vault.read(target):
            raise RuntimeError('Local account is not saved yet. Import it before syncing.')
        self._vault.write(target, current)

    def save_local(self, *, allow_new: bool) -> None:
        with self._lock:
            self._require_idle()
            self._save_local(allow_new=allow_new)

    def select(self, account_id: str) -> None:
        with self._lock:
            self._require_idle()
            selected = self._vault.read(self._vault.target(account_id))
            if not selected or selected.id != account_id:
                raise RuntimeError('Saved Antigravity account missing or mismatched.')
            current = self._vault.read(NATIVE_TARGET)
            if current:
                # Preserve any CLI token rotation before replacing the native login.
                self._vault.write(self._vault.target(current.id), current)
                if current.id == account_id:
                    return
            self._vault.write(NATIVE_TARGET, selected)

    def remove(self, account_id: str) -> None:
        with self._lock:
            self._require_idle()
            self._vault.remove(account_id)

    def _finish_login(self, process: subprocess.Popen) -> None:
        try:
            code = process.wait()
            with self._lock:
                if code:
                    raise RuntimeError(f'Antigravity login exited with code {code}.')
                self._save_local(allow_new=True)
        except (OSError, RuntimeError) as exc:
            with self._lock:
                self._login_error = str(exc)
        finally:
            with self._lock:
                self._login_running = False

    def start_login(self) -> None:
        with self._lock:
            self._require_idle()
            current = self._vault.read(NATIVE_TARGET)
            if current:
                self._vault.write(self._vault.target(current.id), current)
            env = os.environ.copy()
            configure_native_environment(env)
            process = subprocess.Popen([*command_argv('antigravity'), 'acp', '--login'], env=env,
                                       cwd=Path.home(), creationflags=subprocess.CREATE_NEW_CONSOLE)
            self._login_running = True
            self._login_error = None
            Thread(target=self._finish_login, args=(process,), daemon=True).start()


native_account = NativeAccount()
