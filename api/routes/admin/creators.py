"""
Admin Creators page: the UGC creator campaign (logic in api/services/creators.py).

  GET   /api/control/creators                    one row per creator (partner):
                                                 visits, check-ups, sign-ups,
                                                 paying users, commission, Premium end
  PATCH /api/control/creators/{user_id}/code     give a creator a readable code

A creator is a Partner (set on the Permissions page), so this page sits in
the same access area as Permissions (api/services/admin_access.py).
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api.routes.dependencies import admin_required
from api.services import creators
from database.pg_connections import get_db

router = APIRouter(prefix="/control/creators", tags=["admin-creators"])


class CodeChange(BaseModel):
    """The new referral code, e.g. AMAKA."""
    code: str = Field(..., min_length=4, max_length=20)


@router.get("")
def list_creators(admin=Depends(admin_required), db: Session = Depends(get_db)):
    """Every creator and how their link is doing."""
    return {"success": True, "data": creators.creator_report(db)}


@router.patch("/{user_id}/code")
def change_creator_code(user_id: int, body: CodeChange, admin=Depends(admin_required), db: Session = Depends(get_db)):
    """Give a creator a new referral code (their link becomes lavoo.io/c/CODE)."""
    # 1. Change it; a plain message when the code is bad or taken.
    try:
        code = creators.change_code(db, user_id, body.code)
    except ValueError as problem:
        raise HTTPException(status_code=400, detail=str(problem))
    # 2. The new code and link.
    return {"success": True, "data": {"code": code, "link": f"https://lavoo.io/c/{code}"}}
