"""
SEO tickets 2, the backend parts:
  - ticket 1: which Build Room posts Google may index (api/services/buildroom_seo.py),
    and the admin-only off-topic flag;
  - ticket 2: a double tap on Post makes one post, not two;
  - ticket 4: a Signal post's address follows its title until it is published.
"""
from tests.handler_call import run_handler
import asyncio
import itertools

import pytest
from fastapi import HTTPException

from api.routes.community.community import OffTopicRequest, get_indexable_posts, set_discussion_off_topic
from api.routes.signals.signals import update_signal
from api.services import buildroom_seo
from database.pg_models import CommunityChannel, CommunityDiscussion, DiscussionReply, Signal, SignalUpdate, User

_ids = itertools.count(1)
WORDS_160 = " ".join(["word"] * 160)


def make_user(db, **extra):
    """A member (or an admin, with is_admin=True)."""
    n = next(_ids)
    user = User(name=f"Builder {n}", email=f"seo2-{n}@test.local", password="x", confirm_password="x", **extra)
    db.add(user)
    db.flush()
    return user


def make_post(db, author, content="Short post", replies=(), **extra):
    """A Build Room post with the given replies' text."""
    channel = db.query(CommunityChannel).filter_by(slug="seo2-general").first()
    if not channel:
        channel = CommunityChannel(name="General", slug="seo2-general")
        db.add(channel)
        db.flush()
    post = CommunityDiscussion(channel_id=channel.id, user_id=author.id, title="How do I price my cakes?",
                               content=content, **extra)
    db.add(post)
    db.flush()
    for text in replies:
        db.add(DiscussionReply(discussion_id=post.id, user_id=author.id, content=text))
    db.flush()
    return post


# ── Ticket 1: the rule ──────────────────────────────────────────────────────

def test_words_ignore_tags_and_markdown():
    assert buildroom_seo.count_words("<p>Two <b>words</b></p>", "## *and* three more") == 5


def test_only_answered_long_on_topic_public_posts_are_indexable(db):
    author = make_user(db)
    # 1. Long and answered: indexable.
    good = make_post(db, author, content=WORDS_160, replies=["Try a price list."])
    # 2. Long but nobody answered: not indexable.
    unanswered = make_post(db, author, content=WORDS_160)
    # 3. Answered but short (a test post): not indexable.
    short = make_post(db, author, content="testing", replies=["ok"])
    # 4. Long and answered but off-topic, or private: not indexable.
    off = make_post(db, author, content=WORDS_160, replies=["Reply"], off_topic=True)
    private = make_post(db, author, content=WORDS_160, replies=["Reply"], visibility="tagged_only")
    found = {p["id"] for p in buildroom_seo.indexable_posts(db)}
    assert good.id in found
    assert not found & {unanswered.id, short.id, off.id, private.id}


def test_the_sitemap_list_has_only_indexable_posts(db, monkeypatch):
    # The endpoint the main app's sitemap reads (no cache in tests).
    async def no_cache(key):
        return None

    async def keep(*args, **kwargs):
        return None
    monkeypatch.setattr("api.routes.community.community.get_cached", no_cache)
    monkeypatch.setattr("api.routes.community.community.set_cached", keep)
    author = make_user(db)
    good = make_post(db, author, content=WORDS_160, replies=["Answer"])
    thin = make_post(db, author, content="Hello")
    ids = {p["id"] for p in asyncio.run(get_indexable_posts(db))["data"]}
    assert good.id in ids and thin.id not in ids


def test_only_admins_can_mark_a_post_off_topic(db, monkeypatch):
    async def no_op(*args, **kwargs):
        return None
    monkeypatch.setattr("api.routes.community.community.delete_cached", no_op)
    author = make_user(db)
    post = make_post(db, author, content=WORDS_160, replies=["Answer"])
    # 1. A member is refused.
    with pytest.raises(HTTPException) as refused:
        asyncio.run(set_discussion_off_topic(post.id, OffTopicRequest(off_topic=True), author, db))
    assert refused.value.status_code == 403
    # 2. An admin sets it, and the post leaves the indexable list.
    admin = make_user(db, is_admin=True)
    assert asyncio.run(set_discussion_off_topic(post.id, OffTopicRequest(off_topic=True), admin, db))["off_topic"] is True
    assert post.id not in {p["id"] for p in buildroom_seo.indexable_posts(db)}


# ── Ticket 4: a Signal post's address follows its title ────────────────────

def make_draft(db, slug, title):
    """A moderator's draft Signal post with the given slug and title."""
    author = make_user(db, role="moderator")
    post = Signal(author_id=author.id, title=title, slug=slug, content="Body", status="draft")
    db.add(post)
    db.commit()
    return author, post


def test_publishing_an_untitled_draft_takes_the_slug_from_the_title(db):
    author, post = make_draft(db, "untitled-draft-8", "7 Tools Every Solo Founder Should Have Right Now")
    run_handler(update_signal(post.id, SignalUpdate(status="published"), author, db))
    db.refresh(post)
    assert post.slug == "7-tools-every-solo-founder-should-have-right-now"


def test_a_new_title_replaces_a_numbered_slug_made_from_the_old_title(db):
    author, post = make_draft(db, "how-to-identify-business-problems-1", "How to identify business problems")
    run_handler(update_signal(post.id, SignalUpdate(title="How to Make Hard Decisions"), author, db))
    db.refresh(post)
    assert post.slug == "how-to-make-hard-decisions"


def test_a_slug_the_author_typed_is_kept(db):
    author, post = make_draft(db, "the-board-that-said-never", "The Board That Said Never: What Nvidia's U-Turn Teaches")
    run_handler(update_signal(post.id, SignalUpdate(status="published"), author, db))
    db.refresh(post)
    assert post.slug == "the-board-that-said-never"


# ── Ticket 2: a double tap on Post makes one post ──────────────────────────

def test_a_double_tap_on_post_makes_one_post(db, monkeypatch):
    from fastapi import BackgroundTasks
    from api.routes.community import community

    async def no_op(*args, **kwargs):
        return None
    monkeypatch.setattr(community, "delete_cached", no_op)
    author = make_user(db)
    channel = CommunityChannel(name="General", slug="seo2-double")
    db.add(channel)
    db.flush()
    body = community.CreateDiscussionRequest(title="Lagos or Abuja", content="Where should I open first?",
                                             channel_id=channel.id)
    # 1. The same post sent twice in a row.
    first = asyncio.run(community.create_discussion(body, BackgroundTasks(), author, db))
    second = asyncio.run(community.create_discussion(body, BackgroundTasks(), author, db))
    # 2. One post: the second answer is the first post.
    assert second["data"]["id"] == first["data"]["id"] and second["duplicate"] is True
    assert db.query(CommunityDiscussion).filter_by(user_id=author.id, title="Lagos or Abuja").count() == 1
