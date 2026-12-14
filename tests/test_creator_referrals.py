"""
Tests for the UGC creator campaign: a creator's link (lavoo.io/c/CODE ->
/checkup?ref=CODE) credits the sign-ups that come through their check-ups.

  - A check-up keeps a valid referral code (and drops a malformed one).
  - Claiming it with a NEW account that has no referrer credits the creator
    like a referred sign-up: Referral row, 80 chops each (the new member's
    50 topped up), referral count, the account's channel.
  - No credit when: the account already has a referrer, the account is
    older than 7 days, or it is the creator's own account.
  - The admin Creators report counts visits, check-ups, sign-ups, paying
    users and commission per currency.
  - A creator can be given a readable code; the old code text on referred
    accounts follows, and a taken or malformed code is refused.

Everything runs against real Postgres.
"""
import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from api.services import creators
from api.services.referral_credit import clean_code, credit_from_checkup
from database.pg_models import (
    AcquisitionEvent, BusinessAnalysis, ChopsAward, Commission, Referral, Subscriptions, User,
)
from decision_engine import guest_checkup

_ids = itertools.count(1)


def make_user(db, code=None, partner=False, created_at=None, chops=50):
    """An account (a new member gets the 50 sign-up chops, as at sign-up)."""
    n = next(_ids)
    user = User(name=f"Creator test {n}", email=f"creator{n}@test.local", password="x", confirm_password="x",
                referral_code=code or f"RC{n:06d}", is_partner=partner, total_chops=chops,
                acquisition_source="normal_signup")
    if partner:
        user.partner_since = datetime.now(UTC)
        user.partner_premium_until = datetime.now(UTC) + timedelta(days=182)
    db.add(user)
    db.commit()
    if created_at:
        user.created_at = created_at
        db.commit()
    return user


def checkup_with_code(db, code, visitor="v-creator"):
    """A finished guest check-up that came through a referral link."""
    analysis = BusinessAnalysis(user_id=None, business_goal="My bakery has no customers on weekdays")
    db.add(analysis)
    db.commit()
    row = guest_checkup.start(db, analysis.business_goal, visitor, None, "creator", code, referral_code=code)
    guest_checkup.finish(db, row.id, analysis_id=analysis.id)
    db.refresh(row)
    return row


@pytest.fixture(autouse=True)
def roomy_limits(monkeypatch):
    """No free-check-up limits in these tests."""
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_VISITOR", 1000)
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_IP", 1000)
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_DAY", 100000)


# ── The code on the check-up ────────────────────────────────────────────────

def test_a_checkup_keeps_a_valid_code_and_drops_a_bad_one(db):
    assert clean_code(" amaka ") == "AMAKA"
    assert clean_code("ab") is None and clean_code("has space") is None and clean_code(None) is None
    good = checkup_with_code(db, "amaka", visitor="v-good")
    bad = checkup_with_code(db, "<script>", visitor="v-bad")
    assert good.referral_code == "AMAKA" and bad.referral_code is None


# ── Credit on claim ─────────────────────────────────────────────────────────

def test_claiming_credits_the_creator_like_a_referred_signup(db):
    creator = make_user(db, code="AMAKA1", partner=True, chops=0)
    row = checkup_with_code(db, "AMAKA1", visitor="v-credit")
    member = make_user(db)

    guest_checkup.claim(db, row.token, member)
    db.refresh(member)
    db.refresh(creator)
    # 1. The Referral row (commissions are found through it).
    referral = db.query(Referral).filter_by(referred_user_id=member.id).one()
    assert referral.referrer_id == creator.id and referral.via_staff_pool is False
    # 2. The account names its referrer and came by referral.
    assert member.referrer_code == "AMAKA1" and member.acquisition_source == "referral"
    # 3. Chops: the member's 50 topped up to 80, and 80 to the creator.
    assert member.total_chops == 80 and creator.total_chops == 80
    assert creator.referral_count == 1
    assert db.query(ChopsAward).filter_by(user_id=creator.id, reason="referrer").count() == 1
    # 4. Claiming again gives nothing twice.
    guest_checkup.claim(db, row.token, member)
    assert db.query(Referral).filter_by(referred_user_id=member.id).count() == 1


