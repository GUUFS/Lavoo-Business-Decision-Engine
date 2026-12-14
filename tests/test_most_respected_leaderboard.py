"""Unit tests for Build Room 'Most Respected' engagement leaderboard."""

from datetime import datetime, timedelta, timezone
import os
import sys
from types import ModuleType

import pytest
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
from api.services.buildroom_respect import RESPECT_WEIGHTS, compute_most_respected
from database.pg_models import (
    CommunityChannel,
    CommunityDiscussion,
    DiscussionBookmark,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    SavedItem,
    User,
)


def _run_async(coro):
    """Execute coroutine endpoints or pass through plain-def return values."""
    if not hasattr(coro, "send"):
        return coro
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
        CommunityChannel.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        DiscussionLike.__table__,
        DiscussionBookmark.__table__,
        DiscussionPollVote.__table__,
        SavedItem.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user(
    db,
    email: str,
    name: str,
    username: str,
    *,
    total_chops: int = 0,
    is_active: bool = True,
    is_bot: bool = False,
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


def _seed_post(
    db,
    author: User,
    channel: CommunityChannel,
    *,
    title: str = "Post",
    post_type: str = "discussion",
    visibility: str = "public",
    quoted_discussion_id: int | None = None,
    created_at: datetime | None = None,
) -> CommunityDiscussion:
    post = CommunityDiscussion(
        channel_id=channel.id,
        user_id=author.id,
        title=title,
        content="Body",
        post_type=post_type,
        visibility=visibility,
        quoted_discussion_id=quoted_discussion_id,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db.add(post)
    db.commit()
    db.refresh(post)
    return post


def test_chops_alone_do_not_win_most_respected_and_weights_apply():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        channel = _seed_channel(db)
        whale = _seed_user(db, "whale@example.com", "Chops Whale", "whale", total_chops=10000)
        alice = _seed_user(db, "alice@example.com", "Alice Builder", "alice", total_chops=50)
        bob = _seed_user(db, "bob@example.com", "Bob Peer", "bob", total_chops=80)
        carol = _seed_user(db, "carol@example.com", "Carol Peer", "carol", total_chops=90)

        alice_post = _seed_post(db, alice, channel, title="Launch lesson")
        alice_poll = _seed_post(db, alice, channel, title="Pricing poll", post_type="poll")
        bob_post = _seed_post(db, bob, channel, title="Bob's update")

        # Engagement on Alice's posts:
        # - 1 spice from Bob (3.0)
        _seed_post(db, bob, channel, title="Re: Launch lesson", post_type="spiced", quoted_discussion_id=alice_post.id)
        # - 1 reply from Bob + 1 reply from Carol on alice_post (2 * 2.0 = 4.0)
        db.add(DiscussionReply(discussion_id=alice_post.id, user_id=bob.id, content="Great post"))
        db.add(DiscussionReply(discussion_id=alice_post.id, user_id=carol.id, content="Agreed"))
        # - 1 bookmark from Carol (2.0) — also saved in SavedItem; must deduplicate!
        db.add(DiscussionBookmark(discussion_id=alice_post.id, user_id=carol.id))
        db.add(SavedItem(item_id=alice_post.id, item_type="discussion", user_id=carol.id))
        # - 1 legacy SavedItem bookmark from Bob without DiscussionBookmark row (2.0)
        db.add(SavedItem(item_id=alice_post.id, item_type="post", user_id=bob.id))
        # - 2 cooked likes (2 * 1.0 = 2.0)
        db.add(DiscussionLike(discussion_id=alice_post.id, user_id=bob.id))
        db.add(DiscussionLike(discussion_id=alice_post.id, user_id=carol.id))
        # - 2 poll votes (2 * 0.5 = 1.0)
        db.add(DiscussionPollVote(discussion_id=alice_poll.id, user_id=bob.id, option_index=0))
        db.add(DiscussionPollVote(discussion_id=alice_poll.id, user_id=carol.id, option_index=1))

        # Engagement on Bob's post: 1 cooked from Carol (1.0)
        db.add(DiscussionLike(discussion_id=bob_post.id, user_id=carol.id))
        # Whale only receives a save on a non-discussion item_type (ignored)
        db.add(SavedItem(item_id=alice_post.id, item_type="resource", user_id=whale.id))
        db.commit()

        ranked = compute_most_respected(db, limit=10, window="all_time")
        assert [row["user_id"] for row in ranked] == [alice.id, bob.id]
        assert whale.id not in [row["user_id"] for row in ranked]

        top = ranked[0]
        expected_score = (
            RESPECT_WEIGHTS["spiced"] * 1
            + RESPECT_WEIGHTS["replies"] * 2
            + RESPECT_WEIGHTS["bookmarks"] * 2
            + RESPECT_WEIGHTS["cooked"] * 2
            + RESPECT_WEIGHTS["poll_votes"] * 2
        )
        assert expected_score == 14
        assert top["engagement_score"] == 14
        assert top["breakdown"] == {
            "spiced": 1,
            "replies": 2,
            "bookmarks": 2,
            "cooked": 2,
            "poll_votes": 2,
        }
        assert top["unique_engaged_peers"] == 2
        assert top["post_count"] == 2

        # Global Chops leaderboard remains unchanged and still puts Whale #1
        global_lb = _run_async(community_routes.get_leaderboard(limit=10, current_user=None, db=db))
        assert global_lb["data"][0]["user_id"] == whale.id
    finally:
        db.close()


def test_excludes_self_engagement_bots_private_posts_and_reply_spam():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        channel = _seed_channel(db)
        alice = _seed_user(db, "alice@example.com", "Alice", "alice")
        spammer = _seed_user(db, "bob@example.com", "Bob", "bob")
        voo = _seed_user(db, "voo@lavoo.io", "Voo", "voo", is_bot=True)
        inactive = _seed_user(db, "ghost@example.com", "Ghost", "ghost", is_active=False)

        pub_1 = _seed_post(db, alice, channel, title="Public 1")
        pub_2 = _seed_post(db, alice, channel, title="Public 2")
        private_post = _seed_post(db, alice, channel, title="Private DM", visibility="tagged_only")
        voo_post = _seed_post(db, voo, channel, title="Voo Announcement")

        # Self-engagement on Alice's own posts (must all be ignored)
        db.add(DiscussionLike(discussion_id=pub_1.id, user_id=alice.id))
        db.add(DiscussionReply(discussion_id=pub_1.id, user_id=alice.id, content="Self bump"))
        db.add(DiscussionBookmark(discussion_id=pub_1.id, user_id=alice.id))
        db.add(DiscussionPollVote(discussion_id=pub_1.id, user_id=alice.id, option_index=0))
        _seed_post(db, alice, channel, title="Self spice", post_type="spiced", quoted_discussion_id=pub_1.id)

        # Voo & inactive engagement on Alice's posts (must be ignored)
        db.add(DiscussionReply(discussion_id=pub_1.id, user_id=voo.id, content="Voo Angle"))
        db.add(DiscussionLike(discussion_id=pub_1.id, user_id=voo.id))
        db.add(DiscussionLike(discussion_id=pub_1.id, user_id=inactive.id))

        # Engagement on private tagged_only post (must be ignored)
        db.add(DiscussionLike(discussion_id=private_post.id, user_id=spammer.id))
        db.add(DiscussionReply(discussion_id=private_post.id, user_id=spammer.id, content="Private reply"))

        # Engagement on Voo's post (Voo must not appear on Most Respected)
        db.add(DiscussionLike(discussion_id=voo_post.id, user_id=alice.id))

        # Reply spam: Bob replies 4 times on pub_1 (counts once = 2.0) and once on pub_2 (counts once = 2.0)
        for idx in range(4):
            db.add(DiscussionReply(discussion_id=pub_1.id, user_id=spammer.id, content=f"Reply {idx}"))
        db.add(DiscussionReply(discussion_id=pub_2.id, user_id=spammer.id, content="Nice follow-up"))
        db.commit()

        ranked = compute_most_respected(db, limit=10, window="all_time")
        assert len(ranked) == 1
        assert ranked[0]["user_id"] == alice.id
        assert ranked[0]["breakdown"]["replies"] == 2
        assert ranked[0]["breakdown"]["cooked"] == 0
        assert ranked[0]["breakdown"]["spiced"] == 0
        assert ranked[0]["breakdown"]["bookmarks"] == 0
        assert ranked[0]["breakdown"]["poll_votes"] == 0
        assert ranked[0]["engagement_score"] == 4
        assert ranked[0]["unique_engaged_peers"] == 1
    finally:
        db.close()


def test_tie_breaking_uses_unique_engaged_peers_and_windows_filter_correctly():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        channel = _seed_channel(db)
        alice = _seed_user(db, "alice@example.com", "Alice", "alice")
        bob = _seed_user(db, "bob@example.com", "Bob", "bob")
        p1 = _seed_user(db, "p1@example.com", "Peer 1", "p1")
        p2 = _seed_user(db, "p2@example.com", "Peer 2", "p2")
        p3 = _seed_user(db, "p3@example.com", "Peer 3", "p3")

        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=45)

        alice_post = _seed_post(db, alice, channel, title="Alice post", created_at=old_ts)
        bob_post = _seed_post(db, bob, channel, title="Bob post", created_at=old_ts)

        # Alice: score 3.0 from ONE peer (1 reply + 1 like)
        db.add(DiscussionReply(discussion_id=alice_post.id, user_id=p1.id, content="Nice", created_at=now))
        db.add(DiscussionLike(discussion_id=alice_post.id, user_id=p1.id, created_at=now))

        # Bob: score 3.0 from THREE distinct peers (2 cooked + 2 poll votes = 2*1 + 2*0.5 = 3.0)
        # Note: p1 cooked in the past (45 days ago); p2, p3 interacted recently
        db.add(DiscussionLike(discussion_id=bob_post.id, user_id=p1.id, created_at=old_ts))
        db.add(DiscussionLike(discussion_id=bob_post.id, user_id=p2.id, created_at=now))
        db.add(DiscussionPollVote(discussion_id=bob_post.id, user_id=p1.id, option_index=0, created_at=now))
        db.add(DiscussionPollVote(discussion_id=bob_post.id, user_id=p3.id, option_index=0, created_at=now))
        db.commit()

        # On all_time: both have score 3, Bob wins via 3 unique_engaged_peers > Alice's 1
        all_time = compute_most_respected(db, limit=10, window="all_time")
        assert [r["user_id"] for r in all_time] == [bob.id, alice.id]
        assert all_time[0]["engagement_score"] == 3
        assert all_time[0]["unique_engaged_peers"] == 3

        # On 30d window: Bob's 45-day-old like drops out (score becomes 2), so Alice (score 3) ranks #1
        win_30d = compute_most_respected(db, limit=10, window="30d")
        assert [r["user_id"] for r in win_30d] == [alice.id, bob.id]
        assert win_30d[0]["engagement_score"] == 3
        assert win_30d[1]["engagement_score"] == 2

        with pytest.raises(ValueError):
            compute_most_respected(db, limit=10, window="invalid")
    finally:
        db.close()


def test_most_respected_endpoint_payload_and_cache_invalidation(monkeypatch):
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    deleted_patterns = []

    async def _fake_get_cached(_key):
        return None

    async def _fake_set_cached(_key, _value, ttl_seconds=60):
        return True

    async def _fake_delete_cached(pattern):
        deleted_patterns.append(pattern)

    monkeypatch.setattr(community_routes, "get_cached", _fake_get_cached)
    monkeypatch.setattr(community_routes, "set_cached", _fake_set_cached)
    monkeypatch.setattr(community_routes, "delete_cached", _fake_delete_cached)

    try:
        channel = _seed_channel(db)
        alice = _seed_user(db, "alice@example.com", "Alice", "alice")
        bob = _seed_user(db, "bob@example.com", "Bob", "bob")
        poll = _seed_post(db, alice, channel, title="Poll?", post_type="poll")
        poll.poll_data = {"options": ["A", "B"]}
        db.commit()

        # Bob votes on Alice's poll -> invalidates most_respected cache and gives Alice 0.5 score
        _run_async(
            community_routes.vote_poll(
                discussion_id=poll.id,
                body=community_routes.VotePollRequest(option_index=0),
                current_user=bob,
                db=db,
            )
        )
        assert "community:most_respected:*" in deleted_patterns

        res = _run_async(
            community_routes.get_most_respected_members(limit=4, window="all_time", current_user=None, db=db)
        )
        assert res["success"] is True
        assert res["window"] == "all_time"
        assert len(res["data"]) == 1
        assert res["data"][0]["user_id"] == alice.id
        assert res["data"][0]["engagement_score"] == 0.5
        assert res["data"][0]["breakdown"]["poll_votes"] == 1
    finally:
        db.close()
