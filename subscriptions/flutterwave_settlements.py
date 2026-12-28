"""
Flutterwave settlements, matched against our own payment records.

What it answers (shown on the admin Revenue page):
  - collected: what OUR records say was paid through Flutterwave
    (successful rows in `subscriptions`), per currency;
  - settled: what FLUTTERWAVE says it has paid into the bank (completed
    settlements), with its fees, refunds and chargebacks, per currency;
  - waiting: settlements Flutterwave lists but has not paid yet;
  - matching, payment by payment:
      * paid with us but in no settlement yet (normal for 1-2 working days;
        older ones need a look),
      * in a settlement but missing from our records (a payment we never
        saved, or one whose account was deleted before 28 December 2026,
        when deleting an account still removed its payments). Each one is
        described (who paid, how much, when, and whether their account
        still exists) and the admin can add it to our records
        (record_missing_payment), which ends the warning for good.

Flutterwave's v3 API:
  GET /v3/settlements?page=N&from=YYYY-MM-DD&to=YYYY-MM-DD   the list
  GET /v3/settlements/{id}                                   one, with its payments
The fields are read defensively (several names accepted) because the
documentation pages have moved; anything unreadable is reported, not guessed.

The answer is kept for 10 minutes so opening the page doesn't call
Flutterwave every time.
"""
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

import requests
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from database.pg_models import Subscriptions, User

logger = logging.getLogger(__name__)

FLUTTERWAVE_BASE_URL = "https://api.flutterwave.com/v3"
# Our own saved payment statuses that mean "the money was taken".
PAID_STATUSES = ("successful", "completed", "succeeded")
# A payment younger than this is expected to still be waiting for settlement.
SETTLEMENT_GRACE = timedelta(days=3)
# Stop paging after this many pages (a safety net, never reached normally).
MAX_PAGES = 50
CACHE_SECONDS = 600

# The last answer per period: {days: (saved_at, answer)}.
_cache: dict[int, tuple[float, dict]] = {}


def _secret_key() -> Optional[str]:
    """The same Flutterwave secret key the payment code uses."""
    return os.getenv("NEXT_PUBLIC_FLUTTERWAVE_SECRET_KEY") or os.getenv("FLUTTERWAVE_SECRET_KEY")


def _flw_get(path: str, params: Optional[dict] = None) -> dict:
    """One GET to Flutterwave; raises with Flutterwave's own message on failure."""
    res = requests.get(
        f"{FLUTTERWAVE_BASE_URL}{path}",
        headers={"Authorization": f"Bearer {_secret_key()}"},
        params=params or {}, timeout=20,
    )
    body = res.json() if res.content else {}
    if res.status_code != 200 or body.get("status") != "success":
        raise RuntimeError(f"Flutterwave {path}: {res.status_code} {body.get('message') or ''}".strip())
    return body


def _num(row: dict, *names: str) -> Decimal:
    """The first of these fields that holds a number, else 0."""
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            try:
                return Decimal(str(value))
            except Exception:
                continue
    return Decimal("0")


def fetch_settlements(date_from: str, date_to: str, get: Callable = _flw_get) -> list[dict]:
    """Every settlement Flutterwave lists for the period (all pages)."""
    rows: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        body = get("/settlements", {"page": page, "from": date_from, "to": date_to})
        rows.extend(body.get("data") or [])
        # Stop on the last page (page_info), or when a page comes back empty.
        info = (body.get("meta") or {}).get("page_info") or {}
        total_pages = int(info.get("total_pages") or 0)
        if not body.get("data") or (total_pages and page >= total_pages) or not total_pages:
            break
    return rows


def settlement_payment_refs(settlement_id: Any, get: Callable = _flw_get) -> Optional[list[set[str]]]:
    """The payments inside one settlement, each as its set of references
    (tx_ref, flw_ref, transaction id). None when Flutterwave doesn't list them."""
    found = settlement_payments(settlement_id, get=get)
    return None if found is None else [refs for refs, _ in found]


