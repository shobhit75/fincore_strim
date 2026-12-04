"""FinCore - Streamlit edition. Educational simulation: never use with real money or real data."""
from __future__ import annotations

import os
import uuid

import pandas as pd
import streamlit as st

from fincore.errors import LedgerError
from fincore.ledger import Ledger
from fincore.money import display_money, format_money

st.set_page_config(page_title="FinCore", page_icon="🏦", layout="wide")

DEMO_PASSWORD = os.environ.get("FINCORE_DEMO_PASSWORD", "fincore-demo")


@st.cache_resource
def get_ledger() -> Ledger:
    led = Ledger()
    led.seed_demo(DEMO_PASSWORD)
    return led


led = get_ledger()
ss = st.session_state


# ----------------------------------------------------------------- helpers
def flash(msg: str, kind: str = "success") -> None:
    ss["_flash"] = (kind, msg)


def show_flash() -> None:
    if "_flash" in ss:
        kind, msg = ss.pop("_flash")
        {"success": st.success, "warning": st.warning, "error": st.error}.get(kind, st.info)(msg)


def attempt(fn, *args, ok: str | None = None, rerun: bool = True, **kwargs):
    """Run a ledger call, surfacing LedgerError as a friendly message."""
    try:
        result = fn(*args, **kwargs)
    except LedgerError as e:
        st.error(f"{e.message}  \n`{e.code}`")
        return None
    if ok:
        flash(ok)
    if rerun:
        st.rerun()
    return result if result is not None else True


