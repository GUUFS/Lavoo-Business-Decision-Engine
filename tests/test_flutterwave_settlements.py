"""
Tests for the Flutterwave settlement report (subscriptions/flutterwave_settlements.py).

  - Totals: what we collected vs what Flutterwave settled, its fees, and
    what is still waiting, per currency.
  - Matching: a payment of ours in no settlement (recent = waiting, old =
    overdue), and a settled payment missing from our records.
  - Paging through Flutterwave's list, and errors shown, not raised.
  - A missing payment is described (who paid, whether the account still
    exists), can be added to our records, and deleting an account keeps
    its payments.

Flutterwave is faked (a `get` function); our payments are real Postgres rows.
"""
import itertools
from datetime import UTC, datetime, timedelta

from database.pg_models import Subscriptions, User
from subscriptions import flutterwave_settlements as fs

_ids = itertools.count(1)


def pay(db, amount, days_ago=10, currency="NGN", status="successful", provider="Flutterwave"):
    """One of our saved payments; returns its tx_ref."""
    n = next(_ids)
    user = User(name=f"Payer {n}", email=f"settle{n}-{datetime.now().timestamp()}@test.local",
                password="x", confirm_password="x")
    db.add(user)
    db.flush()
    made = datetime.now(UTC) - timedelta(days=days_ago)
    ref = f"lavoo-tx-{n}-{made.timestamp()}"
    db.add(Subscriptions(
        user_id=user.id, subscription_plan="pro", transaction_id=f"9{n}{int(made.timestamp())}", tx_ref=ref,
        amount=amount, currency=currency, status=status, payment_provider=provider,
        start_date=made, end_date=made + timedelta(days=30), created_at=made,
    ))
    db.commit()
    return ref


