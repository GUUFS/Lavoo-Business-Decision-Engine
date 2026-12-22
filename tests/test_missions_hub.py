"""
Tests for the Missions section (prototype v37): each plan row's extra facts,
archive and focus (the plan in focus cannot be archived), the journal of
reflections with completion dates, and sharing a private reflection.
"""
import pytest
from fastapi import HTTPException

from tests.handler_call import run_handler
from api.routes.user.missions import (
    MissionStepComplete, PlanArchiveRequest, archive_plan, complete_mission_step, focus_plan,
    get_mission_journal, get_user_missions, share_reflection,
)
from database.pg_models import BusinessAnalysis, User

ROADMAP = [{"phase": "Week 1", "tasks": ["Ask three past customers", "Write the sales guide"]}]
CHECKUP = {
    "title": "Win work beyond referrals",
    "primary": {"title": "Work comes only from referrals.", "body": ""},
    "plans": [{"rank": 1, "title": "Learn", "missions": [0]}, {"rank": 2, "title": "Sell", "missions": [1]}],
    "missions": [{"n": 1, "short": "Ask past customers", "title": "Learn why people chose you."},
                 {"n": 2, "short": "Sales guide", "title": "One page to sell from."}],
}


def _founder(db, email):
    """A founder with two plans (different goals, so neither is merged away)."""
    # 1. The founder.
    user = User(name="Ada Founder", email=email, password="x", confirm_password="x", total_chops=0)
    db.add(user)
    db.flush()
    # 2. Two plans from two check-ups.
    plans = []
    for goal in ("I design brands for small firms", "I sell fabric online"):
        a = BusinessAnalysis(user_id=user.id, business_goal=goal, strategic_priority=goal,
                             action_plans=[{"title": "Act"}], execution_roadmap=ROADMAP, checkup=CHECKUP)
        db.add(a)
        db.flush()
        plans.append(a)
    return user, plans


def test_plan_rows_carry_the_diagnosis_stages_and_last_move(db):
    user, (first, _) = _founder(db, "rows@hub.test")
    # 1. Move the first plan forward.
    run_handler(complete_mission_step(first.id, 1, MissionStepComplete(reflection="Two replied"), db, user))
    out = run_handler(get_user_missions(db, user))
    row = next(m for m in out["data"] if m["id"] == first.id)
    # 2. The row has what the page shows.
    assert row["diagnosis"] == "Work comes only from referrals."
    assert row["mission_names"][1]["short"] == "Sales guide"
    assert row["stages"][0] == {"title": "Learn", "missions": [0]}
    assert row["last_moved_at"] and row["archived"] is False
    # 3. The plan that moved is in focus.
    assert out["focus_id"] == first.id


def test_the_plan_in_focus_cannot_be_archived_until_another_is_focused(db):
    user, (first, second) = _founder(db, "archive@hub.test")
    run_handler(focus_plan(first.id, db, user))
    # 1. Refused while in focus.
    with pytest.raises(HTTPException) as err:
        run_handler(archive_plan(first.id, PlanArchiveRequest(archived=True), db, user))
    assert "in focus" in err.value.detail
    # 2. Focus the other plan, then it archives, and comes back.
    run_handler(focus_plan(second.id, db, user))
    run_handler(archive_plan(first.id, PlanArchiveRequest(archived=True), db, user))
    rows = {m["id"]: m for m in run_handler(get_user_missions(db, user))["data"]}
    assert rows[first.id]["archived"] is True and rows[second.id]["archived"] is False
    run_handler(archive_plan(first.id, PlanArchiveRequest(archived=False), db, user))
    assert {m["id"]: m for m in run_handler(get_user_missions(db, user))["data"]}[first.id]["archived"] is False


def test_the_journal_lists_reflections_and_a_private_one_can_be_shared(db):
    user, (first, _) = _founder(db, "journal@hub.test")
    # 1. One private reflection with answers, one shared.
    run_handler(complete_mission_step(first.id, 1, MissionStepComplete(
        reflection="Two replied with the same words", answers={"got": "Yes"}, share=False), db, user))
    run_handler(complete_mission_step(first.id, 2, MissionStepComplete(reflection="Guide written"), db, user))
    data = run_handler(get_mission_journal(db, user))["data"]
    by_day = {e["day"]: e for e in data["entries"]}
    assert by_day[1]["shared"] is False and by_day[1]["answers"] == {"got": "Yes"}
    assert by_day[1]["mission_short"] == "Ask past customers" and by_day[1]["plan_title"] == "Win work beyond referrals"
    assert by_day[2]["shared"] is True
    assert len(data["completions"]) == 2 and data["total_chops"] == 40
    # 2. Share the private one: it is shared now.
    run_handler(share_reflection(first.id, 1, db, user))
    data = run_handler(get_mission_journal(db, user))["data"]
    assert all(e["shared"] for e in data["entries"])
