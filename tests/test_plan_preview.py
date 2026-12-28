"""
Preview a plan (staff only, prototype Settings): a staff member can see the
Build Room with Starter, Pro or Premium Voo limits instead of the team's
unlimited ones. Members cannot set it, and a stored value on a member's
account is ignored.
"""
import itertools

import pytest
from fastapi import HTTPException

import api.routes.user.plan_preview as pp
from api.routes.community.community import _get_user_voo_tier
from database.pg_models import User

_ids = itertools.count(1)


def make_user(db, staff=False, meta=None):
    """A member, or a staff member when staff=True."""
    n = next(_ids)
    user = User(name=f"Preview {n}", email=f"preview{n}@test.local", password="x", confirm_password="x",
                is_staff=staff, user_metadata=meta or {})
    db.add(user)
    db.flush()
    return user


def test_staff_preview_changes_voo_limits_and_clears(db):
    # 1. Staff start with the team's unlimited Voo.
    staff = make_user(db, staff=True)
    assert _get_user_voo_tier(staff, db=db)["tier"] == "team"

    # 2. Previewing Starter gives Starter's limits: no Voo answers, no follow-ups.
    res = pp.set_plan_preview(pp.PlanPreviewBody(plan="starter"), current_user=staff, db=db)
    assert res["data"] == {"allowed": True, "plan": "starter", "rules": pp.PREVIEW_RULES["starter"]}
    tier = _get_user_voo_tier(staff, db=db)
    assert (tier["tier"], tier["angle_per_day"], tier["followups_per_thread"]) == ("starter", 0, 0)

    # 3. Pro: 5 a day, 1 follow-up per thread.
    pp.set_plan_preview(pp.PlanPreviewBody(plan="Pro"), current_user=staff, db=db)
    tier = _get_user_voo_tier(staff, db=db)
    assert (tier["tier"], tier["angle_per_day"], tier["followups_per_thread"]) == ("pro", 5, 1)

    # 4. Clearing it gives the team's limits back.
    res = pp.set_plan_preview(pp.PlanPreviewBody(plan=None), current_user=staff, db=db)
    assert res["data"]["plan"] is None
    assert _get_user_voo_tier(staff, db=db)["tier"] == "team"


def test_members_cannot_preview_and_a_stored_value_is_ignored(db):
    # 1. A member asking to preview is refused.
    member = make_user(db)
    with pytest.raises(HTTPException) as err:
        pp.set_plan_preview(pp.PlanPreviewBody(plan="premium"), current_user=member, db=db)
    assert err.value.status_code == 403
    assert pp.get_plan_preview(current_user=member)["data"]["allowed"] is False

    # 2. Even with a value stored on the account, a member gets their real plan.
    stored = make_user(db, meta={"plan_preview": "premium"})
    assert pp.preview_plan_of(stored) is None
    assert _get_user_voo_tier(stored, db=db)["tier"] != "premium"


def test_an_unknown_plan_is_refused(db):
    staff = make_user(db, staff=True)
    with pytest.raises(HTTPException) as err:
        pp.set_plan_preview(pp.PlanPreviewBody(plan="enterprise"), current_user=staff, db=db)
    assert err.value.status_code == 400
