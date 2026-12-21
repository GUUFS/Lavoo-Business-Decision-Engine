"""
Build Room "Most Respected" leaderboard service.

Ranks real, active members by peer engagement received on their public Build Room
posts using weighted, anti-gaming signals from the canonical relational tables
(never denormalized counters that include self-actions or Voo AI replies).

Weights (Option 2 with poll votes included):
  - Spices / Quotes : 3.0 per distinct peer who spiced the post
  - Replies         : 2.0 per distinct peer replier per post (prevents thread-spam gaming)
  - Bookmarks       : 2.0 per distinct peer who saved the post
  - Cooked          : 1.0 per distinct peer who cooked the post
  - Poll votes      : 0.5 per distinct peer who voted on a poll post
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Union

from sqlalchemy import Float, case, func, literal, or_, union_all
from sqlalchemy.orm import Session, aliased

from database.pg_models import (
    CommunityDiscussion,
    DiscussionBookmark,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    SavedItem,
    User,
)

RESPECT_WEIGHTS: Dict[str, float] = {
    "spiced": 3.0,
    "replies": 2.0,
    "bookmarks": 2.0,
    "cooked": 1.0,
    "poll_votes": 0.5,
}

_WINDOW_DAYS: Dict[str, Optional[int]] = {
    "all_time": None,
    "30d": 30,
    "7d": 7,
}


def non_bot_active_user_filters() -> tuple:
    """Shared SQLAlchemy filter clauses excluding inactive, bot, and Voo accounts."""
    return (
        User.is_active == True,
        (User.is_bot == False) | (User.is_bot.is_(None)),
        func.lower(func.coalesce(User.username, "")) != "voo",
        func.lower(func.coalesce(User.username, "")) != "vooangle",
        func.lower(func.coalesce(User.name, "")) != "voo",
        func.lower(func.coalesce(User.name, "")) != "voo angle",
        func.lower(func.coalesce(User.name, "")) != "voo's angle",
        func.coalesce(User.email, "") != "voo@lavoo.io",
    )


def _window_cutoff(window: str) -> Optional[datetime]:
    """Resolve rolling-window string to a UTC cutoff datetime, or None for all-time."""
    if window not in _WINDOW_DAYS:
        raise ValueError(f"Unsupported window: {window!r}")
    days = _WINDOW_DAYS[window]
    if days is None:
        return None
    return datetime.now(timezone.utc) - timedelta(days=days)


def _clean_score(raw_score: Any) -> Union[int, float]:
    """Format floating sum cleanly as int when whole, else 1-decimal float."""
    val = round(float(raw_score or 0.0), 1)
    return int(val) if val.is_integer() else val


def _public_post_filters(disc_model) -> tuple:
    """Only public Build Room discussions contribute to public respect rankings."""
    return (
        or_(disc_model.visibility == "public", disc_model.visibility.is_(None)),
    )


def _signal_branch(
    db: Session,
    *,
    kind: str,
    source_from,
    orig_disc,
    actor_user_ids_sq,
    discussion_col,
    actor_col,
    created_col,
    cutoff: Optional[datetime],
    extra_filters: tuple = (),
):
    """
    Build one deduplicated (author_id, discussion_id, actor_id, kind, weight, event_at)
    branch excluding self-engagement, private posts, and bot/inactive users.
    """
    query = (
        db.query(
            orig_disc.user_id.label("author_id"),
            orig_disc.id.label("discussion_id"),
            actor_col.label("actor_id"),
            literal(kind).label("kind"),
            literal(float(RESPECT_WEIGHTS[kind]), type_=Float).label("weight"),
            func.max(created_col).label("event_at"),
        )
        .select_from(source_from)
        .join(orig_disc, discussion_col == orig_disc.id)
        .filter(
            *_public_post_filters(orig_disc),
            actor_col != orig_disc.user_id,
            actor_col.in_(db.query(actor_user_ids_sq.c.id)),
            *extra_filters,
        )
    )
    if cutoff is not None:
        query = query.filter(created_col >= cutoff)

    return query.group_by(orig_disc.user_id, orig_disc.id, actor_col).statement


def compute_most_respected(
    db: Session,
    *,
    limit: int = 10,
    window: str = "all_time",
) -> List[Dict[str, Any]]:
    """
    Return top Build Room members ranked by weighted peer engagement on their public posts.

    Tie-breakers:
      1. Weighted engagement_score DESC
      2. Distinct engaged peers across all signals DESC
      3. Total deduplicated peer interactions DESC
      4. Public post count DESC
      5. Most recent peer engagement timestamp DESC
      6. Account creation date ASC
    """
    cutoff = _window_cutoff(window)
    actor_user_ids_sq = (
        db.query(User.id.label("id"))
        .filter(*non_bot_active_user_filters())
        .subquery("active_human_users")
    )

    orig_disc = aliased(CommunityDiscussion, name="orig_disc")
    spice_disc = aliased(CommunityDiscussion, name="spice_disc")

    # Deduplicate DiscussionBookmark and legacy/generic SavedItem rows before counting.
    bm_raw = union_all(
        db.query(
            DiscussionBookmark.discussion_id.label("discussion_id"),
            DiscussionBookmark.user_id.label("user_id"),
            DiscussionBookmark.created_at.label("created_at"),
        ).statement,
        db.query(
            SavedItem.item_id.label("discussion_id"),
            SavedItem.user_id.label("user_id"),
            SavedItem.created_at.label("created_at"),
        )
        .filter(SavedItem.item_type.in_(("discussion", "post")))
        .statement,
    ).alias("raw_bookmarks")

    branches = [
        _signal_branch(
            db,
            kind="spiced",
            source_from=spice_disc,
            orig_disc=orig_disc,
            actor_user_ids_sq=actor_user_ids_sq,
            discussion_col=spice_disc.quoted_discussion_id,
            actor_col=spice_disc.user_id,
            created_col=spice_disc.created_at,
            cutoff=cutoff,
            extra_filters=(spice_disc.quoted_discussion_id.isnot(None),),
        ),
        _signal_branch(
            db,
            kind="replies",
            source_from=DiscussionReply,
            orig_disc=orig_disc,
            actor_user_ids_sq=actor_user_ids_sq,
            discussion_col=DiscussionReply.discussion_id,
            actor_col=DiscussionReply.user_id,
            created_col=DiscussionReply.created_at,
            cutoff=cutoff,
        ),
        _signal_branch(
            db,
            kind="bookmarks",
            source_from=bm_raw,
            orig_disc=orig_disc,
            actor_user_ids_sq=actor_user_ids_sq,
            discussion_col=bm_raw.c.discussion_id,
            actor_col=bm_raw.c.user_id,
            created_col=bm_raw.c.created_at,
            cutoff=cutoff,
        ),
        _signal_branch(
            db,
            kind="cooked",
            source_from=DiscussionLike,
            orig_disc=orig_disc,
            actor_user_ids_sq=actor_user_ids_sq,
            discussion_col=DiscussionLike.discussion_id,
            actor_col=DiscussionLike.user_id,
            created_col=DiscussionLike.created_at,
            cutoff=cutoff,
        ),
        _signal_branch(
            db,
            kind="poll_votes",
            source_from=DiscussionPollVote,
            orig_disc=orig_disc,
            actor_user_ids_sq=actor_user_ids_sq,
            discussion_col=DiscussionPollVote.discussion_id,
            actor_col=DiscussionPollVote.user_id,
            created_col=DiscussionPollVote.created_at,
            cutoff=cutoff,
        ),
    ]

    events = union_all(*branches).alias("respect_events")

    def _kind_count(kind_name: str):
        return func.sum(case((events.c.kind == kind_name, 1), else_=0))

    agg = (
        db.query(
            events.c.author_id.label("author_id"),
            func.sum(events.c.weight).label("engagement_score"),
            func.count(func.distinct(events.c.actor_id)).label("unique_engaged_peers"),
            func.count().label("total_interactions"),
            _kind_count("spiced").label("spiced_count"),
            _kind_count("replies").label("replies_count"),
            _kind_count("bookmarks").label("bookmarks_count"),
            _kind_count("cooked").label("cooked_count"),
            _kind_count("poll_votes").label("poll_votes_count"),
            func.max(events.c.event_at).label("latest_engagement_at"),
        )
        .group_by(events.c.author_id)
        .subquery("respect_agg")
    )

    post_counts = (
        db.query(
            CommunityDiscussion.user_id.label("author_id"),
            func.count(CommunityDiscussion.id).label("post_count"),
        )
        .filter(*_public_post_filters(CommunityDiscussion))
        .group_by(CommunityDiscussion.user_id)
        .subquery("public_post_counts")
    )

    rows = (
        db.query(
            User,
            agg.c.engagement_score,
            agg.c.unique_engaged_peers,
            agg.c.total_interactions,
            agg.c.spiced_count,
            agg.c.replies_count,
            agg.c.bookmarks_count,
            agg.c.cooked_count,
            agg.c.poll_votes_count,
            func.coalesce(post_counts.c.post_count, 0).label("post_count"),
        )
        .join(agg, agg.c.author_id == User.id)
        .outerjoin(post_counts, post_counts.c.author_id == User.id)
        .filter(
            *non_bot_active_user_filters(),
            agg.c.engagement_score > 0,
        )
        .order_by(
            agg.c.engagement_score.desc(),
            agg.c.unique_engaged_peers.desc(),
            agg.c.total_interactions.desc(),
            func.coalesce(post_counts.c.post_count, 0).desc(),
            agg.c.latest_engagement_at.desc(),
            User.created_at.asc(),
        )
        .limit(limit)
        .all()
    )

    return [
        {
            "rank": idx + 1,
            "user_id": user.id,
            "name": user.name,
            "username": user.username,
            "is_staff": bool(
                getattr(user, "is_staff", False)
                or getattr(user, "is_admin", False)
                or (getattr(user, "role", "") or "").lower() in ("admin", "moderator", "lavoo_team")
            ),
            "total_chops": user.total_chops or 0,
            "engagement_score": _clean_score(engagement_score),
            "unique_engaged_peers": int(unique_engaged_peers or 0),
            "total_interactions": int(total_interactions or 0),
            "post_count": int(post_count or 0),
            "breakdown": {
                "spiced": int(spiced_count or 0),
                "replies": int(replies_count or 0),
                "bookmarks": int(bookmarks_count or 0),
                "cooked": int(cooked_count or 0),
                "poll_votes": int(poll_votes_count or 0),
            },
            "joined_at": user.created_at.isoformat() if user.created_at else None,
        }
        for idx, (
            user,
            engagement_score,
            unique_engaged_peers,
            total_interactions,
            spiced_count,
            replies_count,
            bookmarks_count,
            cooked_count,
            poll_votes_count,
            post_count,
        ) in enumerate(rows)
    ]
