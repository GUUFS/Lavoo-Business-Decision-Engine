"""
api/routes/signals/signals.py

Signal (blog) endpoints for the Lavoo platform.

Authoring is restricted to moderators and admins.
Any authenticated user may like or comment.
Published Signals are publicly readable without authentication.

Chop rewards:
  - Like a Signal    →  +2 chops (reversed on unlike)
  - Comment on Signal →  +5 chops (reversed on comment deletion)
"""

import base64
import binascii
import os
import re
import unicodedata
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy import desc, func, or_, cast, String

from database.pg_connections import get_db
from database.pg_models import (
    User,
    Signal,
    SignalLike,
    SignalComment,
    SignalBookmark,
    SignalReaderState,
    SignalNewsletterSubscriber,
    BusinessAnalysis,
    SignalCreate,
    SignalUpdate,
    SignalCommentCreate,
    SignalCommentUpdate,
    SignalReaderStateUpdate,
    SignalSubscribeRequest,
    UserRole,
)
from api.routes.dependencies import get_current_user, get_current_user_optional

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/signals", tags=["signals"])

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LIKE_CHOPS    = 2
COMMENT_CHOPS = 5

VALID_STATUSES = {"draft", "published", "archived"}

# The featured grid on the /blog homepage (the big card + 2 mini cards)
# shows exactly this many posts. Enforced everywhere is_featured can be
# set, not just the dedicated toggle endpoint below, so the invariant
# can't be bypassed via a direct call to update_signal().
MAX_FEATURED = 3

# The hero slot at the top of /blog shows whichever single post is
# pinned — at most one, ever. Same enforcement approach as MAX_FEATURED
# above, sharing the same underlying helper (_apply_capped_flag_change).
MAX_PINNED = 1

# Server-side backstop for cover_image_data. The frontend auto-compresses
# uploads to ~150KB raw before base64-encoding (see
# lib/utils/imageCompression.ts), and base64 inflates that by ~33% — so a
# correctly-compressed image lands around 200KB of text here. This cap is
# set generously above that (not tight to 200KB) specifically so it never
# false-rejects a legitimately compressed image; it exists purely to catch
# someone bypassing the UI and hitting the API directly with an
# uncompressed multi-megabyte image, which is the actual DB-cost risk this
# whole feature is protecting against.
MAX_COVER_IMAGE_B64_CHARS = 400_000


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _check_cover_image_size(cover_image_data: Optional[str]) -> None:
    """
    Raise HTTP 400 if a base64 cover image exceeds the server-side backstop.
    See MAX_COVER_IMAGE_B64_CHARS above for why this limit is set where it
    is — this is a safety net against bypassing the frontend's
    auto-compression, not the primary size-shaping mechanism.
    """
    if cover_image_data and len(cover_image_data) > MAX_COVER_IMAGE_B64_CHARS:
        raise HTTPException(
            status_code=400,
            detail="This cover image is too large. Please choose a smaller image. "
                   "Images are automatically optimized when uploaded through the editor.",
        )


def _generate_slug(title: str) -> str:
    """
    Convert a post title or custom slug string to a lowercase, URL-safe slug.
    Example: "Hello World! (2026)" → "hello-world-2026"
    """
    if not title:
        return "post"
    value = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^\w\s-]", "", value).strip().lower()
    value = re.sub(r"[-\s]+", "-", value).strip("-")
    return value or "post"


def _slug_follows_title(slug: str | None, title: str | None) -> bool:
    """True when the slug was made from the title (not typed by the author),
    so it should change when the title changes (SEO tickets 2, ticket 4).

    Made from the title means: the title's slug, that slug with a "-2" style
    number added to keep it unique, or the placeholder of an untitled draft."""
    if not slug:
        return True
    base = _generate_slug(title or "")
    return slug == base or re.fullmatch(re.escape(base) + r"-\d+", slug) is not None or slug.startswith("untitled")


def _unique_slug(base_slug: str, db: Session, exclude_id: int = None) -> str:
    """
    Append an incrementing suffix to base_slug until the slug is unique in
    the database. The exclude_id allows a signal to retain its own slug
    during an update without triggering a false conflict.
    """
    slug    = base_slug
    counter = 1
    while True:
        query = db.query(Signal).filter(Signal.slug == slug)
        if exclude_id:
            query = query.filter(Signal.id != exclude_id)
        if not query.first():
            return slug
        slug = f"{base_slug}-{counter}"
        counter += 1


def _estimate_read_time(content: str) -> str:
    """
    Estimate reading time from word count at 200 wpm.
    Returns a human-readable string such as "4 min read".
    """
    word_count = len(content.split())
    minutes    = max(1, round(word_count / 200))
    return f"{minutes} min read"


def _require_moderator(current_user: User) -> User:
    """
    Raise HTTP 403 unless the user holds the moderator role or is an admin.
    Call at the top of any write endpoint that authors Signals.
    Staff and partner accounts also carry moderator privileges.
    """
    is_moderator = (
        getattr(current_user, "role", None) in (UserRole.MODERATOR.value, "moderator", "admin", "staff")
        or bool(getattr(current_user, "is_admin", False))
        or bool(getattr(current_user, "is_staff", False))
        or bool(getattr(current_user, "is_partner", False))
    )
    if not is_moderator:
        raise HTTPException(
            status_code=403,
            detail="Only moderators can author Signal posts.",
        )
    return current_user


def _apply_capped_flag_change(
    signal: Signal,
    field: str,  # "is_featured" or "is_pinned" — validated against this exact set below
    want_value: bool,
    db: Session,
    max_count: int,
    noun: str,  # participle form for messages, e.g. "featured" / "pinned"
    verb: str,  # base verb form for messages, e.g. "feature" / "pin"
    replace_id: Optional[int] = None,
) -> None:
    """
    Shared cap-enforcement for both is_featured (max MAX_FEATURED) and
    is_pinned (max MAX_PINNED — effectively a single "hero slot"). Mutates
    `signal` (and possibly a replaced signal) in place; caller is
    responsible for db.commit(). Does not check the acting user's
    permissions — callers must already have authorized the request.

    - Turning the flag off is always allowed.
    - Turning it on succeeds immediately if fewer than `max_count` other
      posts currently have it set.
    - Turning it on while already at the cap raises HTTP 409 with the list
      of posts currently holding the flag (id/title/slug), UNLESS
      `replace_id` names one of them — in which case that post has the
      flag cleared and this one gets it, atomically, in the same
      transaction.

    `field` is restricted to a known-safe set rather than accepting any
    string, so a typo here fails loudly at call time instead of silently
    no-op'ing via getattr on a nonexistent attribute. `noun`/`verb` are
    passed separately rather than derived from one another (e.g. stripping
    "featured" down to "feature") because that kind of string surgery is
    exactly the sort of thing that quietly produces bad grammar in one of
    the two branches below.
    """
    if field not in ("is_featured", "is_pinned"):
        raise ValueError(f"_apply_capped_flag_change: unsupported field {field!r}")

    current_value = signal.is_featured if field == "is_featured" else signal.is_pinned
    if current_value == want_value:
        return  # already in the desired state — nothing to do

    if not want_value:
        if field == "is_featured":
            signal.is_featured = False
        else:
            signal.is_pinned = False
        return

    query = db.query(Signal).filter(Signal.id != signal.id)
    query = query.filter(Signal.is_featured == True) if field == "is_featured" else query.filter(Signal.is_pinned == True)  # noqa: E712
    holders = query.order_by(desc(Signal.published_at)).all()

    if len(holders) < max_count:
        if field == "is_featured":
            signal.is_featured = True
        else:
            signal.is_pinned = True
        return

    if replace_id is not None:
        target = next((s for s in holders if s.id == replace_id), None)
        if not target:
            raise HTTPException(
                status_code=400,
                detail=f"The post you selected to replace is not currently {noun}.",
            )
        if field == "is_featured":
            target.is_featured = False
            signal.is_featured = True
        else:
            target.is_pinned = False
            signal.is_pinned = True
        return

    cap_phrase = (
        f"Only {max_count} post can be {noun} at once."
        if max_count == 1
        else f"You can {verb} at most {max_count} posts at once."
    )
    raise HTTPException(
        status_code=409,
        detail={
            "status":  "limit_reached",
            "message": f"{cap_phrase} Choose one below to replace, or remove the {noun} status from a post first.",
            "conflicting_posts": [
                {"id": s.id, "title": s.title, "slug": s.slug} for s in holders
            ],
        },
    )


