"""
A Signal post's updated_at means "last edited" (the sitemap sends it to
Google as the post's lastmod). Reading a post bumps its view counter; that
must not move updated_at (api/routes/signals/signals.py, _keep_edit_date).
"""
from tests.handler_call import run_handler
import asyncio
from datetime import UTC, datetime

from fastapi import Response

from api.routes.signals.signals import get_signal
from database.pg_models import Signal, User

EDITED = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


def test_reading_a_post_keeps_its_edit_date(db):
    # 1. A published post last edited on 20 Nov.
    author = User(name="Editor", email="editor@signal.test", password="x", confirm_password="x")
    reader1 = User(name="Reader One", email="reader1@signal.test", password="x", confirm_password="x")
    reader2 = User(name="Reader Two", email="reader2@signal.test", password="x", confirm_password="x")
    db.add_all([author, reader1, reader2])
    db.flush()
    post = Signal(author_id=author.id, title="The board that said never", slug="board-said-never-test",
                  content="Body", status="published", published_at=EDITED, updated_at=EDITED, view_count=0)
    db.add(post)
    db.flush()
    # 2. Reader 1 opens it twice -> counts once; Reader 2 opens it -> counts twice;
    #    anonymous and author opens do not inflate the per-user read count.
    for _ in range(2):
        run_handler(get_signal(str(post.id), Response(), db, reader1))
    run_handler(get_signal(str(post.id), Response(), db, reader2))
    run_handler(get_signal(str(post.id), Response(), db, None))
    run_handler(get_signal(str(post.id), Response(), db, author))
    db.refresh(post)
    # 3. Two unique readers counted; the edit date has not moved.
    assert post.view_count == 2
    assert post.updated_at == EDITED


def test_public_posts_link_to_their_cover_instead_of_sending_it(db):
    """The Signal's page was about 5 MB because every post carried its cover
    picture. Public answers now carry a link; the link returns the picture."""
    import base64
    from api.routes.signals.signals import get_signal_cover, list_signals
    # 1. A published post with an uploaded cover picture.
    author = User(name="Editor", email="cover@signal.test", password="x", confirm_password="x")
    db.add(author)
    db.flush()
    picture = b"\x89PNG fake picture bytes"
    post = Signal(author_id=author.id, title="Cover test", slug="cover-test", content="Body",
                  status="published", published_at=EDITED, updated_at=EDITED,
                  cover_image_data="data:image/png;base64," + base64.b64encode(picture).decode())
    db.add(post)
    db.flush()
    # 2. The public list: no picture data, a link to it instead.
    listed = run_handler(list_signals(Response(), page=1, limit=50, category=None, tag=None, featured=None,
                                      pinned=None, search=None, db=db))
    mine = next(s for s in listed["signals"] if s["id"] == post.id)
    assert mine["cover_image_data"] is None
    assert mine["cover_image_url"].endswith(f"/api/signals/{post.id}/cover?v={int(EDITED.timestamp())}")
    # 3. The link gives the picture itself.
    cover = run_handler(get_signal_cover(post.id, db))
    assert cover.body == picture and cover.media_type == "image/png"


def test_the_slug_lookup_is_light_and_does_not_count_a_view(db):
    """The main app's middleware asks for a post's slug on every old link."""
    from api.routes.signals.signals import get_signal_slug
    author = User(name="Editor", email="slug@signal.test", password="x", confirm_password="x",
                  avatar_url="data:image/png;base64," + "A" * 5000)
    db.add(author)
    db.flush()
    post = Signal(author_id=author.id, title="Slug test", slug="slug-test", content="Body",
                  status="published", published_at=EDITED, updated_at=EDITED, view_count=0)
    db.add(post)
    db.flush()
    assert run_handler(get_signal_slug(post.id, db)) == {"id": post.id, "slug": "slug-test"}
    db.refresh(post)
    assert post.view_count == 0
    # Passing track_view=False (used by Next.js SSR/metadata/prefetches) also does not count a view.
    ssr_preview = run_handler(get_signal(str(post.id), Response(), db, None, track_view=False))
    assert ssr_preview["id"] == post.id
    db.refresh(post)
    assert post.view_count == 0
    # The public post leaves out a picture stored inside the account.
    public = run_handler(get_signal(str(post.id), Response(), db, None))
    assert public["author"]["avatar_url"] is None


