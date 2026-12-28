"""
The Seven-day builder badge (prototype v37b): open Lavoo 7 days in a row, be
active in The Build Room on each of those days, finish at least 4 Missions.
100 Chops, claimed once. These check the counting, the week row, the claim
and that a post really counts as a Build Room day.
"""
import itertools
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

import api.routes.user.week_badge as wb
from database.pg_models import ChopsAward, CommunityChannel, CommunityDiscussion, User

_ids = itertools.count(1)
TODAY = date(2026, 12, 28)


def make_user(db, visits=()):
    """A member who opened Lavoo on the given days."""
    n = next(_ids)
    user = User(name=f"Week {n}", email=f"week{n}@test.local", password="x", confirm_password="x",
                user_metadata={"visit_days": [d.isoformat() for d in visits]})
    db.add(user)
    db.flush()
    return user


@pytest.fixture(autouse=True)
def fixed_day(monkeypatch):
    # Step 1: a fixed today, and 4 Missions done unless a test says otherwise.
    monkeypatch.setattr(wb, "_today", lambda: TODAY)
    monkeypatch.setattr(wb, "compute_user_mission_pulse", lambda db, uid, include_private_details=False: {"completed_steps_total": 4})


def last(n, end=TODAY):
    """The n days ending on `end`."""
    return [end - timedelta(days=k) for k in range(n)]


def test_a_full_week_is_ready_and_claiming_pays_100_once(db, monkeypatch):
    # Seven days opened and active in the room, four Missions: ready.
    user = make_user(db, last(7))
    monkeypatch.setattr(wb, "_room_days", lambda db, uid, since: set(last(7)))
    status = wb.week_badge_status(db, user)
    assert [c["now"] for c in status["checks"]] == [7, 7, 4]
    assert status["ready"] and not status["claimed"]
    assert [d["state"] for d in status["week"]] == ["full"] * 7 and status["week"][-1]["today"]
    # Claim: 100 Chops in the ledger, then it is claimed and cannot be claimed again.
    before = user.total_chops or 0
    out = wb.claim_week_badge(current_user=user, db=db)
    assert out["chops"] == 100 and user.total_chops == before + 100
    assert db.query(ChopsAward).filter_by(user_id=user.id, reason="week_badge").count() == 1
    assert out["data"]["claimed"] and not out["data"]["ready"]
    with pytest.raises(HTTPException) as e:
        wb.claim_week_badge(current_user=user, db=db)
    assert e.value.status_code == 409


def test_today_is_still_open_and_a_gap_breaks_the_run(db, monkeypatch):
    # Opened the six days before today, not yet today: still a run of 6.
    user = make_user(db, last(6, TODAY - timedelta(days=1)))
    monkeypatch.setattr(wb, "_room_days", lambda db, uid, since: set())
    status = wb.week_badge_status(db, user)
    assert status["checks"][0]["now"] == 6 and status["checks"][1]["now"] == 0
    assert status["week"][-1]["state"] == "off" and status["week"][0]["state"] == "half"
    assert not status["ready"]
    # A missed day three days ago: only the last two days count.
    user2 = make_user(db, [TODAY, TODAY - timedelta(days=1), TODAY - timedelta(days=3)])
    assert wb.week_badge_status(db, user2)["checks"][0]["now"] == 2
    # Not ready: claiming is refused.
    with pytest.raises(HTTPException) as e:
        wb.claim_week_badge(current_user=user, db=db)
    assert e.value.status_code == 400


def test_a_visit_is_kept_once_a_day(db):
    # Two visits on the same day: one day kept.
    user = make_user(db)
    wb.record_visit(current_user=user, db=db)
    wb.record_visit(current_user=user, db=db)
    assert user.user_metadata["visit_days"] == [TODAY.isoformat()]


def test_a_post_counts_as_a_build_room_day(db):
    # A post made today makes today a room day.
    user = make_user(db, [TODAY])
    channel = CommunityChannel(name="General", slug=f"general-week-{user.id}", category="General")
    db.add(channel)
    db.flush()
    db.add(CommunityDiscussion(channel_id=channel.id, user_id=user.id, title="Hi", content="First post",
                               created_at=datetime.combine(TODAY, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)))
    db.flush()
    assert TODAY in wb._room_days(db, user.id, TODAY - timedelta(days=7))
