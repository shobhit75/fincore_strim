import sqlite3
import threading

import pytest

from fincore.errors import LedgerError
from fincore.money import format_money, parse_money


def xfer(led, ids, who="anna", src="wlt_anna", dst="wlt_rohan", amount="100", key="k1", reason=None):
    return led.create_transfer(principal_id=f"user:{ids[who]}", idempotency_key=key, source_wallet_id=src,
                               destination_wallet_id=dst, amount=amount, reason=reason, customer_user_id=ids[who])


def bal(led, w):
    return led.get_wallet_balance(w)["ledger"]


def test_money_parsing():
    assert parse_money("12.3456") == 123456
    assert format_money(parse_money("184250")) == "184250"
    for bad in ["0", "-1", "1.23456", "abc", "", "1e3"]:
        with pytest.raises(LedgerError):
            parse_money(bad)


def test_seed_balanced_and_idempotent(led):
    assert led.integrity()["balancedTransactions"] and led.integrity()["ledgerNetZero"]
    assert led.seed_demo("x") is False
    assert bal(led, "wlt_anna") == parse_money("184250")


def test_transfer_moves_money_and_balances(led, ids):
    t = xfer(led, ids, amount="250.5")
    assert t["status"] == "COMPLETED"
    assert bal(led, "wlt_anna") == parse_money("184250") - parse_money("250.5")
    assert bal(led, "wlt_rohan") == parse_money("92400") + parse_money("250.5")
    assert led.integrity()["ledgerNetZero"]
    assert led.list_outbox_events()[0]["type"] == "transfer.completed"


def test_idempotent_replay_and_conflict(led, ids):
    a = xfer(led, ids, key="same")
    b = xfer(led, ids, key="same")
    assert b["replayed"] and a["id"] == b["id"]
    assert bal(led, "wlt_rohan") == parse_money("92400") + parse_money("100")
    with pytest.raises(LedgerError) as e:
        xfer(led, ids, key="same", amount="101")
    assert e.value.code == "CONFLICT"


def test_insufficient_funds_rolls_back(led, ids):
    before = led.integrity()["postedTransactions"]
    with pytest.raises(LedgerError) as e:
        xfer(led, ids, amount="999999")
    assert e.value.code == "INSUFFICIENT_FUNDS"
    assert led.integrity()["postedTransactions"] == before
    assert led.list_transfers() == []


def test_holds_reduce_available(led, ids):
    admin = ids["admin1"]
    h = led.create_hold(admin, "wlt_ishaan", "42000", "test")
    assert led.get_wallet_balance("wlt_ishaan")["available"] == parse_money("750")
    with pytest.raises(LedgerError):
        xfer(led, ids, who="ishaan", src="wlt_ishaan", dst="wlt_rohan", amount="800")  # no consent anyway
    led.release_hold(admin, h["id"])
    assert led.get_wallet_balance("wlt_ishaan")["available"] == parse_money("42750")
    with pytest.raises(LedgerError):
        led.release_hold(admin, h["id"])


def test_customer_cannot_spend_others_wallet(led, ids):
    with pytest.raises(LedgerError) as e:
        xfer(led, ids, who="rohan", src="wlt_anna", dst="wlt_rohan")
    assert e.value.code == "NOT_FOUND"


def test_customer_requires_beneficiary_consent_flow(led, ids):
    with pytest.raises(LedgerError) as e:  # anna -> nisha has no consent
        xfer(led, ids, dst="wlt_nisha", key="n1")
    assert e.value.code == "FORBIDDEN"
    led.add_beneficiary(ids["anna"], "wlt_nisha", "Nisha")
    with pytest.raises(LedgerError):  # still pending
        xfer(led, ids, dst="wlt_nisha", key="n2")
    reqs = led.beneficiary_requests_for_recipient(ids["nisha"])
    assert len(reqs) == 1
    with pytest.raises(LedgerError):  # wrong recipient cannot approve
        led.approve_beneficiary_request(ids["rohan"], reqs[0]["id"])
    led.approve_beneficiary_request(ids["nisha"], reqs[0]["id"])
    assert xfer(led, ids, dst="wlt_nisha", key="n3")["status"] == "COMPLETED"


