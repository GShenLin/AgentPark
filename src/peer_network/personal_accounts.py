"""Persistent identities, device grants and single-use SMS and device challenges."""
import hashlib
import secrets
import sqlite3
import time
from pathlib import Path

from fastapi import HTTPException

from src.sqlite_runtime import connect_sqlite

from .account_verification import Contact
from .portal_sign_in import MemberAccessCommand


class PersonalAccounts:
    def __init__(self, path: Path | None):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = connect_sqlite(path or ":memory:", check_same_thread=False)
        if path:
            path.chmod(0o600)
        db = self.db
        # Rebuild the referenced users table in one transaction during schema upgrades.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if "phone" in {row[1] for row in db.execute("PRAGMA table_info(users)")}:
                db.execute("ALTER TABLE users RENAME COLUMN phone TO identifier")
                db.execute("ALTER TABLE users ADD COLUMN channel TEXT NOT NULL DEFAULT 'sms'")
                db.execute("ALTER TABLE sms RENAME TO verification_codes")
                db.execute("ALTER TABLE verification_codes RENAME COLUMN phone TO recipient")
                db.execute("ALTER TABLE verification_codes ADD COLUMN channel TEXT NOT NULL DEFAULT 'sms'")
                db.execute("ALTER TABLE verification_codes ADD COLUMN purpose TEXT NOT NULL DEFAULT ''")
            columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
            if "password_hash" not in columns:
                db.execute("""CREATE TABLE users_new(
                    id TEXT PRIMARY KEY, identifier TEXT NOT NULL, channel TEXT NOT NULL,
                    salt BLOB, password_hash BLOB, UNIQUE(channel, identifier),
                    CHECK ((channel='password' AND salt IS NOT NULL AND password_hash IS NOT NULL)
                        OR (channel IN ('sms','email') AND salt IS NULL AND password_hash IS NULL)))""")
                if columns:
                    db.execute("INSERT INTO users_new(id,identifier,channel) SELECT id,identifier,channel FROM users")
                    db.execute("DROP TABLE users")
                db.execute("ALTER TABLE users_new RENAME TO users")
            db.execute("CREATE TABLE IF NOT EXISTS grants(user TEXT REFERENCES users(id), device TEXT, PRIMARY KEY(user,device))")
            db.execute("""CREATE TABLE IF NOT EXISTS read_only_devices(
                user TEXT NOT NULL, device TEXT NOT NULL, PRIMARY KEY(user, device),
                FOREIGN KEY(user, device) REFERENCES grants(user, device) ON DELETE CASCADE)""")
            db.execute("CREATE TABLE IF NOT EXISTS redeemed(nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS phone_bindings(
                token_hash BLOB PRIMARY KEY, device TEXT NOT NULL, workspace_grant TEXT NOT NULL, expires INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS verification_codes(id TEXT PRIMARY KEY, recipient TEXT NOT NULL,
                address TEXT NOT NULL, issued INTEGER NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, channel TEXT NOT NULL, purpose TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS verification_time ON verification_codes(issued)")

            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Invalid personal account references")
        db.execute("PRAGMA foreign_keys=ON")

    def register_password(self, name: str, salt: bytes, password_hash: bytes) -> str:
        user = secrets.token_hex(16)
        with self.db as db:
            inserted = db.execute("""INSERT INTO users(id,identifier,channel,salt,password_hash)
                VALUES(?,?,'password',?,?) ON CONFLICT(channel,identifier) DO NOTHING""",
                (user, name, salt, password_hash)).rowcount
            if not inserted:
                raise HTTPException(409, "Account already registered.")
        return user

    def password_credentials(self, name: str):
        return self.db.execute("SELECT id,salt,password_hash FROM users WHERE channel='password' AND identifier=?",
                               (name,)).fetchone()

    def delete_password_user(self, user: str):
        with self.db as db:
            db.execute("DELETE FROM grants WHERE user=?", (user,))
            if not db.execute("DELETE FROM users WHERE id=? AND channel='password'", (user,)).rowcount:
                raise HTTPException(409, "Account has changed. Sign in again.")

    def reserve(self, contact: Contact, purpose: str, address: str, daily_limit: int) -> str:
        now = int(time.time())
        with self.db as db:
            db.execute("DELETE FROM verification_codes WHERE issued<=?", (now - 86400,))
            total, number, recent, ip = db.execute("""
                SELECT count(*), count(CASE WHEN recipient=? THEN 1 END),
                    count(CASE WHEN recipient=? AND issued>? THEN 1 END),
                    count(CASE WHEN address=? AND issued>? THEN 1 END) FROM verification_codes WHERE channel=?
            """, (contact.value, contact.value, now - 60, address, now - 3600, contact.channel)).fetchone()
            if total >= daily_limit or number >= 10 or recent or ip >= 30:
                raise HTTPException(429, "Verification sending limit reached. Please try again later.")
            key = secrets.token_hex(16)
            db.execute("UPDATE verification_codes SET ready=0 WHERE recipient=?", (contact.value,))
            db.execute("INSERT INTO verification_codes(id,channel,recipient,purpose,address,issued) VALUES(?,?,?,?,?,?)",
                       (key, contact.channel, contact.value, purpose, address, now))
            return key

    def sent(self, key: str):
        with self.db as db:
            db.execute("""UPDATE verification_codes AS current SET ready=1 WHERE id=? AND NOT EXISTS
                       (SELECT 1 FROM verification_codes newer WHERE newer.recipient=current.recipient
                        AND newer.issued>current.issued)""", (key,))

    def verification(self, contact: Contact, purpose: str) -> str:
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM verification_codes WHERE channel=? AND recipient=? AND purpose=? "
                             "AND ready=1 AND attempts<5 AND issued>?",
                             (contact.channel, contact.value, purpose, time.time()-300)).fetchone()
            if not row:
                raise HTTPException(401, "Invalid or expired verification code.")
            db.execute("UPDATE verification_codes SET attempts=attempts+1 WHERE id=?", (row[0],))
            return row[0]

    def _consume(self, key: str, contact: Contact):
        if not self.db.execute("UPDATE verification_codes SET ready=0 WHERE id=? AND recipient=? AND channel=? "
                               "AND ready=1 AND issued>?", (key, contact.value, contact.channel, time.time()-300)).rowcount:
            raise HTTPException(401, "Invalid or expired verification code.")

    def change_phone(self, user, old, old_key, new, new_key):
        with self.db as db:
            self._consume(old_key, old)
            self._consume(new_key, new)
            if db.execute("SELECT 1 FROM users WHERE channel='sms' AND identifier=?", (new.value,)).fetchone():
                raise HTTPException(409, "This number is already linked to an account.")
            if not db.execute("UPDATE users SET identifier=?, channel=? WHERE id=? AND identifier=?",
                              (new.value, new.channel, user, old.value)).rowcount:
                raise HTTPException(409, "Account has changed. Sign in again.")

    def delete_user(self, user, contact, key):
        with self.db as db:
            self._consume(key, contact)
            db.execute("DELETE FROM grants WHERE user=?", (user,))
            if not db.execute("DELETE FROM users WHERE id=? AND identifier=?", (user, contact.value)).rowcount:
                raise HTTPException(409, "Account has changed. Sign in again.")

    def identity(self, user: str) -> tuple[str, str]:
        row = self.db.execute("SELECT channel,identifier FROM users WHERE id=?", (user,)).fetchone()
        if row is None:
            raise HTTPException(401, "Account no longer exists.")
        return row

    def contact(self, user: str) -> Contact:
        channel, value = self.identity(user)
        if channel == "password":
            raise HTTPException(400, "This account uses password authentication.")
        return Contact(channel, value)

    def authenticate(self, key: str, contact: Contact, *, register: bool) -> str:
        with self.db as db:
            self._consume(key, contact)
            row = db.execute("SELECT id FROM users WHERE channel=? AND identifier=?", (contact.channel, contact.value)).fetchone()
            if register and not row:
                user = secrets.token_hex(16)
                db.execute("INSERT INTO users(id,channel,identifier) VALUES(?,?,?)", (user, contact.channel, contact.value))
                return user
            if not register and row:
                return row[0]
        # Even a duplicate registration or a login for an unknown account consumes the verified code.
        if register:
            raise HTTPException(409, "Account already registered.")
        raise HTTPException(404, "Register this account first.")

    def grants(self, user: str) -> set[str]:
        return set(self.device_permissions(user))

    def device_permissions(self, user: str) -> dict[str, bool]:
        return {device: bool(read_only) for device, read_only in self.db.execute(
            """SELECT g.device, r.device IS NOT NULL FROM grants g
               LEFT JOIN read_only_devices r USING(user, device) WHERE g.user=?""", (user,))}

    def member_access(self, device: str, proof: MemberAccessCommand) -> list[dict]:
        with self.db:
            self._consume_proof(proof.nonce, proof.expires_at)
            if proof.account:
                key = (proof.account, device)
                if not self.db.execute("SELECT 1 FROM grants WHERE user=? AND device=?", key).fetchone():
                    raise HTTPException(404, "Account is not bound to this computer.")
                if proof.action == "restrict":
                    self.db.execute("INSERT OR IGNORE INTO read_only_devices VALUES (?,?)", key)
                else:
                    self.db.execute("DELETE FROM read_only_devices WHERE user=? AND device=?", key)
            rows = self.db.execute("""SELECT u.id, u.channel, u.identifier, r.user IS NOT NULL
                FROM grants g JOIN users u ON u.id=g.user LEFT JOIN read_only_devices r USING(user, device)
                WHERE g.device=? ORDER BY u.identifier""", (device,))
            return [{"id": user, "label": self.display_name(channel, value), "read_only": bool(restricted)}
                    for user, channel, value, restricted in rows]

    def _consume_proof(self, nonce: str, expires: int):
        self.db.execute("DELETE FROM redeemed WHERE expires<=?", (time.time(),))
        if not self.db.execute("INSERT OR IGNORE INTO redeemed VALUES(?,?)", (nonce, expires)).rowcount:
            raise HTTPException(409, "This device code has already been used.")

    def bind_phone(self, token: str, device: str, grant: str, nonce: str,
                   code_expires: int, binding_expires: int) -> None:
        now = int(time.time())
        with self.db:
            self.db.execute("DELETE FROM redeemed WHERE expires<=?", (now,))
            key = f"signin:{device}:{nonce}"
            if not self.db.execute("INSERT OR IGNORE INTO redeemed VALUES(?,?)", (key, code_expires)).rowcount:
                raise HTTPException(401, "Sign-in code has already been used.")
            self.db.execute("DELETE FROM phone_bindings WHERE expires<=?", (now,))
            self.db.execute("INSERT INTO phone_bindings VALUES(?,?,?,?)",
                            (hashlib.sha256(token.encode()).digest(), device, grant, binding_expires))

    def phone_binding(self, token: str, now: float) -> tuple[str, str, int] | None:
        if len(token) != 43:
            return None
        return self.db.execute(
            "SELECT device, workspace_grant, expires FROM phone_bindings WHERE token_hash=? AND expires>?",
            (hashlib.sha256(token.encode()).digest(), now),
        ).fetchone()

    def extend_phone_binding(self, token: str, now: int, expires: int) -> None:
        with self.db:
            self.db.execute("UPDATE phone_bindings SET expires=? WHERE token_hash=? AND expires>? AND expires<?",
                            (expires, hashlib.sha256(token.encode()).digest(), now, expires))

    def unbind_phone(self, token: str) -> None:
        if len(token) == 43:
            with self.db:
                self.db.execute("DELETE FROM phone_bindings WHERE token_hash=?", (hashlib.sha256(token.encode()).digest(),))

    def bind(self, user: str, device: str, nonce: str, expires: int):
        with self.db:
            self._consume_proof(nonce, expires)
            self.db.execute("INSERT OR IGNORE INTO grants(user,device) VALUES(?,?)", (user, device))

    def manage_members(self, device: str, account: str, nonce: str, expires: int) -> list[dict]:
        with self.db:
            self._consume_proof(nonce, expires)
            if account:
                self.db.execute("DELETE FROM grants WHERE user=? AND device=?", (account, device))
            return self.members(device)

    def members(self, device: str) -> list[dict]:
        rows = self.db.execute("SELECT id,channel,identifier FROM users JOIN grants ON user=id WHERE device=? ORDER BY identifier", (device,))
        return [{"id": identity, "label": self.display_name(channel, value)} for identity, channel, value in rows]

    def remove(self, user: str, device: str):
        with self.db:
            self.db.execute("DELETE FROM grants WHERE user=? AND device=?", (user, device))

    def label(self, user: str) -> str:
        return self.display_name(*self.identity(user))

    @staticmethod
    def display_name(channel: str, value: str) -> str:
        return value if channel == "password" else Contact(channel, value).masked()
