"""Thread-safe SQLite persistence for central_backend (users, unified wallets, transactions, live sessions)."""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import sqlite3
import threading
import time
from typing import Any

PBKDF2_ITERATIONS = 600_000
_LEGACY_PBKDF2_ITERATIONS = 120_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if len(parts) == 4:
            alg, iter_s, salt, expected = parts
            iters = int(iter_s)
        elif len(parts) == 3:
            alg, salt, expected = parts
            iters = _LEGACY_PBKDF2_ITERATIONS
        else:
            return False
        if alg != "pbkdf2_sha256" or iters < 10_000:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iters)
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:
        return False


class CentralStore:
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or os.environ.get("REALX_CENTRAL_DB", "realx_central.sqlite3")
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    google_sub TEXT,
                    terms_accepted_at REAL,
                    token_version INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wallets (
                    user_id TEXT PRIMARY KEY REFERENCES users(id),
                    credits INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transactions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id),
                    provider TEXT NOT NULL,
                    pack_id TEXT NOT NULL,
                    credits INTEGER NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    status TEXT NOT NULL,
                    external_ref TEXT UNIQUE,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_sessions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id),
                    tier TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    consent_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    seconds_billed INTEGER NOT NULL DEFAULT 0,
                    credits_debited INTEGER NOT NULL DEFAULT 0,
                    started_at REAL NOT NULL,
                    ended_at REAL
                );
                CREATE TABLE IF NOT EXISTS webhook_events (
                    event_id TEXT PRIMARY KEY,
                    received_at REAL NOT NULL
                );
                """
            )
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(users)").fetchall()}
            if "token_version" not in cols:
                self._conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")

    def health_check(self) -> bool:
        try:
            with self._lock:
                row = self._conn.execute("SELECT 1").fetchone()
                return bool(row and row[0] == 1)
        except Exception:
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def create_user(self, *, email: str, display_name: str, password: str | None = None, google_sub: str | None = None) -> dict[str, Any]:
        now = time.time()
        uid = "usr_" + secrets.token_hex(12)
        pw_hash = hash_password(password) if password else ""
        clean_email = email.strip().lower()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO users (id, email, display_name, password_hash, google_sub, terms_accepted_at, token_version, created_at) VALUES (?, ?, ?, ?, ?, NULL, 1, ?)",
                    (uid, clean_email, display_name.strip() or clean_email.split("@")[0], pw_hash, google_sub, now),
                )
                self._conn.execute(
                    "INSERT INTO wallets (user_id, credits, updated_at) VALUES (?, 0, ?)",
                    (uid, now),
                )
                self._conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                self._conn.execute("ROLLBACK")
                raise ValueError("email_already_registered") from None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_user_by_id(uid)  # type: ignore[return-value]

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def link_google_sub(self, user_id: str, google_sub: str) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "UPDATE users SET google_sub = COALESCE(google_sub, ?) WHERE id = ?",
                (google_sub, user_id),
            )
        return self.get_user_by_id(user_id)  # type: ignore[return-value]

    def bump_token_version(self, user_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE users SET token_version = token_version + 1 WHERE id = ?", (user_id,))

    def accept_terms(self, user_id: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute("UPDATE users SET terms_accepted_at = COALESCE(terms_accepted_at, ?) WHERE id = ?", (now, user_id))
        return self.get_user_by_id(user_id)  # type: ignore[return-value]

    def get_balance(self, user_id: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT credits FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
            return int(row["credits"]) if row else 0

    def create_transaction(self, *, user_id: str, provider: str, pack_id: str, credits: int, amount_cents: int, currency: str, external_ref: str | None = None) -> dict[str, Any]:
        now = time.time()
        tx_id = "tx_" + secrets.token_hex(12)
        ext = external_ref or tx_id
        with self._lock:
            self._conn.execute(
                "INSERT INTO transactions (id, user_id, provider, pack_id, credits, amount_cents, currency, status, external_ref, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (tx_id, user_id, provider, pack_id, credits, amount_cents, currency, ext, now),
            )
            row = self._conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            return dict(row)

    def complete_transaction(self, tx_id_or_ref: str) -> dict[str, Any] | None:
        _, tx = self.record_webhook_and_complete(None, tx_id_or_ref)
        return tx

    def record_webhook_and_complete(self, event_id: str | None, tx_id_or_ref: str) -> tuple[bool, dict[str, Any] | None]:
        """Atomically deduplicate webhook `event_id` and credit the transaction once."""
        now = time.time()
        clean_eid = (event_id or "").strip()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if clean_eid:
                    seen = self._conn.execute(
                        "SELECT 1 FROM webhook_events WHERE event_id = ?",
                        (clean_eid,),
                    ).fetchone()
                    if seen:
                        self._conn.execute("COMMIT")
                        return True, None
                    self._conn.execute(
                        "INSERT INTO webhook_events (event_id, received_at) VALUES (?, ?)",
                        (clean_eid, now),
                    )
                if not tx_id_or_ref:
                    self._conn.execute("COMMIT")
                    return False, None
                row = self._conn.execute(
                    "SELECT * FROM transactions WHERE id = ? OR external_ref = ?",
                    (tx_id_or_ref, tx_id_or_ref),
                ).fetchone()
                if not row:
                    self._conn.execute("COMMIT")
                    return False, None
                tx = dict(row)
                if tx["status"] == "paid":
                    self._conn.execute("COMMIT")
                    return False, tx
                self._conn.execute("UPDATE transactions SET status = 'paid' WHERE id = ?", (tx["id"],))
                self._conn.execute(
                    "UPDATE wallets SET credits = credits + ?, updated_at = ? WHERE user_id = ?",
                    (int(tx["credits"]), now, tx["user_id"]),
                )
                self._conn.execute("COMMIT")
                tx["status"] = "paid"
                return False, tx
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_transactions(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transactions WHERE user_id = ? ORDER BY created_at DESC LIMIT 25",
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def debit_wallet(self, user_id: str, amount: int) -> tuple[int, int]:
        """Atomically debit up to `amount` credits without going below 0. Returns (debited, remaining)."""
        if amount <= 0:
            return 0, self.get_balance(user_id)
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT credits FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
                bal = int(row["credits"]) if row else 0
                actual = min(bal, amount)
                new_bal = bal - actual
                self._conn.execute("UPDATE wallets SET credits = ?, updated_at = ? WHERE user_id = ?", (new_bal, now, user_id))
                self._conn.execute("COMMIT")
                return actual, new_bal
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def start_session_atomic(
        self,
        *,
        user_id: str,
        tier: str,
        mode: str,
        provider: str,
        consent_sha256: str,
        min_credits: int,
    ) -> tuple[dict[str, Any] | None, int, str | None]:
        """Atomically verify wallet balance + single active paid session and insert `live_sessions`."""
        now = time.time()
        sid = "live_" + secrets.token_hex(12)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                w_row = self._conn.execute("SELECT credits FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
                bal = int(w_row["credits"]) if w_row else 0
                if bal < min_credits:
                    self._conn.execute("ROLLBACK")
                    return None, bal, "insufficient_credits"
                if min_credits > 0:
                    active = self._conn.execute(
                        "SELECT id FROM live_sessions WHERE user_id = ? AND status = 'active' AND tier != 'local_free' LIMIT 1",
                        (user_id,),
                    ).fetchone()
                    if active:
                        self._conn.execute("ROLLBACK")
                        return None, bal, "active_session_exists"
                self._conn.execute(
                    "INSERT INTO live_sessions (id, user_id, tier, mode, provider, consent_sha256, status, seconds_billed, credits_debited, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?, 'active', 0, 0, ?, NULL)",
                    (sid, user_id, tier, mode, provider, consent_sha256, now),
                )
                row = self._conn.execute("SELECT * FROM live_sessions WHERE id = ?", (sid,)).fetchone()
                self._conn.execute("COMMIT")
                return dict(row), bal, None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def bill_session_atomic(
        self,
        *,
        user_id: str,
        session_id: str,
        cumulative_seconds: int,
        rate_per_min: int,
        stop: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically meter and debit session credits inside one BEGIN IMMEDIATE transaction."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                s_row = self._conn.execute("SELECT * FROM live_sessions WHERE id = ?", (session_id,)).fetchone()
                if not s_row or s_row["user_id"] != user_id:
                    self._conn.execute("ROLLBACK")
                    return None
                sess = dict(s_row)
                w_row = self._conn.execute("SELECT credits FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
                bal = int(w_row["credits"]) if w_row else 0
                if sess["status"] != "active":
                    self._conn.execute("COMMIT")
                    return {
                        "session_id": session_id,
                        "credits_balance": bal,
                        "credits_debited": int(sess["credits_debited"]),
                        "seconds_billed": int(sess["seconds_billed"]),
                        "exhausted": True,
                    }

                server_elapsed = max(0, int(now - float(sess["started_at"])))
                secs = max(int(sess["seconds_billed"]), max(0, int(cumulative_seconds)), server_elapsed)
                target_total = math.ceil((secs / 60.0) * rate_per_min) if rate_per_min > 0 else 0
                delta = max(0, target_total - int(sess["credits_debited"]))
                actual = min(bal, delta)
                remaining = bal - actual
                new_total_debited = int(sess["credits_debited"]) + actual
                exhausted = rate_per_min > 0 and remaining <= 0

                if actual > 0:
                    self._conn.execute(
                        "UPDATE wallets SET credits = ?, updated_at = ? WHERE user_id = ?",
                        (remaining, now, user_id),
                    )
                if stop or exhausted:
                    self._conn.execute(
                        "UPDATE live_sessions SET seconds_billed = ?, credits_debited = ?, status = 'stopped', ended_at = ? WHERE id = ?",
                        (secs, new_total_debited, now, session_id),
                    )
                else:
                    self._conn.execute(
                        "UPDATE live_sessions SET seconds_billed = ?, credits_debited = ? WHERE id = ?",
                        (secs, new_total_debited, session_id),
                    )
                self._conn.execute("COMMIT")
                return {
                    "session_id": session_id,
                    "credits_balance": remaining,
                    "credits_debited": new_total_debited,
                    "seconds_billed": secs,
                    "exhausted": exhausted,
                }
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def create_session(self, *, user_id: str, tier: str, mode: str, provider: str, consent_sha256: str) -> dict[str, Any]:
        now = time.time()
        sid = "live_" + secrets.token_hex(12)
        with self._lock:
            self._conn.execute(
                "INSERT INTO live_sessions (id, user_id, tier, mode, provider, consent_sha256, status, seconds_billed, credits_debited, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?, 'active', 0, 0, ?, NULL)",
                (sid, user_id, tier, mode, provider, consent_sha256, now),
            )
            row = self._conn.execute("SELECT * FROM live_sessions WHERE id = ?", (sid,)).fetchone()
            return dict(row)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM live_sessions WHERE id = ?", (session_id,)).fetchone()
            return dict(row) if row else None

    def update_session_billing(self, session_id: str, seconds_billed: int, credits_debited: int, *, status: str | None = None) -> None:
        now = time.time()
        with self._lock:
            if status == "stopped":
                self._conn.execute(
                    "UPDATE live_sessions SET seconds_billed = ?, credits_debited = ?, status = 'stopped', ended_at = ? WHERE id = ?",
                    (seconds_billed, credits_debited, now, session_id),
                )
            else:
                self._conn.execute(
                    "UPDATE live_sessions SET seconds_billed = ?, credits_debited = ? WHERE id = ?",
                    (seconds_billed, credits_debited, session_id),
                )