# Where the public site fetches cover pictures from (GET /api/signals/{id}/cover).
PUBLIC_API_URL = os.getenv(
    "PUBLIC_API_URL", "https://lavoo-business-decision-engine-production.up.railway.app"
).rstrip("/")


def _cover_link(signal: Signal) -> Optional[str]:
    """The address of a post's uploaded cover picture, or None when it has
    none. The edit time is added so a changed picture is fetched again."""
    if not signal.cover_image_data:
        return None
    version = int(signal.updated_at.timestamp()) if signal.updated_at else 0
    return f"{PUBLIC_API_URL}/api/signals/{signal.id}/cover?v={version}"


def _get_or_create_reader_state(db: Session, user_id: int) -> SignalReaderState:
    """Fetch or create a reader's Signal progress/moves row."""
    state = db.query(SignalReaderState).filter(SignalReaderState.user_id == user_id).first()
    if not state:
        state = SignalReaderState(
            user_id=user_id,
            progress_map={},
            completed_ids=[],
            moves=[],
            daily_checkins=[],
            weekly_subscribed=False,
        )
        db.add(state)
        db.commit()
        db.refresh(state)
    return state


def _format_reader_state(state: Optional[SignalReaderState], bookmarked_ids: list[int]) -> dict:
    """Serialise reader state for /briefing and /reader/state."""
    return {
        "bookmarked_ids": list(bookmarked_ids),
        "progress_map": dict(state.progress_map or {}) if state else {},
        "completed_ids": list(state.completed_ids or []) if state else [],
        "moves": list(state.moves or []) if state else [],
        "daily_checkins": list(state.daily_checkins or []) if state else [],
        "weekly_subscribed": bool(state.weekly_subscribed) if state else False,
    }


def _match_signals_to_analysis(signals_list: list[Signal], analysis: BusinessAnalysis, limit: int = 3) -> tuple[str, list[Signal]]:
    """Rank published Signal posts by relevance to a founder's latest check-up bottleneck."""
    pb = analysis.primary_bottleneck if isinstance(analysis.primary_bottleneck, dict) else {}
    constraint_title = str(pb.get("title") or "").strip()
    constraint_desc = str(pb.get("description") or "").strip()
    priority = str(analysis.strategic_priority or "").strip()
    goal = str(analysis.business_goal or "").strip()
    headline = constraint_title or priority or goal or "Your latest check-up"

    raw_text = f"{constraint_title} {constraint_desc} {priority} {goal}".lower()
    stop = {"with", "that", "this", "from", "your", "have", "they", "what", "when", "into", "more", "than", "about"}
    tokens = {w for w in re.findall(r"[a-z]{4,}", raw_text) if w not in stop}

    def score_signal(sig: Signal) -> tuple[int, float]:
        meta = sig.editorial_meta if isinstance(sig.editorial_meta, dict) else {}
        haystack = " ".join([
            sig.title or "",
            sig.excerpt or "",
            sig.category or "",
            " ".join(sig.tags or []),
            str(meta.get("problem_tag") or ""),
            str(meta.get("decision") or ""),
        ]).lower()
        hits = sum(2 if tok in (sig.title or "").lower() else 1 for tok in tokens if tok in haystack)
        if sig.category and "diagnosis" in sig.category.lower():
            hits += 1
        ts = sig.published_at.timestamp() if sig.published_at else 0.0
        return (hits, ts)

    ranked = sorted(signals_list, key=score_signal, reverse=True)
    return headline, ranked[:limit]


def _format_signal(
    signal: Signal,
    current_user_id: int = None,
    db: Session = None,
    public: bool = False,
    liked_ids: Optional[set[int]] = None,
    bookmarked_ids: Optional[set[int]] = None,
) -> dict:
    """
    Serialise a Signal ORM object to the standard API response shape.
    Resolves has_liked and has_bookmarked when a current_user_id is supplied.

    public=True (the public list and post): an uploaded cover picture is
    sent as a link (cover_image_url), not as the picture itself. Sending the
    pictures made The Signal's page about 5 MB, very slow on mobile data.
    The editor screens keep public=False and get the picture data.
    """
    if liked_ids is not None:
        has_liked = signal.id in liked_ids
    elif current_user_id and db:
        has_liked = db.query(SignalLike).filter(
            SignalLike.signal_id == signal.id,
            SignalLike.user_id   == current_user_id,
        ).first() is not None
    else:
        has_liked = False

    if bookmarked_ids is not None:
        has_bookmarked = signal.id in bookmarked_ids
    elif current_user_id and db:
        has_bookmarked = db.query(SignalBookmark).filter(
            SignalBookmark.signal_id == signal.id,
            SignalBookmark.user_id   == current_user_id,
        ).first() is not None
    else:
        has_bookmarked = False

    canonical_url = f"https://lavoo.io/l/thesignal/{signal.id}/{signal.slug}"

    return {
        "id":              signal.id,
        "title":           signal.title,
        "slug":            signal.slug,
        "canonical_url":   canonical_url,
        "excerpt":         signal.excerpt,
        "content":         signal.content,
        "cover_image_url": (_cover_link(signal) or signal.cover_image_url) if public else signal.cover_image_url,
        "cover_image_data": None if public else signal.cover_image_data,
        "category":        signal.category,
        "tags":            signal.tags,
        "editorial_meta":  signal.editorial_meta,
        "status":          signal.status,
        "read_time":       signal.read_time,
        "is_featured":     signal.is_featured,
        "is_pinned":       signal.is_pinned,
        "view_count":      signal.view_count,
        "like_count":      signal.like_count,
        "comment_count":   signal.comment_count,
        "published_at":    signal.published_at.isoformat() if signal.published_at else None,
        "created_at":      signal.created_at.isoformat() if signal.created_at else None,
        "updated_at":      signal.updated_at.isoformat() if signal.updated_at else None,
        "has_liked":       has_liked,
        "has_bookmarked":  has_bookmarked,
        "author": {
            "id":         signal.author.id,
            "name":       signal.author.name,
            # Public answers leave out a picture stored inside the account
            # (a ~490 KB "data:" text repeated on every post made the list
            # 7.5 MB); the page shows the author's initial instead.
            "avatar_url": None if public and (signal.author.avatar_url or "").startswith("data:") else signal.author.avatar_url,
            "role":       signal.author.role,
        },
    }


