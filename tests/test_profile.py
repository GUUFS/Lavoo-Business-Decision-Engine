"""Tests for founder profile defaults, updates, clearing fields, and community profile view."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import sys
from types import ModuleType

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

if "database.pg_connections" not in sys.modules and not os.getenv("TEST_DATABASE_URL"):
    os.environ.setdefault("SECRET_KEY", "test-only-secret")
    _sqlite_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _sqlite_session_local = sessionmaker(autocommit=False, autoflush=False, bind=_sqlite_engine)
    _pg_stub = ModuleType("database.pg_connections")
    _pg_stub.Base = declarative_base()
    _pg_stub.engine = _sqlite_engine
    _pg_stub.SessionLocal = _sqlite_session_local
    _pg_stub.init_db = lambda: None
    _pg_stub.get_db_info = lambda: {"type": "sqlite", "host": "memory"}

    def _stub_get_db():
        db = _sqlite_session_local()
        try:
            yield db
        finally:
            db.close()

    _pg_stub.get_db = _stub_get_db
    sys.modules["database.pg_connections"] = _pg_stub

from api.routes.community import community as community_routes
from api.routes.user import profile as profile_routes
from database.pg_models import (
    BusinessAnalysis,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    Subscriptions,
    User,
)


def _make_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        User.__table__,
        Subscriptions.__table__,
        BusinessAnalysis.__table__,
        CommunityChannel.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        DiscussionLike.__table__,
        DiscussionPollVote.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def _create_user(db, email: str, name: str, username: str | None = None) -> User:
    user = User(
        name=name,
        email=email,
        username=username,
        password="hashed-password",
        confirm_password="hashed-password",
        subscription_status="active",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _run_coro_sync(coro):
    """Step an async route handler that performs synchronous SQLAlchemy queries without opening an event loop socket.
    A handler that is a plain `def` (most database-only ones, December 2026) has already answered."""
    if not hasattr(coro, "send"):
        return coro
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise RuntimeError("Coroutine yielded unexpectedly during synchronous test")


def test_new_user_profile_has_no_fabricated_defaults():
    db = _make_memory_db()
    try:
        alice = _create_user(db, "alice@example.com", "Alice Founder")
        assert alice.location is None
        assert alice.venture_stage is None

        own_profile = profile_routes.get_profile(current_user=alice, db=db)
        assert own_profile["location"] == ""
        assert own_profile["venture_stage"] == ""
        assert own_profile["company_name"] == ""
        assert own_profile["industry"] == ""
        assert own_profile["bio"] == ""
        assert own_profile["expertise"] == []
        assert own_profile["open_to"] == []
        assert own_profile["recent_wins"] == []
        assert own_profile["has_custom_username"] is False

        public_resp = _run_coro_sync(
            community_routes.get_user_profile(
                user_identifier=str(alice.id),
                current_user=None,
                db=db,
            )
        )
        public_data = public_resp["data"]
        assert public_data["location"] == ""
        assert public_data["venture_stage"] == ""
        assert public_data["company_name"] == ""
        assert public_data["expertise"] == []
        assert public_data["open_to"] == []
        assert public_data["recent_wins"] == []
    finally:
        db.close()


def test_update_profile_persists_changes_allows_clearing_and_validates_username():
    db = _make_memory_db()
    try:
        alice = _create_user(db, "alice@example.com", "Alice Founder", username="alicefounder")
        _create_user(db, "bob@example.com", "Bob Founder", username="bobtaken")

        res = profile_routes.update_profile(
            profile_data=profile_routes.ProfileUpdateRequest(
                name="  Alice Updated  ",
                company_name="  Kora Health  ",
                location="  Nairobi, KE  ",
                venture_stage="  Post-revenue  ",
                bio="  Building diagnostics tools  ",
                expertise=["  Diagnostics ", " GTM "],
                open_to=[" Investor intros ", ""],
                recent_wins=[" Signed 3 clinics "],
            ),
            current_user=alice,
            db=db,
        )
        assert res["success"] is True
        assert res["data"]["name"] == "Alice Updated"
        assert res["data"]["company_name"] == "Kora Health"
        assert res["data"]["location"] == "Nairobi, KE"
        assert res["data"]["venture_stage"] == "Post-revenue"
        assert res["data"]["bio"] == "Building diagnostics tools"
        assert res["data"]["expertise"] == ["Diagnostics", "GTM"]
        assert res["data"]["open_to"] == ["Investor intros"]
        assert res["data"]["recent_wins"] == ["Signed 3 clinics"]

        # Clearing location & venture_stage persists None and reads back empty instead of snapping to Lagos/Pre-revenue
        profile_routes.update_profile(
            profile_data=profile_routes.ProfileUpdateRequest(
                location="",
                venture_stage="   ",
                company_name="",
            ),
            current_user=alice,
            db=db,
        )
        refreshed = profile_routes.get_profile(current_user=alice, db=db)
        assert refreshed["location"] == ""
        assert refreshed["venture_stage"] == ""
        assert refreshed["company_name"] == ""

        # Taken username raises explicit 400 error
        with pytest.raises(HTTPException) as exc_info:
            profile_routes.update_profile(
                profile_data=profile_routes.ProfileUpdateRequest(username="bobtaken"),
                current_user=alice,
                db=db,
            )
        assert exc_info.value.status_code == 400
    finally:
        db.close()


def test_profile_includes_mission_pulse_billing_and_public_scores():
    db = _make_memory_db()
    try:
        alice = _create_user(db, "alice-pulse@example.com", "Alice Pulse", username="alicepulse")
        alice.total_chops = 250
        alice.stripe_payment_method_id = "pm_test_123"
        alice.card_brand = "visa"
        alice.card_last4 = "4242"
        alice.card_exp_month = 12
        alice.card_exp_year = 2028
        now_utc = datetime.now(timezone.utc)
        sub = Subscriptions(
            user_id=alice.id,
            subscription_plan="monthly",
            plan_tier="pro",
            transaction_id="tx_pulse_test_1",
            tx_ref="ref_pulse_test_1",
            amount=Decimal("20.00"),
            currency="USD",
            status="completed",
            subscription_status="active",
            payment_provider="stripe",
            start_date=now_utc - timedelta(days=1),
            end_date=now_utc + timedelta(days=29),
        )
        db.add(sub)
        db.commit()

        roadmap = [
            {"phase": 1, "title": "Stage 1", "tasks": [f"Mission task {i}" for i in range(1, 8)]}
        ]
        analysis = BusinessAnalysis(
            user_id=alice.id,
            business_goal="Grow B2B referrals",
            confidence_score=80,
            execution_roadmap=roadmap,
            action_plans=[{"title": "Clarify offer"}],
            user_progress={
                "completed_actions": [f"1_action_1", f"1_action_2"],
                "completion_dates": {},
            },
        )
        db.add(analysis)
        db.commit()
        db.refresh(analysis)
        # Re-key completed_actions using the persisted analysis.id
        analysis.user_progress = {
            "completed_actions": [f"{analysis.id}_action_1", f"{analysis.id}_action_2"],
            "completion_dates": {},
        }
        db.commit()

        own = profile_routes.get_profile(current_user=alice, db=db)
        assert own["mission_pulse"]["total"] == 7
        assert own["mission_pulse"]["done_count"] == 2
        assert own["mission_pulse"]["done_days"] == [0, 1]
        assert own["mission_pulse"]["next_day"] == 2
        assert own["has_saved_card"] is True
        assert own["card_last4"] == "4242"
        assert own["plan_tier"] in ("pro", "premium")

        removed = profile_routes.remove_avatar(current_user=alice, db=db)
        assert removed["avatar_url"] is None

        public_resp = _run_coro_sync(
            community_routes.get_user_profile(
                user_identifier="alicepulse",
                current_user=None,
                db=db,
            )
        )["data"]
        assert public_resp["metrics"]["decision_score"] == own["execution_score"]
        assert public_resp["metrics"]["missions_done"] == 2
        assert public_resp["recent_posts"] == []
    finally:
        db.close()