def settlement_payments(settlement_id: Any, get: Callable = _flw_get) -> Optional[list[tuple[set[str], dict]]]:
    """The payments inside one settlement: each one's set of references and
    Flutterwave's own row (amount, customer, date). None when not listed."""
    body = get(f"/settlements/{settlement_id}")
    data = body.get("data") or {}
    # The list has been named differently over time: take whichever is there.
    payments = None
    for key in ("transactions", "meta", "settlement_transactions"):
        if isinstance(data.get(key), list):
            payments = data[key]
            break
    if payments is None:
        return None
    refs = []
    for p in payments:
        if not isinstance(p, dict):
            continue
        ids = {str(p.get(k)) for k in ("tx_ref", "txref", "flw_ref", "flwref", "transaction_id", "id")
               if p.get(k) not in (None, "")}
        if ids:
            refs.append((ids, p))
    return refs


def _first(row: dict, *names: str) -> Optional[str]:
    """The first of these fields that holds a value, as text."""
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return str(value)
    return None


def lookup_payment(tx_ref: str, get: Callable = _flw_get) -> Optional[dict]:
    """Flutterwave's record of one payment, found by our tx_ref
    (GET /transactions/verify_by_reference). None when it can't be read."""
    try:
        return get("/transactions/verify_by_reference", {"tx_ref": tx_ref}).get("data") or None
    except Exception as exc:
        logger.info("[settlements] lookup of %s failed: %s", tx_ref, exc)
        return None


def describe_missing(db: Session, refs: set[str], row: dict, currency: str,
                     get: Callable = _flw_get) -> dict:
    """One settled payment we have no record of, made readable for the admin:
    its references, amount, date, who paid, whether that account still
    exists, and whether we hold it under another status."""
    # Step 1: what the settlement itself says about the payment.
    tx_ref = _first(row, "tx_ref", "txref")
    item: dict[str, Any] = {
        "refs": sorted(refs), "tx_ref": tx_ref,
        "transaction_id": _first(row, "transaction_id", "id"),
        "amount": float(_num(row, "amount", "charged_amount")) or None,
        "currency": (_first(row, "currency") or currency).upper(),
        "paid_at": _first(row, "created_at", "transaction_date", "date"),
        "email": _first(row, "customer_email", "email")
        or _first(row.get("customer") or {}, "email"),
        "account": None, "saved_status": None,
    }
    # Step 2: anything missing is read from Flutterwave's own payment record.
    if tx_ref and (not item["email"] or not item["amount"] or not item["paid_at"]):
        flw = lookup_payment(tx_ref, get=get) or {}
        item["email"] = item["email"] or _first(flw.get("customer") or {}, "email")
        item["amount"] = item["amount"] or (float(_num(flw, "amount")) or None)
        item["currency"] = (_first(flw, "currency") or item["currency"]).upper()
        item["paid_at"] = item["paid_at"] or _first(flw, "created_at")
        item["transaction_id"] = item["transaction_id"] or _first(flw, "id")
    # Step 3: is it in our records under another status or provider name?
    saved = db.query(Subscriptions).filter(or_(
        Subscriptions.tx_ref.in_(list(refs)), Subscriptions.transaction_id.in_(list(refs)),
    )).first()
    if saved is not None:
        item["saved_status"] = saved.status
    # Step 4: does the payer still have an account?
    if item["email"]:
        user = db.query(User).filter(func.lower(User.email) == item["email"].lower()).first()
        if user is not None:
            item["account"] = {"id": user.id, "name": user.name, "email": user.email,
                               "plan": getattr(user, "subscription_plan", None)}
    return item


# How long each kind of payment gives a plan, read from the tx_ref
# (LAVOO-MONTHLY-..., LAVOO-QUARTERLY-..., LAVOO-YEARLY-..., LAVOO-RENEW-PLAN-...).
_PLAN_DAYS = {"MONTHLY": 30, "QUARTERLY": 90, "YEARLY": 365, "ANNUAL": 365}