def _format_comment(comment: SignalComment, include_replies: bool = True) -> dict:
    """
    Serialise a SignalComment ORM object.
    Soft-deleted comments expose is_deleted=True with content cleared —
    the record is preserved so threaded replies are not orphaned.
    """
    replies = []
    if include_replies and comment.replies:
        replies = [
            _format_comment(reply, include_replies=False)
            for reply in comment.replies
            if not reply.is_deleted
        ]

    return {
        "id":                comment.id,
        "signal_id":         comment.signal_id,
        "user_id":           comment.user_id,
        "parent_comment_id": comment.parent_comment_id,
        "content":           comment.content,
        "is_edited":         comment.is_edited,
        "edited_at":         comment.edited_at.isoformat() if comment.edited_at else None,
        "is_deleted":        comment.is_deleted,
        "created_at":        comment.created_at.isoformat() if comment.created_at else None,
        "replies":           replies,
        "author": {
            "id":         comment.user.id,
            "name":       comment.user.name,
            "avatar_url": comment.user.avatar_url,
            "role":       comment.user.role,
        },
    }


def _keep_edit_date(signal) -> None:
    """Keep a post's updated_at as it is when only a counter changes (a view,
    like or comment). updated_at is "last edited": the sitemap tells Google
    a post changed when it moves, so reading or liking a post mustn't move it.
    Marking it as set (to its current value) stops onupdate=now() replacing it."""
    flag_modified(signal, "updated_at")


# ---------------------------------------------------------------------------
# Read endpoints  (publicly accessible)
# ---------------------------------------------------------------------------

