"""
The chops rules (api/services/chops_ledger.py), run against real Postgres.

  Sign-up (owner's decision, 8 December 2026)
    - no referral code: the new member gets 50
    - with a referral code: the new member gets 80 and the referrer 80
    - auto-assigned to a staff member: 50 to the new member, none to staff
    - a code typed into the sign-up form that doesn't exist is refused
  Paid plans (the pricing page: "Chops each month", Pro 3,000, Premium 5,000)
    - every month a payment covers: monthly 1, quarterly 3, yearly 12
    - the first month at payment, the next ones as each month starts
    - a webhook that arrives twice gives nothing extra; a $0 trial gives none
  A referral's payment: 20 to the referrer (not to a staff-pool assignee)
  Refund or chargeback: everything that payment gave is taken back, once,
  never below 0; an old payment's one-off chops are taken back too.
"""
import itertools
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import BackgroundTasks, HTTPException, Response

from api.routes.auth import signup
from api.services import chops_ledger
from database.pg_models import ChopsAward, PendingSignup, Referral, Subscriptions, User
from subscriptions.commission_service import CommissionService

_ids = itertools.count(1)
# A payment made after the ledger started (8 December 2026).
PAID_AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
# What the pricing page lists (lavoo_main_app/app/(landing)/pricing/pricing-client.tsx,
# "Chops each month"): checked against the page itself below when it's there.
PRICING_PAGE = {"pro": 3000, "premium": 5000}


def make_user(db, **extra):
    """A member."""
    n = next(_ids)
    user = User(name=f"Chops {n}", email=f"chops{n}@test.local", password="x", confirm_password="x", **extra)
    db.add(user)
    db.flush()
    return user


def make_payment(db, user, tier="pro", period="monthly", amount="20.00", when=PAID_AT, status="completed"):
    """One payment by `user` for `tier` on `period`, made at `when`."""
    n = next(_ids)
    days = {"monthly": 30, "quarterly": 90, "yearly": 365}[period]
    payment = Subscriptions(
        user_id=user.id, subscription_plan=period, plan_tier=tier, transaction_id=f"chops-tx{n}",
        tx_ref=f"chops-ref{n}", amount=Decimal(amount), currency="USD", status=status,
        subscription_status="active", payment_provider="stripe", created_at=when, start_date=when,
        end_date=when + timedelta(days=days),
    )
    db.add(payment)
    db.flush()
    return payment


def verify(db, email, referrer_code=None, staff=None):
    """Finish a sign-up (the email code step), with or without a referral
    code; `staff` is who the staff pool would assign (None: nobody)."""
    db.add(PendingSignup(email=email, name="New Builder", password_hash="h", confirm_password_hash="h",
                         referrer_code=referrer_code, verification_code="123456",
                         code_expires_at=datetime.now(UTC) + timedelta(minutes=15)))
    db.commit()
    with patch.object(signup.email_service, "send_welcome_email", lambda *a, **k: None), \
         patch("api.services.staff_referral_service.assign_next_staff_referrer", return_value=staff):
        signup.verify_signup(BackgroundTasks(), Response(), email, "123456", db)
    return db.query(User).filter_by(email=email).one()


# ── Sign-up ──────────────────────────────────────────────────────────────────

def test_a_sign_up_without_a_code_gives_50(db):
    user = verify(db, "no-code@test.local")
    assert user.total_chops == 50
    assert [(a.reason, a.amount) for a in db.query(ChopsAward).filter_by(user_id=user.id)] == [("signup", 50)]


def test_a_sign_up_with_a_code_gives_80_to_each(db):
    referrer = make_user(db, referral_code="FRIEND80")
    db.commit()
    user = verify(db, "with-code@test.local", referrer_code="FRIEND80")
    db.refresh(referrer)
    # 1. 80 each; the referrer's also counts as referral chops.
    assert user.total_chops == 80
    assert (referrer.total_chops, referrer.referral_chops) == (80, 80)
    # 2. The referral records the 80, and the ledger has both awards.
    assert db.query(Referral).filter_by(referred_user_id=user.id).one().chops_awarded == 80
    assert {a.reason for a in db.query(ChopsAward).filter(ChopsAward.user_id.in_([user.id, referrer.id]))} == {
        "referred_signup", "referrer"}


