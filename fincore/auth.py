"""Demo authentication with DB-persisted, revocable sessions.

Educational only: demo users share a documented demo password. Session tokens are
random, only a SHA-256 hash is stored, and every check validates id + hash + user +
revocation + expiry (mirroring the canonical app's session registry).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from .db import read_conn, write_tx
from .errors import LedgerError

SESSION_TTL = timedelta(hours=8)
PBKDF2_ROUNDS = 120_000


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, db_path=None):
        self.db_path = db_path

    def create_user(self, username: str, display_name: str, role: str, password: str) -> int:
        salt = secrets.token_hex(16)
        with write_tx(self.db_path) as c:
            cur = c.execute(
                "INSERT INTO users (username, display_name, role, pw_salt, pw_hash, created_at) VALUES (?,?,?,?,?,?)",
                (username, display_name, role, salt, hash_password(password, salt), now_iso()),
            )
            return int(cur.lastrowid)

    def login(self, username: str, password: str, label: str = "Streamlit browser session") -> tuple[str, dict]:
        """Returns (token, user). Token format: '<session_id>.<secret>'."""
        with read_conn(self.db_path) as c:
            row = c.execute("SELECT * FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
        # Always compute a hash so unknown users and wrong passwords take similar time.
        salt = row["pw_salt"] if row else "00" * 16
        candidate = hash_password(password, salt)
        if not row or not hmac.compare_digest(candidate, row["pw_hash"]):
            raise LedgerError("FORBIDDEN", "Invalid username or password")
        session_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        token = f"{session_id}.{secret}"
        created = datetime.now(timezone.utc)
        with write_tx(self.db_path) as c:
            c.execute(
                "INSERT INTO sessions (id, user_id, token_hash, label, created_at, expires_at) VALUES (?,?,?,?,?,?)",
                (session_id, row["id"], _token_hash(token), label, created.isoformat(timespec="milliseconds"),
                 (created + SESSION_TTL).isoformat(timespec="milliseconds")),
            )
        return token, self._user_dict(row)

    def verify(self, token: str | None) -> dict | None:
        if not token or "." not in token:
            return None
        session_id = token.split(".", 1)[0]
        with read_conn(self.db_path) as c:
            s = c.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not s or s["revoked_at"] is not None:
                return None
            if not hmac.compare_digest(s["token_hash"], _token_hash(token)):
                return None
            if datetime.fromisoformat(s["expires_at"]) <= datetime.now(timezone.utc):
                return None
            u = c.execute("SELECT * FROM users WHERE id = ?", (s["user_id"],)).fetchone()
        if not u:
            return None
        user = self._user_dict(u)
        user["session_id"] = session_id
        return user

    def logout(self, token: str | None) -> None:
        if not token or "." not in token:
            return
        with write_tx(self.db_path) as c:
            c.execute("UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                      (now_iso(), token.split(".", 1)[0]))

    def list_sessions(self, user_id: int, current_session_id: str | None = None) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute("SELECT * FROM sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 50", (user_id,)).fetchall()
        now = datetime.now(timezone.utc)
        out = []
        for r in rows:
            active = r["revoked_at"] is None and datetime.fromisoformat(r["expires_at"]) > now
            out.append({"id": r["id"], "label": r["label"], "created_at": r["created_at"], "expires_at": r["expires_at"],
                        "active": active, "current": r["id"] == current_session_id})
        return out

    def revoke_session(self, user_id: int, session_id: str, current_session_id: str | None) -> None:
        if session_id == current_session_id:
            raise LedgerError("VALIDATION", "Use Sign out to end the current session")
        with write_tx(self.db_path) as c:
            cur = c.execute("UPDATE sessions SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                            (now_iso(), session_id, user_id))
            if cur.rowcount == 0:
                raise LedgerError("NOT_FOUND", "Active session not found")

    def revoke_other_sessions(self, user_id: int, current_session_id: str | None) -> int:
        with write_tx(self.db_path) as c:
            cur = c.execute("UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND id <> ? AND revoked_at IS NULL",
                            (now_iso(), user_id, current_session_id or ""))
            return cur.rowcount

    @staticmethod
    def _user_dict(row) -> dict:
        return {"id": row["id"], "username": row["username"], "display_name": row["display_name"], "role": row["role"]}