@router.get("")
def list_signals(
    response: Response,
    page:     int           = Query(default=1, ge=1),
    limit:    int           = Query(default=10, ge=1, le=50),
    category: Optional[str] = Query(default=None),
    tag:      Optional[str] = Query(default=None),
    featured: Optional[bool]= Query(default=None),
    pinned:   Optional[bool]= Query(default=None),
    search:   Optional[str] = Query(default=None),
    db:       Session       = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """
    Return a paginated list of published Signal posts.

    Supports filtering by category, tag, featured flag, and a keyword
    search across title and excerpt. Results are ordered by pinned status
    (pinned posts appear first), then by published_at descending.
    """
    # This list changes on every publish, feature/unfeature, and like, and
    # is read by a plain browser fetch() with no cache-busting query
    # param — without an explicit no-store, either the browser's own HTTP
    # cache or an intermediate proxy/CDN can silently serve a stale copy,
    # which only a hard refresh (bypassing HTTP cache) would reveal.
    response.headers["Cache-Control"] = "no-store"

    uid = current_user.id if isinstance(current_user, User) else None
    query = db.query(Signal).options(joinedload(Signal.author)).filter(Signal.status == "published")

    if category:
        query = query.filter(Signal.category.ilike(f"%{category}%"))

    if tag:
        # `tags` is a plain JSON column (not JSONB), so there is no native
        # `@>` containment operator to rely on here. Casting to text and
        # matching the quoted tag substring works without needing a JSONB
        # migration. Matches an exact tag value, e.g. ["AI", "automation"].
        query = query.filter(cast(Signal.tags, String).ilike(f'%"{tag}"%'))

    if featured is not None:
        query = query.filter(Signal.is_featured == featured)

    if pinned is not None:
        query = query.filter(Signal.is_pinned == pinned)

    if search:
        term = f"%{search}%"
        query = query.filter(
            or_(
                Signal.title.ilike(term),
                Signal.excerpt.ilike(term),
                Signal.category.ilike(term),
            )
        )

    total = query.count()

    signals = (
        query
        .order_by(desc(Signal.is_pinned), desc(Signal.published_at))
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    liked_ids: Optional[set[int]] = None
    bookmarked_ids: Optional[set[int]] = None
    if uid and signals:
        sig_ids = [s.id for s in signals]
        liked_ids = {
            r[0] for r in db.query(SignalLike.signal_id).filter(
                SignalLike.user_id == uid, SignalLike.signal_id.in_(sig_ids)
            ).all()
        }
        bookmarked_ids = {
            r[0] for r in db.query(SignalBookmark.signal_id).filter(
                SignalBookmark.user_id == uid, SignalBookmark.signal_id.in_(sig_ids)
            ).all()
        }

    return {
        "signals":     [_format_signal(s, current_user_id=uid, public=True, liked_ids=liked_ids, bookmarked_ids=bookmarked_ids) for s in signals],
        "total":       total,
        "page":        page,
        "limit":       limit,
        "total_pages": (total + limit - 1) // limit,
    }


@router.get("/briefing")
def get_signal_briefing(
    response: Response,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """
    Return The Signal front-page briefing bundle:
    - daily_signal & weekly_signal (derived from live published pinned/featured posts)
    - top_read (most-viewed published posts)
    - for_you (matched to signed-in user's latest completed Decision Engine check-up)
    - reader (user's bookmarks, reading progress, 24h moves, weekly subscription state)
    """
    response.headers["Cache-Control"] = "no-store"
    uid = current_user.id if isinstance(current_user, User) else None

    published = (
        db.query(Signal)
        .options(joinedload(Signal.author))
        .filter(Signal.status == "published")
        .order_by(desc(Signal.is_pinned), desc(Signal.published_at))
        .all()
    )

    liked_ids: Optional[set[int]] = None
    bookmarked_list: list[int] = []
    bookmarked_set: Optional[set[int]] = None
    reader_payload = _format_reader_state(None, [])

    if uid:
        sig_ids = [s.id for s in published]
        liked_ids = {
            r[0] for r in db.query(SignalLike.signal_id).filter(
                SignalLike.user_id == uid, SignalLike.signal_id.in_(sig_ids)
            ).all()
        } if sig_ids else set()
        bookmarked_list = [
            r[0] for r in db.query(SignalBookmark.signal_id).filter(
                SignalBookmark.user_id == uid
            ).all()
        ]
        bookmarked_set = set(bookmarked_list)
        state = db.query(SignalReaderState).filter(SignalReaderState.user_id == uid).first()
        reader_payload = _format_reader_state(state, bookmarked_list)

    def fmt(s: Optional[Signal]):
        if not s:
            return None
        return _format_signal(s, current_user_id=uid, public=True, liked_ids=liked_ids, bookmarked_ids=bookmarked_set)

    pinned_or_featured = next((s for s in published if s.is_pinned), None) or next((s for s in published if s.is_featured), None) or (published[0] if published else None)
    daily_signal = fmt(published[0] if published else None)
    weekly_signal = fmt(pinned_or_featured)

    top_read = [
        fmt(s)
        for s in sorted(
            published,
            key=lambda x: ((x.view_count or 0), (x.like_count or 0), (x.published_at.timestamp() if x.published_at else 0.0)),
            reverse=True,
        )[:4]
    ]

    for_you = None
    if uid and published:
        latest_analysis = (
            db.query(BusinessAnalysis)
            .filter(BusinessAnalysis.user_id == uid, BusinessAnalysis.status == "completed")
            .order_by(desc(BusinessAnalysis.created_at))
            .first()
        )
        if latest_analysis:
            constraint_headline, matched = _match_signals_to_analysis(published, latest_analysis, limit=3)
            for_you = {
                "analysis_id": latest_analysis.id,
                "constraint": constraint_headline,
                "signals": [fmt(s) for s in matched],
            }

    return {
        "daily_signal": daily_signal,
        "weekly_signal": weekly_signal,
        "top_read": top_read,
        "for_you": for_you,
        "reader": reader_payload,
        "published_count": len(published),
    }


@router.get("/reader/state")
def get_reader_state(
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the authenticated reader's bookmarks, progress map, 24h moves, and daily check-ins."""
    response.headers["Cache-Control"] = "no-store"
    state = _get_or_create_reader_state(db, current_user.id)
    bookmarked_ids = [
        r[0] for r in db.query(SignalBookmark.signal_id).filter(
            SignalBookmark.user_id == current_user.id
        ).all()
    ]
    return _format_reader_state(state, bookmarked_ids)


@router.put("/reader/state")
def update_reader_state(
    payload: SignalReaderStateUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Persist scroll depth, finished state, 24h action move, daily dot check-in, or weekly subscription."""
    state = _get_or_create_reader_state(db, current_user.id)

    if payload.signal_id is not None and payload.progress is not None:
        pmap = dict(state.progress_map or {})
        clamped = max(0, min(100, int(payload.progress)))
        prev = int(pmap.get(str(payload.signal_id), 0) or 0)
        pmap[str(payload.signal_id)] = max(prev, clamped) if clamped < 100 else 100
        state.progress_map = pmap
        flag_modified(state, "progress_map")

        if payload.completed or clamped >= 88:
            comp = list(state.completed_ids or [])
            if payload.signal_id not in comp:
                comp.append(payload.signal_id)
                state.completed_ids = comp
                flag_modified(state, "completed_ids")

    if payload.move_action and isinstance(payload.move_action, dict):
        act = payload.move_action.get("action")
        moves = [dict(m) for m in (state.moves or []) if isinstance(m, dict)]
        sid = payload.move_action.get("signal_id")
        if act == "add" and sid is not None:
            text_val = str(payload.move_action.get("text") or "").strip()[:300]
            if text_val and not any(m.get("signal_id") == sid for m in moves):
                moves.insert(0, {
                    "signal_id": sid,
                    "title": str(payload.move_action.get("title") or "")[:160],
                    "slug": str(payload.move_action.get("slug") or "")[:160],
                    "text": text_val,
                    "done": False,
                    "saved_at": datetime.now(timezone.utc).isoformat(),
                })
        elif act == "toggle" and sid is not None:
            for m in moves:
                if m.get("signal_id") == sid:
                    m["done"] = not bool(m.get("done"))
        elif act == "remove" and sid is not None:
            moves = [m for m in moves if m.get("signal_id") != sid]
        state.moves = moves[:25]
        flag_modified(state, "moves")

    if payload.checkin_date:
        day_str = str(payload.checkin_date).strip()[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_str):
            days = list(state.daily_checkins or [])
            if day_str not in days:
                days.append(day_str)
                state.daily_checkins = days[-60:]
                flag_modified(state, "daily_checkins")

    if payload.weekly_subscribed is not None:
        state.weekly_subscribed = bool(payload.weekly_subscribed)

    db.commit()
    db.refresh(state)
    bookmarked_ids = [
        r[0] for r in db.query(SignalBookmark.signal_id).filter(
            SignalBookmark.user_id == current_user.id
        ).all()
    ]
    return _format_reader_state(state, bookmarked_ids)


@router.post("/subscribe")
def subscribe_signal_briefing(
    payload: SignalSubscribeRequest,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Subscribe an email (or the logged-in user) to the Monday weekly Signal briefing."""
    uid = current_user.id if isinstance(current_user, User) else None
    raw_email = (payload.email or (current_user.email if isinstance(current_user, User) else "") or "").strip().lower()
    if not raw_email or "@" not in raw_email or "." not in raw_email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please provide a valid email address.")

    existing = db.query(SignalNewsletterSubscriber).filter(
        func.lower(SignalNewsletterSubscriber.email) == raw_email
    ).first()
    if existing:
        existing.is_active = True
        if uid and not existing.user_id:
            existing.user_id = uid
    else:
        db.add(SignalNewsletterSubscriber(
            email=raw_email,
            user_id=uid,
            source=payload.source or "signal_weekly",
            is_active=True,
        ))

    if uid:
        state = _get_or_create_reader_state(db, uid)
        state.weekly_subscribed = True

    db.commit()
    return {"status": "success", "email": raw_email, "subscribed": True, "message": "Subscribed to the Monday briefing."}


@router.get("/manage/analytics")
def get_signal_analytics(
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Real PostgreSQL engagement analytics across Signals for moderators and admins."""
    response.headers["Cache-Control"] = "no-store"
    _require_moderator(current_user)

    query = db.query(Signal).options(joinedload(Signal.author))
    if not getattr(current_user, "is_admin", False):
        query = query.filter(Signal.author_id == current_user.id)

    all_posts = query.order_by(desc(Signal.published_at), desc(Signal.created_at)).all()
    post_ids = [s.id for s in all_posts]

    bookmark_counts: dict[int, int] = {}
    if post_ids:
        for sid, cnt in (
            db.query(SignalBookmark.signal_id, func.count(SignalBookmark.id))
            .filter(SignalBookmark.signal_id.in_(post_ids))
            .group_by(SignalBookmark.signal_id)
            .all()
        ):
            bookmark_counts[sid] = int(cnt)

    # Completion counts stored inside signal_reader_states.completed_ids
    completion_counts: dict[int, int] = {}
    total_completed_reads = 0
    for (comp_list,) in db.query(SignalReaderState.completed_ids).all():
        if isinstance(comp_list, list):
            for sid in comp_list:
                if sid in set(post_ids):
                    completion_counts[sid] = completion_counts.get(sid, 0) + 1
                    total_completed_reads += 1

    subscribers_count = db.query(SignalNewsletterSubscriber).filter(
        SignalNewsletterSubscriber.is_active == True  # noqa: E712
    ).count()

    total_views = sum(s.view_count or 0 for s in all_posts)
    total_likes = sum(s.like_count or 0 for s in all_posts)
    total_comments = sum(s.comment_count or 0 for s in all_posts)
    total_bookmarks = sum(bookmark_counts.values())
    published_posts = [s for s in all_posts if s.status == "published"]
    draft_posts = [s for s in all_posts if s.status == "draft"]

    # 30-day activity series from real likes & comments timestamps
    now = datetime.now(timezone.utc)
    day_keys = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]
    likes_by_day: dict[str, int] = {k: 0 for k in day_keys}
    comments_by_day: dict[str, int] = {k: 0 for k in day_keys}
    bookmarks_by_day: dict[str, int] = {k: 0 for k in day_keys}

    if post_ids:
        since = now - timedelta(days=30)
        for (dt,) in db.query(SignalLike.created_at).filter(
            SignalLike.signal_id.in_(post_ids), SignalLike.created_at >= since
        ).all():
            if dt:
                k = dt.strftime("%Y-%m-%d")
                if k in likes_by_day:
                    likes_by_day[k] += 1
        for (dt,) in db.query(SignalComment.created_at).filter(
            SignalComment.signal_id.in_(post_ids),
            SignalComment.is_deleted == False,  # noqa: E712
            SignalComment.created_at >= since,
        ).all():
            if dt:
                k = dt.strftime("%Y-%m-%d")
                if k in comments_by_day:
                    comments_by_day[k] += 1
        for (dt,) in db.query(SignalBookmark.created_at).filter(
            SignalBookmark.signal_id.in_(post_ids), SignalBookmark.created_at >= since
        ).all():
            if dt:
                k = dt.strftime("%Y-%m-%d")
                if k in bookmarks_by_day:
                    bookmarks_by_day[k] += 1

    timeseries = [
        {
            "date": k,
            "likes": likes_by_day[k],
            "comments": comments_by_day[k],
            "bookmarks": bookmarks_by_day[k],
            "interactions": likes_by_day[k] + comments_by_day[k] + bookmarks_by_day[k],
        }
        for k in day_keys
    ]

    desk_breakdown: dict[str, dict] = {}
    for s in published_posts:
        cat = s.category or "Uncategorized"
        entry = desk_breakdown.setdefault(cat, {"category": cat, "count": 0, "views": 0, "likes": 0, "comments": 0})
        entry["count"] += 1
        entry["views"] += s.view_count or 0
        entry["likes"] += s.like_count or 0
        entry["comments"] += s.comment_count or 0

    pieces = [
        {
            "id": s.id,
            "title": s.title,
            "slug": s.slug,
            "category": s.category or "The Signal",
            "status": s.status,
            "published_at": s.published_at.isoformat() if s.published_at else None,
            "read_time": s.read_time or "3 min read",
            "view_count": s.view_count or 0,
            "like_count": s.like_count or 0,
            "comment_count": s.comment_count or 0,
            "bookmark_count": bookmark_counts.get(s.id, 0),
            "completion_count": completion_counts.get(s.id, 0),
        }
        for s in all_posts
    ]

    return {
        "summary": {
            "total_posts": len(all_posts),
            "published_count": len(published_posts),
            "draft_count": len(draft_posts),
            "total_views": total_views,
            "total_likes": total_likes,
            "total_comments": total_comments,
            "total_bookmarks": total_bookmarks,
            "total_completions": total_completed_reads,
            "subscribers_count": subscribers_count,
        },
        "desks": sorted(desk_breakdown.values(), key=lambda x: x["views"], reverse=True),
        "timeseries_30d": timeseries,
        "pieces": pieces,
    }


@router.get("/validate-slug")
def validate_slug(
    slug:         str           = Query(..., min_length=1),
    exclude_id:   Optional[int] = Query(default=None),
    db:           Session       = Depends(get_db),
    current_user: User          = Depends(get_current_user),
):
    """
    Validate whether a proposed URL slug is valid and available.
    Restricted to moderators and admins.
    """
    _require_moderator(current_user)
    sanitized = _generate_slug(slug)
    if not sanitized:
        return {
            "valid": False,
            "available": False,
            "slug": "",
            "message": "Slug cannot be empty or contain only special characters."
        }

    query = db.query(Signal).filter(Signal.slug == sanitized)
    if exclude_id is not None:
        query = query.filter(Signal.id != exclude_id)
    exists = query.first() is not None

    return {
        "valid": True,
        "available": not exists,
        "slug": sanitized,
        "message": "Slug is available" if not exists else "Slug is already taken by another post"
    }


@router.get("/{identifier}")
def get_signal(
    identifier: str,
    response: Response,
    db:   Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """
    Return a single published Signal by its ID or URL slug.
    Increments the view counter on every successful request.

    Uses optional auth (get_current_user_optional) so:
      - a logged-in visitor gets an accurate `has_liked` on their own likes
      - a logged-out visitor still gets the full post, just with
        `has_liked: false` always (there's no session to check against)
    """
    response.headers["Cache-Control"] = "no-store"

    if identifier.isdigit():
        signal = db.query(Signal).filter(
            Signal.id == int(identifier),
            Signal.status == "published",
        ).first()
    else:
        signal = db.query(Signal).filter(
            Signal.slug == identifier,
            Signal.status == "published",
        ).first()

    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    # Increment view count without a full model refresh
    signal.view_count = (signal.view_count or 0) + 1
    _keep_edit_date(signal)  # a counter changed, not the post
    db.commit()
    db.refresh(signal)

    return _format_signal(
        signal,
        current_user_id=current_user.id if current_user else None,
        db=db,
        public=True,
    )


@router.get("/{signal_id}/slug")
def get_signal_slug(signal_id: int, db: Session = Depends(get_db)):
    """A published post's current slug, and nothing else. The main app's
    middleware asks this to send old addresses to the current one with a 301
    and missing posts to a 404 (lavoo_main_app/lib/public-routes.ts). Fast,
    and it does not count as a view."""
    row = db.query(Signal.id, Signal.slug).filter(Signal.id == signal_id, Signal.status == "published").first()
    if not row:
        raise HTTPException(status_code=404, detail="Signal not found.")
    return {"id": row.id, "slug": row.slug}


@router.get("/{signal_id}/cover")
def get_signal_cover(signal_id: int, db: Session = Depends(get_db)):
    """A published post's uploaded cover picture, as a picture file the
    browser can cache (the link carries the edit time, so a cache of a day
    is safe)."""
    # 1. Only published posts with an uploaded picture.
    signal = db.query(Signal).filter(Signal.id == signal_id, Signal.status == "published").first()
    if not signal or not signal.cover_image_data:
        raise HTTPException(status_code=404, detail="No cover picture.")
    # 2. "data:image/webp;base64,...." -> the type and the bytes.
    match = re.match(r"data:(image/[a-zA-Z0-9.+-]+);base64,(.*)", signal.cover_image_data, re.S)
    if not match:
        raise HTTPException(status_code=404, detail="No cover picture.")
    try:
        picture = base64.b64decode(match.group(2))
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=404, detail="No cover picture.")
    # 3. Sent as a file, cached by browsers and proxies for a day.
    return Response(content=picture, media_type=match.group(1),
                    headers={"Cache-Control": "public, max-age=86400"})


# ---------------------------------------------------------------------------
# Authoring endpoints  (moderator / admin only)
# ---------------------------------------------------------------------------

@router.post("", status_code=201)
def create_signal(
    payload:      SignalCreate,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Create a new Signal post.

    - Restricted to users with role == "moderator" or is_admin == True.
    - Slug is auto-generated from the title and guaranteed unique.
    - Read time is estimated from content length.
    - published_at is set automatically when status is "published".
    """
    _require_moderator(current_user)

    if payload.status and payload.status not in VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Must be one of: {', '.join(VALID_STATUSES)}.",
        )

    _check_cover_image_size(payload.cover_image_data)

    if payload.slug and payload.slug.strip():
        base_slug = _generate_slug(payload.slug)
    else:
        base_slug = _generate_slug(payload.title)
    slug = _unique_slug(base_slug, db)

    published_at = None
    if payload.status == "published":
        published_at = datetime.now(timezone.utc)

    signal = Signal(
        author_id       = current_user.id,
        title           = payload.title,
        slug            = slug,
        excerpt         = payload.excerpt,
        content         = payload.content,
        cover_image_url = payload.cover_image_url,
        cover_image_data = payload.cover_image_data,
        category        = payload.category,
        tags            = payload.tags,
        editorial_meta  = payload.editorial_meta,
        status          = payload.status or "draft",
        published_at    = published_at,
        read_time       = _estimate_read_time(payload.content),
        is_featured     = payload.is_featured or False,
        is_pinned       = payload.is_pinned or False,
    )

    db.add(signal)
    db.commit()
    db.refresh(signal)

    logger.info(f"Signal created: id={signal.id} slug='{signal.slug}' author={current_user.email}")
    return _format_signal(signal, current_user_id=current_user.id, db=db)


@router.patch("/{signal_id}")
def update_signal(
    signal_id:    int,
    payload:      SignalUpdate,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Update an existing Signal post.

    - Restricted to the post's author or an admin.
    - Only supplied (non-None) fields are applied — others are left unchanged.
    - Slug is updated if custom slug is provided, or regenerated from the
      title when the title changes or the post is published (unless the
      author typed their own slug).
    - published_at is set when status changes to "published" for the first time.
    """
    _require_moderator(current_user)

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    # Authors may only edit their own posts; admins may edit any
    if signal.author_id != current_user.id and not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="You can only edit your own Signal posts.",
        )

    if payload.status and payload.status not in VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Must be one of: {', '.join(VALID_STATUSES)}.",
        )

    _check_cover_image_size(payload.cover_image_data)

    if payload.slug is not None and payload.slug.strip():
        base_slug   = _generate_slug(payload.slug)
        signal.slug = _unique_slug(base_slug, db, exclude_id=signal_id)
    elif (payload.title is not None or payload.status == "published") and _slug_follows_title(signal.slug, signal.title):
        # The slug follows the title (it was never typed by the author): it
        # changes with the title, and is made again from the final title when
        # the post is published, so a draft's "untitled-draft-8" never goes live.
        base_slug   = _generate_slug(payload.title if payload.title is not None else signal.title)
        signal.slug = _unique_slug(base_slug, db, exclude_id=signal_id)

    if payload.title is not None:
        signal.title = payload.title

    if payload.content is not None:
        signal.content    = payload.content
        signal.read_time  = _estimate_read_time(payload.content)

    if payload.excerpt         is not None: signal.excerpt         = payload.excerpt
    if payload.cover_image_url is not None: signal.cover_image_url = payload.cover_image_url
    if payload.cover_image_data is not None: signal.cover_image_data = payload.cover_image_data
    if payload.category        is not None: signal.category        = payload.category
    if payload.tags            is not None: signal.tags            = payload.tags
    if payload.editorial_meta  is not None:
        signal.editorial_meta = payload.editorial_meta
        flag_modified(signal, "editorial_meta")
    if payload.is_featured is not None:
        # Enforced here too (not just the dedicated /feature endpoint) so
        # the MAX_FEATURED cap can't be bypassed via a direct edit-form
        # save. No replace_id support on this path by design — conflicts
        # are resolved through the dedicated toggle endpoint's UI, which
        # can show the moderator which posts are currently featured.
        _apply_capped_flag_change(signal, "is_featured", payload.is_featured, db, MAX_FEATURED, noun="featured", verb="feature", replace_id=None)
    if payload.is_pinned is not None:
        # Same reasoning as is_featured above — the hero slot is a
        # single-post cap now, not a free toggle, so this has to go
        # through the same enforcement rather than setting the column
        # directly.
        _apply_capped_flag_change(signal, "is_pinned", payload.is_pinned, db, MAX_PINNED, noun="pinned", verb="pin", replace_id=None)

    if payload.status is not None:
        # Set published_at the first time a post goes live
        if payload.status == "published" and signal.status != "published":
            signal.published_at = datetime.now(timezone.utc)
        signal.status = payload.status

    db.commit()
    db.refresh(signal)

    logger.info(f"Signal updated: id={signal.id} by user={current_user.email}")
    return _format_signal(signal, current_user_id=current_user.id, db=db)


@router.delete("/{signal_id}", status_code=200)
def delete_signal(
    signal_id:    int,
    permanent:    bool = Query(default=True),
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Delete or archive a Signal post.
    When permanent=True (default), removes the record and its associations completely from the database.
    """
    _require_moderator(current_user)

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    if signal.author_id != current_user.id and not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="You can only delete your own Signal posts.",
        )

    if permanent:
        db.query(SignalBookmark).filter(SignalBookmark.signal_id == signal_id).delete(synchronize_session=False)
        db.query(SignalLike).filter(SignalLike.signal_id == signal_id).delete(synchronize_session=False)
        db.query(SignalComment).filter(SignalComment.signal_id == signal_id).delete(synchronize_session=False)
        db.delete(signal)
        db.commit()
        logger.info(f"Signal permanently deleted: id={signal_id} by user={current_user.email}")
        return {"status": "success", "message": "Signal has been permanently deleted."}
    else:
        signal.status = "archived"
        db.commit()
        logger.info(f"Signal archived: id={signal.id} by user={current_user.email}")
        return {"status": "success", "message": "Signal has been archived."}


# ---------------------------------------------------------------------------
# Like endpoints  (authenticated users)
# ---------------------------------------------------------------------------

@router.post("/{signal_id}/like")
def toggle_like(
    signal_id:    int,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Toggle the current user's like on a Signal post.

    - First call  → creates a SignalLike, awards +2 chops to the user,
                     increments signal.like_count.
    - Second call → removes the SignalLike, deducts 2 chops,
                     decrements signal.like_count.

    Returns the new like state and the user's updated total_chops.
    """
    signal = db.query(Signal).filter(
        Signal.id     == signal_id,
        Signal.status == "published",
    ).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    existing_like = db.query(SignalLike).filter(
        SignalLike.signal_id == signal_id,
        SignalLike.user_id   == current_user.id,
    ).first()

    if existing_like:
        # ── Unlike ────────────────────────────────────────────────────────────
        chops_to_deduct = existing_like.chops_awarded

        db.delete(existing_like)

        signal.like_count              = max(0, (signal.like_count or 0) - 1)
        _keep_edit_date(signal)  # a counter changed, not the post
        current_user.total_chops       = max(0, (current_user.total_chops or 0) - chops_to_deduct)
        current_user.signal_like_chops = max(0, (current_user.signal_like_chops or 0) - chops_to_deduct)

        db.commit()

        logger.info(
            f"Signal unliked: signal={signal_id} user={current_user.id} "
            f"chops_deducted={chops_to_deduct}"
        )
        return {
            "status":       "success",
            "liked":        False,
            "like_count":   signal.like_count,
            "total_chops":  current_user.total_chops,
            "message":      "Like removed.",
        }

    else:
        # ── Like ──────────────────────────────────────────────────────────────
        new_like = SignalLike(
            user_id       = current_user.id,
            signal_id     = signal_id,
            chops_awarded = LIKE_CHOPS,
        )
        db.add(new_like)

        signal.like_count              = (signal.like_count or 0) + 1
        _keep_edit_date(signal)  # a counter changed, not the post
        current_user.total_chops       = (current_user.total_chops or 0) + LIKE_CHOPS
        current_user.signal_like_chops = (current_user.signal_like_chops or 0) + LIKE_CHOPS

        db.commit()

        logger.info(
            f"Signal liked: signal={signal_id} user={current_user.id} "
            f"chops_awarded={LIKE_CHOPS}"
        )
        return {
            "status":       "success",
            "liked":        True,
            "like_count":   signal.like_count,
            "total_chops":  current_user.total_chops,
            "message":      f"Signal liked! +{LIKE_CHOPS} chops awarded.",
        }


@router.post("/{signal_id}/bookmark")
def toggle_bookmark(
    signal_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Toggle saving/bookmarking a published Signal post for the authenticated reader."""
    signal = db.query(Signal).filter(
        Signal.id == signal_id,
        Signal.status == "published",
    ).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    existing = db.query(SignalBookmark).filter(
        SignalBookmark.signal_id == signal_id,
        SignalBookmark.user_id == current_user.id,
    ).first()
    if existing:
        db.delete(existing)
        db.commit()
        return {"status": "success", "bookmarked": False, "message": "Removed from Saved."}

    db.add(SignalBookmark(user_id=current_user.id, signal_id=signal_id))
    db.commit()
    return {"status": "success", "bookmarked": True, "message": "Saved to your library."}


# ---------------------------------------------------------------------------
# Comment endpoints  (authenticated users)
# ---------------------------------------------------------------------------

@router.get("/{signal_id}/comments")
def list_comments(
    signal_id: int,
    response:  Response,
    page:      int = Query(default=1, ge=1),
    limit:     int = Query(default=20, ge=1, le=100),
    db:        Session = Depends(get_db),
):
    """
    Return a paginated list of top-level comments for a Signal post,
    each carrying its first-level replies inline.

    Soft-deleted comments are included so thread structure is preserved,
    but their content is replaced with "[deleted]" by the formatter.
    """
    response.headers["Cache-Control"] = "no-store"

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    # Fetch only top-level comments; replies are loaded via relationship.
    # joinedload both `user` (this comment's author) and `replies.user`
    # (each reply's author) up front — without this, SQLAlchemy lazy-loads
    # the author separately for every comment AND every reply individually,
    # turning a single request into 1 + 2*N queries on a busy thread.
    query = db.query(SignalComment).options(
        joinedload(SignalComment.user),
        joinedload(SignalComment.replies).joinedload(SignalComment.user),
    ).filter(
        SignalComment.signal_id         == signal_id,
        SignalComment.parent_comment_id == None,   # noqa: E711 — SQLAlchemy requires `==`
    )

    total    = query.count()
    comments = (
        query
        .order_by(SignalComment.created_at.asc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    return {
        "comments":    [_format_comment(c) for c in comments],
        "total":       total,
        "page":        page,
        "limit":       limit,
        "total_pages": (total + limit - 1) // limit,
    }


@router.post("/{signal_id}/comments", status_code=201)
def create_comment(
    signal_id:    int,
    payload:      SignalCommentCreate,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Post a comment on a Signal.

    - Any authenticated user may comment.
    - Supports one level of threading via parent_comment_id.
    - Awards +5 chops to the commenter on creation.
    - Increments signal.comment_count.
    """
    signal = db.query(Signal).filter(
        Signal.id     == signal_id,
        Signal.status == "published",
    ).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    if not payload.content or not payload.content.strip():
        raise HTTPException(status_code=400, detail="Comment content cannot be empty.")

    # Validate parent comment belongs to the same signal
    if payload.parent_comment_id is not None:
        parent = db.query(SignalComment).filter(
            SignalComment.id        == payload.parent_comment_id,
            SignalComment.signal_id == signal_id,
            SignalComment.is_deleted == False,   # noqa: E712
        ).first()
        if not parent:
            raise HTTPException(
                status_code=404,
                detail="Parent comment not found on this Signal.",
            )

    comment = SignalComment(
        signal_id         = signal_id,
        user_id           = current_user.id,
        parent_comment_id = payload.parent_comment_id,
        content           = payload.content.strip(),
        chops_awarded     = COMMENT_CHOPS,
    )
    db.add(comment)

    # Award chops and update counters
    signal.comment_count               = (signal.comment_count or 0) + 1
    _keep_edit_date(signal)  # a counter changed, not the post
    current_user.total_chops           = (current_user.total_chops or 0) + COMMENT_CHOPS
    current_user.signal_comment_chops  = (current_user.signal_comment_chops or 0) + COMMENT_CHOPS

    db.commit()
    db.refresh(comment)

    logger.info(
        f"Comment created: id={comment.id} signal={signal_id} "
        f"user={current_user.id} chops_awarded={COMMENT_CHOPS}"
    )
    return {
        **_format_comment(comment),
        "total_chops": current_user.total_chops,
        "message":     f"Comment posted! +{COMMENT_CHOPS} chops awarded.",
    }


@router.patch("/{signal_id}/comments/{comment_id}")
def update_comment(
    signal_id:    int,
    comment_id:   int,
    payload:      SignalCommentUpdate,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Edit the content of an existing comment.

    - Only the comment's author may edit it.
    - is_edited and edited_at are updated automatically.
    - Deleted comments cannot be edited.
    """
    comment = db.query(SignalComment).filter(
        SignalComment.id        == comment_id,
        SignalComment.signal_id == signal_id,
    ).first()

    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found.")

    if comment.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot edit a deleted comment.")

    if comment.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only edit your own comments.")

    if not payload.content or not payload.content.strip():
        raise HTTPException(status_code=400, detail="Comment content cannot be empty.")

    comment.content   = payload.content.strip()
    comment.is_edited = True
    comment.edited_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(comment)

    return _format_comment(comment)


@router.delete("/{signal_id}/comments/{comment_id}", status_code=200)
def delete_comment(
    signal_id:    int,
    comment_id:   int,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Soft-delete a comment.

    - Authors may delete their own comments.
    - Moderators and admins may delete any comment.
    - The record is preserved (is_deleted=True, content="[deleted]") so that
      threaded replies are not orphaned.
    - Chops awarded at comment-time are deducted from the author's balance.
    - signal.comment_count is decremented.
    """
    comment = db.query(SignalComment).filter(
        SignalComment.id        == comment_id,
        SignalComment.signal_id == signal_id,
    ).first()

    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found.")

    if comment.is_deleted:
        raise HTTPException(status_code=400, detail="Comment is already deleted.")

    is_own_comment = comment.user_id == current_user.id
    is_moderator = (
        getattr(current_user, "role", None) in (UserRole.MODERATOR.value, "moderator", "admin", "staff")
        or bool(getattr(current_user, "is_admin", False))
        or bool(getattr(current_user, "is_staff", False))
        or bool(getattr(current_user, "is_partner", False))
    )
    if not is_own_comment and not is_moderator and not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to delete this comment.",
        )

    # Retrieve the comment author to deduct chops (may differ from current_user)
    comment_author = db.query(User).filter(User.id == comment.user_id).first()
    chops_to_deduct = comment.chops_awarded or COMMENT_CHOPS

    # Soft-delete: preserve thread shape, clear sensitive content
    comment.is_deleted = True
    comment.content    = "[deleted]"

    # Deduct chops from the original commenter
    if comment_author:
        comment_author.total_chops           = max(0, (comment_author.total_chops or 0) - chops_to_deduct)
        comment_author.signal_comment_chops  = max(0, (comment_author.signal_comment_chops or 0) - chops_to_deduct)

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if signal:
        signal.comment_count = max(0, (signal.comment_count or 0) - 1)
        _keep_edit_date(signal)  # a counter changed, not the post

    db.commit()

    logger.info(
        f"Comment soft-deleted: id={comment_id} signal={signal_id} "
        f"deleted_by={current_user.id} chops_deducted={chops_to_deduct}"
    )
    return {
        "status":  "success",
        "message": "Comment deleted.",
    }


# ---------------------------------------------------------------------------
# Moderator / admin management endpoints
# ---------------------------------------------------------------------------

@router.get("/manage/all")
def list_all_signals_for_moderator(
    response: Response,
    page:   int           = Query(default=1, ge=1),
    limit:  int           = Query(default=10, ge=1, le=50),
    status: Optional[str] = Query(default=None),
    current_user: User    = Depends(get_current_user),
    db:     Session       = Depends(get_db),
):
    """
    Return all Signals regardless of status — for the moderator dashboard.

    A moderator sees only their own posts across all statuses.
    An admin sees every post across all statuses.
    """
    response.headers["Cache-Control"] = "no-store"

    _require_moderator(current_user)

    query = db.query(Signal).options(joinedload(Signal.author))

    if not current_user.is_admin:
        # Moderators see only their own signals
        query = query.filter(Signal.author_id == current_user.id)

    if status and status in VALID_STATUSES:
        query = query.filter(Signal.status == status)

    total   = query.count()
    signals = (
        query
        .order_by(desc(Signal.created_at))
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    return {
        "signals":     [_format_signal(s, current_user_id=current_user.id, db=db) for s in signals],
        "total":       total,
        "page":        page,
        "limit":       limit,
        "total_pages": (total + limit - 1) // limit,
    }


@router.get("/manage/{signal_id}")
def get_signal_for_edit(
    signal_id:    int,
    response:     Response,
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Return a single Signal by id, regardless of status — for the editor.

    Unlike the public GET /{slug} endpoint, this works for drafts and
    archived posts (which have no meaningful public route) and is scoped
    to the requester:
      - Authors may fetch their own post in any status.
      - Admins may fetch any post.
      - Moderators requesting another author's post get 403, matching the
        same ownership rule enforced on update/delete.

    Registered before /manage/{signal_id}/feature and /pin below is fine —
    FastAPI dispatches by path template, and those routes have an extra
    path segment, so there's no ambiguity with this one.
    """
    response.headers["Cache-Control"] = "no-store"

    _require_moderator(current_user)

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    if signal.author_id != current_user.id and not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="You can only edit your own Signal posts.",
        )

    return _format_signal(signal, current_user_id=current_user.id, db=db)


@router.patch("/manage/{signal_id}/feature")
def toggle_featured(
    signal_id:    int,
    replace_id:   Optional[int] = Query(
        default=None,
        description="If the featured cap is already reached, the id of a "
                    "currently-featured post to unfeature in the same "
                    "request as this one is featured.",
    ),
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Toggle the is_featured flag on a Signal.

    - Moderators may feature/unfeature their own posts; admins may do so
      for any post — matching the ownership rule on update/delete.
    - Unfeaturing always succeeds.
    - Featuring while MAX_FEATURED posts are already featured returns
      HTTP 409 with the current featured list, unless `replace_id` is
      supplied to swap one out atomically.
    """
    _require_moderator(current_user)

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    if signal.author_id != current_user.id and not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="You can only feature your own Signal posts.",
        )

    want_featured = not signal.is_featured
    _apply_capped_flag_change(
        signal, "is_featured", want_featured, db,
        max_count=MAX_FEATURED, noun="featured", verb="feature", replace_id=replace_id,
    )
    db.commit()
    db.refresh(signal)

    state = "featured" if signal.is_featured else "unfeatured"
    logger.info(f"Signal {state}: id={signal.id} by user={current_user.email}")
    return {
        "status":      "success",
        "is_featured": signal.is_featured,
        "message":     f"Signal has been {state}.",
    }


@router.patch("/manage/{signal_id}/pin")
def toggle_pinned(
    signal_id:    int,
    replace_id:   Optional[int] = Query(
        default=None,
        description="If a post is already pinned, its id — to unpin it in "
                    "the same request as this one is pinned.",
    ),
    current_user: User    = Depends(get_current_user),
    db:           Session = Depends(get_db),
):
    """
    Toggle the is_pinned flag on a Signal — the single "hero slot" shown
    at the top of the /blog homepage.

    - Moderators may pin/unpin their own posts; admins may do so for any
      post — matching the ownership rule on update/delete. (Previously
      admin-only; opened up to moderators as part of this feature.)
    - Unpinning always succeeds.
    - Pinning while a post is already pinned (MAX_PINNED = 1, so this is
      effectively "any time another post holds the slot") returns HTTP 409
      with that post's info, unless `replace_id` confirms swapping it out.
    """
    _require_moderator(current_user)

    signal = db.query(Signal).filter(Signal.id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found.")

    if signal.author_id != current_user.id and not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="You can only pin your own Signal posts.",
        )

    want_pinned = not signal.is_pinned
    _apply_capped_flag_change(
        signal, "is_pinned", want_pinned, db,
        max_count=MAX_PINNED, noun="pinned", verb="pin", replace_id=replace_id,
    )
    db.commit()
    db.refresh(signal)

    state = "pinned" if signal.is_pinned else "unpinned"
    logger.info(f"Signal {state}: id={signal.id} by user={current_user.email}")
    return {
        "status":    "success",
        "is_pinned": signal.is_pinned,
        "message":   f"Signal has been {state}.",
    }