def money_df(rows: list[dict], money_cols: list[str]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    for col in money_cols:
        if col in df:
            df[col] = df[col].map(lambda v: display_money(v) if isinstance(v, int) else v)
    return df


def short_ts(df: pd.DataFrame, col: str = "createdAt") -> pd.DataFrame:
    if col in df:
        df[col] = pd.to_datetime(df[col]).dt.strftime("%Y-%m-%d %H:%M:%S")
    return df


def current_user() -> dict | None:
    user = led.auth.verify(ss.get("token"))
    if user is None:
        ss.pop("token", None)
    return user


# ------------------------------------------------------------------- login
def login_view() -> None:
    st.title("🏦 FinCore")
    st.caption("Digital wallet, double-entry ledger and payment-operations learning platform (Streamlit edition)")
    st.warning("Educational simulation. Do not enter real money, bank, card, identity or authentication data.", icon="⚠️")
    left, right = st.columns([1, 1])
    with left:
        with st.form("login"):
            username = st.text_input("Username", placeholder="anna")
            password = st.text_input("Password", type="password")
            if st.form_submit_button("Sign in", type="primary", width="stretch"):
                try:
                    token, _ = led.auth.login(username, password)
                except LedgerError as e:
                    st.error(e.message)
                else:
                    ss["token"] = token
                    st.rerun()
    with right:
        st.subheader("Demo accounts")
        st.markdown(
            f"Password for all demo users: `{DEMO_PASSWORD}`\n\n"
            "| Username | Role | Wallet |\n|---|---|---|\n"
            "| `anna` | customer | `wlt_anna` (pre-approved beneficiary: Rohan) |\n"
            "| `rohan` | customer | `wlt_rohan` |\n"
            "| `nisha` | customer | `wlt_nisha` |\n"
            "| `ishaan` | customer | `wlt_ishaan` |\n"
            "| `admin1`, `admin2` | operator | two admins enable the maker-checker flow |"
        )
        st.caption("Tip: open a second browser/incognito window to sign in as another user at the same time.")


# -------------------------------------------------------- customer pages
def page_wallets(user: dict) -> None:
    st.header("My wallets")
    wallets = led.list_wallets_for_user(user["id"])
    if not wallets:
        st.info("You do not currently own a wallet. An administrator can provision one, or a recovery request may be waiting under **Wallet ownership**.")
        return
    for w in wallets:
        with st.container(border=True):
            st.subheader(w["walletId"])
            a, b, c = st.columns(3)
            a.metric("Ledger balance", display_money(w["ledger"]))
            b.metric("On hold", display_money(w["held"]))
            c.metric("Available", display_money(w["available"]))
    st.subheader("Recent activity")
    transfers = led.list_transfers_for_user(user["id"])
    if transfers:
        mine = {w["walletId"] for w in wallets}
        df = pd.DataFrame(transfers)
        df["direction"] = df["sourceWalletId"].map(lambda s: "Sent" if s in mine else "Received")
        df["amount"] = df["amountUnits"].map(display_money)
        st.dataframe(short_ts(df)[["createdAt", "reference", "direction", "sourceWalletId", "destinationWalletId", "amount", "status", "reason"]],
                     hide_index=True, width="stretch")
    else:
        st.caption("No transfers yet.")


def page_transfer(user: dict) -> None:
    st.header("Send money")
    wallets = led.list_wallets_for_user(user["id"])
    if not wallets:
        st.info("You need a wallet to send money.")
        return
    bens = [b for b in led.list_beneficiaries(user["id"]) if b["usable"]]
    if not bens:
        st.info("No approved beneficiaries yet. Add one under **Beneficiaries**; the recipient must approve before you can send.")
        return
    # One idempotency key per rendered form; re-submitting the same key can never double-post.
    ss.setdefault("idem_key", f"web-{uuid.uuid4()}")
    with st.form("transfer"):
        src = st.selectbox("From", [w["walletId"] for w in wallets],
                           format_func=lambda i: f"{i} - available {display_money(next(w['available'] for w in wallets if w['walletId'] == i))}")
        dest = st.selectbox("To (approved beneficiary)", [b["walletId"] for b in bens],
                            format_func=lambda i: f"{next(b['alias'] for b in bens if b['walletId'] == i)} ({i})")
        amount = st.text_input("Amount (INR)", value="100", help="Up to 4 decimal places")
        reason = st.text_input("Reference note (optional)", max_chars=255)
        st.caption(f"Idempotency key: `{ss['idem_key']}`")
        submitted = st.form_submit_button("Send", type="primary")
    if submitted:
        t = attempt(led.create_transfer, principal_id=f"user:{user['id']}", idempotency_key=ss["idem_key"], source_wallet_id=src,
                    destination_wallet_id=dest, amount=amount, reason=reason, customer_user_id=user["id"], rerun=False)
        if t:
            ss.pop("idem_key", None)
            flash(f"Transfer {t['reference']} completed: {display_money(t['amountUnits'])} to {dest}.")
            st.rerun()


def page_statement(user: dict) -> None:
    st.header("Statement")
    wallets = led.list_wallets_for_user(user["id"])
    if not wallets:
        st.info("You do not own a wallet.")
        return
    wid = st.selectbox("Wallet", [w["walletId"] for w in wallets])
    s = led.statement(wid, user_id=user["id"])
    a, b, c = st.columns(3)
    a.metric("Opening", display_money(s["openingBalance"]))
    b.metric("Closing", display_money(s["closingBalance"]))
    c.metric("Available", display_money(s["availableBalance"]))
    if s["lines"]:
        df = money_df(s["lines"], ["amount", "balanceAfter"])
        st.dataframe(short_ts(df).iloc[::-1], hide_index=True, width="stretch")
        csv = pd.DataFrame([{**l, "amount": format_money(l["amount"]), "balanceAfter": format_money(l["balanceAfter"])} for l in s["lines"]]).to_csv(index=False)
        st.download_button("Download CSV", csv, file_name=f"statement_{wid}.csv", mime="text/csv")


def page_beneficiaries(user: dict) -> None:
    st.header("Beneficiaries")
    st.caption("A beneficiary is usable only after the wallet's current owner approves your request.")
    incoming = led.beneficiary_requests_for_recipient(user["id"])
    if incoming:
        st.subheader(f"Requests to receive money from others ({len(incoming)})")
        for r in incoming:
            with st.container(border=True):
                st.write(f"**{r['requester']}** wants to add your wallet `{r['wallet_id']}` as “{r['alias']}”.")
                a, b, _ = st.columns([1, 1, 4])
                if a.button("Approve", key=f"ba{r['id']}", type="primary"):
                    attempt(led.approve_beneficiary_request, user["id"], r["id"], ok="Beneficiary approved.")
                if b.button("Reject", key=f"br{r['id']}"):
                    attempt(led.reject_beneficiary_request, user["id"], r["id"], ok="Beneficiary request rejected.")
    st.subheader("Add a beneficiary")
    with st.form("addben", clear_on_submit=True):
        wallet_id = st.text_input("Recipient wallet ID", placeholder="wlt_nisha")
        alias = st.text_input("Alias", max_chars=80, placeholder="Nisha")
        if st.form_submit_button("Request approval"):
            res = attempt(led.add_beneficiary, user["id"], wallet_id.strip(), alias, rerun=False)
            if res:
                flash(f"{res['alias']}: {res['status']} ({res['note']})")
                st.rerun()
    st.subheader("My beneficiaries")
    rows = led.list_beneficiaries(user["id"])
    if rows:
        st.dataframe(short_ts(pd.DataFrame(rows))[["alias", "walletId", "recipient", "status", "usable", "createdAt"]], hide_index=True, width="stretch")
    else:
        st.caption("None yet.")


def page_ownership(user: dict) -> None:
    st.header("Wallet ownership")
    reqs = [r for r in led.list_recovery_requests(admin=False, user_id=user["id"]) if r["status"] in ("PENDING_APPROVAL", "AWAITING_CONFIRMATION")]
    for r in reqs:
        with st.container(border=True):
            st.write(f"Recovery request **#{r['id']}** for wallet `{r['wallet_id']}` - status **{r['status']}**")
            st.caption(f"Reason: {r['reason']}")
            if r["status"] == "AWAITING_CONFIRMATION":
                st.write("Two administrators have approved. Confirm from this signed-in session to take ownership.")
                a, b, _ = st.columns([1, 1, 4])
                if a.button("Confirm ownership", key=f"cf{r['id']}", type="primary"):
                    attempt(led.confirm_ownership_recovery, user["id"], r["id"], ok="You are now the wallet owner. Earlier beneficiary consents were revoked.")
                if b.button("Decline", key=f"dc{r['id']}"):
                    attempt(led.decline_ownership_recovery, user["id"], r["id"], "Declined by customer", ok="Request declined.")
            else:
                st.write("Waiting for a second administrator to approve.")
    st.info("Maker-checker recovery plus your confirmation proves control of a FinCore session only. It is not KYC or legal identity verification.", icon="ℹ️")
    wallets = led.list_wallets_for_user(user["id"])
    if wallets:
        with st.expander("Release a wallet I own"):
            with st.form("release"):
                wid = st.selectbox("Wallet", [w["walletId"] for w in wallets])
                reason = st.text_input("Reason")
                if st.form_submit_button("Release ownership"):
                    attempt(led.release_wallet_ownership, user["id"], wid, reason, ok=f"{wid} released. Beneficiary consents were revoked.")
    st.subheader("History")
    ev = led.list_ownership_events(user_id=user["id"], limit=50)
    if ev:
        st.dataframe(short_ts(pd.DataFrame(ev), "created_at")[["created_at", "wallet_id", "event_type", "from_name", "to_name", "actor_name", "reason"]],
                     hide_index=True, width="stretch")


def page_sessions(user: dict) -> None:
    st.header("Sessions")
    rows = led.auth.list_sessions(user["id"], user["session_id"])
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    active_others = [r for r in rows if r["active"] and not r["current"]]
    if active_others:
        pick = st.selectbox("Revoke a session", [r["id"] for r in active_others])
        a, b, _ = st.columns([1, 1, 4])
        if a.button("Revoke selected"):
            attempt(led.auth.revoke_session, user["id"], pick, user["session_id"], ok="Session revoked.")
        if b.button("Revoke all others"):
            n = attempt(led.auth.revoke_other_sessions, user["id"], user["session_id"], ok="Other sessions revoked.")
    else:
        st.caption("No other active sessions.")


# ----------------------------------------------------------- admin pages
def page_ops(user: dict) -> None:
    st.header("Operations snapshot")
    s = led.operations_snapshot()
    r1 = st.columns(4)
    r1[0].metric("Payment intents", s["paymentIntents"])
    r1[1].metric("Completed", s["completedTransfers"])
    r1[2].metric("Completed volume", display_money(s["completedAmountUnits"]))
    r1[3].metric("Active holds", s["activeHolds"])
    r2 = st.columns(4)
    r2[0].metric("In flight", s["inFlightTransfers"])
    r2[1].metric("Reversed / pending", s["reversedTransfers"])
    r2[2].metric("Posted transactions", s["postedTransactions"])
    r2[3].metric("Outbox pending", s["outboxPending"])
    if s["balancedTransactions"] and s["ledgerNetZero"]:
        st.success("Ledger integrity: every posted transaction balances and total debits equal total credits.")
    else:
        st.error("Ledger integrity check FAILED.")
    st.caption(f"Provider rails: {s['providerRails']} · Webhook dispatcher: {s['webhookDispatcher']} · Settlement processor: {s['settlementProcessor']} · as of {s['asOf']}")
    st.subheader("Wallets")
    st.dataframe(money_df(led.list_all_wallets(), ["ledger", "held", "available"])[["walletId", "owner", "ledger", "held", "available"]], hide_index=True, width="stretch")
    st.subheader("Recent outbox events")
    ev = led.list_outbox_events(20)
    if ev:
        df = pd.DataFrame(ev)
        df["payload"] = df["payload"].map(str)
        st.dataframe(short_ts(df)[["createdAt", "type", "aggregateId", "payload", "publishedAt"]], hide_index=True, width="stretch")
    st.caption("Events are recorded transactionally with each posting. No outbound dispatcher is bundled in the Streamlit edition (at-least-once delivery stays a deployment concern).")


def page_transfers_admin(user: dict) -> None:
    st.header("Transfers")
    transfers = led.list_transfers()
    if transfers:
        df = pd.DataFrame(transfers)
        df["amount"] = df["amountUnits"].map(display_money)
        st.dataframe(short_ts(df)[["createdAt", "reference", "sourceWalletId", "destinationWalletId", "amount", "status", "reason"]], hide_index=True, width="stretch")
        st.subheader("Reverse or cancel")
        pick = st.selectbox("Transfer", [t["id"] for t in transfers], format_func=lambda i: next(f"{t['reference']} - {t['status']} - {display_money(t['amountUnits'])}" for t in transfers if t["id"] == i))
        reason = st.text_input("Reversal reason", key="revreason")
        a, b, _ = st.columns([1, 1, 4])
        if a.button("Reverse", type="primary"):
            res = attempt(led.reverse_transfer, user["id"], pick, reason, rerun=False)
            if res:
                flash(f"Transfer is now {res['status']}." + (" Recipient lacks available funds; retry later." if res["status"] == "REVERSAL_PENDING" else ""),
                      "warning" if res["status"] == "REVERSAL_PENDING" else "success")
                st.rerun()
        if b.button("Cancel"):
            attempt(led.cancel_transfer, user["id"], pick, ok="Transfer cancelled.")
    else:
        st.caption("No transfers yet.")
    with st.expander("Operator transfer between any two wallets"):
        wallets = [w["walletId"] for w in led.list_all_wallets()]
        ss.setdefault("admin_idem", f"ops-{uuid.uuid4()}")
        with st.form("optransfer"):
            src = st.selectbox("From", wallets, key="op_src")
            dest = st.selectbox("To", wallets, index=min(1, len(wallets) - 1), key="op_dst")
            amount = st.text_input("Amount (INR)", "100", key="op_amt")
            note = st.text_input("Reason", key="op_note")
            if st.form_submit_button("Post transfer"):
                t = attempt(led.create_transfer, principal_id=f"admin:{user['id']}", idempotency_key=ss["admin_idem"], source_wallet_id=src,
                            destination_wallet_id=dest, amount=amount, reason=note, admin_user_id=user["id"], rerun=False)
                if t:
                    ss.pop("admin_idem", None)
                    flash(f"Posted {t['reference']}.")
                    st.rerun()


def page_holds(user: dict) -> None:
    st.header("Holds")
    wallets = [w["walletId"] for w in led.list_all_wallets()]
    with st.form("hold", clear_on_submit=True):
        wid = st.selectbox("Wallet", wallets)
        amount = st.text_input("Amount (INR)", "1000")
        reason = st.text_input("Reason")
        if st.form_submit_button("Place hold"):
            attempt(led.create_hold, user["id"], wid, amount, reason, ok="Hold placed.")
    holds = led.list_holds()
    if holds:
        st.dataframe(short_ts(pd.DataFrame(holds)), hide_index=True, width="stretch")
        active = [h for h in holds if h["status"] == "ACTIVE"]
        if active:
            pick = st.selectbox("Release hold", [h["id"] for h in active], format_func=lambda i: next(f"{h['walletId']} - {h['amount']} - {h['reason'] or ''}" for h in active if h["id"] == i))
            if st.button("Release"):
                attempt(led.release_hold, user["id"], pick, ok="Hold released.")


def page_risk(user: dict) -> None:
    st.header("Risk assessments")
    st.caption("Read-only explanatory heuristics from internal transfer history (rule RV-2026.12-demo). Not fraud verdicts and never an automated block.")
    rows = led.risk_assessments(100)
    if not rows:
        st.info("No transfers to assess yet. Send a few as a customer.")
        return
    counts = pd.Series([r["band"] for r in rows]).value_counts()
    cols = st.columns(3)
    for col, band in zip(cols, ["HIGH", "MEDIUM", "LOW"]):
        col.metric(band.title(), int(counts.get(band, 0)))
    df = pd.DataFrame([{**{k: r[k] for k in ("createdAt", "reference", "sourceWalletId", "destinationWalletId", "amount", "score", "band")},
                        "reasons": "; ".join(r["reasons"])} for r in rows])
    st.dataframe(short_ts(df), hide_index=True, width="stretch",
                 column_config={"score": st.column_config.ProgressColumn("score", min_value=0.0, max_value=1.0, format="%.2f")})
    with st.expander("Signal breakdown"):
        pick = st.selectbox("Transfer", [r["reference"] for r in rows])
        r = next(x for x in rows if x["reference"] == pick)
        st.bar_chart(pd.Series(r["signals"]))
        st.write("\n".join(f"- {x}" for x in r["reasons"]))
        st.caption("Weights: velocity 30%, amount anomaly 25%, new destination 20%, recent exceptions 15%, off-hours 10%. No identity, device, IP or provider telemetry is connected.")


def page_ownership_admin(user: dict) -> None:
    st.header("Wallet ownership controls")
    users = led.list_users("customer")
    names = {u["id"]: f"{u['display_name']} ({u['username']})" for u in users}
    wallets = led.list_all_wallets()
    st.dataframe(pd.DataFrame(wallets)[["walletId", "owner", "ownerUsername"]], hide_index=True, width="stretch")
    t1, t2, t3 = st.tabs(["Recovery requests", "Provision unowned wallet", "Audit trail"])
    with t1:
        with st.form("recreq", clear_on_submit=True):
            wid = st.selectbox("Wallet", [w["walletId"] for w in wallets])
            target = st.selectbox("Proposed new owner", list(names), format_func=names.get)
            reason = st.text_input("Reason (required)")
            if st.form_submit_button("Open recovery request (maker)"):
                attempt(led.request_ownership_recovery, user["id"], wid, target, reason, ok="Recovery request created. A different administrator must approve it.")
        for r in led.list_recovery_requests(admin=True):
            with st.container(border=True):
                st.write(f"**#{r['id']}** `{r['wallet_id']}` → {r['target_name']} · **{r['status']}** · opened by {r['maker_name']}")
                st.caption(r["reason"] + (f" · rejected: {r['rejection_reason']}" if r["rejection_reason"] else ""))
                if r["status"] in ("PENDING_APPROVAL", "AWAITING_CONFIRMATION"):
                    a, b, c = st.columns([1, 2, 1])
                    if r["status"] == "PENDING_APPROVAL" and a.button("Approve (checker)", key=f"ap{r['id']}", type="primary"):
                        attempt(led.approve_ownership_recovery, user["id"], r["id"], ok="Approved. Waiting for the target customer to confirm.")
                    why = b.text_input("Rejection reason", key=f"rw{r['id']}", label_visibility="collapsed", placeholder="Rejection reason")
                    if c.button("Reject", key=f"rj{r['id']}"):
                        attempt(led.reject_ownership_recovery, user["id"], r["id"], why, ok="Request rejected.")
    with t2:
        unowned = [w["walletId"] for w in wallets if not w["owner"]]
        if not unowned:
            st.caption("Every wallet currently has an owner.")
        else:
            with st.form("assign"):
                wid = st.selectbox("Wallet", unowned)
                target = st.selectbox("Owner", list(names), format_func=names.get, key="assign_to")
                if st.form_submit_button("Assign owner"):
                    attempt(led.assign_wallet_owner, user["id"], target, wid, ok="Owner assigned.")
    with t3:
        ev = led.list_ownership_events(limit=200)
        if ev:
            st.dataframe(short_ts(pd.DataFrame(ev), "created_at")[["created_at", "wallet_id", "event_type", "from_name", "to_name", "actor_name", "reason"]], hide_index=True, width="stretch")
        st.caption("Events are append-only: SQLite triggers abort any UPDATE or DELETE.")


CUSTOMER_PAGES = {"Wallets": page_wallets, "Send money": page_transfer, "Statement": page_statement,
                  "Beneficiaries": page_beneficiaries, "Wallet ownership": page_ownership, "Sessions": page_sessions}
ADMIN_PAGES = {"Operations": page_ops, "Transfers": page_transfers_admin, "Holds": page_holds, "Risk": page_risk,
               "Wallet ownership": page_ownership_admin, "Sessions": page_sessions}


def main() -> None:
    user = current_user()
    if user is None:
        login_view()
        return
    pages = ADMIN_PAGES if user["role"] == "admin" else CUSTOMER_PAGES
    with st.sidebar:
        st.title("🏦 FinCore")
        st.write(f"**{user['display_name']}**  \n`{user['username']}` · {user['role']}")
        choice = st.radio("Navigate", list(pages), label_visibility="collapsed")
        if st.button("Sign out", width="stretch"):
            led.auth.logout(ss.get("token"))
            for k in list(ss.keys()):
                del ss[k]
            st.rerun()
        st.caption("Educational simulation - not for real funds.")
    show_flash()
    pages[choice](user)


main()
