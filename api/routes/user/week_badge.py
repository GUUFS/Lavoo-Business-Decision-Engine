"""The Seven-day builder badge (prototype v37b, weekbadge.js): show up for a
week, be useful in The Build Room, and keep your Missions moving. Worth 100
Chops, claimed once, by the person themself.

The three checks:
  1. Open Lavoo 7 days in a row (the app reports each day it is opened:
     POST /api/user/week-badge/visit; the days live in user_metadata).
  2. Be active in The Build Room on each of those days (a post, a reply or
     a like ("cooked") that day, read from the Build Room tables).
  3. Finish at least 4 Missions (the same count as the profile's
     "Missions done").

Days are calendar days in UTC. Today still counts as open until the person
acts, as in the prototype: a run of days ending yesterday is not broken yet.
"""
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from api.routes.auth.login import get_current_user
from api.routes.user.stats import compute_user_mission_pulse
from api.services.chops_ledger import award
from database.pg_connections import get_db
from database.pg_models import CommunityDiscussion, DiscussionLike, DiscussionReply, User

router = APIRouter(prefix="/api/user/week-badge", tags=["Seven-day builder"])

BADGE_ID = "seven-day"
BADGE_CHOPS = 100
DAYS = 7
MISSIONS = 4
# How many visit days are kept (enough for any run the badge can need).
KEEP_DAYS = 60
# The letter under each day's circle, by date.weekday() (Monday is 0).
DAY_LETTER = ["M", "T", "W", "T", "F", "S", "S"]


def _today() -> date:
    """Today, as the badge counts days (UTC)."""
    return datetime.now(timezone.utc).date()


def _meta(user: User) -> dict:
    """The user's metadata as a dict (it may be empty or missing)."""
    return dict(user.user_metadata or {}) if isinstance(user.user_metadata, dict) else {}


def _visit_days(user: User) -> set[date]:
    """The days this person opened Lavoo."""
    out: set[date] = set()
    for raw in _meta(user).get("visit_days", []) or []:
        try:
            out.add(date.fromisoformat(str(raw)))
        except ValueError:
            continue
    return out


def _room_days(db: Session, user_id: int, since: date) -> set[date]:
    """The days this person posted, replied or cooked a post in The Build Room."""
    start = datetime.combine(since, datetime.min.time(), tzinfo=timezone.utc)
    days: set[date] = set()
    # Step 1: one query per kind of action, only the dates.
    for model in (CommunityDiscussion, DiscussionReply, DiscussionLike):
        rows = db.query(model.created_at).filter(model.user_id == user_id, model.created_at >= start).all()
        for (at,) in rows:
            if at is None:
                continue
            moment = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
            days.add(moment.astimezone(timezone.utc).date())
    return days


def _run(days: set[date], today: date) -> int:
    """How many days in a row end today (or yesterday, while today is still open)."""
    d = today if today in days else today - timedelta(days=1)
    n = 0
    while d in days and n < KEEP_DAYS:
        n += 1
        d -= timedelta(days=1)
    return n


def _claimed_on(user: User) -> str | None:
    """The day the badge was claimed (ISO), or None."""
    return (_meta(user).get("badges_claimed") or {}).get(BADGE_ID)


def week_badge_status(db: Session, user: User) -> dict:
    """Where the person stands: the last seven days, the three checks, ready or claimed."""
    today = _today()
    visits = _visit_days(user)
    room = _room_days(db, user.id, today - timedelta(days=KEEP_DAYS))
    both = visits & room
    # Step 1: the three checks, as the prototype counts them.
    missions = int(compute_user_mission_pulse(db, user.id, include_private_details=False).get("completed_steps_total") or 0)
    checks = [
        {"label": f"Open Lavoo {DAYS} days in a row", "now": min(_run(visits, today), DAYS), "of": DAYS},
        {"label": "Be active in The Build Room on each of those days", "now": min(_run(both, today), DAYS), "of": DAYS},
        {"label": f"Finish at least {MISSIONS} Missions", "now": min(missions, MISSIONS), "of": MISSIONS},
    ]
    # Step 2: the last seven days, oldest first: both (full), opened only (half) or missed (off).
    week = []
    for k in range(DAYS - 1, -1, -1):
        d = today - timedelta(days=k)
        state = "full" if d in both else "half" if d in visits else "off"
        week.append({"date": d.isoformat(), "letter": DAY_LETTER[d.weekday()], "today": k == 0, "state": state})
    claimed = _claimed_on(user)
    return {
        "id": BADGE_ID,
        "chops": BADGE_CHOPS,
        "checks": checks,
        "week": week,
        "room_today": today in room,
        "claimed": bool(claimed),
        "claimed_on": claimed,
        "ready": not claimed and all(c["now"] >= c["of"] for c in checks),
    }


@router.post("/visit")
def record_visit(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The app was opened today: remember the day (once a day, the last 60 kept)."""
    today = _today().isoformat()
    meta = _meta(current_user)
    days = [d for d in (meta.get("visit_days") or []) if isinstance(d, str)]
    if today not in days:
        meta["visit_days"] = sorted(set(days + [today]))[-KEEP_DAYS:]
        current_user.user_metadata = meta
        flag_modified(current_user, "user_metadata")
        db.commit()
    return {"success": True, "date": today}


@router.get("")
def get_week_badge(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The badge card on the profile."""
    return {"success": True, "data": week_badge_status(db, current_user)}


@router.post("/claim")
def claim_week_badge(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Claim the 100 Chops, once, when all three checks are done."""
    # Step 1: only when it is ready (and not claimed before).
    status = week_badge_status(db, current_user)
    if status["claimed"]:
        raise HTTPException(status_code=409, detail="You already have the Seven-day builder badge.")
    if not status["ready"]:
        raise HTTPException(status_code=400, detail="This badge is not ready yet.")
    # Step 2: the Chops, recorded in the ledger, and the claim kept.
    award(db, current_user, BADGE_CHOPS, "week_badge", note="Seven-day builder badge")
    meta = _meta(current_user)
    meta["badges_claimed"] = {**(meta.get("badges_claimed") or {}), BADGE_ID: _today().isoformat()}
    current_user.user_metadata = meta
    flag_modified(current_user, "user_metadata")
    db.commit()
    return {"success": True, "chops": BADGE_CHOPS, "total_chops": current_user.total_chops or 0,
            "data": week_badge_status(db, current_user)}
