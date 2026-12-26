import asyncio
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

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
from database.pg_models import (
    ChopsAward,
    CommunityActivity,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionBookmark,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    SavedItem,
    User,
    UserNotification,
    UserSettings,
)
from decision_engine.voo_checks import check_angle, check_followup


def _make_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in (
        User.__table__,
        CommunityChannel.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        DiscussionLike.__table__,
        DiscussionBookmark.__table__,
        DiscussionPollVote.__table__,
        CommunityActivity.__table__,
        SavedItem.__table__,
        UserNotification.__table__,
        UserSettings.__table__,
        ChopsAward.__table__,
    ):
        tbl.create(bind=engine, checkfirst=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return Session()


def test_five_cooked_awards_five_chops_once_and_ignores_self_cook():
    db = _make_memory_db()
    ch = CommunityChannel(name="General", slug="general")
    db.add(ch)
    db.flush()

    author = User(name="Author", email="author@test.com", username="author", password="x", confirm_password="x", total_chops=10)
    peers = [
        User(name=f"Peer {i}", email=f"p{i}@test.com", username=f"peer{i}", password="x", confirm_password="x", total_chops=0)
        for i in range(1, 7)
    ]
    db.add_all([author, *peers])
    db.flush()

    post = CommunityDiscussion(channel_id=ch.id, user_id=author.id, title="Real pricing test", content="Tested prices today")
    db.add(post)
    db.commit()

    # Author cooks own post first -> must not count toward 5 peer cooks
    res_self = asyncio.run(community_routes.like_discussion(post.id, current_user=author, db=db))
    assert res_self["cooked_chops_awarded"] == 0

    # First 4 peer cooks -> still 0 milestone Chops
    for p in peers[:4]:
        res = asyncio.run(community_routes.like_discussion(post.id, current_user=p, db=db))
        assert res["cooked_chops_awarded"] == 0
    db.refresh(author)
    assert author.total_chops == 10

    # 5th peer cook -> awards +5 Chops once
    res_5 = asyncio.run(community_routes.like_discussion(post.id, current_user=peers[4], db=db))
    assert res_5["cooked_chops_awarded"] == 5
    db.refresh(author)
    db.refresh(post)
    assert author.total_chops == 15
    assert post.cooked_milestone_awarded is True

    # 6th peer cook -> no additional Chops
    res_6 = asyncio.run(community_routes.like_discussion(post.id, current_user=peers[5], db=db))
    assert res_6["cooked_chops_awarded"] == 0
    db.refresh(author)
    assert author.total_chops == 15

    # Toggle unlike + recook must never re-award
    asyncio.run(community_routes.like_discussion(post.id, current_user=peers[4], db=db))
    res_re = asyncio.run(community_routes.like_discussion(post.id, current_user=peers[4], db=db))
    assert res_re["cooked_chops_awarded"] == 0
    db.refresh(author)
    assert author.total_chops == 15

    awards = db.query(ChopsAward).filter_by(user_id=author.id, reason="cooked_milestone").all()
    assert len(awards) == 1 and awards[0].amount == 5


def test_resolve_discussion_awards_zero_chops():
    db = _make_memory_db()
    ch = CommunityChannel(name="Questions", slug="questions")
    db.add(ch)
    db.flush()

    author = User(name="Asker", email="asker@test.com", username="asker", password="x", confirm_password="x", total_chops=50)
    helper = User(name="Helper", email="helper@test.com", username="helper", password="x", confirm_password="x", total_chops=25)
    db.add_all([author, helper])
    db.flush()

    post = CommunityDiscussion(channel_id=ch.id, user_id=author.id, title="How to price?", content="Need help pricing", post_type="questions")
    db.add(post)
    db.flush()

    reply = DiscussionReply(discussion_id=post.id, user_id=helper.id, content="Charge per unit.")
    db.add(reply)
    db.commit()

    body = community_routes.ResolveDiscussionRequest(decision_note="Will charge per unit.", chosen_reply_id=reply.id)
    res = asyncio.run(community_routes.resolve_discussion(post.id, body=body, current_user=author, db=db))

    db.refresh(post)
    db.refresh(author)
    db.refresh(helper)
    assert res["is_resolved"] is True
    assert res["chops_awarded"] == 0
    assert res["chosen_reply_chops_awarded"] == 0
    assert post.is_resolved is True
    assert author.total_chops == 50
    assert helper.total_chops == 25


def test_discussions_search_finds_members_without_posts_and_mod_can_delete_voo_reply():
    db = _make_memory_db()
    ch = CommunityChannel(name="General", slug="general")
    db.add(ch)
    db.flush()

    voo = community_routes.ensure_voo_bot_user(db)
    mod = User(name="Mod User", email="mod@test.com", username="moduser", password="x", confirm_password="x", is_admin=True, is_staff=True)
    lurker = User(name="Kingsley Silent", email="kingsley.s@test.com", username="kingsleysilent", password="x", confirm_password="x", total_chops=50)
    poster = User(name="Kingsley Active", email="kingsley.a@test.com", username="kingsleyactive", password="x", confirm_password="x", total_chops=120)
    db.add_all([mod, lurker, poster])
    db.flush()

    post = CommunityDiscussion(
        channel_id=ch.id,
        user_id=poster.id,
        title="Customer discovery log",
        content="Spoke to five shops today.",
        voo_status="completed",
    )
    db.add(post)
    db.flush()

    voo_rep = DiscussionReply(discussion_id=post.id, user_id=voo.id, content="Try asking which one paid this month.")
    db.add(voo_rep)
    db.flush()
    post.voo_reply_id = voo_rep.id
    post.reply_count = 1
    db.commit()

    # Fake minimal Request
    fake_req = SimpleNamespace(headers={}, client=None)
    resp = asyncio.run(
        community_routes.get_discussions(
            request=fake_req,
            channel_id=None,
            topic=None,
            country=None,
            limit=20,
            offset=0,
            current_user=mod,
            db=db,
            q="Kingsley",
            saved_only=False,
        )
    )
    members = resp.get("matching_members", [])
    usernames = {m["username"]: m for m in members}
    assert "kingsleysilent" in usernames
    assert usernames["kingsleysilent"]["post_count"] == 0
    assert usernames["kingsleysilent"]["latest_post_id"] is None
    assert "kingsleyactive" in usernames
    assert usernames["kingsleyactive"]["post_count"] == 1
    assert usernames["kingsleyactive"]["latest_post_id"] == post.id

    # Mod can delete stale Voo reply and reset voo_reply_id cleanly
    del_res = asyncio.run(community_routes.delete_reply(post.id, voo_rep.id, current_user=mod, db=db))
    assert del_res["success"] is True
    db.refresh(post)
    assert post.voo_reply_id is None
    assert post.voo_status == "skipped"
    assert post.reply_count == 0


def test_voo_completeness_checks_and_facts_consistency():
    incomplete = check_followup(
        {
            "respond": True,
            "reply_type": "how_to",
            "reasoning": "incomplete output",
            "care": False,
            "answer": "You earn Chops for activities, and the practical return is visibility and vocational gifted chops from someone who values your",
        },
        allow_lavoo_terms=True,
        is_explicit_voo_question=True,
    )
    assert not incomplete.ok
    assert any("ending punctuation" in p for p in incomplete.problems)

    complete = check_angle(
        {
            "respond": True,
            "question_type": "direct",
            "reasoning": "Direct question about earning money on Lavoo.",
            "angle_type": "constraint",
            "angle": "You earn Chops by taking part, and spend them gifting peers in The Build Room.\n\nIf you want real cash payouts on Lavoo, use Rewards (Earnings) to share your invite links when members upgrade to paid plans.",
            "test": "Open Rewards to view your invite rules and track paying referrals.",
        },
        allow_lavoo_terms=True,
        input_text="Can I make money on Lavoo?",
    )
    assert complete.ok, complete.summary_reason()

    facts_path = Path(community_routes.__file__).resolve().parent / "voo_lavoo_facts.txt"
    facts_text = facts_path.read_text(encoding="utf-8")
    assert "3 days of full Premium trial" in facts_text
    assert "5 cooked reactions" in facts_text
    assert "resolving questions" not in facts_text
    assert "Rewards (Earnings)" in facts_text