def test_signal_v37_bookmark_reader_state_briefing_and_analytics(db):
    from api.routes.signals.signals import (
        create_signal,
        get_signal_briefing,
        get_signal_analytics,
        subscribe_signal_briefing,
        toggle_bookmark,
        update_reader_state,
    )
    from database.pg_models import BusinessAnalysis, SignalCreate, SignalReaderStateUpdate, SignalSubscribeRequest

    author = User(
        name="Mod", email="mod@signal.test", password="x", confirm_password="x",
        role="moderator", is_admin=True,
    )
    reader = User(
        name="Founder", email="founder@signal.test", password="x", confirm_password="x",
        role="normal_user",
    )
    db.add_all([author, reader])
    db.flush()

    created = run_handler(create_signal(
        SignalCreate(
            title="Stop discounting when cash feels tight",
            content="Body paragraph about pricing power and margins across small businesses.",
            excerpt="A clear decision rule on discounting vs packaging.",
            category="The Diagnosis",
            tags=["pricing", "cash"],
            editorial_meta={
                "decision": "Raise price on top tier before cutting cost.",
                "points": ["Check margin per unit.", "Audit repeat buyer rate."],
                "move": "Review top 5 SKUs margin today.",
                "problem_tag": "Pricing",
            },
            status="published",
            is_featured=True,
            is_pinned=True,
        ),
        author,
        db,
    ))
    assert created["editorial_meta"]["decision"] == "Raise price on top tier before cutting cost."

    bm1 = run_handler(toggle_bookmark(created["id"], reader, db))
    assert bm1["bookmarked"] is True

    state1 = run_handler(update_reader_state(
        SignalReaderStateUpdate(
            signal_id=created["id"],
            progress=92,
            completed=True,
            checkin_date="2026-12-22",
            move_action={
                "action": "add",
                "signal_id": created["id"],
                "title": created["title"],
                "slug": created["slug"],
                "text": "Review top 5 SKUs margin today.",
            },
        ),
        reader,
        db,
    ))
    assert created["id"] in state1["completed_ids"]
    assert state1["progress_map"][str(created["id"])] == 92
    assert len(state1["moves"]) == 1

    db.add(BusinessAnalysis(
        user_id=reader.id,
        business_goal="Fix cashflow and pricing",
        primary_bottleneck={"title": "Pricing leakage", "description": "Discounting reduces cash margin"},
        strategic_priority="Protect pricing power",
        status="completed",
    ))
    db.flush()

    sub = run_handler(subscribe_signal_briefing(SignalSubscribeRequest(email="founder@signal.test"), db, reader))
    assert sub["subscribed"] is True

    briefing = run_handler(get_signal_briefing(Response(), db, reader))
    assert briefing["weekly_signal"]["id"] == created["id"]
    assert briefing["daily_signal"]["daily_line"]
    assert briefing["home_signal"]["id"] == created["id"]
    assert briefing["for_you"]["constraint"] == "Pricing leakage"
    assert created["id"] in briefing["reader"]["bookmarked_ids"]
    assert briefing["reader"]["weekly_subscribed"] is True

    from api.routes.signals.signals import track_signal_event
    from database.pg_models import SignalEventRequest
    ev_res = run_handler(track_signal_event(created["id"], SignalEventRequest(event_type="checkup_start"), db, reader))
    assert ev_res["event_type"] == "checkup_start"

    analytics = run_handler(get_signal_analytics(Response(), author, db))
    assert analytics["summary"]["published_count"] >= 1
    assert analytics["summary"]["total_bookmarks"] >= 1
    assert analytics["summary"]["subscribers_count"] >= 1
    assert analytics["funnel"]["checkup_starts"] >= 1
    assert analytics["voo_insight"]["headline"]

    # Every non-admin moderator sees the same platform-wide Signal analytics,
    # and timeseries interactions do not double-count daily views.
    other_mod = User(
        name="Other Mod", email="other_mod@signal.test", password="x", confirm_password="x",
        role="moderator", is_admin=False,
    )
    db.add(other_mod)
    db.flush()

    track_view_res = run_handler(track_signal_event(created["id"], SignalEventRequest(event_type="view"), db, reader))
    assert track_view_res["counted"] is True
    # Repeat view or check-up event by the same reader is permanently deduplicated per user.
    dup_view_res = run_handler(track_signal_event(created["id"], SignalEventRequest(event_type="view"), db, reader))
    assert dup_view_res["counted"] is False
    dup_checkup_res = run_handler(track_signal_event(created["id"], SignalEventRequest(event_type="checkup_start"), db, reader))
    assert dup_checkup_res["counted"] is False

    shared_analytics = run_handler(get_signal_analytics(Response(), other_mod, db))
    assert shared_analytics["summary"]["published_count"] == analytics["summary"]["published_count"]
    assert shared_analytics["summary"]["total_views"] >= 1
    assert shared_analytics["timeseries_30d"][-1]["interactions"] == (
        shared_analytics["timeseries_30d"][-1]["likes"]
        + shared_analytics["timeseries_30d"][-1]["comments"]
        + shared_analytics["timeseries_30d"][-1]["bookmarks"]
    )
    created_piece = next(p for p in shared_analytics["pieces"] if p["id"] == created["id"])
    assert created_piece["view_count"] == 1
    assert created_piece["can_edit"] is False
    assert created_piece["author_name"] == "Mod"
