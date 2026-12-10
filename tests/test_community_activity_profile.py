"""Unit tests for real per-user My Activity and Build Room Breakdown metrics."""

from datetime import datetime, timedelta, timezone
import os
import sys
from types import ModuleType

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

from api.routes.auth import login as auth_login  # noqa: F401
from api.routes.community import community as community_routes
from database.pg_models import (
    BusinessAnalysis,
    ChannelMember,
    CommunityActivity,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionBookmark,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    EventRegistration,
    SavedItem,
    User,
    UserNotification,
    UserSettings,
)


def _run_async(coro):
    """Execute pure-Python coroutine endpoints without opening OS self-pipe sockets.
    A handler that is a plain `def` (FastAPI runs those in its threadpool)
    already returned its answer, so that is handed back as is."""
    # 1. Plain-def handlers: the value is the answer.
    if not hasattr(coro, "send"):
        return coro
    # 2. Async handlers: step them once.
    try:
        step = coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError(f"Unexpected Future suspension in unit test: {step!r}")


def _make_memory_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        User.__table__,
        UserSettings.__table__,
        UserNotification.__table__,
        BusinessAnalysis.__table__,
        CommunityChannel.__table__,
        ChannelMember.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        DiscussionLike.__table__,
        DiscussionBookmark.__table__,
        DiscussionPollVote.__table__,
        EventRegistration.__table__,
        CommunityActivity.__table__,
        SavedItem.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user(
    db,
    email: str,
    name: str,
    username: str,
    total_chops: int = 0,
    is_active: bool = True,
    is_bot: bool = False,
    login_streak: int = 0,
    share_reflections: bool = True,
) -> User:
    user = User(
        name=name,
        email=email,
        username=username,
        password="hashed-password",
        confirm_password="hashed-password",
        subscription_status="active",
        total_chops=total_chops,
        is_active=is_active,
        is_bot=is_bot,
        login_streak=login_streak,
        share_reflections=share_reflections,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _seed_channel(db, slug: str = "general") -> CommunityChannel:
    ch = CommunityChannel(name="General", slug=slug, category="General", is_public=True)
    db.add(ch)
    db.commit()
    db.refresh(ch)
    return ch


def test_profile_computes_real_personal_metrics_without_hardcoded_values():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        channel = _seed_channel(db)
        user_a = _seed_user(db, "a@example.com", "Alice Builder", "alice", total_chops=120, login_streak=0)
        user_b = _seed_user(db, "b@example.com", "Bob Leader", "bob", total_chops=300, login_streak=0)
        inactive_high = _seed_user(db, "inactive@example.com", "Ghost", "ghost", total_chops=999, is_active=False)
        bot_high = _seed_user(db, "voo@lavoo.io", "Voo", "voo", total_chops=9999, is_bot=True)
        assert inactive_high.id and bot_high.id

        now = datetime.now(timezone.utc)
        yesterday = now - timedelta(days=1)

        # User A creates 1 discussion post (receives 45 Chops) and 1 Build Room reflection
        post_a = CommunityDiscussion(
            channel_id=channel.id,
            user_id=user_a.id,
            title="Pricing experiment",
            content="Tested 3-day trial conversion.",
            post_type="discussion",
            chops_gifted=45,
            created_at=now,
        )
        refl_a = CommunityDiscussion(
            channel_id=channel.id,
            user_id=user_a.id,
            title="Weekly reflection",
            content="Followed up with 8 leads.",
            post_type="reflection",
            chops_gifted=0,
            created_at=yesterday,
        )
        # User B creates 2 discussions (Chops gifted here must NOT leak into User A)
        post_b1 = CommunityDiscussion(
            channel_id=channel.id,
            user_id=user_b.id,
            title="Cold outreach thread",
            content="How do you warm up cold DMs?",
            post_type="discussion",
            chops_gifted=500,
            created_at=yesterday,
        )
        post_b2 = CommunityDiscussion(
            channel_id=channel.id,
            user_id=user_b.id,
            title="Landing page review",
            content="Share feedback on headline clarity.",
            post_type="discussion",
            chops_gifted=200,
            created_at=yesterday,
        )
        db.add_all([post_a, refl_a, post_b1, post_b2])
        db.commit()
        for row in (post_a, refl_a, post_b1, post_b2):
            db.refresh(row)

        # Mission reflections for User A: 1 valid (mirrored key deduped) + 1 placeholder ("test" ignored)
        analysis = BusinessAnalysis(
            user_id=user_a.id,
            business_goal="Grow B2B SaaS demos",
            execution_roadmap=[{"phase": 1, "title": "Outreach", "tasks": [{"id": "t1", "text": "Talk to 5 buyers"}]}],
            user_progress={
                "reflections": {
                    "1_action_1": "Talked to 5 buyers and booked 2 demos.",
                    "1": "Talked to 5 buyers and booked 2 demos.",
                    "2": "test",
                },
                "completion_dates": {"1_action_1": now.isoformat()},
                "roadmap_comments": {
                    "t1": [{"id": "c1", "text": "Talked to 5 buyers and booked 2 demos.", "createdAt": now.isoformat()}]
                },
            },
            created_at=yesterday,
            updated_at=now,
        )
        db.add(analysis)

        # User A replies twice to post_b1 and once to post_b2 -> replies=3, posts_replied_to=2
        db.add_all([
            DiscussionReply(discussion_id=post_b1.id, user_id=user_a.id, content="Reply one", created_at=now),
            DiscussionReply(discussion_id=post_b1.id, user_id=user_a.id, content="Follow up reply", created_at=now),
            DiscussionReply(discussion_id=post_b2.id, user_id=user_a.id, content="Tighten subheadline", created_at=yesterday),
            # Other user's reply must not count for User A
            DiscussionReply(discussion_id=post_a.id, user_id=user_b.id, content="Nice post", created_at=now),
        ])

        # User A cooks 2 posts, votes in 1 poll, spices 1 post, gifts chops once
        db.add_all([
            DiscussionLike(user_id=user_a.id, discussion_id=post_b1.id, created_at=now),
            DiscussionLike(user_id=user_a.id, discussion_id=post_b2.id, created_at=now),
            DiscussionPollVote(user_id=user_a.id, discussion_id=post_b1.id, option_index=0, created_at=now),
            CommunityActivity(user_id=user_a.id, action_type="spiced", target_id=post_b1.id, target_type="discussion", target_name=post_b1.title),
            CommunityActivity(user_id=user_a.id, action_type="gifted_chops", target_id=post_b2.id, target_type="discussion", target_name=post_b2.title),
        ])
        db.commit()

        res = _run_async(community_routes.get_my_community_profile(current_user=user_a, db=db))
        data = res["data"]

        assert res["success"] is True
        assert data["posts_shared"] == 1
        assert data["reflections_shared"] == 2
        assert data["posts_replied_to"] == 2
        assert data["replies"] == 3
        assert data["chops_received"] == 45
        assert data["posts_cooked"] == 2
        # 1 discussion + 1 community reflection + 1 mission reflection + 3 replies + 2 cooks + 1 poll + 1 spice + 1 chops gift = 11
        assert data["build_room_engagement"] == 11
        # Active yesterday + today = 2 consecutive days (not hardcoded 7)
        assert data["streak"] == 2
        # Only active non-bot user_b ranks ahead
        assert data["rank"] == 2
        assert len(data["badges"]) == 4
    finally:
        db.close()


def test_brand_new_user_profile_returns_zeroes_and_empty_badges():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        fresh = _seed_user(db, "fresh@example.com", "Fresh User", "fresh", total_chops=0, login_streak=0)
        res = _run_async(community_routes.get_my_community_profile(current_user=fresh, db=db))
        data = res["data"]

        assert data["posts_shared"] == 0
        assert data["reflections_shared"] == 0
        assert data["posts_replied_to"] == 0
        assert data["chops_received"] == 0
        assert data["build_room_engagement"] == 0
        assert data["streak"] == 0
        assert data["badges"] == []
    finally:
        db.close()


def test_get_my_activity_includes_mission_reflections_and_respects_opt_out():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        user_in = _seed_user(db, "in@example.com", "Opt In", "optin", share_reflections=True)
        user_out = _seed_user(db, "out@example.com", "Opt Out", "optout", share_reflections=False)
        now = datetime.now(timezone.utc)

        db.add_all([
            BusinessAnalysis(
                user_id=user_in.id,
                business_goal="Launch MVP",
                execution_roadmap=[{"phase": 1, "tasks": [{"id": "task_1", "text": "Ship waitlist landing page"}]}],
                user_progress={
                    "reflections": {"1_action_1": "Shipped the waitlist page and collected 14 signups."},
                    "completion_dates": {"1_action_1": now.isoformat()},
                    "roadmap_comments": {
                        "task_1": [{"id": "rc1", "text": "Shipped the waitlist page and collected 14 signups."}]
                    },
                },
                created_at=now,
                updated_at=now,
            ),
            BusinessAnalysis(
                user_id=user_out.id,
                business_goal="Private test",
                execution_roadmap=[],
                user_progress={"reflections": {"1_action_1": "Private reflection that should stay hidden."}},
                created_at=now,
                updated_at=now,
            ),
        ])
        db.commit()

        in_events = _run_async(
            community_routes.get_my_activity(limit=12, type_filter="reflection", current_user=user_in, db=db)
        )["data"]
        assert len(in_events) == 1
        assert in_events[0]["type"] == "reflection"
        assert in_events[0]["target_type"] == "mission_reflection"
        assert in_events[0]["points"] == 20

        out_profile = _run_async(community_routes.get_my_community_profile(current_user=user_out, db=db))["data"]
        out_events = _run_async(
            community_routes.get_my_activity(limit=12, type_filter="reflection", current_user=user_out, db=db)
        )["data"]
        assert out_profile["reflections_shared"] == 0
        assert out_events == []
    finally:
        db.close()


def test_gift_chops_to_reply_logs_activity_and_updates_engagement(monkeypatch):
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        monkeypatch.setattr(community_routes, "_notify_community", lambda *a, **kw: None)
        ch = _seed_channel(db)
        giver = _seed_user(db, "giver@example.com", "Giver", "giver", total_chops=100)
        receiver = _seed_user(db, "recv@example.com", "Receiver", "recv", total_chops=10)

        disc = CommunityDiscussion(
            channel_id=ch.id,
            user_id=giver.id,
            title="Feedback request",
            content="What do you think?",
            post_type="discussion",
        )
        db.add(disc)
        db.commit()
        db.refresh(disc)

        reply = DiscussionReply(discussion_id=disc.id, user_id=receiver.id, content="Try narrowing ICP.")
        db.add(reply)
        db.commit()
        db.refresh(reply)

        before = _run_async(community_routes.get_my_community_profile(current_user=giver, db=db))["data"]
        _run_async(
            community_routes.gift_chops_to_reply(
                discussion_id=disc.id,
                reply_id=reply.id,
                body=community_routes.GiftChopsRequest(amount=15),
                current_user=giver,
                db=db,
            )
        )
        after = _run_async(community_routes.get_my_community_profile(current_user=giver, db=db))["data"]

        assert after["total_chops"] == 85
        assert after["build_room_engagement"] == before["build_room_engagement"] + 1
    finally:
        db.close()
