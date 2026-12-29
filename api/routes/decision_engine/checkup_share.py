"""
Shared check-up cards (prototype v37, js/views/share.js "Share your diagnosis").

When someone posts their check-up's link on WhatsApp, X, LinkedIn or Facebook,
the preview shows the prototype's designed card with their diagnosis, not the
general Lavoo picture. The website draws that card (app/api/og/checkup) from
what this file keeps.

  POST /api/checkup-share/{analysis_id}   (signed in, own check-up only)
       Makes the card's text on the server and returns a short key. The link
       is lavoo.io/c/REFERRAL_CODE/KEY: the referral code keeps the Builder
       Bonus, the key names the card.
  GET  /api/public/checkup-share/{key}    (anyone: the link preview)
       Only what the card shows, and the owner's referral code.

Private details never leave: the diagnosis has names, numbers, money, links
and emails hidden here (the same rules as the share sheet), and the first move
and first name are kept only when the person chose to show them.
"""
import logging
import re
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from api.routes.auth.login import get_current_user
from database.pg_connections import get_db
from database.pg_models import BusinessAnalysis, CheckupShare, User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["checkup-share"])

HIDDEN = "•••"


def redact(text: str, hide: list) -> str:
    """The share sheet's rules (checkup-share.tsx redact): emails, links, money,
    numbers and the person's own names become •••."""
    # Step 1: emails, links, money, then numbers (with their units).
    t = str(text or "")
    t = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", HIDDEN, t)
    t = re.sub(r"https?://\S+|www\.\S+", HIDDEN, t)
    t = re.sub(r"[₦£$€]\s?\d[\d,.]*\s?[kKmMbB]?", HIDDEN, t)
    t = re.sub(r"\b\d[\d,.]*\s?(%|k|m|naira|pounds|dollars)?\b", HIDDEN, t, flags=re.I)
    # Step 2: the person's own names, when long enough to be a real name.
    for h in hide:
        if h and len(h) > 2:
            t = t.replace(h, HIDDEN)
    return t


class ShareRequest(BaseModel):
    theme: str = "dark"        # dark | light, as chosen in the share sheet
    show_move: bool = True     # "Show my first move"
    show_name: bool = False    # "Show my first name"


def _user_id(current_user) -> int:
    """The signed-in user's id (a dict or a User)."""
    if isinstance(current_user, dict):
        return int(current_user.get("id") or current_user.get("user_id"))
    return int(current_user.id)


def _new_key(db: Session) -> str:
    """A short key no other card has (8 letters and digits)."""
    while True:
        key = secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:8]
        if len(key) == 8 and not db.query(CheckupShare.id).filter(CheckupShare.key == key).first():
            return key


@router.post("/api/checkup-share/{analysis_id}")
def create_share(analysis_id: int, body: ShareRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """The key for this check-up's card, made from the check-up on the server."""
    # Step 1: the person's own check-up only.
    user = db.query(User).filter(User.id == _user_id(current_user)).first()
    analysis = db.query(BusinessAnalysis).filter(BusinessAnalysis.id == analysis_id).first()
    if not user or not analysis or analysis.user_id != user.id:
        raise HTTPException(status_code=404, detail="Check-up not found")
    # Step 2: the check-up as the result page reads it (older ones included).
    from api.routes.decision_engine.analyzer import format_analysis_for_frontend
    checkup = (format_analysis_for_frontend(analysis) or {}).get("checkup") or {}
    title = ((checkup.get("primary") or {}).get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="This check-up has no diagnosis to share yet.")
    # Step 3: only what the card shows, private details hidden.
    quote = redact(title, [user.name, user.company_name, checkup.get("business")])
    plans = checkup.get("plans") or []
    move = ((plans[0] or {}).get("title") or "").strip()[:300] if (body.show_move and plans) else None
    first = (user.name or "").strip().split()
    first_name = first[0][:60] if (body.show_name and first) else None
    theme = "light" if body.theme == "light" else "dark"
    # Step 4: the same card again keeps its key (the sheet asks on each change).
    same = db.query(CheckupShare).filter(
        CheckupShare.user_id == user.id, CheckupShare.analysis_id == analysis.id,
        CheckupShare.quote == quote, CheckupShare.move.is_(None) if move is None else CheckupShare.move == move,
        CheckupShare.first_name.is_(None) if first_name is None else CheckupShare.first_name == first_name,
        CheckupShare.theme == theme,
    ).first()
    if same:
        return {"key": same.key, "referral_code": user.referral_code}
    # Step 5: a new card.
    share = CheckupShare(key=_new_key(db), user_id=user.id, analysis_id=analysis.id,
                         quote=quote, move=move or None, first_name=first_name, theme=theme)
    db.add(share)
    db.commit()
    return {"key": share.key, "referral_code": user.referral_code}


@router.get("/api/public/checkup-share/{key}")
def read_share(key: str, db: Session = Depends(get_db)):
    """What a shared card shows (for its link preview and page). Public."""
    # Step 1: a well-formed key only.
    if not re.fullmatch(r"[A-Za-z0-9]{6,16}", key or ""):
        raise HTTPException(status_code=404, detail="Not found")
    share = db.query(CheckupShare).filter(CheckupShare.key == key).first()
    if not share:
        raise HTTPException(status_code=404, detail="Not found")
    # Step 2: the card, and the owner's referral code for the Builder Bonus.
    owner = db.query(User.referral_code).filter(User.id == share.user_id).first()
    return {
        "quote": share.quote,
        "move": share.move,
        "first_name": share.first_name,
        "theme": share.theme,
        "referral_code": owner[0] if owner else None,
    }
