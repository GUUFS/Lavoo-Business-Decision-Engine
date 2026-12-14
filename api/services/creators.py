"""
The UGC creator campaign: creators are Partners (subscriptions/partner_service.py:
free Premium for 6 months, 50% Builder Bonus) who share their check-up link,
lavoo.io/c/CODE (-> /checkup?ref=CODE&utm_source=creator&utm_campaign=CODE).

This file:
  - creator_report: one row per partner, for the admin Creators page:
      visits      the ad page opened from their link (LandingOpen events
                  tagged with their code as the campaign);
      check-ups   check-ups run with their code (GuestCheckup.referral_code);
      sign-ups    accounts credited to them (Referral rows, not staff pool);
      paying      those accounts with at least one real payment;
      commission  earned, paid and owed, per currency (NGN and USD differ);
      Premium     when their free Premium ends.
  - change_code: give a creator a readable code (AMAKA instead of 7KX2P9QA).
    Commissions find the referrer by Referral row (user id), so a new code
    never moves earnings; the old code text on their referred accounts is
    updated too, so every page shows the same code.
"""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from api.services.chops_ledger import PAID_STATUSES
from api.services.referral_credit import clean_code
from database.pg_models import (
    AcquisitionEvent, Commission, GuestCheckup, PendingSignup, Referral, Subscriptions, User,
)

# Commission states (subscriptions/commission_service.py):
#   paid out: paid, auto_settled (a Flutterwave split paid it at payment
#             time) and clawed_back (paid, then the payment was refunded:
#             the money still left Lavoo);
#   owed:     pending, approved, processing, failed (a payout that failed
#             is retried), and clawback (the negative row of a refund,
#             taken off what is owed next);
#   left out: reversed, refunded, cancelled (never paid, nothing owed).
PAID_COMMISSION = {"paid", "auto_settled", "clawed_back"}
OWED_COMMISSION = {"pending", "approved", "processing", "failed", "clawback"}


def _money(amounts: dict) -> list[dict]:
    """{"NGN": Decimal} as [{"currency": "NGN", "amount": 1234.5}], biggest first."""
    return [{"currency": c, "amount": float(round(a, 2))}
            for c, a in sorted(amounts.items(), key=lambda kv: -kv[1]) if a]


def creator_report(db: Session) -> list[dict]:
    """One row per partner (creator), most sign-ups first."""
    # 1. The creators: every partner.
    creators = db.query(User).filter(User.is_partner.is_(True)).all()
    if not creators:
        return []
    ids = [c.id for c in creators]
    codes = {c.id: (c.referral_code or "").upper() for c in creators}
    code_list = [code.lower() for code in codes.values() if code]

    # 2. Visits: the ad page opened with their code as the campaign.
    visits = dict(db.query(func.lower(AcquisitionEvent.campaign), func.count(AcquisitionEvent.id))
                  .filter(AcquisitionEvent.event_name == "LandingOpen",
                          func.lower(AcquisitionEvent.campaign).in_(code_list))
                  .group_by(func.lower(AcquisitionEvent.campaign)).all()) if code_list else {}
    # 3. Check-ups run with their code.
    checkups = dict(db.query(func.lower(GuestCheckup.referral_code), func.count(GuestCheckup.id))
                    .filter(func.lower(GuestCheckup.referral_code).in_(code_list))
                    .group_by(func.lower(GuestCheckup.referral_code)).all()) if code_list else {}
    # 4. Sign-ups credited to them (not staff-pool assignments).
    referred = defaultdict(list)
    for referrer_id, user_id in (db.query(Referral.referrer_id, Referral.referred_user_id)
                                 .filter(Referral.referrer_id.in_(ids),
                                         Referral.via_staff_pool.isnot(True)).all()):
        referred[referrer_id].append(user_id)
    # 5. Which of those accounts have paid at least once.
    all_referred = [u for users in referred.values() for u in users]
    paying_ids = {u for (u,) in db.query(Subscriptions.user_id).filter(
        Subscriptions.user_id.in_(all_referred), func.lower(Subscriptions.status).in_(list(PAID_STATUSES)),
        Subscriptions.amount > 0).distinct().all()} if all_referred else set()
    # 6. Commission per creator, per currency: earned, paid, owed.
    earned, paid, owed = (defaultdict(lambda: defaultdict(Decimal)) for _ in range(3))
    for user_id, currency, status, amount in (db.query(Commission.user_id, Commission.currency, Commission.status,
                                                       func.sum(Commission.amount))
                                              .filter(Commission.user_id.in_(ids))
                                              .group_by(Commission.user_id, Commission.currency, Commission.status).all()):
        currency, status, amount = (currency or "USD").upper(), (status or "").lower(), Decimal(amount or 0)
        if status not in PAID_COMMISSION | OWED_COMMISSION:
            continue
        earned[user_id][currency] += amount
        if status in PAID_COMMISSION:
            paid[user_id][currency] += amount
        elif status in OWED_COMMISSION:
            owed[user_id][currency] += amount

    # 7. One row each.
    rows = []
    for c in creators:
        code = codes[c.id]
        rows.append({
            "user_id": c.id, "name": c.name, "email": c.email, "code": code or None,
            "link": f"https://lavoo.io/c/{code}" if code else None,
            "partner_since": c.partner_since.isoformat() if c.partner_since else None,
            "premium_until": c.partner_premium_until.isoformat() if c.partner_premium_until else None,
            "visits": int(visits.get(code.lower(), 0)) if code else 0,
            "checkups": int(checkups.get(code.lower(), 0)) if code else 0,
            "signups": len(referred[c.id]),
            "paying": sum(1 for u in referred[c.id] if u in paying_ids),
            "earned": _money(earned[c.id]), "paid": _money(paid[c.id]), "owed": _money(owed[c.id]),
        })
    rows.sort(key=lambda r: (-r["signups"], -r["visits"], (r["name"] or "").lower()))
    return rows


def change_code(db: Session, user_id: int, new_code: str) -> str:
    """Give a creator a new referral code. Returns the code. Raises
    ValueError with a plain message when it can't."""
    # 1. A valid, unused code.
    code = clean_code(new_code)
    if not code:
        raise ValueError("A code is 4 to 20 letters and numbers, no spaces.")
    user = db.get(User, user_id)
    if user is None:
        raise ValueError("That account doesn't exist.")
    old = (user.referral_code or "").upper()
    if code == old:
        return code
    taken = db.query(User.id).filter(func.upper(User.referral_code) == code, User.id != user_id).first()
    if taken:
        raise ValueError(f"{code} is already someone's code. Pick another.")
    # 2. Their code, and the code text on accounts and pending sign-ups that
    #    name the old one (earnings follow the Referral rows, so nothing moves).
    user.referral_code = code
    if old:
        db.query(User).filter(func.upper(User.referrer_code) == old).update(
            {User.referrer_code: code}, synchronize_session=False)
        db.query(PendingSignup).filter(func.upper(PendingSignup.referrer_code) == old).update(
            {PendingSignup.referrer_code: code}, synchronize_session=False)
    db.commit()
    return code