def record_missing_payment(db: Session, tx_ref: str, get: Callable = _flw_get) -> dict:
    """Adds a payment Flutterwave settled, but we never saved, to our records.

    Checked with Flutterwave first (it must be a successful payment with this
    tx_ref). The row is linked to the payer's account when one still exists
    with that email, else kept without an account (the account was deleted).
    It records the money only: it gives no plan and no chops, and it is not
    marked active (the admin gives a plan from the Users page if one is owed).
    """
    # Step 1: not already saved under this tx_ref.
    if db.query(Subscriptions).filter(Subscriptions.tx_ref == tx_ref).first():
        return {"status": "exists", "message": "This payment is already in our records."}
    # Step 2: Flutterwave's own record: it must exist and be successful.
    flw = lookup_payment(tx_ref, get=get)
    if not flw:
        return {"status": "not_found", "message": "Flutterwave has no payment with this reference."}
    if str(flw.get("status") or "").lower() != "successful":
        return {"status": "not_successful", "message": f"Flutterwave lists this payment as {flw.get('status')}."}
    transaction_id = _first(flw, "id") or tx_ref
    if db.query(Subscriptions).filter(Subscriptions.transaction_id == transaction_id).first():
        return {"status": "exists", "message": "This payment is already in our records."}
    # Step 3: the payer's account, when it still exists.
    email = _first(flw.get("customer") or {}, "email")
    user = db.query(User).filter(func.lower(User.email) == email.lower()).first() if email else None
    # Step 4: the plan length from the reference, and the payment's date.
    parts = tx_ref.upper().split("-")
    kind = next((p for p in parts if p in _PLAN_DAYS), "MONTHLY")
    try:
        paid_at = datetime.fromisoformat(str(flw.get("created_at")).replace("Z", "+00:00"))
    except Exception:
        paid_at = datetime.now(timezone.utc)
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=timezone.utc)
    # Step 5: save it like a normal Flutterwave payment, marked as added by an admin.
    row = Subscriptions(
        user_id=user.id if user else None, subscription_plan=kind.lower(),
        tx_ref=tx_ref, transaction_id=transaction_id,
        amount=_num(flw, "amount"), currency=(_first(flw, "currency") or "NGN").upper(),
        status="successful", subscription_status="recorded_by_admin",
        payment_provider="Flutterwave", start_date=paid_at,
        end_date=paid_at + timedelta(days=_PLAN_DAYS[kind]), created_at=paid_at,
    )
    db.add(row)
    db.commit()
    # Step 6: the saved report is out of date now.
    _cache.clear()
    return {"status": "recorded", "message": "Added to our records.", "id": row.id,
            "account": user.email if user else None}


def _our_payments(db: Session, since: datetime) -> list[Subscriptions]:
    """Our successful Flutterwave payments in the period."""
    return db.query(Subscriptions).filter(
        func.lower(Subscriptions.payment_provider) == "flutterwave",
        func.lower(Subscriptions.status).in_(PAID_STATUSES),
        Subscriptions.created_at >= since,
    ).all()