def test_rejected_beneficiary_blocks_and_can_be_rerequested(led, ids):
    led.add_beneficiary(ids["anna"], "wlt_nisha", "N")
    r = led.beneficiary_requests_for_recipient(ids["nisha"])[0]
    led.reject_beneficiary_request(ids["nisha"], r["id"])
    with pytest.raises(LedgerError):
        xfer(led, ids, dst="wlt_nisha", key="x")
    assert led.add_beneficiary(ids["anna"], "wlt_nisha", "N")["status"] == "PENDING"


def test_cannot_add_own_wallet_or_unknown(led, ids):
    with pytest.raises(LedgerError):
        led.add_beneficiary(ids["anna"], "wlt_anna", "me")
    with pytest.raises(LedgerError):
        led.add_beneficiary(ids["anna"], "wlt_nope", "x")


def test_reverse_transfer_and_pending_retry(led, ids):
    admin = ids["admin1"]
    t = xfer(led, ids, amount="1000")
    r = led.reverse_transfer(admin, t["id"], "customer dispute")
    assert r["status"] == "REVERSED"
    assert bal(led, "wlt_anna") == parse_money("184250")
    assert led.integrity()["ledgerNetZero"]
    with pytest.raises(LedgerError):
        led.reverse_transfer(admin, t["id"], "again")
    # Recipient has spent funds -> REVERSAL_PENDING with no ledger change
    led.add_beneficiary(ids["ishaan"], "wlt_rohan", "R")
    rq = led.beneficiary_requests_for_recipient(ids["rohan"])[0]
    led.approve_beneficiary_request(ids["rohan"], rq["id"])
    t2 = xfer(led, ids, who="ishaan", src="wlt_ishaan", dst="wlt_rohan", amount="40000", key="i1")
    assert t2["status"] == "COMPLETED"
    led.create_hold(admin, "wlt_rohan", str(parse_money("1") and "132000"))  # lock funds
    pend = led.reverse_transfer(admin, t2["id"], "fraud")
    assert pend["status"] == "REVERSAL_PENDING"
    assert bal(led, "wlt_ishaan") == parse_money("2750")
    for h in led.list_holds():
        led.release_hold(admin, h["id"])
    assert led.reverse_transfer(admin, t2["id"], "fraud")["status"] == "REVERSED"
    assert bal(led, "wlt_ishaan") == parse_money("42750")


def test_non_admin_forbidden(led, ids):
    with pytest.raises(LedgerError) as e:
        led.create_hold(ids["anna"], "wlt_anna", "1")
    assert e.value.code == "FORBIDDEN"
    with pytest.raises(LedgerError):
        led.reverse_transfer(ids["anna"], "x", "y")


def test_ledger_entries_are_append_only(led, tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE entries SET amount = 1 WHERE id = 1")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM entries")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE ownership_events SET reason='x'")


def test_unbalanced_posting_rejected(led):
    from fincore.db import write_tx
    with write_tx(led.db_path) as c:
        a = led._wallet_account(c, "wlt_anna")["id"]
        b = led._wallet_account(c, "wlt_rohan")["id"]
        with pytest.raises(LedgerError):
            led._post(c, "X", "bad", [(a, "DEBIT", 10), (b, "CREDIT", 9)])


def test_concurrent_debits_cannot_overspend(led, ids):
    """Two simultaneous 15 debits against 20 available: exactly one wins."""
    led.add_beneficiary(ids["ishaan"], "wlt_rohan", "R")
    led.approve_beneficiary_request(ids["rohan"], led.beneficiary_requests_for_recipient(ids["rohan"])[0]["id"])
    # drain ishaan down to 20 via an admin transfer
    led.create_transfer(principal_id="admin", idempotency_key="drain", source_wallet_id="wlt_ishaan",
                        destination_wallet_id="wlt_nisha", amount=str(42750 - 20), admin_user_id=ids["admin1"])
    results, barrier = [], threading.Barrier(2)

    def run(i):
        barrier.wait()
        try:
            results.append(xfer(led, ids, who="ishaan", src="wlt_ishaan", dst="wlt_rohan", amount="15", key=f"c{i}"))
        except LedgerError as e:
            results.append(e)

    ts = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    ok = [r for r in results if isinstance(r, dict)]
    bad = [r for r in results if isinstance(r, LedgerError)]
    assert len(ok) == 1 and len(bad) == 1 and bad[0].code == "INSUFFICIENT_FUNDS"
    assert bal(led, "wlt_ishaan") == parse_money("5")
    assert led.integrity()["ledgerNetZero"]