def fake_flutterwave(settlements, details, pages=1):
    """A stand-in for Flutterwave: the list (split into `pages`) and each settlement's payments."""
    calls = []

    def get(path, params=None):
        calls.append((path, params))
        if path == "/settlements":
            page = params["page"]
            per = max(1, -(-len(settlements) // pages))
            chunk = settlements[(page - 1) * per: page * per]
            return {"status": "success", "data": chunk,
                    "meta": {"page_info": {"total_pages": pages, "current_page": page}}}
        sid = int(path.rsplit("/", 1)[1])
        return {"status": "success", "data": {"id": sid, "meta": details[sid]}}

    get.calls = calls
    return get


def report(db, get):
    """Our NGN line of the report (a fresh one, no 10-minute copy)."""
    r = fs.settlement_report(db, days=60, get=get, use_cache=False)
    return r, r["currencies"].get("NGN")


def test_totals_and_matching(db):
    settled_ref = pay(db, 7400, days_ago=10)
    late_ref = pay(db, 7400, days_ago=9)        # paid 9 days ago, in no settlement: overdue
    fresh_ref = pay(db, 7400, days_ago=1)       # paid yesterday: still waiting, not overdue
    get = fake_flutterwave(
        settlements=[
            {"id": 1, "status": "completed", "currency": "NGN", "gross_amount": 14800, "app_fee": 207.2,
             "merchant_fee": 0, "stampduty_charge": 50, "refund": 0, "chargeback": 0,
             "net_amount": 14542.8, "transaction_count": 2},
            {"id": 2, "status": "pending", "currency": "NGN", "gross_amount": 7400, "net_amount": 7296.4},
        ],
        details={1: [{"tx_ref": settled_ref, "amount": 7400}, {"tx_ref": "someone-elses-ref", "amount": 7400}],
                 2: []},
    )
    r, ngn = report(db, get)
    # 1. Totals: ours (at least our three) vs Flutterwave's settled and waiting.
    assert r["status"] == "ok"
    assert ngn["collected_count"] >= 3
    assert ngn["settled_gross"] == 14800 and ngn["settled_net"] == 14542.8
    assert abs(ngn["fees"] - 257.2) < 0.001
    assert ngn["waiting_count"] == 1 and ngn["waiting_net"] == 7296.4
    # 2. Matching: the late one is overdue, yesterday's isn't, the settled one isn't listed.
    waiting = {p["tx_ref"]: p for p in r["not_settled_yet"]}
    assert waiting[late_ref]["overdue"] is True
    assert waiting[fresh_ref]["overdue"] is False
    assert settled_ref not in waiting
    # 3. A settled payment we never saved is flagged, with its references.
    assert any(m["refs"] == ["someone-elses-ref"] for m in r["missing_in_our_records"])


def test_failed_and_other_provider_payments_are_not_counted(db):
    get = fake_flutterwave([], {})
    _, before = report(db, get)
    before_count = before["collected_count"] if before else 0
    pay(db, 7400, status="failed")
    pay(db, 7, currency="GBP", provider="stripe", status="completed")
    _, after = report(db, get)
    assert (after["collected_count"] if after else 0) == before_count


def test_every_page_of_settlements_is_read(db):
    rows = [{"id": i, "status": "completed", "currency": "NGN", "gross_amount": 100, "net_amount": 98}
            for i in range(1, 6)]
    get = fake_flutterwave(rows, {i: [] for i in range(1, 6)}, pages=3)
    _, ngn = report(db, get)
    assert ngn["settled_count"] == 5 and ngn["settled_gross"] == 500
    assert [p["page"] for path, p in get.calls if path == "/settlements"] == [1, 2, 3]


def test_a_flutterwave_error_is_shown_not_raised(db):
    def broken(path, params=None):
        raise RuntimeError("Flutterwave /settlements: 401 Invalid authorization key")
    r, _ = report(db, broken)
    assert r["status"] == "error" and "401" in r["error"]


def test_matching_is_marked_unavailable_when_flutterwave_lists_no_payments(db):
    """An older answer with no payment list: totals still shown, matching skipped, nothing invented."""
    def get(path, params=None):
        if path == "/settlements":
            return {"status": "success", "data": [{"id": 7, "status": "completed", "currency": "NGN",
                                                    "gross_amount": 7400, "net_amount": 7296}]}
        return {"status": "success", "data": {"id": 7}}
    r, ngn = report(db, get)
    assert ngn["settled_gross"] == 7400
    assert r["payment_matching"] == "unavailable" and r["not_settled_yet"] == []


def fake_with_lookup(settlements, details, payments):
    """Flutterwave with its payment lookup too (GET /transactions/verify_by_reference)."""
    base = fake_flutterwave(settlements, details)

    def get(path, params=None):
        if path == "/transactions/verify_by_reference":
            found = payments.get(params["tx_ref"])
            if not found:
                raise RuntimeError("Flutterwave /transactions/verify_by_reference: 400 No transaction found")
            return {"status": "success", "data": found}
        return base(path, params)
    return get


def _flw_payment(tx_ref, email, amount=7400, status="successful", days_ago=20, pid=None):
    """Flutterwave's own record of one payment."""
    made = datetime.now(UTC) - timedelta(days=days_ago)
    return {"id": pid or abs(hash(tx_ref)) % 10**9, "tx_ref": tx_ref, "amount": amount, "currency": "NGN",
            "status": status, "created_at": made.isoformat(), "customer": {"email": email}}


def test_missing_payment_is_described_with_its_payer(db):
    """A settled payment we lack: who paid, and whether their account still exists."""
    # Step 1: one payer still has an account, the other was deleted.
    n = next(_ids)
    live = User(name="Still here", email=f"live{n}@test.local", password="x", confirm_password="x")
    db.add(live)
    db.commit()
    ref_live, ref_gone = f"LAVOO-MONTHLY-{n}-AAAAA", f"LAVOO-QUARTERLY-{n}-BBBBB"
    get = fake_with_lookup(
        settlements=[{"id": 1, "status": "completed", "currency": "NGN", "gross_amount": 14800, "net_amount": 14600}],
        details={1: [{"tx_ref": ref_live}, {"tx_ref": ref_gone}]},
        payments={ref_live: _flw_payment(ref_live, live.email.upper()), ref_gone: _flw_payment(ref_gone, f"gone{n}@test.local")},
    )
    # Step 2: both are listed, each described from Flutterwave's own record.
    r, _ = report(db, get)
    by_ref = {m["tx_ref"]: m for m in r["missing_in_our_records"]}
    assert by_ref[ref_live]["amount"] == 7400 and by_ref[ref_live]["paid_at"]
    assert by_ref[ref_live]["account"]["id"] == live.id
    assert by_ref[ref_gone]["email"] == f"gone{n}@test.local" and by_ref[ref_gone]["account"] is None


def test_recording_a_missing_payment_ends_the_warning(db):
    """Added to our records (checked with Flutterwave first), it is no longer missing."""
    n = next(_ids)
    ref = f"LAVOO-QUARTERLY-{n}-CCCCC"
    payments = {ref: _flw_payment(ref, f"deleted{n}@test.local", amount=19980)}
    get = fake_with_lookup(
        settlements=[{"id": 1, "status": "completed", "currency": "NGN", "gross_amount": 19980, "net_amount": 19700}],
        details={1: [{"tx_ref": ref}]}, payments=payments,
    )
    # Step 1: recorded, without an account (that payer's account is gone), for 90 days.
    out = fs.record_missing_payment(db, ref, get=get)
    assert out["status"] == "recorded" and out["account"] is None
    row = db.query(Subscriptions).filter(Subscriptions.tx_ref == ref).one()
    assert row.user_id is None and row.status == "successful" and float(row.amount) == 19980
    assert row.subscription_status == "recorded_by_admin" and (row.end_date - row.start_date).days == 90
    # Step 2: the report no longer lists it, and recording it twice changes nothing.
    r, _ = report(db, get)
    assert all(m["tx_ref"] != ref for m in r["missing_in_our_records"])
    assert fs.record_missing_payment(db, ref, get=get)["status"] == "exists"


def test_only_successful_flutterwave_payments_can_be_recorded(db):
    n = next(_ids)
    failed, unknown = f"LAVOO-MONTHLY-{n}-FAIL1", f"LAVOO-MONTHLY-{n}-NONE1"
    get = fake_with_lookup([], {}, {failed: _flw_payment(failed, "x@test.local", status="failed")})
    assert fs.record_missing_payment(db, failed, get=get)["status"] == "not_successful"
    assert fs.record_missing_payment(db, unknown, get=get)["status"] == "not_found"
    assert db.query(Subscriptions).filter(Subscriptions.tx_ref.in_([failed, unknown])).count() == 0


def test_deleting_an_account_keeps_its_payments(db):
    """The admin's full delete detaches the payments instead of removing them."""
    from api.routes.admin.users import _delete_user_completely
    ref = pay(db, 7400)
    row = db.query(Subscriptions).filter(Subscriptions.tx_ref == ref).one()
    user_id = row.user_id
    summary = _delete_user_completely(db, user_id)
    db.commit()
    db.expire_all()
    kept = db.query(Subscriptions).filter(Subscriptions.tx_ref == ref).one()
    assert kept.user_id is None and summary.get("payments_kept") == 1
    assert db.query(User).filter(User.id == user_id).first() is None
