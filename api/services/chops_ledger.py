"""
Chops ledger: every award of chops in one place, recorded so it can be
checked and undone (database table chops_awards).

The rules (owner's decisions, 8 December 2026, and the pricing page):

  Sign-up
    - no referral code:            the new member gets 50
    - with a referral code/link:   the new member gets 80, the referrer 80
    - auto-assigned to a staff member (no code): the new member gets 50,
      the staff member gets none (they did not refer anyone)
  Paid plans (owner's decision, 8 December 2026: per subscription, not per month)
    - Pro 3,000 and Premium 5,000 for each paid subscription, given once
      when the payment goes through, whatever its length (monthly,
      quarterly or yearly). A renewal is a new payment, so it earns again.
    - a payment of 0 (a free trial or free month) earns none
  A referral's payment
    - the referrer gets 20 each time someone they referred pays
  Refund or chargeback
    - everything a payment gave (its plan chops and the referrer's 20) is taken
      back (reverse_for_subscription). Chops never go below 0; any shortfall
      is written in the award's note.

Each award adds to users.total_chops (and users.referral_chops for the
referral rewards) and writes one chops_awards row. Awards for a payment are
keyed by (subscription, reason), so the same one is never given twice
(webhooks can arrive more than once).
"""
import logging
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from database.pg_models import ChopsAward, Subscriptions, User

logger = logging.getLogger(__name__)

# ── The amounts ──────────────────────────────────────────────────────────────
SIGNUP_CHOPS = 50
REFERRED_SIGNUP_CHOPS = 80
REFERRER_CHOPS = 80
PLAN_CHOPS = {"pro": 3000, "premium": 5000}
REFERRAL_SUBSCRIPTION_CHOPS = 20
# The payment statuses that count as paid (same set as commission_service).
PAID_STATUSES = ("completed", "active", "paid", "successful", "succeeded")
# Payments before this date got the old one-off plan chops (Pro 1,500,
# Premium 3,000) with no ledger rows; they are not given again.
LEDGER_START = datetime(2026, 12, 8, tzinfo=UTC)
OLD_PLAN_CHOPS = {"pro": 1500, "premium": 3000}
# The reasons that count as referral rewards (also added to referral_chops).
REFERRAL_REASONS = ("referrer", "referral_subscription")


def _aware(moment: datetime | None) -> datetime | None:
    """The same moment with a time zone (old rows may have none)."""
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def award(db: Session, user: User, amount: int, reason: str, subscription_id: int | None = None,
          month_number: int | None = None, note: str | None = None) -> ChopsAward | None:
    """Give a member chops and record it. For a payment's award, returns None
    (and gives nothing) if that same award was already given."""
    # 1. A payment's award is given once only.
    if subscription_id is not None:
        already = db.query(ChopsAward).filter(
            ChopsAward.subscription_id == subscription_id, ChopsAward.reason == reason,
            ChopsAward.month_number.is_(None) if month_number is None else ChopsAward.month_number == month_number,
        ).first()
        if already:
            return None
    # 2. Add it to the member's balance (and their referral total).
    user.total_chops = (user.total_chops or 0) + amount
    if reason in REFERRAL_REASONS:
        user.referral_chops = (user.referral_chops or 0) + amount
    # 3. Record it.
    row = ChopsAward(user_id=user.id, amount=amount, reason=reason, subscription_id=subscription_id,
                     month_number=month_number, note=note)
    db.add(row)
    db.flush()
    logger.info(f"[CHOPS] +{amount} to user {user.id} ({reason}, subscription={subscription_id}, month={month_number})")
    return row


def award_signup_chops(db: Session, new_user: User, referrer: User | None, via_staff_pool: bool) -> int:
    """The sign-up rewards. Returns what the referrer got (0 if none), for
    the referral's own record (Referral.chops_awarded)."""
    # 1. Joined with someone's referral code or link: 80 each.
    if referrer is not None and not via_staff_pool:
        award(db, new_user, REFERRED_SIGNUP_CHOPS, "referred_signup", note=f"Joined with {referrer.referral_code}")
        award(db, referrer, REFERRER_CHOPS, "referrer", note=f"Referred user {new_user.id}")
        return REFERRER_CHOPS
    # 2. No code (even if a staff member was assigned): 50 to the new member.
    award(db, new_user, SIGNUP_CHOPS, "signup")
    return 0


def plan_tier_of(subscription: Subscriptions) -> str | None:
    """pro or premium for a payment (the plan saved on it, or worked out
    from the amount for older rows); None if neither."""
    from subscriptions.commission_service import CommissionService
    tier = CommissionService._subscription_tier(subscription)
    return tier if tier in PLAN_CHOPS else None


