"""Tests for the longitudinal Voo Insight Mission Study engine and API."""

from datetime import datetime, timedelta, timezone
import json
import os
import sys
from types import ModuleType
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

# Allow running offline in unit-test environments without a live Postgres server
# while still honoring real local Postgres when TEST_DATABASE_URL is configured.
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

from api.routes.user import missions as missions_routes
from database.pg_models import (
    BusinessAnalysis,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionReply,
    User,
    VooMissionStudy,
)
from decision_engine.voo_study import (
    build_founder_dossier,
    build_personalized_fallback,
)


def _make_memory_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        User.__table__,
        BusinessAnalysis.__table__,
        CommunityChannel.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        VooMissionStudy.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _make_memory_db():
    return _make_memory_session_factory()()


def _create_user(db, email: str, name: str, login_streak: int = 0) -> User:
    user = User(
        name=name,
        email=email,
        password="hashed-password",
        confirm_password="hashed-password",
        subscription_status="active",
        login_streak=login_streak,
        total_chops=120,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _create_analysis(
    db,
    user_id: int,
    goal: str,
    bottleneck_title: str,
    step_1_text: str,
    step_2_text: str,
    completed_steps: list[int] | None = None,
    reflections: dict[int, str] | None = None,
    activated_hours_ago: float | None = None,
    created_days_ago: int = 0,
) -> BusinessAnalysis:
    now = datetime.now(timezone.utc)
    analysis = BusinessAnalysis(
        user_id=user_id,
        business_goal=goal,
        primary_bottleneck={"title": bottleneck_title, "description": f"Root constraint: {bottleneck_title}"},
        secondary_constraints=[{"title": "Tight runway"}],
        what_to_stop="Avoid extra feature polish before first customer payment.",
        strategic_priority=f"Resolve {bottleneck_title}",
        action_plans=[{"id": 1, "title": step_1_text}, {"id": 2, "title": step_2_text}],
        execution_roadmap=[{"phase": "Execution", "tasks": [step_1_text, step_2_text]}],
        confidence_score=84,
        status="completed",
        created_at=now - timedelta(days=created_days_ago),
    )
    db.add(analysis)
    db.flush()

    comp_ids = [f"{analysis.id}_action_{idx}" for idx in (completed_steps or [])]
    comp_dates = {
        f"{analysis.id}_action_{idx}": (now - timedelta(hours=2)).isoformat()
        for idx in (completed_steps or [])
    }
    refl_map = {
        f"{analysis.id}_action_{idx}": text
        for idx, text in (reflections or {}).items()
    }
    mission_config = {}
    if activated_hours_ago is not None:
        activated_dt = now - timedelta(hours=activated_hours_ago)
        mission_config = {
            "start_date": activated_dt.strftime("%Y-%m-%d"),
            "day_plans": [{"day": 1, "durationDays": 1}, {"day": 2, "durationDays": 1}],
            "activated_at": activated_dt.isoformat(),
        }

    analysis.user_progress = {
        "completed_actions": comp_ids,
        "completion_dates": comp_dates,
        "reflections": refl_map,
        "roadmap_comments": {},
        "mission_config": mission_config,
    }
    db.commit()
    db.refresh(analysis)
    return analysis


def test_different_founders_stopping_at_step_one_receive_distinct_insights():
    db = _make_memory_db()
    try:
        alice = _create_user(db, "alice@example.com", "Alice", login_streak=6)
        _create_analysis(
            db,
            alice.id,
            goal="Sell monthly bookkeeping retainers to dental clinics",
            bottleneck_title="Generic positioning without clinic proof",
            step_1_text="Call 5 dental clinic practice managers",
            step_2_text="Build a 1-page sample audit",
            completed_steps=[],
            created_days_ago=6,
        )
        alice_current = _create_analysis(
            db,
            alice.id,
            goal="Automate invoice reconciliation for B2B distributors",
            bottleneck_title="No validated pain from finance leads",
            step_1_text="Message 10 finance controllers for workflow calls",
            step_2_text="Draft scope from the top 3 interviews",
            completed_steps=[],
            activated_hours_ago=36,
            created_days_ago=1,
        )

        bob = _create_user(db, "bob@example.com", "Bob", login_streak=0)
        bob_current = _create_analysis(
            db,
            bob.id,
            goal="Sell organic hair oil subscriptions via WhatsApp status",
            bottleneck_title="Buyers hesitate on first-order trust",
            step_1_text="Send sample tester packs to 5 repeat buyers",
            step_2_text="Publish 3 customer unboxing stories",
            completed_steps=[],
            activated_hours_ago=4,
            created_days_ago=0,
        )

        dossier_a = build_founder_dossier(db, alice, alice_current, day_num=1, is_overdue=True, hours_overdue=12.0)
        dossier_b = build_founder_dossier(db, bob, bob_current, day_num=1, is_overdue=False, hours_overdue=0.0)

        assert dossier_a["evidence_hash"] != dossier_b["evidence_hash"]
        assert dossier_a["patterns"]["total_analyses"] == 2
        assert dossier_a["patterns"]["most_common_other_stop_day"] == 1
        assert dossier_a["telemetry"]["login_streak"] == 6
        assert dossier_b["patterns"]["total_analyses"] == 1

        fallback_a = build_personalized_fallback(dossier_a)
        fallback_b = build_personalized_fallback(dossier_b)
        assert fallback_a["insight"] != fallback_b["insight"]
        assert "No validated pain from finance leads" in fallback_a["insight"]
        assert "Buyers hesitate on first-order trust" in fallback_b["insight"]
        assert "\u2014" not in fallback_a["insight"] and "\u2013" not in fallback_a["insight"]
        assert "\u2014" not in fallback_b["insight"] and "\u2013" not in fallback_b["insight"]
    finally:
        db.close()


def test_dossier_tracks_all_analyses_reflections_prior_ai_studies_and_hash_invalidation():
    db = _make_memory_db()
    try:
        user = _create_user(db, "founder@example.com", "Founder", login_streak=4)
        first = _create_analysis(
            db,
            user.id,
            goal="Launch micro-SaaS uptime alerts",
            bottleneck_title="Weak cold outbound messaging",
            step_1_text="Send 10 outbound DMs to indie devs",
            step_2_text="Ask 3 respondents to try onboarding live",
            completed_steps=[1, 2],
            reflections={1: "Sent 10 DMs, got 0 replies from CTOs"},
            created_days_ago=5,
        )
        prior_study = VooMissionStudy(
            user_id=user.id,
            analysis_id=first.id,
            step_day=2,
            evidence_hash="old-hash",
            badge="REFLECTION SIGNAL",
            insight_type="tactical",
            insight_text="Zero replies across 10 CTO DMs points to targeting mismatch.",
            observations=["10 outbound DMs returned 0 replies"],
            source="ai",
        )
        db.add(prior_study)
        db.commit()

        second = _create_analysis(
            db,
            user.id,
            goal="Launch micro-SaaS uptime alerts",
            bottleneck_title="Cold outreach lacks specific pain hook",
            step_1_text="Rewrite pitch for DevOps leads with recent outage",
            step_2_text="Test 5 personalized outreach messages",
            completed_steps=[],
            activated_hours_ago=2,
            created_days_ago=0,
        )

        # Prior reflections & AI observations remain visible even though goals match (no deduplication here)
        d1 = build_founder_dossier(db, user, second, day_num=1, is_overdue=False, hours_overdue=0.0)
        assert d1["patterns"]["total_analyses"] == 2
        assert d1["patterns"]["latest_reflection"]["text"] == "Sent 10 DMs, got 0 replies from CTOs"
        assert len(d1["prior_ai_observations"]) == 1
        assert "0 replies" in d1["prior_ai_observations"][0]["observations"][0]

        # Completing step 1 or adding a reflection mutates evidence_hash
        second.user_progress = {
            **second.user_progress,
            "completed_actions": [f"{second.id}_action_1"],
            "reflections": {f"{second.id}_action_1": "2 DevOps leads replied asking for pricing"},
        }
        db.commit()
        d2 = build_founder_dossier(db, user, second, day_num=2, is_overdue=False, hours_overdue=0.0)
        assert d2["evidence_hash"] != d1["evidence_hash"]

        # Increasing login streak mutates evidence_hash
        user.login_streak = 7
        db.commit()
        d3 = build_founder_dossier(db, user, second, day_num=2, is_overdue=False, hours_overdue=0.0)
        assert d3["evidence_hash"] != d2["evidence_hash"]
    finally:
        db.close()


def test_voo_study_llm_persistence_caching_and_refresh_api():
    import pytest
    from fastapi import HTTPException

    db = _make_memory_db()
    try:
        alice = _create_user(db, "api-user@example.com", "API User", login_streak=3)
        bob = _create_user(db, "other@example.com", "Other User", login_streak=1)
        analysis = _create_analysis(
            db,
            alice.id,
            goal="Grow paid creator memberships in UK",
            bottleneck_title="Low trial-to-paid clarity",
            step_1_text="Audit onboarding drop-off on landing page",
            step_2_text="Interview 3 churned trial creators",
            completed_steps=[],
            activated_hours_ago=30,
        )

        # Verify routes are registered cleanly on missions router
        route_paths = {
            (tuple(sorted(r.methods or [])), r.path)
            for r in missions_routes.router.routes
            if hasattr(r, "methods")
        }
        assert (("GET",), "/missions/{analysis_id}/voo-insight") in route_paths
        assert (("POST",), "/missions/{analysis_id}/voo-insight/refresh") in route_paths

        calls = []

        def fake_llm(system_prompt, user_prompt, **kwargs):
            calls.append({"user_prompt": user_prompt, "kwargs": kwargs})
            payload = {
                "badge": "EXECUTION STUDY",
                "type": "stalled",
                "insight": f"Run #{len(calls)}: Across your UK creator membership Check-up, Day 1 trial-to-paid audit is overdue while your 3-day login streak continues.",
                "study_summary": "Study tracks trial conversion friction and login cadence without step completion.",
                "observations": [
                    "1 Check-up diagnosing trial-to-paid clarity.",
                    "0 mission steps closed while login streak stands at 3 days.",
                ],
                "next_move": "Inspect the last 5 trial signups and record where each paused.",
            }
            return json.dumps(payload), "grok-4.3"

        with patch("decision_engine.voo_study.call_voo_llm", side_effect=fake_llm):
            # 1. First GET generates and persists AI study without web_search
            res1 = missions_routes.get_mission_voo_insight(
                analysis_id=analysis.id,
                day=1,
                is_overdue=True,
                hours_overdue=6.0,
                force=False,
                db=db,
                current_user=alice,
            )
            assert res1["success"] is True
            body1 = res1["data"]
            assert body1["source"] == "ai"
            assert body1["is_ai"] is True
            assert body1["cached"] is False
            assert "Run #1:" in body1["insight"]
            assert calls[0]["kwargs"].get("use_web_search") is False

            # 2. Second GET with same overdue bucket serves cached study without invoking LLM again
            res2 = missions_routes.get_mission_voo_insight(
                analysis_id=analysis.id,
                day=1,
                is_overdue=True,
                hours_overdue=8.0,
                force=False,
                db=db,
                current_user=alice,
            )
            body2 = res2["data"]
            assert body2["cached"] is True
            assert len(calls) == 1

            # 3. POST refresh regenerates even on identical snapshot
            res3 = missions_routes.refresh_mission_voo_insight(
                analysis_id=analysis.id,
                body=missions_routes.VooInsightRefreshRequest(day=1, is_overdue=True, hours_overdue=8.0),
                db=db,
                current_user=alice,
            )
            body3 = res3["data"]
            assert body3["cached"] is False
            assert "Run #2:" in body3["insight"]
            assert len(calls) == 2

            # 4. Ownership guard rejects access by another user with 404
            with pytest.raises(HTTPException) as exc_info:
                missions_routes.get_mission_voo_insight(
                    analysis_id=analysis.id,
                    day=1,
                    is_overdue=False,
                    hours_overdue=0.0,
                    force=False,
                    db=db,
                    current_user=bob,
                )
            assert exc_info.value.status_code == 404
    finally:
        db.close()
