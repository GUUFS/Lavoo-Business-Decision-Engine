"""Unit tests for canonical Build Room topic counts and server-side topic filtering."""

from datetime import datetime, timedelta, timezone
import os
import sys
from types import ModuleType
from types import SimpleNamespace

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

from api import cache as api_cache
from api.routes.auth import login as auth_login  # noqa: F401
from api.routes.community import community as community_routes
from database.pg_models import (
    BusinessAnalysis,
    ChannelMember,
    CommunityActivity,
    CommunityChannel,
    CommunityDiscussion,
    CommunityEvent,
    DiscussionBookmark,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    EventRegistration,
    FounderInsightCard,
    SavedItem,
    User,
    UserNotification,
    UserSettings,
    VooAngleLog,
    VooCallLog,
    VooFollowupLog,
)


def _run_async(coro):
    """Drive pure-Python coroutine endpoints cleanly without OS self-pipe sockets."""
    try:
        step = coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError(f"Unexpected Future suspension in unit test: {step!r}")


def _reset_caches():
    api_cache._memory_cache.clear()
    community_routes._MISSION_REFLECTIONS_CACHE["data"] = []
    community_routes._MISSION_REFLECTIONS_CACHE["expires_at"] = 0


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
        CommunityEvent.__table__,
        EventRegistration.__table__,
        FounderInsightCard.__table__,
        CommunityActivity.__table__,
        SavedItem.__table__,
        VooAngleLog.__table__,
        VooFollowupLog.__table__,
        VooCallLog.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user(db, email: str, name: str, username: str) -> User:
    u = User(
        name=name,
        email=email,
        username=username,
        password="hashed-password",
        confirm_password="hashed-password",
        subscription_status="active",
        is_active=True,
        total_chops=100,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _seed_channel(db, slug: str = "general") -> CommunityChannel:
    ch = CommunityChannel(name="General", slug=slug, category="General", is_public=True)
    db.add(ch)
    db.commit()
    db.refresh(ch)
    return ch


def _fake_request():
    return SimpleNamespace(headers={}, query_params={}, client=None)


def test_topic_counts_include_all_categories_polls_and_quick_questions():
    _reset_caches()
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        ch = _seed_channel(db)
        author = _seed_user(db, "author@example.com", "Ada Builder", "ada")
        viewer = _seed_user(db, "viewer@example.com", "Viewer User", "viewer")

        now = datetime.now(timezone.utc)
        # Seed discussions across every canonical category + quick-compose question + private post
        posts = [
            ("What worked: cold outreach", "Sent 30 tailored Looms.", "what-worked", None, "public", 1),
            ("Best CRM tool for solo founders?", "Recommending Attio.", "tool-recommendations", None, "public", 2),
            ("Looking for technical co-founder", "Building B2B SaaS.", "collaboration-offers", None, "public", 3),
            ("How do I price B2B pilots?", "Need advice.", "questions", None, "public", 4),
            ("Your thought on Lavoo?", "What do you think of Lavoo?", "general", None, "public", 5),
            ("Closed first $1k MRR!", "Milestone reached.", "shared-wins", None, "public", 6),
            ("Playbook PDF template", "Free Notion link inside.", "resources", None, "public", 7),
            ("Founder weekly reflection", "Lesson learned.", "reflection", None, "public", 8),
            ("Which pricing model works best?", "Vote below", "poll", {"options": ["Monthly", "Annual"]}, "public", 9),
            ("General founder check-in", "Good morning builders!", "general", None, "public", 10),
            ("Secret tagged post", "Private update", "shared-wins", None, "tagged_only", 11),
        ]
        for title, content, p_type, poll_data, vis, mins in posts:
            db.add(CommunityDiscussion(
                channel_id=ch.id,
                user_id=author.id,
                title=title,
                content=content,
                post_type=p_type,
                poll_data=poll_data,
                visibility=vis,
                created_at=now - timedelta(minutes=mins),
            ))

        # FounderInsightCard rows must NOT inflate Build Room topic counts
        db.add(FounderInsightCard(
            highlight_stat="78%",
            insight_text="Founders who reflect daily grow faster.",
            source="Build Room metric",
            category="global",
            is_active=True,
        ))
        # Mission reflection adds 1 reflection
        db.add(BusinessAnalysis(
            user_id=author.id,
            business_goal="Launch MVP",
            execution_roadmap=[{"phase": 1, "tasks": [{"id": "t1", "text": "Talk to users"}]}],
            user_progress={"reflections": {"1_action_1": "Spoke with 4 prospective customers."}},
            created_at=now,
            updated_at=now,
        ))
        db.commit()

        public_counts = _run_async(community_routes.get_community_topic_counts(current_user=viewer, db=db))["data"]
        assert public_counts["what-worked"] == 1
        assert public_counts["tool-recommendations"] == 1
        assert public_counts["collaboration-offers"] == 1
        # Explicit question ("How do I price...") + quick-compose question ("Your thought on Lavoo?") = 2
        # Poll with "?" must stay in polls, NOT questions
        assert public_counts["questions"] == 2
        assert public_counts["polls"] == 1
        assert public_counts["shared-wins"] == 1  # tagged_only post excluded for non-tagged viewer
        assert public_counts["resources"] == 1
        assert public_counts["reflections"] == 2  # 1 CommunityDiscussion reflection + 1 mission reflection
        assert public_counts["general"] == 1
        assert public_counts["all"] == 11

        owner_counts = _run_async(community_routes.get_community_topic_counts(current_user=author, db=db))["data"]
        assert owner_counts["shared-wins"] == 2
        assert owner_counts["all"] == 12
    finally:
        _reset_caches()
        db.close()


def test_get_discussions_filters_by_topic_beyond_first_30_posts():
    _reset_caches()
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        ch = _seed_channel(db)
        author = _seed_user(db, "old@example.com", "Old Poster", "oldposter")
        now = datetime.now(timezone.utc)

        # Older topic posts placed BEFORE 35 newer general posts (so ?limit=30 without topic filter would miss them)
        older_time = now - timedelta(days=10)
        db.add_all([
            CommunityDiscussion(
                channel_id=ch.id,
                user_id=author.id,
                title="Older What Worked Play",
                content="Cold email formula that booked 8 calls.",
                post_type="what-worked",
                created_at=older_time,
            ),
            CommunityDiscussion(
                channel_id=ch.id,
                user_id=author.id,
                title="When does blackfriday sales begin globally?",
                content="Planning seasonal campaign",
                post_type="general",
                created_at=older_time + timedelta(minutes=1),
            ),
            CommunityDiscussion(
                channel_id=ch.id,
                user_id=author.id,
                title="Should we launch a freemium plan?",
                content="Vote!",
                post_type="poll",
                poll_data={"options": ["Yes", "No"]},
                created_at=older_time + timedelta(minutes=2),
            ),
        ])
        for i in range(35):
            db.add(CommunityDiscussion(
                channel_id=ch.id,
                user_id=author.id,
                title=f"Daily update #{i}",
                content="Shipping incremental improvements today.",
                post_type="general",
                created_at=now - timedelta(minutes=i),
            ))
        db.commit()

        ww_res = _run_async(community_routes.get_discussions(
            request=_fake_request(),
            country="US",
            channel_id=None,
            topic="what-worked",
            limit=30,
            offset=0,
            current_user=author,
            db=db,
        ))
        assert len(ww_res["data"]) == 1
        assert ww_res["data"][0]["title"] == "Older What Worked Play"
        assert ww_res["data"][0]["topic"] == "what-worked"

        q_res = _run_async(community_routes.get_discussions(
            request=_fake_request(),
            country="US",
            channel_id=None,
            topic="questions",
            limit=30,
            offset=0,
            current_user=author,
            db=db,
        ))
        assert len(q_res["data"]) == 1
        assert q_res["data"][0]["title"] == "When does blackfriday sales begin globally?"
        assert q_res["data"][0]["channel"] == "questions"
        assert q_res["data"][0]["topic"] == "questions"

        poll_res = _run_async(community_routes.get_discussions(
            request=_fake_request(),
            country="US",
            channel_id=None,
            topic="polls",
            limit=30,
            offset=0,
            current_user=author,
            db=db,
        ))
        assert len(poll_res["data"]) == 1
        assert poll_res["data"][0]["title"] == "Should we launch a freemium plan?"
        assert poll_res["data"][0]["channel"] == "polls"
        assert poll_res["data"][0]["topic"] == "polls"
    finally:
        _reset_caches()
        db.close()


def test_get_discussions_returns_voo_preview_staff_flag_and_search_saved_filters():
    _reset_caches()
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        from database.pg_models import DiscussionReply, SavedItem, VooAngleLog, VooFollowupLog

        ch = _seed_channel(db)
        staff_user = _seed_user(db, "staff@example.com", "Ada Founder", "ada")
        staff_user.is_staff = True
        member = _seed_user(db, "member@example.com", "Tunde Maker", "tunde")
        bot = _seed_user(db, "voo@lavoo.io", "Voo's Angle", "voo")
        bot.is_bot = True
        db.commit()

        now = datetime.now(timezone.utc)
        q_post = CommunityDiscussion(
            channel_id=ch.id,
            user_id=staff_user.id,
            title="Should I raise agency retainer prices this quarter?",
            content="Clients keep saying yes too quickly during discovery calls.",
            post_type="questions",
            voo_status="completed",
            created_at=now - timedelta(minutes=2),
        )
        other_post = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="Shipped onboarding checklist v2",
            content="Reduced drop-off on step 3.",
            post_type="shared-wins",
            created_at=now - timedelta(minutes=1),
        )
        db.add_all([q_post, other_post])
        db.commit()
        db.refresh(q_post)
        db.refresh(other_post)

        voo_reply = DiscussionReply(
            discussion_id=q_post.id,
            user_id=bot.id,
            content="@ada If everyone accepts on the first call, your price is filtering nobody.\n\nQuote double on the next three qualified leads.\n\nTHE VOO TEST: Quote 2x to your next three prospects before touching the landing page.",
            created_at=now - timedelta(minutes=1),
        )
        db.add(voo_reply)
        db.commit()
        db.refresh(voo_reply)
        q_post.voo_reply_id = voo_reply.id
        db.add(VooAngleLog(
            post_id=q_post.id,
            opening="If everyone accepts on the first call",
            test="Quote 2x to your next three prospects before touching the landing page.",
            angle_type="reframe",
        ))
        followup_rep = DiscussionReply(
            discussion_id=q_post.id,
            user_id=bot.id,
            parent_reply_id=voo_reply.id,
            content="@ada Start with new inbound prospects.",
            created_at=now - timedelta(seconds=30),
        )
        db.add(followup_rep)
        db.add(VooFollowupLog(
            post_id=q_post.id,
            reply_type="clarifying",
            reply="Start with new inbound prospects.",
        ))
        db.add(SavedItem(user_id=member.id, item_id=other_post.id, item_type="discussion"))
        db.commit()

        feed = _run_async(community_routes.get_discussions(
            request=_fake_request(),
            country="US",
            channel_id=None,
            topic=None,
            limit=20,
            offset=0,
            current_user=member,
            db=db,
        ))
        by_id = {row["id"]: row for row in feed["data"]}
        assert q_post.id in by_id
        qp = by_id[q_post.id]
        assert qp["author"]["is_staff"] is True
        assert qp["voo_preview"] is not None
        assert qp["voo_preview"]["reply_id"] == voo_reply.id
        assert not qp["voo_preview"]["first_line"].startswith("@ada")
        assert len(qp["voo_preview"]["first_line"]) <= 88
        assert "Quote 2x to your next three prospects" in (qp["voo_preview"]["test_line"] or "")
        assert qp["voo_preview"]["angle_type"] == "reframe"
        assert qp["voo_preview"]["followup_count"] == 1

        search_res = _run_async(community_routes.get_discussions(
            request=_fake_request(),
            country="US",
            channel_id=None,
            topic=None,
            limit=20,
            offset=0,
            current_user=member,
            db=db,
            q="retainer",
        ))
        assert [row["id"] for row in search_res["data"]] == [q_post.id]

        saved_res = _run_async(community_routes.get_discussions(
            request=_fake_request(),
            country="US",
            channel_id=None,
            topic=None,
            limit=20,
            offset=0,
            current_user=member,
            db=db,
            saved_only=True,
        ))
        assert [row["id"] for row in saved_res["data"]] == [other_post.id]
    finally:
        _reset_caches()
        db.close()