def is_paid(subscription: Subscriptions) -> bool:
    """A real, paid payment: a paid status and more than 0 charged."""
    try:
        charged = float(subscription.amount or 0)
    except (TypeError, ValueError):
        charged = 0.0
    return (subscription.status or "").lower() in PAID_STATUSES and charged > 0


def grant_plan_chops(db: Session, subscription: Subscriptions) -> int:
    """Give a paid subscription its plan chops (Pro 3,000, Premium 5,000),
    once, whatever its length. Returns the chops given now (0 if already
    given, not paid, or not Pro/Premium)."""
    # 1. Only real payments from the ledger's start, on Pro or Premium.
    if not is_paid(subscription):
        return 0
    if (_aware(subscription.created_at) or _aware(subscription.start_date) or LEDGER_START) < LEDGER_START:
        return 0
    tier = plan_tier_of(subscription)
    if tier is None:
        logger.info(f"[CHOPS] subscription {subscription.id}: not a known Pro/Premium price, no plan chops")
        return 0
    user = db.get(User, subscription.user_id)
    if user is None:
        return 0
    # 2. Once per subscription (a repeated webhook gives nothing).
    #    month_number 1 so the table's unique key also blocks a second award.
    row = award(db, user, PLAN_CHOPS[tier], "plan", subscription_id=subscription.id, month_number=1,
                note=f"{tier.title()} {subscription.subscription_plan or 'monthly'} subscription")
    if row is None:
        return 0
    subscription.chops_awarded = True
    return row.amount


def award_referral_subscription(db: Session, subscription: Subscriptions) -> int:
    """20 chops to the referrer when someone they referred pays (once per
    payment, real referrals only, not staff-pool assignments)."""
    from database.pg_models import Referral
    if not is_paid(subscription):
        return 0
    referral = db.query(Referral).filter(Referral.referred_user_id == subscription.user_id).first()
    if referral is None or referral.via_staff_pool:
        return 0
    referrer = db.get(User, referral.referrer_id)
    if referrer is None:
        return 0
    row = award(db, referrer, REFERRAL_SUBSCRIPTION_CHOPS, "referral_subscription",
                subscription_id=subscription.id, note=f"User {subscription.user_id} paid")
    if row is None:
        return 0
    referral.chops_awarded = (referral.chops_awarded or 0) + REFERRAL_SUBSCRIPTION_CHOPS
    # Tell the referrer.
    from api.services.notification_service import NotificationService
    NotificationService.create_notification(
        db=db, user_id=referrer.id, type="referral_subscription", title="Your referral subscribed",
        message=f"Someone you referred subscribed to a plan. You earned {REFERRAL_SUBSCRIPTION_CHOPS} chops.",
        link="/dashboard/earnings",
    )
    return REFERRAL_SUBSCRIPTION_CHOPS


def _take_back(user: User, amount: int, reason: str) -> int:
    """Take chops off a member, never below 0. Returns how many were taken."""
    taken = min(amount, max(user.total_chops or 0, 0))
    user.total_chops = (user.total_chops or 0) - taken
    if reason in REFERRAL_REASONS:
        user.referral_chops = max((user.referral_chops or 0) - amount, 0)
    return taken


def reverse_for_subscription(db: Session, subscription: Subscriptions, why: str) -> int:
    """A refund or chargeback: take back every award this payment gave
    (its plan chops and the referrer's 20). Safe to call twice. Returns the
    chops taken back."""
    now = datetime.now(UTC)
    taken_total = 0
    # 1. Awards in the ledger.
    rows = db.query(ChopsAward).filter(ChopsAward.subscription_id == subscription.id,
                                       ChopsAward.reversed_at.is_(None)).all()
    for row in rows:
        user = db.get(User, row.user_id)
        if user is not None:
            taken = _take_back(user, row.amount, row.reason)
            taken_total += taken
            if taken < row.amount:
                row.note = f"{row.note or ''} | refund: only {taken} of {row.amount} could be taken back (balance was lower)".strip(" |")
        row.reversed_at, row.reversed_reason = now, why
    # 2. A payment from before the ledger: its one-off plan chops.
    if not rows and getattr(subscription, "chops_awarded", False):
        tier = plan_tier_of(subscription)
        user = db.get(User, subscription.user_id)
        if tier and user is not None:
            amount = OLD_PLAN_CHOPS[tier]
            taken_total += _take_back(user, amount, "plan")
            db.add(ChopsAward(user_id=user.id, amount=-amount, reason="plan", subscription_id=subscription.id,
                              month_number=0, note=f"Old one-off plan chops taken back ({why})",
                              reversed_at=now, reversed_reason=why))
    subscription.chops_awarded = False
    db.flush()
    if taken_total:
        logger.info(f"[CHOPS] {why}: took back {taken_total} chops for subscription {subscription.id}")
    return taken_total