def test_no_credit_when_the_account_already_has_a_referrer(db):
    first = make_user(db, code="FIRSTREF")
    creator = make_user(db, code="SECONDREF", partner=True)
    member = make_user(db)
    member.referrer_code = first.referral_code
    db.commit()
    row = checkup_with_code(db, "SECONDREF", visitor="v-has-ref")
    guest_checkup.claim(db, row.token, member)
    db.refresh(member)
    assert member.referrer_code == "FIRSTREF"
    assert db.query(Referral).filter_by(referrer_id=creator.id).count() == 0


def test_no_credit_for_an_old_account_or_the_creators_own(db):
    creator = make_user(db, code="OWNCODE1", partner=True)
    old = make_user(db, created_at=datetime.now(UTC) - timedelta(days=30))
    # 1. An account older than 7 days is not a new sign-up.
    assert credit_from_checkup(db, old, "OWNCODE1") is False
    # 2. A creator can't refer themselves.
    assert credit_from_checkup(db, creator, "OWNCODE1") is False
    # 3. An unknown code credits nobody.
    assert credit_from_checkup(db, make_user(db), "NOSUCHCODE") is False
    assert db.query(Referral).filter_by(referrer_id=creator.id).count() == 0


# ── The admin Creators report ───────────────────────────────────────────────

def test_the_report_counts_the_funnel_and_commission_per_currency(db):
    creator = make_user(db, code="REPORT1", partner=True)
    make_user(db, code="NOTPARTNER")  # not a partner: not listed
    # 1. Two visits from their link (one tagged in lower case), one check-up.
    for n, campaign in enumerate(["REPORT1", "report1"]):
        db.add(AcquisitionEvent(event_id=f"evt-report-{n}", event_name="LandingOpen", campaign=campaign))
    db.commit()
    row = checkup_with_code(db, "REPORT1", visitor="v-report")
    # 2. Two sign-ups: one through the check-up, one paying.
    payer = make_user(db)
    guest_checkup.claim(db, row.token, payer)
    other = make_user(db)
    credit_from_checkup(db, other, "REPORT1")
    sub = Subscriptions(user_id=payer.id, subscription_plan="premium", transaction_id="tx-report-1",
                        tx_ref="ref-report-1", amount=Decimal("20000"), currency="NGN", status="completed",
                        payment_provider="flutterwave", start_date=datetime.now(UTC),
                        end_date=datetime.now(UTC) + timedelta(days=30))
    db.add(sub)
    db.commit()
    # 3. Commission: 10,000 NGN paid out, 5 USD owed, one reversed (left out).
    for status, amount, currency in [("paid", "10000", "NGN"), ("pending", "5", "USD"), ("reversed", "99", "USD")]:
        db.add(Commission(user_id=creator.id, referred_user_id=payer.id, subscription_id=sub.id,
                          amount=Decimal(amount), currency=currency, status=status))
    db.commit()

    rows = {r["code"]: r for r in creators.creator_report(db)}
    assert "NOTPARTNER" not in rows
    mine = rows["REPORT1"]
    assert (mine["visits"], mine["checkups"], mine["signups"], mine["paying"]) == (2, 1, 2, 1)
    assert mine["link"] == "https://lavoo.io/c/REPORT1"
    assert mine["paid"] == [{"currency": "NGN", "amount": 10000.0}]
    assert mine["owed"] == [{"currency": "USD", "amount": 5.0}]
    assert {m["currency"] for m in mine["earned"]} == {"NGN", "USD"}


# ── A readable code ─────────────────────────────────────────────────────────

def test_a_creator_gets_a_readable_code_and_referred_accounts_follow(db):
    creator = make_user(db, code="X7K2P9QA", partner=True)
    member = make_user(db)
    credit_from_checkup(db, member, "X7K2P9QA")
    db.commit()

    assert creators.change_code(db, creator.id, "chioma") == "CHIOMA"
    db.refresh(creator)
    db.refresh(member)
    assert creator.referral_code == "CHIOMA" and member.referrer_code == "CHIOMA"
    # The Referral row (what commissions use) is untouched.
    assert db.query(Referral).filter_by(referred_user_id=member.id).one().referrer_id == creator.id
    # A taken or malformed code is refused.
    make_user(db, code="TAKEN1")
    with pytest.raises(ValueError):
        creators.change_code(db, creator.id, "taken1")
    with pytest.raises(ValueError):
        creators.change_code(db, creator.id, "no spaces!")
