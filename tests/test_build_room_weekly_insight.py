"""Tests for Build Room Weekly Insight aggregator, NVIDIA synthesis, cron, and API routes."""

from datetime import datetime, timedelta, timezone
import json
import os
import sys
from types import ModuleType
from unittest.mock import patch

from fastapi import BackgroundTasks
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
from cron.insights.weekly_buildroom_insight import run_weekly_buildroom_insight_cron
from database.pg_models import (
    BuildRoomWeeklyInsight,
    BusinessAnalysis,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionReply,
    User,
)
from decision_engine.build_room_weekly_insight import (
    build_weekly_buildroom_snapshot,
    current_iso_week_key,
    get_cached_weekly_insight,
    get_or_generate_weekly_insight,
    invalidate_weekly_insight_cache,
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
        BuildRoomWeeklyInsight.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user(db, email: str, name: str, username: str, is_bot: bool = False) -> User:
    u = User(
        name=name,
        email=email,
        username=username,
        password="hashed-password",
        confirm_password="hashed-password",
        subscription_status="active",
        is_bot=is_bot,
        total_chops=200,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _seed_channel(db, slug: str, name: str) -> CommunityChannel:
    ch = CommunityChannel(slug=slug, name=name, description=f"{name} channel")
    db.add(ch)
    db.commit()
    db.refresh(ch)
    return ch


def test_snapshot_filters_bots_private_and_offtopic_posts_and_expands_low_volume():
    invalidate_weekly_insight_cache()
    factory = _make_memory_session_factory()
    db = factory()
    try:
        alice = _seed_user(db, "alice-br@example.com", "Alice", "alice")
        voo = _seed_user(db, "voo@lavoo.io", "Voo's Angle", "voo", is_bot=True)
        ch_refl = _seed_channel(db, "reflections", "Reflections")
        ch_q = _seed_channel(db, "questions", "Questions")

        now = datetime.now(timezone.utc)
        analysis = BusinessAnalysis(
            user_id=alice.id,
            business_goal="Sell wholesale cold brew to offices",
            primary_bottleneck={"title": "No recurring weekly office buyer commitments"},
            status="completed",
            created_at=now - timedelta(days=2),
        )
        db.add(analysis)
        db.flush()

        d_verified = CommunityDiscussion(
            channel_id=ch_refl.id,
            user_id=alice.id,
            title="Walked 5 offices with sample bottles",
            content="Two reception managers asked for weekly pricing.",
            post_type="reflection",
            analysis_id=analysis.id,
            like_count=4,
            reply_count=3,
            spice_count=2,
            chops_gifted=25,
            visibility="public",
            off_topic=False,
            created_at=now - timedelta(days=1),
        )
        d_question = CommunityDiscussion(
            channel_id=ch_q.id,
            user_id=alice.id,
            title="Should I charge deposits on coolers?",
            content="Offices want free trial coolers.",
            post_type="questions",
            like_count=1,
            reply_count=0,
            visibility="public",
            off_topic=False,
            created_at=now - timedelta(days=10),
        )
        d_private = CommunityDiscussion(
            channel_id=ch_refl.id,
            user_id=alice.id,
            title="Private note secret@email.com",
            content="Should never appear in snapshot",
            post_type="reflection",
            visibility="tagged_only",
            off_topic=False,
            created_at=now - timedelta(days=1),
        )
        d_offtopic = CommunityDiscussion(
            channel_id=ch_refl.id,
            user_id=alice.id,
            title="Unrelated meme post",
            content="Off topic content",
            post_type="general",
            visibility="public",
            off_topic=True,
            created_at=now - timedelta(days=1),
        )
        d_bot = CommunityDiscussion(
            channel_id=ch_q.id,
            user_id=voo.id,
            title="Bot post",
            content="Generated by bot",
            post_type="discussion",
            visibility="public",
            off_topic=False,
            created_at=now - timedelta(days=1),
        )
        db.add_all([d_verified, d_question, d_private, d_offtopic, d_bot])
        db.commit()

        snapshot = build_weekly_buildroom_snapshot(db, now=now)
        assert snapshot["low_volume_7d"] is True
        assert snapshot["window_days"] == 14
        assert snapshot["window_7d"]["total_posts"] == 1
        assert snapshot["active_window"]["total_posts"] == 2
        assert snapshot["active_window"]["verified_checkup_posts"]["count"] == 1
        assert snapshot["active_window"]["unlinked_posts"]["count"] == 1
        assert snapshot["active_window"]["questions_stats"]["count"] == 1
        assert snapshot["active_window"]["questions_stats"]["unanswered"] == 1
        assert snapshot["active_window"]["trending_bottlenecks"][0]["title"] == "No recurring weekly office buyer commitments"

        titles = [d["title"] for d in snapshot["active_window"]["top_discussions"]]
        assert "Private note secret@email.com" not in titles
        assert "Unrelated meme post" not in titles
        assert "Bot post" not in titles
    finally:
        db.close()


def test_weekly_insight_uses_nvidia_primary_validates_cta_and_caches_per_week():
    invalidate_weekly_insight_cache()
    factory = _make_memory_session_factory()
    db = factory()
    try:
        builder = _seed_user(db, "b1@example.com", "Builder", "builder1")
        ch = _seed_channel(db, "questions", "Questions")
        db.add(
            CommunityDiscussion(
                channel_id=ch.id,
                user_id=builder.id,
                title="Pricing tier feedback needed",
                content="Should Starter tier cap weekly check-ups at 2?",
                post_type="questions",
                reply_count=4,
                like_count=3,
                visibility="public",
                created_at=datetime.now(timezone.utc) - timedelta(hours=12),
            )
        )
        db.commit()

        calls = []

        def fake_nvidia_llm(system_prompt, user_prompt, **kwargs):
            calls.append(kwargs)
            raw = (
                "<think>Let me analyze the 7d Build Room metrics carefully.</think>\n"
                + json.dumps(
                    {
                        "insight": (
                            "Pricing Questions pulled four peer replies in one thread while unlinked updates stalled quietly. "
                            "Bring your sharpest pricing tradeoff here today."
                        ),
                        "highlight_phrase": "pricing questions",
                        "angle": "questions_traction",
                        "cta_label": "Ask the Room",
                        "cta_topic": "questions",
                        "supporting_stat_note": "questions thread generated 4 replies and 3 likes",
                    }
                )
            )
            return raw, "nvidia/nemotron-3-ultra-550b-a55b"

        week_key = current_iso_week_key()

        with patch("decision_engine.build_room_weekly_insight.call_voo_llm", side_effect=fake_nvidia_llm):
            # 1. Non-blocking read when row does not exist schedules background generation
            bg = BackgroundTasks()
            fast_res = get_cached_weekly_insight(db=db, background_tasks=bg)
            assert fast_res["refreshing"] is True
            assert len(bg.tasks) == 1
            assert len(calls) == 0

            # 2. Direct generation calls NVIDIA NIM primary without web search and strips <think> tags
            gen_res = get_or_generate_weekly_insight(db=db, week_key=week_key, force_refresh=False)
            assert len(calls) == 1
            assert calls[0].get("primary_provider") == "nvidia"
            assert calls[0].get("use_web_search") is False
            assert gen_res["source"] == "nvidia"
            assert gen_res["model_used"] == "nvidia/nemotron-3-ultra-550b-a55b"
            assert gen_res["highlight_phrase"] == "Pricing Questions"
            assert gen_res["cta_topic"] == "questions"
            assert gen_res["cta_label"] == "Ask the Room"

            # 3. Repeat read serves cached DB/memory row without calling NVIDIA again
            cached_res = get_cached_weekly_insight(db=db, background_tasks=BackgroundTasks())
            assert cached_res["cached"] is True
            assert cached_res["insight_text"] == gen_res["insight_text"]
            assert len(calls) == 1

            # 4. Cron runner against same week is idempotent (does not call LLM again unless force=True)
            with patch("database.pg_connections.SessionLocal", factory):
                rc = run_weekly_buildroom_insight_cron(force=False)
                assert rc == 0
                assert len(calls) == 1

                rc_force = run_weekly_buildroom_insight_cron(force=True)
                assert rc_force == 0
                assert len(calls) == 2

        route_paths = {
            (tuple(sorted(r.methods or [])), r.path)
            for r in community_routes.router.routes
            if hasattr(r, "methods")
        }
        assert (("GET",), "/api/community/weekly-insight") in route_paths
        assert (("POST",), "/api/community/weekly-insight/refresh") in route_paths
    finally:
        invalidate_weekly_insight_cache()
        db.close()


def test_main_startup_registers_weekly_buildroom_watch_job():
    from pathlib import Path
    import ast

    main_path = Path(__file__).resolve().parents[1] / "api" / "main.py"
    source = main_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    func_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "_run_weekly_buildroom_insight_once" in func_names
    assert "run_weekly_buildroom_insight_job" in func_names
    assert 'watch_job("Weekly Build Room insight", run_weekly_buildroom_insight_job())' in source
