"""
Credit a referrer after sign-up, from the check-up the new account claims.

WHY: a creator shares lavoo.io/c/CODE (-> /checkup?ref=CODE). The visitor
runs a check-up, then may sign up later or on another device (the "Email me
my check-up" link), where the code from the link is gone. The check-up keeps
the code (GuestCheckup.referral_code), so when the new account claims it
(decision_engine/guest_checkup.claim), the creator is credited exactly as if
the code had been used at sign-up (api/routes/auth/signup.py).

GUARDS (credit_from_checkup returns False and changes nothing when any fails):
  - the code is well-formed and belongs to a real account;
  - the account is new: created within LATE_CREDIT_DAYS;
  - the account has no referrer yet (a referrer is never replaced);
  - it isn't the referrer's own account.

WHAT IT GIVES (the same as a referred sign-up):
  - the Referral row (commissions are found through it, by user id);
  - the new member's chops topped up from 50 to 80, and 80 to the referrer;
  - the referrer's referral count and a "New referral" notification;
  - the account's channel set to "referral".
"""
import logging
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from api.services import chops_ledger
from api.services.notification_service import NotificationService
from database.pg_models import NotificationType, Referral, User

logger = logging.getLogger(__name__)

# How new an account must be to get a late referral credit.
LATE_CREDIT_DAYS = 7
# A referral code: 4 to 20 letters and numbers (the same rule as the sign-up form).
CODE_RE = re.compile(r"^[A-Z0-9]{4,20}$")


def clean_code(code: str | None) -> str | None:
    """The code in capitals, or None when it isn't a valid referral code."""
    # 1. Upper case, no spaces.
    cleaned = (code or "").strip().upper()
    # 2. Only letters and numbers, 4 to 20 of them.
    return cleaned if CODE_RE.match(cleaned) else None


def _aware(moment: datetime | None) -> datetime | None:
    """The same moment with a time zone (old rows may have none)."""
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def credit_from_checkup(db: Session, user: User, code: str | None, now: datetime | None = None) -> bool:
    """Make the owner of `code` this new account's referrer, with the full
    referral rewards. Returns True when credited. The last step (the
    notification, as at sign-up) commits, saving every change above with it."""
    now = now or datetime.now(UTC)
    # 1. A real code, and a referrer who isn't this account.
    code = clean_code(code)
    if not code:
        return False
    referrer = db.query(User).filter(User.referral_code == code).first()
    if referrer is None or referrer.id == user.id:
        return False
    # 2. A new account with no referrer yet (by code or by Referral row).
    created = _aware(user.created_at)
    if created is None or now - created > timedelta(days=LATE_CREDIT_DAYS):
        return False
    if user.referrer_code or db.query(Referral.id).filter(Referral.referred_user_id == user.id).first():
        return False

    # 3. The link: the referrer on the account and the Referral row.
    user.referrer_code = referrer.referral_code
    user.acquisition_source = "referral"
    referrer.referral_count = (referrer.referral_count or 0) + 1
    # 4. Chops: the new member got 50 at sign-up; a referred sign-up gets 80.
    top_up = chops_ledger.REFERRED_SIGNUP_CHOPS - chops_ledger.SIGNUP_CHOPS
    chops_ledger.award(db, user, top_up, "referred_signup", note=f"Joined with {code} (from their check-up)")
    chops_ledger.award(db, referrer, chops_ledger.REFERRER_CHOPS, "referrer", note=f"Referred user {user.id}")
    db.add(Referral(referrer_id=referrer.id, referred_user_id=user.id, chops_awarded=chops_ledger.REFERRER_CHOPS,
                    created_at=now, via_staff_pool=False))
    # 5. Tell the referrer, like a sign-up with their code does.
    NotificationService.create_notification(
        db=db, user_id=referrer.id, type=NotificationType.REFERRAL_REGISTERED.value,
        title=f"New referral! +{chops_ledger.REFERRER_CHOPS} chops",
        message=f"{user.name} signed up from your check-up link. You earned {chops_ledger.REFERRER_CHOPS} chops!",
        link="/l/earnings",
    )
    logger.info(f"[REFERRAL] user {user.id} credited to referrer {referrer.id} ({code}) from their check-up")
    return True
