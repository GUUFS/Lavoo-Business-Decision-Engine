"""
Which Build Room posts Google may index (SEO tickets 2, ticket 1).

A post is indexable only when ALL of these are true:
  - it is public (not "tagged only") and not flagged off-topic by an admin;
  - it has an answer: Voo's Angle or at least one reply;
  - the post and its answers have at least MIN_INDEX_WORDS words together.

Posts that fail stay visible to members, but the page says "noindex, follow"
and the sitemap leaves them out. The page and the sitemap both read the
result from here, so the rule lives in one place.
"""
import re

from sqlalchemy.orm import Session

from database.pg_models import CommunityDiscussion, DiscussionReply

# The one number to tune: words across the post and its answers.
MIN_INDEX_WORDS = 150

# Tags and markdown symbols are not words.
_TAGS = re.compile(r"<[^>]+>")
_SYMBOLS = re.compile(r"[#*_>`~\[\]()|-]+")


def count_words(*texts: str | None) -> int:
    """Words in the given texts, ignoring HTML tags and markdown symbols."""
    total = 0
    for text in texts:
        if not text:
            continue
        # 1. Remove tags and symbols, then 2. count what is left.
        plain = _SYMBOLS.sub(" ", _TAGS.sub(" ", text))
        total += len(plain.split())
    return total


def is_indexable(post: CommunityDiscussion, reply_texts: list[str]) -> bool:
    """The rule (see the top of this file) for one post and its replies' text."""
    # 1. Private or off-topic posts are never indexed.
    if (post.visibility or "public") != "public" or bool(getattr(post, "off_topic", False)):
        return False
    # 2. It needs an answer (Voo's Angle is a reply too).
    if not reply_texts and not post.voo_reply_id:
        return False
    # 3. Enough words across the post and its answers.
    return count_words(post.title, post.content, *reply_texts) >= MIN_INDEX_WORDS


def indexable_posts(db: Session, limit: int = 1000) -> list[dict]:
    """Every indexable post (newest first) for the sitemap: id, title and dates."""
    # 1. The public, on-topic posts.
    posts = (
        db.query(CommunityDiscussion)
        .filter(CommunityDiscussion.visibility == "public")
        .filter(CommunityDiscussion.off_topic.isnot(True))
        .order_by(CommunityDiscussion.created_at.desc())
        .limit(limit)
        .all()
    )
    if not posts:
        return []
    # 2. Their replies' text, in one query.
    replies: dict[int, list[str]] = {}
    rows = (
        db.query(DiscussionReply.discussion_id, DiscussionReply.content)
        .filter(DiscussionReply.discussion_id.in_([p.id for p in posts]))
        .all()
    )
    for discussion_id, content in rows:
        replies.setdefault(discussion_id, []).append(content or "")
    # 3. Keep the ones that pass the rule.
    return [
        {
            "id": p.id,
            "title": p.title,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "updated_at": (p.updated_at or p.created_at).isoformat() if (p.updated_at or p.created_at) else None,
        }
        for p in posts
        if is_indexable(p, replies.get(p.id, []))
    ]