def test_statement_running_balance(led, ids):
    xfer(led, ids, amount="50")
    s = led.statement("wlt_anna", user_id=ids["anna"])
    assert s["lines"][-1]["balanceAfter"] == s["closingBalance"] == parse_money("184200")
    with pytest.raises(LedgerError):
        led.statement("wlt_anna", user_id=ids["rohan"])


def test_ownership_recovery_maker_checker(led, ids):
    a1, a2 = ids["admin1"], ids["admin2"]
    led.add_beneficiary(ids["anna"], "wlt_nisha", "N")
    led.approve_beneficiary_request(ids["nisha"], led.beneficiary_requests_for_recipient(ids["nisha"])[0]["id"])
    rid = led.request_ownership_recovery(a1, "wlt_nisha", ids["ishaan"], "lost access")
    with pytest.raises(LedgerError) as e:  # same admin cannot approve
        led.approve_ownership_recovery(a1, rid)
    assert e.value.code == "FORBIDDEN"
    with pytest.raises(LedgerError):  # not yet approved -> cannot confirm
        led.confirm_ownership_recovery(ids["ishaan"], rid)
    led.approve_ownership_recovery(a2, rid)
    with pytest.raises(LedgerError):  # only target may confirm
        led.confirm_ownership_recovery(ids["anna"], rid)
    led.confirm_ownership_recovery(ids["ishaan"], rid)
    assert [w["walletId"] for w in led.list_wallets_for_user(ids["ishaan"])] == ["wlt_ishaan", "wlt_nisha"]
    assert led.list_wallets_for_user(ids["nisha"]) == []
    # previous consent invalidated -> anna must re-request
    with pytest.raises(LedgerError):
        xfer(led, ids, dst="wlt_nisha", key="after")
    types = [e["event_type"] for e in led.list_ownership_events(wallet_id="wlt_nisha")]
    assert types[:3] == ["RECOVERY_CONFIRMED", "RECOVERY_APPROVED", "RECOVERY_REQUESTED"]


def test_recovery_decline_and_duplicate_open(led, ids):
    rid = led.request_ownership_recovery(ids["admin1"], "wlt_nisha", ids["ishaan"], "r")
    with pytest.raises(LedgerError):
        led.request_ownership_recovery(ids["admin2"], "wlt_nisha", ids["anna"], "r2")
    led.decline_ownership_recovery(ids["ishaan"], rid, "not me")
    assert led.list_recovery_requests(admin=True)[0]["status"] == "DECLINED"


def test_release_and_assign(led, ids):
    led.release_wallet_ownership(ids["nisha"], "wlt_nisha", "closing")
    with pytest.raises(LedgerError):
        xfer(led, ids, who="nisha", src="wlt_nisha", dst="wlt_rohan")
    with pytest.raises(LedgerError):
        led.assign_wallet_owner(ids["admin1"], ids["anna"], "wlt_anna")  # owned
    led.assign_wallet_owner(ids["admin1"], ids["ishaan"], "wlt_nisha")
    assert any(w["walletId"] == "wlt_nisha" for w in led.list_wallets_for_user(ids["ishaan"]))


def test_risk_assessments(led, ids):
    for i in range(5):
        xfer(led, ids, amount="10", key=f"r{i}")
    xfer(led, ids, amount="5000", key="big")
    r = led.risk_assessments()
    assert r[0]["amount"] == "5000" and r[0]["signals"]["velocity"] == 1.0
    assert r[0]["score"] > r[-1]["score"] - 1
    assert all(x["band"] in ("LOW", "MEDIUM", "HIGH") for x in r)
    snap = led.operations_snapshot()
    assert snap["completedTransfers"] == 6 and snap["providerRails"] == "NOT_CONNECTED"


def test_sessions(led, ids):
    a = led.auth
    tok, user = a.login("Anna", "pw-test-123")
    assert a.verify(tok)["id"] == ids["anna"]
    assert a.verify(tok + "x") is None
    with pytest.raises(LedgerError):
        a.login("anna", "wrong")
    tok2, _ = a.login("anna", "pw-test-123")
    sid = a.verify(tok)["session_id"]
    assert a.revoke_other_sessions(ids["anna"], sid) == 1
    assert a.verify(tok2) is None and a.verify(tok) is not None
    a.logout(tok)
    assert a.verify(tok) is None
