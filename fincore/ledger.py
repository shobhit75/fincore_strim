"""Double-entry ledger, transfers, holds, reversals, beneficiaries and wallet ownership.

All mutating calls run inside a single `BEGIN IMMEDIATE` SQLite transaction, so a failed
call leaves no partial postings and competing debits are strictly serialised.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone

from .auth import Auth, now_iso
from .db import init_db, read_conn, write_tx
from .errors import LedgerError
from .money import format_money, parse_money

TRANSFER_STATUSES = ("PENDING", "PROCESSING", "COMPLETED", "CANCELLED", "REVERSED", "REVERSAL_PENDING")
SYSTEM_ACCOUNTS = [
    ("system:platform-cash", "ASSET"),
    ("system:settlement-clearing", "ASSET"),
    ("system:fee-revenue", "REVENUE"),
    ("system:suspense", "SUSPENSE"),
]
DEMO_WALLETS = [
    # username, display, wallet, opening balance
    ("anna", "Anna Verma", "wlt_anna", "184250"),
    ("rohan", "Rohan Mehta", "wlt_rohan", "92400"),
    ("nisha", "Nisha Rao", "wlt_nisha", "68180"),
    ("ishaan", "Ishaan Kapoor", "wlt_ishaan", "42750"),
]


def _uid() -> str:
    return str(uuid.uuid4())


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Ledger:
    def __init__(self, db_path=None):
        self.db_path = db_path
        init_db(db_path)
        self.auth = Auth(db_path)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _wallet_account(c, wallet_id: str):
        row = c.execute("SELECT * FROM accounts WHERE wallet_id = ?", (wallet_id,)).fetchone()
        if not row:
            raise LedgerError("NOT_FOUND", f"Wallet {wallet_id} has no ledger account")
        return row

    @staticmethod
    def _balance(c, account_id: int) -> int:
        r = c.execute(
            "SELECT COALESCE(SUM(CASE entry_type WHEN 'CREDIT' THEN amount ELSE -amount END),0) AS b "
            "FROM entries e JOIN transactions t ON t.id=e.transaction_id WHERE e.account_id=? AND t.status='POSTED'",
            (account_id,),
        ).fetchone()
        return int(r["b"])

    @staticmethod
    def _held(c, account_id: int) -> int:
        r = c.execute("SELECT COALESCE(SUM(amount),0) AS h FROM holds WHERE account_id=? AND status='ACTIVE'", (account_id,)).fetchone()
        return int(r["h"])

    def _available(self, c, account_id: int) -> int:
        return self._balance(c, account_id) - self._held(c, account_id)

    @staticmethod
    def _emit(c, event_type: str, aggregate_id: str, payload: dict) -> None:
        c.execute("INSERT INTO outbox_events (id, event_type, aggregate_id, payload, created_at) VALUES (?,?,?,?,?)",
                  (_uid(), event_type, aggregate_id, json.dumps(payload, default=str), now_iso()))

    def _post(self, c, txn_type: str, reference: str, lines: list[tuple[int, str, int]]) -> tuple[str, str]:
        if len(lines) < 2 or any(a <= 0 for _, _, a in lines):
            raise LedgerError("VALIDATION", "A posting requires at least two positive entries")
        debits = sum(a for _, t, a in lines if t == "DEBIT")
        credits = sum(a for _, t, a in lines if t == "CREDIT")
        if debits != credits:
            raise LedgerError("VALIDATION", "Unbalanced posting rejected: debit total must equal credit total")
        for account_id, _, _ in lines:
            acct = c.execute("SELECT status FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not acct or acct["status"] != "ACTIVE":
                raise LedgerError("VALIDATION", "All posting accounts must be active")
        txn_id, created = _uid(), now_iso()
        c.execute("INSERT INTO transactions (id, reference, type, status, created_at) VALUES (?,?,?,'POSTED',?)",
                  (txn_id, reference, txn_type, created))
        for account_id, entry_type, amount in lines:
            c.execute("INSERT INTO entries (transaction_id, account_id, entry_type, amount, created_at) VALUES (?,?,?,?,?)",
                      (txn_id, account_id, entry_type, amount, created))
        return txn_id, created

    @staticmethod
    def _require_admin(c, user_id: int) -> None:
        r = c.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
        if not r or r["role"] != "admin":
            raise LedgerError("FORBIDDEN", "Administrator permission is required")

    @staticmethod
    def _owner_of(c, wallet_id: str):
        r = c.execute("SELECT user_id FROM wallet_owners WHERE wallet_id=?", (wallet_id,)).fetchone()
        return int(r["user_id"]) if r else None

    def _assert_owner(self, c, user_id: int, wallet_id: str) -> None:
        # Same error for "missing" and "someone else's" so wallet ids can't be probed.
        if self._owner_of(c, wallet_id) != user_id:
            raise LedgerError("NOT_FOUND", "Wallet not found")

    @staticmethod
    def _transfer_dict(r) -> dict:
        return {
            "id": r["id"], "reference": r["reference"], "sourceWalletId": r["source_wallet_id"],
            "destinationWalletId": r["destination_wallet_id"], "amount": format_money(r["amount"]),
            "amountUnits": r["amount"], "reason": r["reason"], "status": r["status"],
            "ledgerTransactionId": r["ledger_transaction_id"], "createdAt": r["created_at"],
            "idempotencyKey": r["idempotency_key"],
        }

    # ------------------------------------------------------------------ seeding
    def seed_demo(self, demo_password: str) -> bool:
        """Create demo users/wallets once. Returns True if seeded."""
        with read_conn(self.db_path) as c:
            if c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]:
                return False
        self.auth.create_user("admin1", "Operations Admin A", "admin", demo_password)
        self.auth.create_user("admin2", "Operations Admin B", "admin", demo_password)
        user_ids = {}
        for username, display, _, _ in DEMO_WALLETS:
            user_ids[username] = self.auth.create_user(username, display, "customer", demo_password)
        with write_tx(self.db_path) as c:
            for code, typ in SYSTEM_ACCOUNTS:
                c.execute("INSERT INTO accounts (code, type) VALUES (?,?)", (code, typ))
            cash = c.execute("SELECT id FROM accounts WHERE code='system:platform-cash'").fetchone()["id"]
            for username, _, wallet, opening in DEMO_WALLETS:
                cur = c.execute("INSERT INTO accounts (wallet_id, code, type) VALUES (?,?,'LIABILITY')", (wallet, f"wallet:{wallet}"))
                self._post(c, "SEED", f"seed:{wallet}", [(cash, "DEBIT", parse_money(opening)), (cur.lastrowid, "CREDIT", parse_money(opening))])
                c.execute("INSERT INTO wallet_owners (wallet_id, user_id, assigned_at) VALUES (?,?,?)", (wallet, user_ids[username], now_iso()))
                c.execute("INSERT INTO ownership_events (wallet_id, event_type, to_user_id, reason, created_at) VALUES (?,?,?,?,?)",
                          (wallet, "ASSIGNED", user_ids[username], "Demo seed provisioning", now_iso()))
            # One pre-approved beneficiary so the first transfer works out of the box.
            c.execute("INSERT INTO wallet_beneficiaries (user_id, recipient_user_id, wallet_id, alias, status, verified_at, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (user_ids["anna"], user_ids["rohan"], "wlt_rohan", "Rohan", "ACTIVE", now_iso(), now_iso()))
        return True

    # ------------------------------------------------------------------ wallets
    def get_wallet_balance(self, wallet_id: str, user_id: int | None = None) -> dict:
        with read_conn(self.db_path) as c:
            if user_id is not None:
                self._assert_owner(c, user_id, wallet_id)
            acct = self._wallet_account(c, wallet_id)
            ledger, held = self._balance(c, acct["id"]), self._held(c, acct["id"])
        return {"walletId": wallet_id, "ledger": ledger, "held": held, "available": ledger - held, "currency": "INR"}

    def list_wallets_for_user(self, user_id: int) -> list[dict]:
        with read_conn(self.db_path) as c:
            ids = [r["wallet_id"] for r in c.execute("SELECT wallet_id FROM wallet_owners WHERE user_id=? ORDER BY wallet_id", (user_id,))]
        return [self.get_wallet_balance(w) for w in ids]

    def list_all_wallets(self) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute(
                "SELECT a.wallet_id, u.username, u.display_name FROM accounts a "
                "LEFT JOIN wallet_owners o ON o.wallet_id=a.wallet_id LEFT JOIN users u ON u.id=o.user_id "
                "WHERE a.wallet_id IS NOT NULL ORDER BY a.wallet_id").fetchall()
        out = []
        for r in rows:
            bal = self.get_wallet_balance(r["wallet_id"])
            out.append({**bal, "owner": r["display_name"], "ownerUsername": r["username"]})
        return out

    def list_users(self, role: str | None = None) -> list[dict]:
        with read_conn(self.db_path) as c:
            q = "SELECT id, username, display_name, role FROM users" + (" WHERE role=?" if role else "") + " ORDER BY id"
            return [dict(r) for r in c.execute(q, (role,) if role else ())]

    def statement(self, wallet_id: str, user_id: int | None = None) -> dict:
        with read_conn(self.db_path) as c:
            if user_id is not None:
                self._assert_owner(c, user_id, wallet_id)
            acct = self._wallet_account(c, wallet_id)
            rows = c.execute(
                "SELECT t.reference, t.type, e.entry_type, e.amount, e.created_at FROM entries e "
                "JOIN transactions t ON t.id=e.transaction_id WHERE e.account_id=? AND t.status='POSTED' ORDER BY e.id",
                (acct["id"],)).fetchall()
            held, closing = self._held(c, acct["id"]), self._balance(c, acct["id"])
        running, lines = 0, []
        for r in rows:
            signed = r["amount"] if r["entry_type"] == "CREDIT" else -r["amount"]
            running += signed
            lines.append({"reference": r["reference"], "type": r["type"], "amount": signed, "balanceAfter": running, "createdAt": r["created_at"]})
        return {"walletId": wallet_id, "currency": "INR", "openingBalance": 0, "closingBalance": closing,
                "availableBalance": closing - held, "lines": lines}

    # ---------------------------------------------------------------- transfers
    def create_transfer(self, *, principal_id: str, idempotency_key: str, source_wallet_id: str,
                        destination_wallet_id: str, amount, reason: str | None = None,
                        customer_user_id: int | None = None, admin_user_id: int | None = None) -> dict:
        """Create an internal transfer.

        `customer_user_id` enforces ownership of the source wallet and active recipient consent on
        the destination. `admin_user_id` is the operator path (role is re-checked in the DB).
        Exactly one of them must be supplied.
        """
        if (customer_user_id is None) == (admin_user_id is None):
            raise LedgerError("FORBIDDEN", "A verified actor is required")
        key = (idempotency_key or "").strip()
        if not key:
            raise LedgerError("VALIDATION", "Idempotency-Key is required")
        if len(key) > 255:
            raise LedgerError("VALIDATION", "Idempotency-Key is too long")
        if source_wallet_id == destination_wallet_id:
            raise LedgerError("VALIDATION", "Source and destination wallets must be different")
        units = parse_money(amount)
        note = (reason or "").strip()[:255] or "Internal transfer"
        req_hash = hashlib.sha256(json.dumps(
            {"p": principal_id, "s": source_wallet_id, "d": destination_wallet_id, "a": units, "r": note}, sort_keys=True).encode()).hexdigest()
        with write_tx(self.db_path) as c:
            if admin_user_id is not None:
                self._require_admin(c, admin_user_id)
            prior = c.execute("SELECT * FROM idempotency_records WHERE principal_id=? AND idem_key=?", (principal_id, key)).fetchone()
            if prior:
                if prior["request_hash"] != req_hash:
                    raise LedgerError("CONFLICT", "Idempotency key was already used with a different payload")
                t = c.execute("SELECT * FROM transfers WHERE id=?", (prior["transfer_id"],)).fetchone()
                return {**self._transfer_dict(t), "replayed": True}
            src = self._wallet_account(c, source_wallet_id)
            dst = self._wallet_account(c, destination_wallet_id)
            if customer_user_id is not None:
                self._assert_owner(c, customer_user_id, source_wallet_id)
                dest_owner = self._owner_of(c, destination_wallet_id)
                if dest_owner is None:
                    raise LedgerError("NOT_FOUND", "Destination wallet not found")
                if dest_owner != customer_user_id:
                    consent = c.execute(
                        "SELECT 1 FROM wallet_beneficiaries WHERE user_id=? AND wallet_id=? AND status='ACTIVE' AND recipient_user_id=?",
                        (customer_user_id, destination_wallet_id, dest_owner)).fetchone()
                    if not consent:
                        raise LedgerError("FORBIDDEN", "Destination is not an approved beneficiary of its current owner")
            if src["status"] != "ACTIVE" or dst["status"] != "ACTIVE":
                raise LedgerError("VALIDATION", "Wallet account is not active")
            if self._available(c, src["id"]) < units:
                raise LedgerError("INSUFFICIENT_FUNDS", "Insufficient available balance")
            reference = f"trf_{_uid()[:8]}"
            txn_id, created = self._post(c, "TRANSFER", reference, [(src["id"], "DEBIT", units), (dst["id"], "CREDIT", units)])
            transfer_id = _uid()
            c.execute("INSERT INTO transfers (id, reference, source_wallet_id, destination_wallet_id, amount, reason, status, "
                      "ledger_transaction_id, idempotency_key, principal_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (transfer_id, reference, source_wallet_id, destination_wallet_id, units, note, "COMPLETED", txn_id, key, principal_id, created))
            c.execute("INSERT INTO idempotency_records (principal_id, idem_key, request_hash, transfer_id, created_at) VALUES (?,?,?,?,?)",
                      (principal_id, key, req_hash, transfer_id, created))
            self._emit(c, "transfer.completed", transfer_id, {"reference": reference, "source": source_wallet_id,
                                                              "destination": destination_wallet_id, "amount": format_money(units)})
            t = c.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
            return {**self._transfer_dict(t), "replayed": False}

    def list_transfers(self, limit: int = 500) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute("SELECT * FROM transfers ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [self._transfer_dict(r) for r in rows]

    def list_transfers_for_user(self, user_id: int) -> list[dict]:
        with read_conn(self.db_path) as c:
            wallets = [r["wallet_id"] for r in c.execute("SELECT wallet_id FROM wallet_owners WHERE user_id=?", (user_id,))]
            if not wallets:
                return []
            ph = ",".join("?" * len(wallets))
            rows = c.execute(f"SELECT * FROM transfers WHERE source_wallet_id IN ({ph}) OR destination_wallet_id IN ({ph}) "
                             "ORDER BY created_at DESC, rowid DESC LIMIT 200", wallets + wallets).fetchall()
        return [self._transfer_dict(r) for r in rows]

    def get_transfer(self, id_or_reference: str) -> dict:
        with read_conn(self.db_path) as c:
            r = c.execute("SELECT * FROM transfers WHERE id=? OR reference=?", (id_or_reference, id_or_reference)).fetchone()
        if not r:
            raise LedgerError("NOT_FOUND", "Transfer not found")
        return self._transfer_dict(r)

    def cancel_transfer(self, admin_user_id: int, transfer_id: str) -> dict:
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            t = c.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
            if not t:
                raise LedgerError("NOT_FOUND", "Transfer not found")
            if t["status"] not in ("PENDING", "PROCESSING"):
                raise LedgerError("INVALID_STATE", "Only pending or processing transfers can be cancelled")
            c.execute("UPDATE transfers SET status='CANCELLED' WHERE id=?", (transfer_id,))
            self._emit(c, "transfer.cancelled", transfer_id, {"reason": "operator_cancelled"})
            return self._transfer_dict(c.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone())

    def reverse_transfer(self, admin_user_id: int, transfer_id: str, reason: str) -> dict:
        """Compensating posting. If the recipient lacks available funds the transfer parks as
        REVERSAL_PENDING (no ledger change) and can be retried once funds are available."""
        reason = (reason or "").strip()
        if not reason:
            raise LedgerError("VALIDATION", "A reversal reason is required")
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            t = c.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
            if not t:
                raise LedgerError("NOT_FOUND", "Transfer not found")
            if t["status"] not in ("COMPLETED", "REVERSAL_PENDING"):
                raise LedgerError("INVALID_STATE", "Only completed transfers can be reversed")
            src = self._wallet_account(c, t["source_wallet_id"])
            dst = self._wallet_account(c, t["destination_wallet_id"])
            if self._available(c, dst["id"]) < t["amount"]:
                c.execute("UPDATE transfers SET status='REVERSAL_PENDING' WHERE id=?", (transfer_id,))
                c.execute("INSERT INTO reversals (transfer_id, reason, status, created_at) VALUES (?,?,?,?) "
                          "ON CONFLICT(transfer_id) DO UPDATE SET reason=excluded.reason, status='PENDING'",
                          (transfer_id, reason[:255], "PENDING", now_iso()))
            else:
                txn_id, _ = self._post(c, "REVERSAL", f"rev_{t['reference']}", [(dst["id"], "DEBIT", t["amount"]), (src["id"], "CREDIT", t["amount"])])
                c.execute("UPDATE transfers SET status='REVERSED' WHERE id=?", (transfer_id,))
                c.execute("INSERT INTO reversals (transfer_id, reason, status, ledger_transaction_id, created_at) VALUES (?,?,?,?,?) "
                          "ON CONFLICT(transfer_id) DO UPDATE SET reason=excluded.reason, status='POSTED', ledger_transaction_id=excluded.ledger_transaction_id",
                          (transfer_id, reason[:255], "POSTED", txn_id, now_iso()))
                self._emit(c, "transfer.reversed", transfer_id, {"reason": reason})
            return self._transfer_dict(c.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone())

    # -------------------------------------------------------------------- holds
    def create_hold(self, admin_user_id: int, wallet_id: str, amount, reason: str | None = None) -> dict:
        units = parse_money(amount)
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            acct = self._wallet_account(c, wallet_id)
            if self._available(c, acct["id"]) < units:
                raise LedgerError("INSUFFICIENT_FUNDS", "Insufficient available balance for hold")
            hid = _uid()
            c.execute("INSERT INTO holds (id, account_id, amount, status, reason, created_at) VALUES (?,?,?,'ACTIVE',?,?)",
                      (hid, acct["id"], units, (reason or "").strip()[:255] or None, now_iso()))
            return {"id": hid, "walletId": wallet_id, "amount": format_money(units), "status": "ACTIVE"}

    def list_holds(self) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute("SELECT h.*, a.wallet_id FROM holds h JOIN accounts a ON a.id=h.account_id ORDER BY h.created_at DESC").fetchall()
        return [{"id": r["id"], "walletId": r["wallet_id"], "amount": format_money(r["amount"]), "status": r["status"],
                 "reason": r["reason"], "createdAt": r["created_at"]} for r in rows]

    def release_hold(self, admin_user_id: int, hold_id: str) -> None:
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            h = c.execute("SELECT status FROM holds WHERE id=?", (hold_id,)).fetchone()
            if not h:
                raise LedgerError("NOT_FOUND", "Hold not found")
            if h["status"] != "ACTIVE":
                raise LedgerError("INVALID_STATE", "Only active holds can be released")
            c.execute("UPDATE holds SET status='RELEASED' WHERE id=?", (hold_id,))

    # ------------------------------------------------------------ beneficiaries
    def add_beneficiary(self, user_id: int, wallet_id: str, alias: str) -> dict:
        alias = (alias or "").strip()
        if not alias or len(alias) > 80:
            raise LedgerError("VALIDATION", "Beneficiary alias must contain 1 to 80 characters")
        with write_tx(self.db_path) as c:
            acct = c.execute("SELECT status FROM accounts WHERE wallet_id=?", (wallet_id,)).fetchone()
            recipient = self._owner_of(c, wallet_id)
            if not acct or acct["status"] != "ACTIVE" or recipient is None:
                raise LedgerError("NOT_FOUND", "Beneficiary wallet not found")
            if recipient == user_id:
                raise LedgerError("VALIDATION", "A wallet cannot be added as its own beneficiary")
            ex = c.execute("SELECT * FROM wallet_beneficiaries WHERE user_id=? AND wallet_id=?", (user_id, wallet_id)).fetchone()
            same = ex is not None and ex["recipient_user_id"] == recipient
            if same and ex["status"] == "ACTIVE":
                return {"walletId": wallet_id, "alias": ex["alias"], "status": "ACTIVE", "note": "already approved"}
            if same and ex["status"] == "PENDING":
                return {"walletId": wallet_id, "alias": ex["alias"], "status": "PENDING", "note": "already awaiting recipient approval"}
            # New owner, or previously rejected/revoked: a fresh consent decision is required.
            if ex:
                c.execute("UPDATE wallet_beneficiaries SET recipient_user_id=?, alias=?, status='PENDING', verified_at=NULL, created_at=? WHERE id=?",
                          (recipient, alias, now_iso(), ex["id"]))
            else:
                c.execute("INSERT INTO wallet_beneficiaries (user_id, recipient_user_id, wallet_id, alias, status, created_at) VALUES (?,?,?,?,'PENDING',?)",
                          (user_id, recipient, wallet_id, alias, now_iso()))
            return {"walletId": wallet_id, "alias": alias, "status": "PENDING", "note": "sent for recipient approval"}

    def list_beneficiaries(self, user_id: int) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute(
                "SELECT b.*, u.display_name AS recipient_name, (SELECT user_id FROM wallet_owners o WHERE o.wallet_id=b.wallet_id) AS current_owner "
                "FROM wallet_beneficiaries b JOIN users u ON u.id=b.recipient_user_id WHERE b.user_id=? ORDER BY b.created_at DESC", (user_id,)).fetchall()
        out = []
        for r in rows:
            usable = r["status"] == "ACTIVE" and r["current_owner"] == r["recipient_user_id"]
            out.append({"id": r["id"], "walletId": r["wallet_id"], "alias": r["alias"], "status": r["status"],
                        "recipient": r["recipient_name"], "usable": usable, "createdAt": r["created_at"]})
        return out

    def beneficiary_requests_for_recipient(self, recipient_user_id: int) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute(
                "SELECT b.id, b.wallet_id, b.alias, b.created_at, u.display_name AS requester FROM wallet_beneficiaries b "
                "JOIN users u ON u.id=b.user_id JOIN wallet_owners o ON o.wallet_id=b.wallet_id AND o.user_id=b.recipient_user_id "
                "WHERE b.recipient_user_id=? AND b.status='PENDING' ORDER BY b.created_at", (recipient_user_id,)).fetchall()
        return [dict(r) for r in rows]

    def _decide_beneficiary(self, recipient_user_id: int, request_id: int, accept: bool) -> None:
        with write_tx(self.db_path) as c:
            r = c.execute("SELECT * FROM wallet_beneficiaries WHERE id=? AND recipient_user_id=? AND status='PENDING'",
                          (request_id, recipient_user_id)).fetchone()
            # Consent must come from the wallet's *current* owner.
            if not r or self._owner_of(c, r["wallet_id"]) != recipient_user_id:
                raise LedgerError("NOT_FOUND", "Beneficiary request not found")
            c.execute("UPDATE wallet_beneficiaries SET status=?, verified_at=? WHERE id=?",
                      ("ACTIVE" if accept else "REJECTED", now_iso() if accept else None, request_id))

    def approve_beneficiary_request(self, recipient_user_id: int, request_id: int) -> None:
        self._decide_beneficiary(recipient_user_id, request_id, True)

    def reject_beneficiary_request(self, recipient_user_id: int, request_id: int) -> None:
        self._decide_beneficiary(recipient_user_id, request_id, False)

    # --------------------------------------------------------------- ownership
    def _invalidate_consents(self, c, wallet_id: str) -> None:
        c.execute("UPDATE wallet_beneficiaries SET status='REVOKED', verified_at=NULL WHERE wallet_id=? AND status IN ('ACTIVE','PENDING')", (wallet_id,))

    @staticmethod
    def _event(c, wallet_id, event_type, from_user, to_user, actor, request_id, reason) -> None:
        c.execute("INSERT INTO ownership_events (wallet_id, event_type, from_user_id, to_user_id, actor_user_id, recovery_request_id, reason, created_at) "
                  "VALUES (?,?,?,?,?,?,?,?)", (wallet_id, event_type, from_user, to_user, actor, request_id, reason, now_iso()))

    def _customer(self, c, user_id: int) -> None:
        r = c.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
        if not r or r["role"] != "customer":
            raise LedgerError("VALIDATION", "Target must be a customer account")

    def assign_wallet_owner(self, admin_user_id: int, user_id: int, wallet_id: str, reason: str = "Initial wallet provisioning") -> None:
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            self._wallet_account(c, wallet_id)
            self._customer(c, user_id)
            if self._owner_of(c, wallet_id) is not None:
                raise LedgerError("CONFLICT", "Wallet already has an owner; use the recovery workflow to change it")
            c.execute("INSERT INTO wallet_owners (wallet_id, user_id, assigned_at) VALUES (?,?,?)", (wallet_id, user_id, now_iso()))
            self._invalidate_consents(c, wallet_id)
            self._event(c, wallet_id, "ASSIGNED", None, user_id, admin_user_id, None, reason[:255])

    def release_wallet_ownership(self, user_id: int, wallet_id: str, reason: str) -> None:
        reason = (reason or "").strip()
        if not reason:
            raise LedgerError("VALIDATION", "A release reason is required")
        with write_tx(self.db_path) as c:
            self._assert_owner(c, user_id, wallet_id)
            open_req = c.execute("SELECT 1 FROM ownership_recovery_requests WHERE wallet_id=? AND status IN ('PENDING_APPROVAL','AWAITING_CONFIRMATION')", (wallet_id,)).fetchone()
            if open_req:
                raise LedgerError("CONFLICT", "An ownership recovery request is open for this wallet")
            c.execute("DELETE FROM wallet_owners WHERE wallet_id=?", (wallet_id,))
            self._invalidate_consents(c, wallet_id)
            self._event(c, wallet_id, "RELEASED", user_id, None, user_id, None, reason[:255])

    def request_ownership_recovery(self, admin_user_id: int, wallet_id: str, target_user_id: int, reason: str) -> int:
        reason = (reason or "").strip()
        if not reason:
            raise LedgerError("VALIDATION", "A recovery reason is required")
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            self._wallet_account(c, wallet_id)
            self._customer(c, target_user_id)
            owner = self._owner_of(c, wallet_id)
            if owner == target_user_id:
                raise LedgerError("VALIDATION", "Target already owns this wallet")
            if c.execute("SELECT 1 FROM ownership_recovery_requests WHERE wallet_id=? AND status IN ('PENDING_APPROVAL','AWAITING_CONFIRMATION')", (wallet_id,)).fetchone():
                raise LedgerError("CONFLICT", "An ownership recovery request is already open for this wallet")
            cur = c.execute("INSERT INTO ownership_recovery_requests (wallet_id, target_user_id, requested_by, status, reason, snapshot_owner_id, created_at) "
                            "VALUES (?,?,?,'PENDING_APPROVAL',?,?,?)", (wallet_id, target_user_id, admin_user_id, reason[:255], owner, now_iso()))
            rid = int(cur.lastrowid)
            self._event(c, wallet_id, "RECOVERY_REQUESTED", owner, target_user_id, admin_user_id, rid, reason[:255])
            return rid

    def _recovery(self, c, request_id: int, *statuses: str):
        r = c.execute("SELECT * FROM ownership_recovery_requests WHERE id=?", (request_id,)).fetchone()
        if not r:
            raise LedgerError("NOT_FOUND", "Recovery request not found")
        if r["status"] not in statuses:
            raise LedgerError("INVALID_STATE", f"Request is {r['status']}")
        return r

    def approve_ownership_recovery(self, admin_user_id: int, request_id: int) -> None:
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            r = self._recovery(c, request_id, "PENDING_APPROVAL")
            if r["requested_by"] == admin_user_id:
                raise LedgerError("FORBIDDEN", "Maker-checker: a different administrator must approve this request")
            if self._owner_of(c, r["wallet_id"]) != r["snapshot_owner_id"]:
                raise LedgerError("CONFLICT", "Wallet ownership changed after the request was created; submit a new request")
            c.execute("UPDATE ownership_recovery_requests SET status='AWAITING_CONFIRMATION', approved_by=? WHERE id=?", (admin_user_id, request_id))
            self._event(c, r["wallet_id"], "RECOVERY_APPROVED", r["snapshot_owner_id"], r["target_user_id"], admin_user_id, request_id, "Approved by second administrator")

    def reject_ownership_recovery(self, admin_user_id: int, request_id: int, reason: str) -> None:
        reason = (reason or "").strip()
        if not reason:
            raise LedgerError("VALIDATION", "A rejection reason is required")
        with write_tx(self.db_path) as c:
            self._require_admin(c, admin_user_id)
            r = self._recovery(c, request_id, "PENDING_APPROVAL", "AWAITING_CONFIRMATION")
            c.execute("UPDATE ownership_recovery_requests SET status='REJECTED', rejection_reason=?, resolved_at=? WHERE id=?", (reason[:255], now_iso(), request_id))
            self._event(c, r["wallet_id"], "RECOVERY_REJECTED", None, r["target_user_id"], admin_user_id, request_id, reason[:255])

    def confirm_ownership_recovery(self, user_id: int, request_id: int) -> None:
        with write_tx(self.db_path) as c:
            r = self._recovery(c, request_id, "AWAITING_CONFIRMATION")
            if r["target_user_id"] != user_id:
                raise LedgerError("NOT_FOUND", "Recovery request not found")
            current = self._owner_of(c, r["wallet_id"])
            if current != r["snapshot_owner_id"]:
                raise LedgerError("CONFLICT", "Wallet ownership changed after approval; a new request is required")
            if current is None:
                c.execute("INSERT INTO wallet_owners (wallet_id, user_id, assigned_at) VALUES (?,?,?)", (r["wallet_id"], user_id, now_iso()))
            else:
                c.execute("UPDATE wallet_owners SET user_id=?, assigned_at=? WHERE wallet_id=?", (user_id, now_iso(), r["wallet_id"]))
            self._invalidate_consents(c, r["wallet_id"])
            c.execute("UPDATE ownership_recovery_requests SET status='COMPLETED', resolved_at=? WHERE id=?", (now_iso(), request_id))
            self._event(c, r["wallet_id"], "RECOVERY_CONFIRMED", current, user_id, user_id, request_id, "Confirmed by target customer")

    def decline_ownership_recovery(self, user_id: int, request_id: int, reason: str) -> None:
        reason = (reason or "").strip() or "Declined by customer"
        with write_tx(self.db_path) as c:
            r = self._recovery(c, request_id, "PENDING_APPROVAL", "AWAITING_CONFIRMATION")
            if r["target_user_id"] != user_id:
                raise LedgerError("NOT_FOUND", "Recovery request not found")
            c.execute("UPDATE ownership_recovery_requests SET status='DECLINED', rejection_reason=?, resolved_at=? WHERE id=?", (reason[:255], now_iso(), request_id))
            self._event(c, r["wallet_id"], "RECOVERY_DECLINED", None, user_id, user_id, request_id, reason[:255])

    def list_recovery_requests(self, *, admin: bool, user_id: int | None = None) -> list[dict]:
        q = ("SELECT r.*, t.display_name AS target_name, m.display_name AS maker_name FROM ownership_recovery_requests r "
             "JOIN users t ON t.id=r.target_user_id JOIN users m ON m.id=r.requested_by ")
        with read_conn(self.db_path) as c:
            rows = c.execute(q + ("" if admin else "WHERE r.target_user_id=? ") + "ORDER BY r.id DESC LIMIT 100", () if admin else (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def list_ownership_events(self, *, wallet_id: str | None = None, user_id: int | None = None, limit: int = 100) -> list[dict]:
        sql = ("SELECT e.*, f.display_name AS from_name, t.display_name AS to_name, a.display_name AS actor_name FROM ownership_events e "
               "LEFT JOIN users f ON f.id=e.from_user_id LEFT JOIN users t ON t.id=e.to_user_id LEFT JOIN users a ON a.id=e.actor_user_id ")
        where, params = [], []
        if wallet_id:
            where.append("e.wallet_id=?"); params.append(wallet_id)
        if user_id is not None:
            where.append("(e.from_user_id=? OR e.to_user_id=?)"); params += [user_id, user_id]
        sql += ("WHERE " + " AND ".join(where) + " " if where else "") + "ORDER BY e.id DESC LIMIT ?"
        with read_conn(self.db_path) as c:
            return [dict(r) for r in c.execute(sql, params + [limit])]

    # ---------------------------------------------------------- ops / integrity
    def list_outbox_events(self, limit: int = 100) -> list[dict]:
        with read_conn(self.db_path) as c:
            rows = c.execute("SELECT * FROM outbox_events ORDER BY created_at DESC, rowid DESC LIMIT ?", (max(1, min(500, limit)),)).fetchall()
        return [{"id": r["id"], "type": r["event_type"], "aggregateId": r["aggregate_id"], "payload": json.loads(r["payload"]),
                 "createdAt": r["created_at"], "publishedAt": r["published_at"], "deadLetteredAt": r["dead_lettered_at"]} for r in rows]

    def integrity(self) -> dict:
        with read_conn(self.db_path) as c:
            broken = c.execute(
                "SELECT COUNT(*) n FROM (SELECT t.id FROM transactions t LEFT JOIN entries e ON e.transaction_id=t.id WHERE t.status='POSTED' "
                "GROUP BY t.id HAVING COUNT(e.id)<2 OR COALESCE(SUM(CASE WHEN e.entry_type='DEBIT' THEN e.amount END),0) "
                "<> COALESCE(SUM(CASE WHEN e.entry_type='CREDIT' THEN e.amount END),0))").fetchone()["n"]
            posted = c.execute("SELECT COUNT(*) n FROM transactions WHERE status='POSTED'").fetchone()["n"]
            pending = c.execute("SELECT COUNT(*) n FROM outbox_events WHERE published_at IS NULL AND dead_lettered_at IS NULL").fetchone()["n"]
            dead = c.execute("SELECT COUNT(*) n FROM outbox_events WHERE dead_lettered_at IS NOT NULL").fetchone()["n"]
            total_net = c.execute("SELECT COALESCE(SUM(CASE entry_type WHEN 'CREDIT' THEN amount ELSE -amount END),0) s FROM entries").fetchone()["s"]
        return {"balancedTransactions": broken == 0, "postedTransactions": posted, "outboxPending": pending,
                "outboxDeadLettered": dead, "ledgerNetZero": total_net == 0}

    def operations_snapshot(self) -> dict:
        transfers, holds, integ = self.list_transfers(), self.list_holds(), self.integrity()
        completed = [t for t in transfers if t["status"] == "COMPLETED"]
        return {
            "asOf": now_iso(), "paymentIntents": len(transfers), "completedTransfers": len(completed),
            "inFlightTransfers": len([t for t in transfers if t["status"] in ("PENDING", "PROCESSING")]),
            "reversedTransfers": len([t for t in transfers if t["status"] in ("REVERSED", "REVERSAL_PENDING")]),
            "completedAmountUnits": sum(t["amountUnits"] for t in completed),
            "activeHolds": len([h for h in holds if h["status"] == "ACTIVE"]),
            **integ, "providerRails": "NOT_CONNECTED", "webhookDispatcher": "DISABLED", "settlementProcessor": "NOT_CONNECTED",
        }

    def risk_assessments(self, limit: int = 100) -> list[dict]:
        """Read-only demo heuristics over internal transfer history (port of listRiskAssessments)."""
        limit = max(1, min(500, int(limit)))
        chrono = sorted(self.list_transfers(), key=lambda t: _dt(t["createdAt"]))
        out = []
        for t in chrono[-limit:]:
            ts = _dt(t["createdAt"])
            prior = [p for p in chrono if p["sourceWalletId"] == t["sourceWalletId"] and p["id"] != t["id"] and _dt(p["createdAt"]) < ts]
            age = lambda p: (ts - _dt(p["createdAt"])).total_seconds()  # noqa: E731
            recent = [p for p in prior if age(p) <= 600]
            baseline = sorted(p["amountUnits"] for p in prior if age(p) <= 30 * 86400 and p["amountUnits"] > 0)
            if not baseline:
                median = 0.0
            elif len(baseline) % 2:
                median = float(baseline[len(baseline) // 2])
            else:
                median = (baseline[len(baseline) // 2 - 1] + baseline[len(baseline) // 2]) / 2
            amount = float(t["amountUnits"])
            velocity = min(1.0, len(recent) / 4)
            anomaly = max(0.0, min(1.0, (amount / median - 1) / 4)) if median > 0 else 0.25
            new_ben = 0.0 if any(p["destinationWalletId"] == t["destinationWalletId"] for p in prior) else 0.5
            exc = [p for p in prior if age(p) <= 7 * 86400 and p["status"] in ("CANCELLED", "REVERSAL_PENDING", "REVERSED")]
            op_exc = min(1.0, len(exc) / 3)
            hour = ts.astimezone(timezone.utc).hour
            off = 1.0 if hour < 6 or hour >= 22 else 0.0
            score = round(0.30 * velocity + 0.25 * anomaly + 0.20 * new_ben + 0.15 * op_exc + 0.10 * off, 4)
            band = "HIGH" if score >= 0.65 else "MEDIUM" if score >= 0.35 else "LOW"
            reasons = []
            if velocity >= 0.5: reasons.append("Several transfers originated from this wallet within ten minutes")
            if anomaly >= 0.5: reasons.append("Amount is materially above this wallet's recent transfer baseline")
            if new_ben > 0: reasons.append("This is a first observed transfer to the destination wallet")
            if op_exc > 0: reasons.append("Recent cancelled or reversed transfers were observed for the source wallet")
            if off > 0: reasons.append("Transfer timestamp falls in the UTC off-hours window")
            if not reasons: reasons.append("No elevated signal was found in the available transfer history")
            out.append({"transferId": t["id"], "reference": t["reference"], "sourceWalletId": t["sourceWalletId"],
                        "destinationWalletId": t["destinationWalletId"], "amount": t["amount"], "createdAt": t["createdAt"],
                        "score": score, "band": band, "ruleVersion": "RV-2026.12-demo",
                        "signals": {"velocity": velocity, "amountAnomaly": anomaly, "newBeneficiary": new_ben,
                                    "operationalExceptions": op_exc, "offHours": off}, "reasons": reasons})
        return list(reversed(out))