def test_a_staff_pool_assignment_gives_50_and_the_staff_member_none(db):
    staff = make_user(db, referral_code="STAFF001", is_staff=True)
    db.commit()
    user = verify(db, "pool@test.local", staff=staff)
    db.refresh(staff)
    assert user.total_chops == 50
    assert (staff.total_chops or 0) == 0
    referral = db.query(Referral).filter_by(referred_user_id=user.id).one()
    assert referral.via_staff_pool and referral.chops_awarded == 0


def test_a_typed_code_that_does_not_exist_is_refused_but_a_stale_link_is_not(db):
    def start(email, typed):
        return signup.signup(BackgroundTasks(), name="New Builder", email=email, password="pw-123456",
                             confirm_password="pw-123456", company_name=None, referrer_code="NOPE0000",
                             referral_code_typed=typed, utm_source=None, utm_campaign=None, db=db)
    # 1. Typed into the form: refused, with words to fix it.
    with pytest.raises(HTTPException) as refused:
        start("typed@test.local", True)
    assert refused.value.status_code == 400 and "couldn't find that referral code" in refused.value.detail
    # 2. From an old ?ref= link: sign-up goes on without a referrer.
    assert start("link@test.local", False)["requires_verification"] is True


# ── Paid plans: the amounts on the pricing page ──────────────────────────────

def test_the_amounts_match_the_pricing_page():
    assert chops_ledger.PLAN_MONTH_CHOPS == PRICING_PAGE
    page = Path(__file__).resolve().parents[2] / "lavoo_main_app/app/(landing)/pricing/pricing-client.tsx"
    if not page.exists():
        pytest.skip("the main app isn't next to the backend here")
    text = page.read_text()
    assert f"{PRICING_PAGE['pro']:,} Chops every month" in text
    assert f"{PRICING_PAGE['premium']:,} Chops every month" in text
    # The comparison table's "Chops each month" row: Starter, Pro, Premium.
    row = re.search(r"Chops each month.*?</tr>", text, re.S).group(0)
    assert re.findall(r"<td[^>]*>([^<]+)</td>", row) == ["Earned only", "3,000", "5,000"]


@pytest.mark.parametrize("tier,period,months", [
    ("pro", "monthly", 1), ("pro", "quarterly", 3), ("pro", "yearly", 12),
    ("premium", "monthly", 1), ("premium", "quarterly", 3), ("premium", "yearly", 12),
])
def test_each_plan_earns_its_chops_for_every_month_it_covers(db, tier, period, months):
    user = make_user(db)
    payment = make_payment(db, user, tier, period)
    per_month = PRICING_PAGE[tier]
    # 1. At payment: the first month (the payment path itself is tested below).
    chops_ledger.grant_due_plan_months(db, payment, now=PAID_AT)
    assert user.total_chops == per_month
    # 2. One more month's worth as each month starts, and no more than the plan covers.
    for month in range(2, months + 2):
        chops_ledger.grant_due_plan_months(db, payment, now=PAID_AT + timedelta(days=30 * (month - 1), hours=1))
        assert user.total_chops == per_month * min(month, months)
    assert db.query(ChopsAward).filter_by(subscription_id=payment.id, reason="plan_month").count() == months


def test_the_hourly_job_gives_the_months_that_started(db):
    user = make_user(db)
    payment = make_payment(db, user, "premium", "quarterly")
    db.commit()
    # 61 days in: months 1, 2 and 3 have started.
    chops_ledger.grant_all_due_plan_months(db, now=PAID_AT + timedelta(days=61))
    db.refresh(user)
    assert user.total_chops == 3 * 5000
    assert payment.chops_awarded is True


