# FinCore - Streamlit edition

A pure-Python/Streamlit port of the canonical `fincore-completed/` app (React + Express + tRPC + MySQL).
**Educational simulation only - never use with real money or real customer data.**

## Run

```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

Sign in with a demo account (password `fincore-demo`, override with `FINCORE_DEMO_PASSWORD`):
`anna`, `rohan`, `nisha`, `ishaan` (customers) or `admin1`, `admin2` (operators).
Data lives in `data/fincore.db` (SQLite; override with `FINCORE_DB_PATH`). Delete the file to reset.

```bash
python -m pytest -q tests      # 24 tests: engine, concurrency, and headless UI journeys
```

## What was ported

| Original (TypeScript) | Streamlit edition |
|---|---|
| Double-entry ledger, balanced-posting validation, decimal money | `fincore/ledger.py`, `fincore/money.py` (integer 1/10,000 units - exact) |
| MySQL transactions + `SELECT ... FOR UPDATE` | SQLite `BEGIN IMMEDIATE` per operation; concurrent-debit test included |
| Idempotent transfers (key + payload hash, replay/conflict) | same; the UI generates one key per form render |
| Holds, reversals (`REVERSAL_PENDING` when recipient lacks funds), cancel | same; reversal can be retried from `REVERSAL_PENDING` |
| Wallet ownership, beneficiary consent bound to current owner | same; consents are revoked on ownership change/release |
| Maker-checker ownership recovery + target-customer confirmation | same (`admin1` requests, `admin2` approves, customer confirms) |
| Append-only audit via MySQL triggers | SQLite triggers on `entries`, `transactions`, `ownership_events` |
| DB-persisted revocable sessions (token hash, expiry, revoke others) | `fincore/auth.py` + Sessions page |
| Risk assessments (RV-2026.12-demo weights) and Operations snapshot | `Ledger.risk_assessments` / `operations_snapshot`, Risk and Operations pages |
| Transactional outbox | events recorded in the same transaction; shown in Operations |

## Intentionally different / not ported

- **Auth**: tRPC/OAuth platform login is replaced by a demo username/password login (PBKDF2). Replace `fincore/auth.py` for anything beyond a demo.
- **Outbox dispatcher** (HMAC webhooks) is not included; events are recorded and visible only.
- **REST `/api/v1`, OpenAPI/Swagger, Postman, Docker/Compose, CI** were not carried over; Streamlit calls the engine directly. The engine API is plain Python methods on `Ledger`.
- The other sub-projects in the zip (`fincore/` Next.js portal, `fincore (1)`, `(2)`, `(3)`, `fincoreops`) are prototypes/superseded and were not ported; their risk/ops features are covered by the canonical app's equivalents.
- Same limits as `SECURITY.md`: no KYC, no provider rails, no settlement/reconciliation. Not for regulated or real funds.

## Layout

```
streamlit_app.py     UI (customer + operator pages)
fincore/             db.py (schema/triggers), ledger.py, auth.py, money.py, errors.py
tests/               test_ledger.py, test_app.py (Streamlit AppTest)
```

## Deploying

Streamlit Community Cloud works, but its filesystem is ephemeral, so data resets on restart. For anything persistent, mount a volume and set `FINCORE_DB_PATH`.
