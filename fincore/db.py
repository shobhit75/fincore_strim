"""SQLite schema and connection helpers.

Concurrency model: every service call opens its own connection and runs mutating
work inside `BEGIN IMMEDIATE`, which takes the database write lock up-front. That
serialises competing debits (the SQLite analogue of ordered `SELECT ... FOR UPDATE`
in the MySQL original), so two simultaneous debits can never overspend a wallet.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("FINCORE_DB_PATH", Path(__file__).resolve().parent.parent / "data" / "fincore.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('customer','admin')),
  pw_salt TEXT NOT NULL,
  pw_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  token_hash TEXT NOT NULL,
  label TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  wallet_id TEXT UNIQUE,
  code TEXT NOT NULL UNIQUE,
  type TEXT NOT NULL CHECK (type IN ('ASSET','LIABILITY','REVENUE','SUSPENSE')),
  currency TEXT NOT NULL DEFAULT 'INR',
  status TEXT NOT NULL DEFAULT 'ACTIVE'
);
CREATE TABLE IF NOT EXISTS transactions (
  id TEXT PRIMARY KEY,
  reference TEXT NOT NULL UNIQUE,
  type TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'POSTED',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  transaction_id TEXT NOT NULL REFERENCES transactions(id),
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  entry_type TEXT NOT NULL CHECK (entry_type IN ('DEBIT','CREDIT')),
  amount INTEGER NOT NULL CHECK (amount > 0),
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_account ON entries(account_id);
CREATE INDEX IF NOT EXISTS idx_entries_txn ON entries(transaction_id);
CREATE TABLE IF NOT EXISTS holds (
  id TEXT PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  amount INTEGER NOT NULL CHECK (amount > 0),
  status TEXT NOT NULL CHECK (status IN ('ACTIVE','CAPTURED','RELEASED','EXPIRED')),
  reason TEXT,
  expires_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transfers (
  id TEXT PRIMARY KEY,
  reference TEXT NOT NULL UNIQUE,
  source_wallet_id TEXT NOT NULL,
  destination_wallet_id TEXT NOT NULL,
  amount INTEGER NOT NULL CHECK (amount > 0),
  reason TEXT,
  status TEXT NOT NULL CHECK (status IN ('PENDING','PROCESSING','COMPLETED','CANCELLED','REVERSED','REVERSAL_PENDING')),
  ledger_transaction_id TEXT,
  idempotency_key TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reversals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  transfer_id TEXT NOT NULL UNIQUE REFERENCES transfers(id),
  reason TEXT NOT NULL,
  status TEXT NOT NULL,
  ledger_transaction_id TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_records (
  principal_id TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  transfer_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (principal_id, idem_key)
);
CREATE TABLE IF NOT EXISTS outbox_events (
  id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  aggregate_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  published_at TEXT,
  dead_lettered_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wallet_owners (
  wallet_id TEXT PRIMARY KEY REFERENCES accounts(wallet_id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  assigned_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wallet_beneficiaries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  recipient_user_id INTEGER NOT NULL REFERENCES users(id),
  wallet_id TEXT NOT NULL REFERENCES accounts(wallet_id),
  alias TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('PENDING','ACTIVE','REJECTED','REVOKED')),
  verified_at TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (user_id, wallet_id)
);
CREATE TABLE IF NOT EXISTS ownership_recovery_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  wallet_id TEXT NOT NULL REFERENCES accounts(wallet_id),
  target_user_id INTEGER NOT NULL REFERENCES users(id),
  requested_by INTEGER NOT NULL REFERENCES users(id),
  approved_by INTEGER REFERENCES users(id),
  status TEXT NOT NULL CHECK (status IN ('PENDING_APPROVAL','AWAITING_CONFIRMATION','COMPLETED','REJECTED','DECLINED')),
  reason TEXT NOT NULL,
  rejection_reason TEXT,
  snapshot_owner_id INTEGER,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS ownership_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  wallet_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  from_user_id INTEGER,
  to_user_id INTEGER,
  actor_user_id INTEGER,
  recovery_request_id INTEGER,
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL
);

-- Append-only protections (SQLite analogue of the MySQL audit triggers).
CREATE TRIGGER IF NOT EXISTS entries_no_update BEFORE UPDATE ON entries
BEGIN SELECT RAISE(ABORT, 'ledger entries are append-only; post a compensating entry'); END;
CREATE TRIGGER IF NOT EXISTS entries_no_delete BEFORE DELETE ON entries
BEGIN SELECT RAISE(ABORT, 'ledger entries are append-only; post a compensating entry'); END;
CREATE TRIGGER IF NOT EXISTS txn_no_delete BEFORE DELETE ON transactions
BEGIN SELECT RAISE(ABORT, 'ledger transactions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS ownership_events_no_update BEFORE UPDATE ON ownership_events
BEGIN SELECT RAISE(ABORT, 'ownership events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS ownership_events_no_delete BEFORE DELETE ON ownership_events
BEGIN SELECT RAISE(ABORT, 'ownership events are append-only'); END;
"""


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    target = str(path or DEFAULT_DB)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30, isolation_level=None)  # explicit transaction control
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(path: str | os.PathLike | None = None) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx(path: str | os.PathLike | None = None):
    """Open a connection and run a `BEGIN IMMEDIATE` transaction (commit/rollback)."""
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


@contextmanager
def read_conn(path: str | os.PathLike | None = None):
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()
