"""
A referral's payment refunded: the referrer sees it (owner's request,
31 December 2026: "referrers see records about when there is refund for
any of their referrals").

  - They get a notification: who, what happens to their share (cancelled,
    or taken off the next earnings when it was already paid), and that the
    20 Chops for it were taken back.
  - Their Earnings page marks the payment "Refunded" (its row, its month in
    the 6-month strip, its currency's refunded total), never "Missed".
  - Their Chops activity shows the 20 Chops being taken back.
  - A refund that arrives twice tells them once.

Runs against real Postgres (the `db` fixture in conftest.py).
"""
import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from api.services import chops_ledger
from api.services.rewards_service import compute_rewards_overview
from database.pg_models import Commission, Referral, Subscriptions, User, UserNotification
from subscriptions.commission_service import CommissionService

_ids = itertools.count(1)
# A payment made after the chops ledger started (8 December 2026).
PAID_AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def make_user(db, name):
    """A member called `name`."""
    n = next(_ids)
    user = User(name=name, email=f"refund{n}@test.local", password="x", confirm_password="x")
    db.add(user)
    db.flush()
    return user


def referred_payment(db, commission_status):
    """A referrer, the friend they referred, the friend's paid month, the
    referrer's 20 Chops for it and their commission in `commission_status`."""
    # 1. The two members and the referral between them.
    referrer, friend = make_user(db, "Ref Errer"), make_user(db, "Ada Friend")
    db.add(Referral(referrer_id=referrer.id, referred_user_id=friend.id, chops_awarded=80))
    # 2. The friend's payment.
    n = next(_ids)
    payment = Subscriptions(
        user_id=friend.id, subscription_plan="monthly", plan_tier="pro", transaction_id=f"refund-tx{n}",
        tx_ref=f"refund-ref{n}", amount=Decimal("20.00"), currency="USD", status="completed",
        subscription_status="active", payment_provider="stripe", created_at=PAID_AT, start_date=PAID_AT,
        end_date=PAID_AT + timedelta(days=30),
    )
    db.add(payment)
    db.flush()
    # 3. The referrer's 20 Chops and their share of the payment.
    chops_ledger.award_referral_subscription(db, payment)
    commission = Commission(user_id=referrer.id, referred_user_id=friend.id, subscription_id=payment.id,
                            amount=Decimal("4.00"), currency="USD", commission_rate=Decimal("20"),
                            status=commission_status, created_at=PAID_AT)
    db.add(commission)
    db.flush()
    return referrer, friend, payment, commission


def refund_notes(db, user):
    """The referrer's refund notifications."""
    return db.query(UserNotification).filter_by(user_id=user.id, type="referral_refund").all()


def all_rows(overview):
    """Every payment row on the Earnings page, across the months."""
    return [item for month in overview["history_months"] for item in month["items"]]


def test_an_unpaid_share_refunded_is_cancelled_and_the_referrer_is_told(db):
    referrer, friend, payment, commission = referred_payment(db, "pending")
    # 1. Refunded twice (a webhook can arrive twice): one notification only.
    CommissionService.reverse_commission_for_subscription(payment, "refund", db)
    CommissionService.reverse_commission_for_subscription(payment, "refund", db)
    assert commission.status == "reversed"
    notes = refund_notes(db, referrer)
    assert len(notes) == 1
    assert "Ada Friend's payment was refunded" in notes[0].message
    assert "4.00 USD share on it is cancelled" in notes[0].message
    assert "20 Chops you got for it were taken back" in notes[0].message
    assert notes[0].link == "/l/earnings"
    # 2. Earnings: the row says Refunded and cancelled, not Missed.
    overview = compute_rewards_overview(db, db.get(User, referrer.id))
    rows = all_rows(overview)
    refunded = [r for r in rows if r["status"] == "refunded"]
    assert len(refunded) == 1 and refunded[0]["refund_kind"] == "cancelled"
    assert "refunded" in refunded[0]["what"].lower()
    assert not [r for r in rows if r["status"] == "missed" and r["referred_user_id"] == friend.id and r["month"] == 12]
    # 3. The friend's first month in the strip is Refunded.
    invite = next(i for i in overview["paying_invites"] if i["user_id"] == friend.id)
    assert invite["strip"][0] == "refunded" and invite["refunded_payments"] == 1
    # 4. The currency card counts the lost share, and nothing is paid or pending.
    usd = next(c for c in overview["currencies"] if c["code"] == "USD")
    assert (usd["refunded"], usd["paid"], usd["pending"]) == (4.0, 0.0, 0.0)
    # 5. The month's total leaves the refunded share out.
    assert all("USD" not in m["totals_by_currency"] for m in overview["history_months"])
    # 6. Chops activity: the 20 given, then taken back.
    back = [e for e in overview["chops_events"] if e.get("taken_back")]
    assert len(back) == 1 and back[0]["amount"] == -20 and "refunded" in back[0]["reason"]


def test_a_share_already_paid_out_then_refunded_comes_off_the_next_earnings(db):
    referrer, friend, payment, commission = referred_payment(db, "paid")
    CommissionService.reverse_commission_for_subscription(payment, "refund", db)
    assert commission.status == "clawed_back"
    # 1. Told the share was already paid, so it comes off the next earnings.
    notes = refund_notes(db, referrer)
    assert len(notes) == 1 and "already paid to you, so it will come off your next earnings" in notes[0].message
    # 2. Two rows: the payment (paid, then refunded) and the amount taken back.
    kinds = sorted(r["refund_kind"] for r in all_rows(compute_rewards_overview(db, db.get(User, referrer.id)))
                   if r["status"] == "refunded")
    assert kinds == ["paid_then_refunded", "taken_back"]


def test_a_chargeback_says_charged_back(db):
    referrer, _friend, payment, _commission = referred_payment(db, "pending")
    CommissionService.reverse_commission_for_subscription(payment, "dispute", db)
    note = refund_notes(db, referrer)[0]
    assert note.title == "A referral payment was charged back"
    assert "charged back by their bank" in note.message
