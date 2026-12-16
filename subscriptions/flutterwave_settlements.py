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
        saved: needs a look).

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
from sqlalchemy import func
from sqlalchemy.orm import Session

from database.pg_models import Subscriptions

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
            refs.append(ids)
    return refs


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
        for s in settlements:
            try:
                refs = settlement_payment_refs(s.get("id"), get=get)
            except Exception as exc:
                logger.warning("[settlements] settlement %s detail failed: %s", s.get("id"), exc)
                refs = None
            if refs is None:
                report["payment_matching"] = "unavailable"
                break
            settled_refs.extend(refs)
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
            # 4b. Settled payments we never recorded.
            ours_all = set().union(*our_refs) if our_refs else set()
            for refs in settled_refs:
                if not refs & ours_all:
                    report["missing_in_our_records"].append(sorted(refs))

    # 5. Kept for 10 minutes (only good answers, so an error is retried next time).
    if report["status"] == "ok":
        _cache[days] = (time.time(), report)
    return report
