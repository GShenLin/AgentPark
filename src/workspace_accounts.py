from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from src.password_hash import password_hash as _password_hash
from src.sqlite_runtime import connect_sqlite
from src.workspace_settings import get_workspace_root


SESSION_SECONDS = 8 * 60 * 60
INITIAL_DEVICE_PASSWORD = "ap123456"
_DEVICE_KEY = "\0device"
_CACHE_TTL_SECONDS = 2.0
_MAX_AUTH_CACHE_ENTRIES = 512


@dataclass(frozen=True)
class WorkspaceAccount:
    username: str
    developer: bool


@dataclass(frozen=True)
class WorkspaceDeviceAccount:
    username: str
    uses_initial_password: bool


class AccountExistsError(ValueError):
    pass


class WorkspaceAccounts:
    def __init__(self) -> None:
        self._cache_lock = threading.RLock()
        self._schema_ready: dict[str, tuple[int, int, int]] = {}
        self._enabled_cache: dict[str, tuple[float, bool]] = {}
        self._auth_cache: dict[tuple[str, bytes, bool], tuple[float, int, WorkspaceAccount | None]] = {}

    @property
    def path(self) -> Path:
        return Path(get_workspace_root()) / ".auth" / "workspace-accounts.sqlite3"

    @staticmethod
    def _db_key(path: Path) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(path)))

    @staticmethod
    def _file_identity(path: Path) -> tuple[int, int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_ctime_ns)

    def _invalidate(self, path: Path) -> None:
        key = self._db_key(path)
        with self._cache_lock:
            self._enabled_cache.pop(key, None)
            stale_auth = [entry for entry in self._auth_cache if entry[0] == key]
            for entry in stale_auth:
                self._auth_cache.pop(entry, None)

    @contextmanager
    def database(self):
        path = self.path
        key = self._db_key(path)
        ident = self._file_identity(path)
        with self._cache_lock:
            schema_current = ident is not None and self._schema_ready.get(key) == ident
        if not schema_current:
            path.parent.mkdir(parents=True, exist_ok=True)
        with closing(connect_sqlite(path, timeout=30.0, foreign_keys=True)) as connection, connection:
            if not schema_current:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS accounts (
                        account_key TEXT PRIMARY KEY, username TEXT NOT NULL, developer INTEGER NOT NULL,
                        salt BLOB NOT NULL, password_hash BLOB NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS sessions (
                        token_hash BLOB PRIMARY KEY, account_key TEXT NOT NULL REFERENCES accounts ON DELETE CASCADE,
                        expires_at INTEGER NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS device_credentials (
                        account_key TEXT PRIMARY KEY REFERENCES accounts ON DELETE CASCADE,
                        uses_initial_password INTEGER NOT NULL CHECK (uses_initial_password IN (0, 1))
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS phone_account_grants (
                        account_key TEXT PRIMARY KEY REFERENCES accounts ON DELETE CASCADE,
                        grant_id TEXT NOT NULL UNIQUE
                    )
                """)
                new_ident = self._file_identity(path)
                if new_ident is not None:
                    with self._cache_lock:
                        self._schema_ready[key] = new_ident
            yield connection

    def list_accounts(self) -> list[WorkspaceAccount]:
        if not self.path.is_file():
            return []
        with self.database() as db:
            return [self._account(row) for row in db.execute(
                "SELECT username, developer FROM accounts WHERE account_key != ? ORDER BY account_key", (_DEVICE_KEY,),
            )]

    def ensure_device_account(self, username: str) -> None:
        path = self.path
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT username FROM accounts WHERE account_key = ?", (_DEVICE_KEY,)).fetchone()
            if row is None:
                salt = secrets.token_bytes(16)
                db.execute("INSERT INTO accounts VALUES (?, ?, 1, ?, ?)",
                           (_DEVICE_KEY, username, salt, _password_hash(INITIAL_DEVICE_PASSWORD, salt)))
                db.execute("INSERT INTO device_credentials VALUES (?, 1)", (_DEVICE_KEY,))
            elif row[0] != username:
                db.execute("UPDATE accounts SET username = ? WHERE account_key = ?", (username, _DEVICE_KEY))
        self._invalidate(path)

    def device_account(self) -> WorkspaceDeviceAccount | None:
        if not self.path.is_file():
            return None
        with self.database() as db:
            row = db.execute("""
                SELECT username, uses_initial_password FROM accounts JOIN device_credentials USING (account_key)
                WHERE account_key = ?
            """, (_DEVICE_KEY,)).fetchone()
            return WorkspaceDeviceAccount(row[0], bool(row[1])) if row else None

    def update_device_password(self, password: str) -> WorkspaceDeviceAccount | None:
        path = self.path
        salt = secrets.token_bytes(16)
        password_hash = _password_hash(password, salt)
        initial = password == INITIAL_DEVICE_PASSWORD
        with self.database() as db:
            stored = db.execute("SELECT username FROM accounts WHERE account_key = ?", (_DEVICE_KEY,)).fetchone()
            if stored is None:
                return None
            db.execute("UPDATE accounts SET salt = ?, password_hash = ? WHERE account_key = ?",
                       (salt, password_hash, _DEVICE_KEY))
            db.execute("UPDATE device_credentials SET uses_initial_password = ? WHERE account_key = ?",
                       (initial, _DEVICE_KEY))
            db.execute("DELETE FROM sessions WHERE account_key = ?", (_DEVICE_KEY,))
            db.execute("DELETE FROM phone_account_grants WHERE account_key = ?", (_DEVICE_KEY,))
            result = WorkspaceDeviceAccount(stored[0], initial)
        self._invalidate(path)
        return result

    def create(self, username: str, password: str, developer: bool) -> WorkspaceAccount:
        path = self.path
        salt = secrets.token_bytes(16)
        password_hash = _password_hash(password, salt)
        with self.database() as db:
            cursor = db.execute(
                "INSERT INTO accounts VALUES (?, ?, ?, ?, ?) ON CONFLICT (account_key) DO NOTHING",
                (username.casefold(), username, developer, salt, password_hash),
            )
            if cursor.rowcount == 0:
                raise AccountExistsError("An account with this name already exists.")
        self._invalidate(path)
        return WorkspaceAccount(username, developer)

    def update(self, username: str, developer: bool, password: str | None) -> WorkspaceAccount | None:
        path = self.path
        key = username.casefold()
        with self.database() as db:
            if password is None:
                db.execute("UPDATE accounts SET developer = ? WHERE account_key = ?", (developer, key))
            else:
                salt = secrets.token_bytes(16)
                db.execute("UPDATE accounts SET developer = ?, salt = ?, password_hash = ? WHERE account_key = ?",
                           (developer, salt, _password_hash(password, salt), key))
                db.execute("DELETE FROM sessions WHERE account_key = ?", (key,))
                db.execute("DELETE FROM phone_account_grants WHERE account_key = ?", (key,))
            row = db.execute("SELECT username, developer FROM accounts WHERE account_key = ?", (key,)).fetchone()
            account = self._account(row) if row else None
        self._invalidate(path)
        return account

    def contains(self, username: str) -> bool:
        if not self.path.is_file():
            return False
        with self.database() as db:
            return db.execute("SELECT 1 FROM accounts WHERE account_key = ?", (username.casefold(),)).fetchone() is not None

    def enabled(self) -> bool:
        path = self.path
        if not path.is_file():
            return False
        db_key = self._db_key(path)
        now = time.monotonic()
        with self._cache_lock:
            cached = self._enabled_cache.get(db_key)
            if cached is not None and cached[0] > now:
                return cached[1]
        with self.database() as db:
            result = db.execute("SELECT 1 FROM accounts WHERE account_key != ? LIMIT 1", (_DEVICE_KEY,)).fetchone() is not None
        with self._cache_lock:
            self._enabled_cache[db_key] = (time.monotonic() + _CACHE_TTL_SECONDS, result)
        return result

    def login(self, username: str, password: str, previous_token: str, *, local: bool = False) -> str | None:
        path = self.path
        key = username.casefold()
        with self.database() as db:
            row = db.execute("SELECT salt, password_hash FROM accounts WHERE account_key = ?", (key,)).fetchone()
            salt, expected = row if row else (bytes(16), bytes(32))
            valid = secrets.compare_digest(_password_hash(password, salt), expected)
            if row is None or not valid:
                device = db.execute("""
                    SELECT username, salt, password_hash FROM accounts JOIN device_credentials USING (account_key)
                    WHERE account_key = ? AND (? OR NOT uses_initial_password)
                """, (_DEVICE_KEY, local)).fetchone()
                if device is None or device[0].casefold() != key:
                    return None
                _, salt, expected = device
                if not secrets.compare_digest(_password_hash(password, salt), expected):
                    return None
                key = _DEVICE_KEY
            now = int(time.time())
            token = secrets.token_urlsafe(32)
            cursor = db.execute("""
                INSERT INTO sessions (token_hash, account_key, expires_at)
                SELECT ?, account_key, ? FROM accounts WHERE account_key = ? AND password_hash = ?
            """, (_token_hash(token), now + SESSION_SECONDS, key, expected))
            if cursor.rowcount == 0:
                return None
            db.execute("DELETE FROM sessions WHERE expires_at <= ? OR token_hash = ?", (now, _token_hash(previous_token)))
        self._invalidate(path)
        return token

    def authenticate(self, token: str, *, local: bool = False) -> WorkspaceAccount | None:
        path = self.path
        if len(token) != 43 or not path.is_file():
            return None
        db_key = self._db_key(path)
        digest = _token_hash(token)
        cache_key = (db_key, digest, bool(local))
        now_mono = time.monotonic()
        now_wall = int(time.time())
        with self._cache_lock:
            cached = self._auth_cache.get(cache_key)
            if cached is not None and cached[0] > now_mono and cached[1] > now_wall:
                return cached[2]
        with self.database() as db:
            row = db.execute("""
                SELECT username, developer, expires_at FROM sessions JOIN accounts USING (account_key)
                LEFT JOIN device_credentials USING (account_key)
                WHERE token_hash = ? AND expires_at > ?
                AND (? OR COALESCE(uses_initial_password, 0) = 0)
            """, (digest, now_wall, local)).fetchone()
            account = self._account((row[0], row[1])) if row else None
            expires_at = int(row[2]) if row else now_wall + int(_CACHE_TTL_SECONDS)
        with self._cache_lock:
            if len(self._auth_cache) >= _MAX_AUTH_CACHE_ENTRIES:
                self._auth_cache.clear()
            self._auth_cache[cache_key] = (time.monotonic() + _CACHE_TTL_SECONDS, expires_at, account)
        return account

    def phone_account_grant(self, desktop_token: str) -> str | None:
        if not self.path.is_file():
            return None
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if desktop_token:
                source = db.execute(
                    "SELECT account_key FROM sessions WHERE token_hash = ? AND expires_at > ?",
                    (_token_hash(desktop_token), int(time.time())),
                ).fetchone()
            else:
                source = db.execute("SELECT account_key FROM accounts WHERE account_key = ?", (_DEVICE_KEY,)).fetchone()
            if source is None:
                return None
            db.execute("INSERT INTO phone_account_grants VALUES (?, ?) ON CONFLICT(account_key) DO NOTHING",
                       (source[0], secrets.token_hex(16)))
            return db.execute("SELECT grant_id FROM phone_account_grants WHERE account_key = ?",
                              (source[0],)).fetchone()[0]

    def authenticate_phone_grant(self, grant_id: str) -> WorkspaceAccount | None:
        if not self.path.is_file():
            return None
        with self.database() as db:
            row = db.execute("""
                SELECT username, developer FROM phone_account_grants JOIN accounts USING (account_key)
                WHERE grant_id = ?
            """, (grant_id,)).fetchone()
        return self._account(row) if row else None

    def logout(self, token: str) -> None:
        path = self.path
        if len(token) == 43 and path.is_file():
            with self.database() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
            self._invalidate(path)

    @staticmethod
    def _account(row: tuple[str, int]) -> WorkspaceAccount:
        return WorkspaceAccount(row[0], bool(row[1]))


def _token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


workspace_accounts = WorkspaceAccounts()