def test_a_payment_counted_twice_gives_nothing_extra(db):
    user = make_user(db)
    payment = make_payment(db, user, "pro", "monthly", when=datetime.now(UTC))
    # The webhook arrives twice.
    CommissionService.calculate_commission(payment, db)
    CommissionService.calculate_commission(payment, db)
    assert user.total_chops == 3000


def test_a_free_trial_or_free_month_earns_no_plan_chops(db):
    user = make_user(db)
    payment = make_payment(db, user, "pro", "monthly", amount="0.00")
    assert chops_ledger.grant_due_plan_months(db, payment, now=PAID_AT) == 0
    assert (user.total_chops or 0) == 0


def test_a_referrals_payment_gives_the_referrer_20_but_not_a_staff_member(db):
    referrer, staff = make_user(db), make_user(db, is_staff=True)
    friend, pooled = make_user(db), make_user(db)
    db.add_all([Referral(referrer_id=referrer.id, referred_user_id=friend.id, chops_awarded=80),
                Referral(referrer_id=staff.id, referred_user_id=pooled.id, chops_awarded=0, via_staff_pool=True)])
    db.flush()
    assert chops_ledger.award_referral_subscription(db, make_payment(db, friend)) == 20
    assert chops_ledger.award_referral_subscription(db, make_payment(db, pooled)) == 0
    assert (referrer.total_chops, referrer.referral_chops) == (20, 20)
    assert (staff.total_chops or 0) == 0


# ── Refunds ──────────────────────────────────────────────────────────────────

def test_a_refund_takes_back_everything_that_payment_gave_once(db):
    referrer, user = make_user(db), make_user(db)
    db.add(Referral(referrer_id=referrer.id, referred_user_id=user.id, chops_awarded=80))
    user.total_chops = 50  # their sign-up chops stay
    payment = make_payment(db, user, "pro", "quarterly")
    # 1. Two months given, and the referrer's 20.
    chops_ledger.grant_due_plan_months(db, payment, now=PAID_AT + timedelta(days=31))
    chops_ledger.award_referral_subscription(db, payment)
    assert (user.total_chops, referrer.total_chops) == (50 + 6000, 20)
    # 2. Refunded (the same call the Stripe webhook and the admin refund make), twice.
    CommissionService.reverse_commission_for_subscription(payment, "refund", db)
    CommissionService.reverse_commission_for_subscription(payment, "refund", db)
    assert (user.total_chops, referrer.total_chops, referrer.referral_chops) == (50, 0, 0)
    awards = db.query(ChopsAward).filter_by(subscription_id=payment.id).all()
    assert len(awards) == 3 and all(a.reversed_reason == "refund" for a in awards)
    # 3. The month still to come is never given (the payment is refunded now).
    chops_ledger.grant_due_plan_months(db, payment, now=PAID_AT + timedelta(days=65))
    assert user.total_chops == 50


def test_a_refund_never_takes_chops_below_zero(db):
    user = make_user(db)
    payment = make_payment(db, user, "premium", "monthly")
    chops_ledger.grant_due_plan_months(db, payment, now=PAID_AT)
    user.total_chops = 1200  # they used most of the 5,000
    chops_ledger.reverse_for_subscription(db, payment, "dispute")
    assert user.total_chops == 0
    award = db.query(ChopsAward).filter_by(subscription_id=payment.id).one()
    assert "only 1200 of 5000 could be taken back" in award.note


def test_a_refund_of_an_old_payment_takes_back_its_one_off_chops(db):
    user = make_user(db)
    user.total_chops = 2000
    payment = make_payment(db, user, "pro", "monthly", when=datetime(2026, 11, 20, tzinfo=UTC))
    payment.chops_awarded = True  # given the old one-off 1,500
    chops_ledger.reverse_for_subscription(db, payment, "refund")
    chops_ledger.reverse_for_subscription(db, payment, "refund")
    assert user.total_chops == 500
    # The monthly job never touches payments from before the ledger.
    assert chops_ledger.grant_due_plan_months(db, payment, now=datetime(2026, 12, 25, tzinfo=UTC)) == 0