def test_create_discussion_upgrades_quick_compose_questions_and_normalizes_poll_alias(monkeypatch):
    _reset_caches()
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        monkeypatch.setattr(community_routes, "_notify_community", lambda *a, **kw: None)
        ch = _seed_channel(db)
        user = _seed_user(db, "creator@example.com", "Creator", "creator")
        bot = _seed_user(db, "voo@lavoo.io", "Voo", "voo")
        bot.is_bot = True
        db.commit()

        q_res = _run_async(community_routes.create_discussion(
            body=community_routes.CreateDiscussionRequest(
                title="How do I get my first 10 customers?",
                content="Looking for practical acquisition tips.",
                channel_id=ch.id,
                type="general",
            ),
            background_tasks=BackgroundTasks(),
            current_user=user,
            db=db,
        ))
        assert q_res["data"]["type"] == "questions"
        assert q_res["data"]["channel"] == "questions"
        assert q_res["data"]["topic"] == "questions"

        poll_res = _run_async(community_routes.create_discussion(
            body=community_routes.CreateDiscussionRequest(
                title="Which growth channel works best?",
                content="Share your pick",
                channel_id=ch.id,
                type="polls",
                poll_options=["SEO", "Cold Outreach"],
                poll_duration="24h",
            ),
            background_tasks=BackgroundTasks(),
            current_user=user,
            db=db,
        ))
        assert poll_res["data"]["type"] == "poll"
        assert poll_res["data"]["channel"] == "polls"
        assert poll_res["data"]["topic"] == "polls"
    finally:
        _reset_caches()
        db.close()
