"""Shared source labels and first-party funnel event persistence."""
import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database.pg_models import AcquisitionEvent

logger = logging.getLogger(__name__)


def signup_source(referral_code: str | None, utm_source: str | None) -> str:
    """Return the one stable channel label used on every new account."""
    if referral_code:
        return "referral"
    if (utm_source or "").strip().lower() in {"facebook", "fb", "meta", "instagram", "ig"}:
        return "facebook_ad"
    return "normal_signup"


# The pages a sign-up form is on (see users.signup_page).
SIGNUP_PAGES = {"register", "checkup"}


def clean_signup_page(page: str | None) -> str | None:
    """The page name when it is one we know, else None (never free text)."""
    # Anything but text (a missing form field, a direct call) is no page.
    if not isinstance(page, str):
        return None
    page = page.strip().lower()
    return page if page in SIGNUP_PAGES else None


def record_event(db: Session, *, event_id: str | None, event_name: str,
                 visitor_id: str | None = None, user_id: int | None = None,
                 campaign: str | None = None) -> bool:
    """Save one event, ignoring repeat delivery of the same event id."""
    if not event_id:
        return False
    event_id = event_id[:100]
    if db.query(AcquisitionEvent.id).filter(AcquisitionEvent.event_id == event_id).first():
        return False
    try:
        db.add(AcquisitionEvent(
            event_id=event_id[:100], event_name=event_name[:40],
            visitor_id=(visitor_id or "")[:64] or None,
            user_id=user_id, campaign=(campaign or "")[:150] or None,
        ))
        db.commit()
        return True
    except IntegrityError:
        # A browser retry may race the first request. The unique event id is
        # the final deduplication guard; this is a successful no-op.
        db.rollback()
        return False
    except Exception as exc:
        db.rollback()
        logger.warning("[acquisition] %s was not recorded: %s", event_name, exc)
        return False