def settlement_report(db: Session, days: int = 365, get: Callable = _flw_get,
                      use_cache: bool = True) -> dict:
    """The admin's Flutterwave settlement report for the last `days` days."""
    # 0. A fresh answer from the last 10 minutes.
    if use_cache and days in _cache and time.time() - _cache[days][0] < CACHE_SECONDS:
        return _cache[days][1]

    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)

    # 1. Our side: what we recorded as paid, per currency.
    ours = _our_payments(db, since)
    collected: dict[str, dict] = defaultdict(lambda: {"count": 0, "amount": Decimal("0")})
    for row in ours:
        c = collected[(row.currency or "NGN").upper()]
        c["count"] += 1
        c["amount"] += Decimal(str(row.amount or 0))

    report: dict[str, Any] = {
        "days": days, "from": since.date().isoformat(), "to": now.date().isoformat(),
        "checked_at": now.isoformat(), "status": "ok", "error": None,
        "currencies": {}, "not_settled_yet": [], "missing_in_our_records": [],
        "payment_matching": "ok",
    }

    # 2. Flutterwave's side (skipped, with a clear reason, if it can't be reached).
    settlements: list[dict] = []
    if not _secret_key() and get is _flw_get:
        report.update(status="not_configured", error="The Flutterwave secret key is not set on the server.")
    else:
        try:
            settlements = fetch_settlements(since.date().isoformat(), now.date().isoformat(), get=get)
        except Exception as exc:
            logger.warning("[settlements] Flutterwave list failed: %s", exc)
            report.update(status="error", error=str(exc)[:300])

    # 3. Totals per currency: settled (paid to the bank) and waiting.
    flw: dict[str, dict] = defaultdict(lambda: {
        "settled_count": 0, "gross": Decimal("0"), "fees": Decimal("0"), "refunds": Decimal("0"),
        "chargebacks": Decimal("0"), "net": Decimal("0"), "payments": 0,
        "waiting_count": 0, "waiting_net": Decimal("0"),
    })
    for s in settlements:
        f = flw[(s.get("currency") or "NGN").upper()]
        net = _num(s, "net_amount", "amount_settled", "net")
        if (s.get("status") or "").lower() in ("completed", "successful", "settled", "paid"):
            f["settled_count"] += 1
            f["gross"] += _num(s, "gross_amount", "gross")
            f["fees"] += _num(s, "app_fee") + _num(s, "merchant_fee") + _num(s, "stampduty_charge", "stamp_duty")
            f["refunds"] += _num(s, "refund", "refunds")
            f["chargebacks"] += _num(s, "chargeback", "chargebacks")
            f["net"] += net
            f["payments"] += int(_num(s, "transaction_count"))
        else:
            f["waiting_count"] += 1
            f["waiting_net"] += net

    for cur in sorted(set(collected) | set(flw)):
        c, f = collected[cur], flw[cur]
        report["currencies"][cur] = {
            "collected_count": c["count"], "collected": float(c["amount"]),
            "settled_count": f["settled_count"], "settled_payments": f["payments"],
            "settled_gross": float(f["gross"]), "fees": float(f["fees"]),
            "refunds": float(f["refunds"]), "chargebacks": float(f["chargebacks"]),
            "settled_net": float(f["net"]),
            "waiting_count": f["waiting_count"], "waiting_net": float(f["waiting_net"]),
            # Collected by us minus what Flutterwave says it settled (before fees).
            "difference": float(c["amount"] - f["gross"]),
        }

    # 4. Payment by payment (needs each settlement's list of payments).
    if settlements:
        settled_refs: list[set[str]] = []
        # Each settled payment's Flutterwave row and currency, to describe it when missing.
        settled_rows: list[tuple[set[str], dict, str]] = []
        for s in settlements:
            try:
                found = settlement_payments(s.get("id"), get=get)
                refs = None if found is None else [r for r, _ in found]
            except Exception as exc:
                logger.warning("[settlements] settlement %s detail failed: %s", s.get("id"), exc)
                refs = None
            if refs is None:
                report["payment_matching"] = "unavailable"
                break
            settled_refs.extend(refs)
            settled_rows.extend((r, raw, (s.get("currency") or "NGN").upper()) for r, raw in found)
        if report["payment_matching"] == "ok":
            all_settled = set().union(*settled_refs) if settled_refs else set()
            our_refs = []
            # 4a. Ours that no settlement contains.
            for row in ours:
                refs = {str(r) for r in (row.tx_ref, row.transaction_id) if r}
                our_refs.append(refs)
                if not refs & all_settled:
                    made = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
                    report["not_settled_yet"].append({
                        "tx_ref": row.tx_ref, "amount": float(row.amount or 0), "currency": row.currency,
                        "paid_at": made.isoformat(), "overdue": now - made > SETTLEMENT_GRACE,
                    })
            # 4b. Settled payments we never recorded, each described for the admin.
            ours_all = set().union(*our_refs) if our_refs else set()
            for refs, raw, cur in settled_rows:
                if not refs & ours_all:
                    report["missing_in_our_records"].append(describe_missing(db, refs, raw, cur, get=get))

    # 5. Kept for 10 minutes (only good answers, so an error is retried next time).
    if report["status"] == "ok":
        _cache[days] = (time.time(), report)
    return report
