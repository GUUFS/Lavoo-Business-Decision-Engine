"""
Preview a plan (staff only), as in the prototype's Settings.

Staff (User.is_admin or User.is_staff) normally get the team's unlimited Voo.
With a preview set, Lavoo treats them as that plan instead, so they can see
the Build Room the way a Starter, Pro or Premium member sees it: how many
Voo answers a day, how many follow-ups per thread. Nothing is charged and the
real subscription is never touched; the choice lives in
user_metadata["plan_preview"] and is read by community._get_user_voo_tier.

Endpoints (prefix /api/user/plan-preview):
  GET  ""  -> {allowed, plan, rules}   plan is null when not previewing
  PUT  ""  -> body {"plan": "starter" | "pro" | "premium" | null}
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from api.routes.auth.login import get_current_user
from database.pg_connections import get_db
from database.pg_models import User

router = APIRouter(prefix="/api/user/plan-preview", tags=["user"])

# The plans a preview can show, with their Voo limits (the same numbers as
# community._get_user_voo_tier gives each paying tier).
PREVIEW_RULES = {
    "starter": {"tier": "starter", "summary": False, "angle_per_day": 0, "followups_per_thread": 0, "is_paid": False},
    "pro": {"tier": "pro", "summary": True, "angle_per_day": 5, "followups_per_thread": 1, "is_paid": True},
    "premium": {"tier": "premium", "summary": True, "angle_per_day": 10, "followups_per_thread": 3, "is_paid": True},
}


def is_staff_user(user: Optional[User]) -> bool:
    """Staff, as _get_user_voo_tier counts them: an admin or a staff account."""
    return bool(user) and (bool(getattr(user, "is_admin", False)) or bool(getattr(user, "is_staff", False)))


def preview_plan_of(user: Optional[User]) -> Optional[str]:
    """The plan a staff member is previewing, or None (also None for everyone else)."""
    # Step 1: only staff can preview; anyone else always gets their real plan.
    if not is_staff_user(user):
        return None
    # Step 2: read the stored choice and keep it only if it is a known plan.
    meta = getattr(user, "user_metadata", None) or {}
    plan = meta.get("plan_preview") if isinstance(meta, dict) else None
    return plan if plan in PREVIEW_RULES else None


def preview_rules_of(user: Optional[User]) -> Optional[dict]:
    """The Voo rules of the previewed plan (a copy, marked as a preview), or None."""
    plan = preview_plan_of(user)
    return {**PREVIEW_RULES[plan], "preview": True} if plan else None


class PlanPreviewBody(BaseModel):
    plan: Optional[str] = None


def _status(user: User) -> dict:
    """What Settings shows: may this person preview, what are they previewing, and its rules."""
    plan = preview_plan_of(user)
    return {
        "allowed": is_staff_user(user),
        "plan": plan,
        "rules": PREVIEW_RULES[plan] if plan else None,
    }


@router.get("")
def get_plan_preview(current_user: User = Depends(get_current_user)):
    return {"success": True, "data": _status(current_user)}


@router.put("")
def set_plan_preview(
    body: PlanPreviewBody,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Step 1: staff only.
    if not is_staff_user(current_user):
        raise HTTPException(status_code=403, detail="Only the Lavoo team can preview a plan.")
    # Step 2: a known plan, or null to stop previewing.
    plan = (body.plan or "").strip().lower() or None
    if plan is not None and plan not in PREVIEW_RULES:
        raise HTTPException(status_code=400, detail="Pick Starter, Pro or Premium.")
    # Step 3: store it on the account (JSON column: tell SQLAlchemy it changed).
    meta = dict(current_user.user_metadata or {})
    if plan:
        meta["plan_preview"] = plan
    else:
        meta.pop("plan_preview", None)
    current_user.user_metadata = meta
    flag_modified(current_user, "user_metadata")
    db.commit()
    db.refresh(current_user)
    return {"success": True, "data": _status(current_user)}
