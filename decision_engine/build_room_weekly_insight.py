"""
Build Room Weekly Insight Engine (NVIDIA NIM Primary).

Computes a deterministic 7-day (expanding to 14/30d when volume is low) Build Room
execution and community engagement snapshot from PostgreSQL, then uses NVIDIA NIM
(`nvidia/nemotron-3-ultra-550b-a55b` primary, Grok fallback) to synthesize one
punchy, honest sidebar insight paired with a matching topic CTA.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import inspect, or_
from sqlalchemy.orm import Session

from database.pg_models import (
    BuildRoomWeeklyInsight,
    BusinessAnalysis,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionReply,
    User,
)
from decision_engine.voo_llm import call_voo_llm, clean_dashes, parse_json_object

logger = logging.getLogger(__name__)

LOW_VOLUME_THRESHOLD = 5
_WEEKLY_INSIGHT_CACHE: Dict[str, Any] = {"week_key": None, "data": None, "expires_at": 0.0}
_INFLIGHT_WEEKS: set = set()
_INFLIGHT_LOCK = threading.Lock()
_OFF_TOPIC_COL_CACHE: Dict[int, bool] = {}

TOPIC_ALIASES: Dict[str, str] = {
    "reflection": "reflections",
    "reflections": "reflections",
    "what-worked": "what-worked",
    "what_worked": "what-worked",
    "whatworked": "what-worked",
    "question": "questions",
    "questions": "questions",
    "ask-the-community": "questions",
    "decision-help": "questions",
    "tool-recommendation": "tool-recommendations",
    "tool-recommendations": "tool-recommendations",
    "tool_recommendations": "tool-recommendations",
    "collaboration": "collaboration-offers",
    "collaboration-offers": "collaboration-offers",
    "collaboration_offers": "collaboration-offers",
    "shared-win": "shared-wins",
    "shared-wins": "shared-wins",
    "shared_wins": "shared-wins",
    "resource": "resources",
    "resources": "resources",
    "poll": "poll",
    "polls": "poll",
    "discussion": "general",
    "general": "general",
    "spiced": "general",
}

ALLOWED_CTA_TOPICS: Tuple[str, ...] = (
    "reflections",
    "questions",
    "what-worked",
    "tool-recommendations",
    "collaboration-offers",
    "shared-wins",
    "resources",
    "poll",
)

CTA_DEFAULT_LABELS: Dict[str, str] = {
    "reflections": "Add Reflection",
    "questions": "Ask the Room",
    "what-worked": "Share What Worked",
    "tool-recommendations": "Recommend a Tool",
    "collaboration-offers": "Post a Collab",
    "shared-wins": "Share a Win",
    "resources": "Share a Resource",
    "poll": "Start a Poll",
}

BUILD_ROOM_WEEKLY_SYSTEM_PROMPT = """IDENTITY

You are Voo, Lavoo's sharp community intelligence analyst for The Build Room.
You are writing "THIS WEEK'S INSIGHT" — one compact card in The Build Room's right sidebar (~270px wide).

YOUR TASK

Inspect the verified Build Room weekly metrics and top public founder threads in the JSON snapshot.
Choose the single sharpest, genuinely helpful insight from THIS week's builder behavior and pair it with the best matching Build Room topic CTA.

HARD RULES

- HONEST EVIDENCE ONLY: Cite ONLY facts and numbers explicitly present in the JSON snapshot. NEVER invent percentages, multipliers, or Chops earnings comparisons if not directly supported.
- LOW-VOLUME AWARENESS: If `low_volume_7d` is true, do NOT dramatize small-count swings (e.g. "surged 200%"); instead highlight the sharpest recurring discussion theme or verified behavioral takeaway cleanly.
- STRICT FORMAT & LENGTH: Output 25 to 42 words total in 2 short sentences (single paragraph, zero line breaks, zero bullet points).
- HIGHLIGHT PHRASE: Include `"highlight_phrase"` set to an exact 1-to-4 word phrase that appears verbatim inside `"insight"` (it will be styled bold white in the dark sidebar card).
- ANTI-REPETITION: `previous_weekly_insights` shows recently published weekly insights. NEVER repeat the same opening structure, angle, or copy from those previous weeks.
- MATCHING CTA: Pick `"cta_topic"` strictly from: reflections, questions, what-worked, tool-recommendations, collaboration-offers, shared-wins, resources, poll. Choose a short 2-to-4 word `"cta_label"` that matches both the insight and `"cta_topic"`.
- CLEAN PUNCTUATION: Plain English, zero corporate buzzwords, zero em dashes and zero en dashes (use commas, colons, parentheses, or periods).

OUTPUT JSON ONLY

{
  "insight": "25 to 42 words in 2 tight sentences grounded strictly in this week's snapshot.",
  "highlight_phrase": "Exact 1-to-4 word substring present verbatim inside `insight`",
  "angle": "short_snake_case_angle_name",
  "cta_label": "Add Reflection | Ask the Room | Share What Worked | Recommend a Tool | Post a Collab | Share a Win | Share a Resource | Start a Poll",
  "cta_topic": "one of: reflections, questions, what-worked, tool-recommendations, collaboration-offers, shared-wins, resources, poll",
  "supporting_stat_note": "Brief internal note naming the exact snapshot metric or theme behind this choice"
}
"""


def current_iso_week_key(now: Optional[datetime] = None) -> str:
    """Return canonical ISO week identifier in UTC (e.g. '2026-W50')."""
    dt = _as_utc(now) or datetime.now(timezone.utc)
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def invalidate_weekly_insight_cache() -> None:
    _WEEKLY_INSIGHT_CACHE["week_key"] = None
    _WEEKLY_INSIGHT_CACHE["data"] = None
    _WEEKLY_INSIGHT_CACHE["expires_at"] = 0.0


def ensure_weekly_insight_table(db: Session) -> None:
    """Safely ensure build_room_weekly_insights exists without breaking active transactions."""
    try:
        bind = db.get_bind()
        if bind is not None:
            BuildRoomWeeklyInsight.__table__.create(bind=bind, checkfirst=True)
    except Exception as exc:
        logger.debug("[WeeklyInsight] ensure table skipped: %s", exc)


def _has_off_topic_column(db: Session) -> bool:
    try:
        bind = db.get_bind()
        if bind is None:
            return False
        key = id(bind)
        if key in _OFF_TOPIC_COL_CACHE:
            return _OFF_TOPIC_COL_CACHE[key]
        cols = {c["name"] for c in inspect(bind).get_columns("community_discussions")}
        has_col = "off_topic" in cols
        _OFF_TOPIC_COL_CACHE[key] = has_col
        return has_col
    except Exception:
        return False


def _normalize_topic_slug(channel_slug: Optional[str], post_type: Optional[str], has_poll: bool = False) -> str:
    if has_poll:
        return "poll"
    for candidate in (post_type, channel_slug):
        norm = (candidate or "").strip().lower()
        if norm in TOPIC_ALIASES:
            return TOPIC_ALIASES[norm]
    return "general"


def _normalize_cta_topic(raw_topic: Optional[str]) -> str:
    norm = (raw_topic or "").strip().lower()
    mapped = TOPIC_ALIASES.get(norm, norm)
    if mapped in ALLOWED_CTA_TOPICS:
        return mapped
    return "reflections"


def _extract_bottleneck_title(raw_bottleneck: Any) -> str:
    if isinstance(raw_bottleneck, dict):
        return str(raw_bottleneck.get("title") or raw_bottleneck.get("description") or "").strip()
    if isinstance(raw_bottleneck, str):
        raw = raw_bottleneck.strip()
        if not raw:
            return ""
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return str(parsed.get("title") or parsed.get("description") or "").strip()
        except Exception:
            pass
        return raw
    return ""


def _summarize_posts_window(rows: List[Tuple[CommunityDiscussion, Optional[str], Optional[str], Optional[bool], Optional[str]]]) -> Dict[str, Any]:
    """Compute topic, verification, and question metrics over a window of public posts."""
    by_topic_acc: Dict[str, Dict[str, Any]] = {}
    verified_stats = {"count": 0, "replies": 0, "likes": 0, "spices": 0, "chops_gifted": 0}
    unlinked_stats = {"count": 0, "replies": 0, "likes": 0, "spices": 0, "chops_gifted": 0}
    questions_stats = {"count": 0, "resolved": 0, "unanswered": 0, "total_replies": 0}
    scored_discussions: List[Tuple[int, Dict[str, Any]]] = []

    for disc, ch_slug, _ch_name, _is_bot, _username in rows:
        has_poll = bool(getattr(disc, "poll_data", None))
        topic = _normalize_topic_slug(ch_slug, getattr(disc, "post_type", None), has_poll=has_poll)
        replies = int(getattr(disc, "reply_count", 0) or 0)
        likes = int(getattr(disc, "like_count", 0) or 0)
        spices = int(getattr(disc, "spice_count", 0) or 0)
        chops = int(getattr(disc, "chops_gifted", 0) or 0)

        bucket = by_topic_acc.setdefault(
            topic,
            {"posts": 0, "replies": 0, "likes": 0, "spices": 0, "chops_gifted": 0},
        )
        bucket["posts"] += 1
        bucket["replies"] += replies
        bucket["likes"] += likes
        bucket["spices"] += spices
        bucket["chops_gifted"] += chops

        has_verified = bool(getattr(disc, "analysis_id", None) or getattr(disc, "mission_task", None))
        target_group = verified_stats if has_verified else unlinked_stats
        target_group["count"] += 1
        target_group["replies"] += replies
        target_group["likes"] += likes
        target_group["spices"] += spices
        target_group["chops_gifted"] += chops

        if topic == "questions":
            questions_stats["count"] += 1
            if getattr(disc, "is_resolved", False):
                questions_stats["resolved"] += 1
            if replies == 0:
                questions_stats["unanswered"] += 1
            questions_stats["total_replies"] += replies

        eng_score = replies * 3 + likes * 2 + spices * 3 + chops
        snippet = clean_dashes(" ".join((disc.content or "").split()))[:160]
        scored_discussions.append(
            (
                eng_score,
                {
                    "topic": topic,
                    "title": clean_dashes((disc.title or "").strip())[:100],
                    "snippet": snippet,
                    "replies": replies,
                    "likes": likes,
                    "spices": spices,
                    "chops_gifted": chops,
                    "has_verified_checkup": has_verified,
                },
            )
        )

    def _finalize_group(grp: Dict[str, int]) -> Dict[str, Any]:
        c = max(grp["count"], 1) if grp["count"] else 0
        return {
            "count": grp["count"],
            "avg_replies": round(grp["replies"] / c, 2) if c else 0.0,
            "avg_likes": round(grp["likes"] / c, 2) if c else 0.0,
            "avg_spices": round(grp["spices"] / c, 2) if c else 0.0,
            "avg_chops_gifted": round(grp["chops_gifted"] / c, 2) if c else 0.0,
        }

    by_topic: Dict[str, Any] = {}
    for topic, vals in sorted(by_topic_acc.items(), key=lambda item: (-item[1]["posts"], item[0])):
        cnt = vals["posts"]
        by_topic[topic] = {
            "posts": cnt,
            "replies": vals["replies"],
            "likes": vals["likes"],
            "spices": vals["spices"],
            "chops_gifted": vals["chops_gifted"],
            "avg_replies": round(vals["replies"] / cnt, 2) if cnt else 0.0,
            "avg_likes": round(vals["likes"] / cnt, 2) if cnt else 0.0,
        }

    scored_discussions.sort(key=lambda item: -item[0])

    return {
        "total_posts": len(rows),
        "by_topic": by_topic,
        "verified_checkup_posts": _finalize_group(verified_stats),
        "unlinked_posts": _finalize_group(unlinked_stats),
        "questions_stats": {
            "count": questions_stats["count"],
            "resolved": questions_stats["resolved"],
            "unanswered": questions_stats["unanswered"],
            "avg_replies": round(questions_stats["total_replies"] / questions_stats["count"], 2)
            if questions_stats["count"]
            else 0.0,
        },
        "top_discussions": [item[1] for item in scored_discussions[:8]],
    }


def _fetch_public_discussions_since(
    db: Session,
    cutoff: datetime,
    now: datetime,
) -> List[Tuple[CommunityDiscussion, Optional[str], Optional[str], Optional[bool], Optional[str]]]:
    query = (
        db.query(
            CommunityDiscussion,
            CommunityChannel.slug,
            CommunityChannel.name,
            User.is_bot,
            User.username,
        )
        .outerjoin(CommunityChannel, CommunityDiscussion.channel_id == CommunityChannel.id)
        .outerjoin(User, CommunityDiscussion.user_id == User.id)
        .filter(
            CommunityDiscussion.created_at >= cutoff,
            CommunityDiscussion.created_at <= now,
            or_(CommunityDiscussion.visibility != "tagged_only", CommunityDiscussion.visibility.is_(None)),
        )
    )
    if _has_off_topic_column(db):
        query = query.filter(or_(CommunityDiscussion.off_topic == False, CommunityDiscussion.off_topic.is_(None)))

    rows = query.order_by(CommunityDiscussion.created_at.desc()).all()
    filtered = []
    for row in rows:
        disc, _slug, _name, is_bot, username = row
        if is_bot or (username or "").strip().lower() == "voo":
            continue
        filtered.append(row)
    return filtered


def build_weekly_buildroom_snapshot(db: Session, now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Build a verified Build Room activity snapshot for the past 7 days, expanding to
    14 or 30 days automatically if public volume in the last 7 days is low.
    """
    utc_now = _as_utc(now) or datetime.now(timezone.utc)
    week_key = current_iso_week_key(utc_now)

    rows_30d = _fetch_public_discussions_since(db, utc_now - timedelta(days=30), utc_now)

    def _in_range(start_days_ago: float, end_days_ago: float = 0.0) -> list:
        start_dt = utc_now - timedelta(days=start_days_ago)
        end_dt = utc_now - timedelta(days=end_days_ago)
        result = []
        for r in rows_30d:
            created = _as_utc(r[0].created_at)
            if created and start_dt <= created <= end_dt:
                result.append(r)
        return result

    rows_7d = _in_range(7.0, 0.0)
    rows_prev_7d = _in_range(14.0, 7.0)

    summary_7d = _summarize_posts_window(rows_7d)
    summary_prev_7d = _summarize_posts_window(rows_prev_7d)

    active_window_days = 7
    active_summary = summary_7d
    low_volume_7d = summary_7d["total_posts"] < LOW_VOLUME_THRESHOLD
    if low_volume_7d:
        rows_14d = _in_range(14.0, 0.0)
        if len(rows_14d) >= LOW_VOLUME_THRESHOLD or len(rows_30d) <= len(rows_14d):
            active_window_days = 14
            active_summary = _summarize_posts_window(rows_14d)
        else:
            active_window_days = 30
            active_summary = _summarize_posts_window(rows_30d)

    # Non-bot replies count in active window
    reply_cutoff = utc_now - timedelta(days=active_window_days)
    reply_rows = (
        db.query(DiscussionReply.user_id, User.is_bot, User.username)
        .outerjoin(User, DiscussionReply.user_id == User.id)
        .filter(DiscussionReply.created_at >= reply_cutoff, DiscussionReply.created_at <= utc_now)
        .all()
    )
    human_replier_ids = {
        uid for uid, is_bot, uname in reply_rows
        if uid is not None and not is_bot and (uname or "").strip().lower() != "voo"
    }
    human_replies_count = sum(
        1 for _uid, is_bot, uname in reply_rows
        if not is_bot and (uname or "").strip().lower() != "voo"
    )

    # Anonymized trending Check-up bottleneck themes over the active window
    recent_analyses = (
        db.query(BusinessAnalysis.primary_bottleneck)
        .filter(BusinessAnalysis.created_at >= reply_cutoff, BusinessAnalysis.created_at <= utc_now)
        .order_by(BusinessAnalysis.created_at.desc())
        .limit(80)
        .all()
    )
    bottleneck_counts: Counter = Counter()
    for (raw_b,) in recent_analyses:
        title = _extract_bottleneck_title(raw_b)
        if title:
            bottleneck_counts[title[:80]] += 1

    # Recent previous weekly insights for anti-repetition
    ensure_weekly_insight_table(db)
    prior_rows = (
        db.query(BuildRoomWeeklyInsight)
        .filter(BuildRoomWeeklyInsight.week_key != week_key, BuildRoomWeeklyInsight.is_active == True)
        .order_by(BuildRoomWeeklyInsight.created_at.desc(), BuildRoomWeeklyInsight.id.desc())
        .limit(6)
        .all()
    )
    previous_weekly_insights = [
        {
            "week_key": pr.week_key,
            "angle": pr.angle,
            "cta_topic": pr.cta_topic,
            "insight": pr.insight_text,
        }
        for pr in prior_rows
    ]

    return {
        "week_key": week_key,
        "generated_at_utc": utc_now.isoformat(),
        "window_days": active_window_days,
        "low_volume_7d": low_volume_7d,
        "window_7d": summary_7d,
        "previous_7d": {
            "total_posts": summary_prev_7d["total_posts"],
            "by_topic": summary_prev_7d["by_topic"],
        },
        "active_window": {
            **active_summary,
            "human_replies_count": human_replies_count,
            "unique_human_repliers": len(human_replier_ids),
            "trending_bottlenecks": [
                {"title": t, "count": c} for t, c in bottleneck_counts.most_common(4)
            ],
        },
        "previous_weekly_insights": previous_weekly_insights,
    }


def _single_paragraph(text: str) -> str:
    return " ".join(clean_dashes(text or "").split()).strip()


def _match_highlight_verbatim(insight_text: str, candidate_highlight: str) -> Optional[str]:
    clean_hl = _single_paragraph(candidate_highlight).strip(" \"'`.,:;!")
    if not clean_hl or len(clean_hl) > 80:
        return None
    if clean_hl in insight_text:
        return clean_hl
    idx = insight_text.lower().find(clean_hl.lower())
    if idx != -1:
        return insight_text[idx : idx + len(clean_hl)]
    return None


def _validate_weekly_insight(parsed: Optional[dict]) -> Optional[Dict[str, Any]]:
    if not isinstance(parsed, dict):
        return None
    insight = _single_paragraph(str(parsed.get("insight") or ""))
    word_count = len(insight.split())
    if word_count < 12 or word_count > 65:
        return None

    cta_topic = _normalize_cta_topic(parsed.get("cta_topic"))
    raw_label = _single_paragraph(str(parsed.get("cta_label") or ""))
    cta_label = raw_label[:36] if 3 <= len(raw_label) <= 36 else CTA_DEFAULT_LABELS[cta_topic]
    highlight = _match_highlight_verbatim(insight, str(parsed.get("highlight_phrase") or ""))
    angle = re.sub(r"[^a-z0-9_]+", "_", str(parsed.get("angle") or "").lower()).strip("_")[:60] or "weekly_pulse"
    stat_note = _single_paragraph(str(parsed.get("supporting_stat_note") or ""))[:300]

    return {
        "insight_text": insight,
        "highlight_phrase": highlight,
        "angle": angle,
        "cta_label": cta_label,
        "cta_topic": cta_topic,
        "supporting_stat_note": stat_note,
    }


def build_weekly_insight_fallback(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic fallback grounded cleanly in real snapshot numbers without hallucination."""
    active = snapshot.get("active_window", {})
    by_topic = active.get("by_topic", {})
    verified = active.get("verified_checkup_posts", {})
    unlinked = active.get("unlinked_posts", {})
    q_stats = active.get("questions_stats", {})
    bottlenecks = active.get("trending_bottlenecks", [])
    prior_angles = [p.get("angle") for p in snapshot.get("previous_weekly_insights", [])[:2]]
    window_label = "this week" if snapshot.get("window_days", 7) == 7 else f"over the past {snapshot.get('window_days', 14)} days"

    v_count = int(verified.get("count") or 0)
    u_count = int(unlinked.get("count") or 0)
    v_eng = float(verified.get("avg_replies") or 0) + float(verified.get("avg_likes") or 0)
    u_eng = float(unlinked.get("avg_replies") or 0) + float(unlinked.get("avg_likes") or 0)

    q_count = int(q_stats.get("count") or 0)
    q_unanswered = int(q_stats.get("unanswered") or 0)
    q_avg_replies = float(q_stats.get("avg_replies") or 0)

    candidates: List[Dict[str, Any]] = []

    if v_count >= 1 and u_count >= 1 and v_eng >= u_eng:
        candidates.append(
            {
                "angle": "verified_reflections_engagement",
                "insight_text": (
                    f"Verified Reflections tied to real Check-up steps drew stronger discussion {window_label} than standalone updates. "
                    "Execute one step today and share the raw lesson here."
                ),
                "highlight_phrase": "Verified Reflections",
                "cta_label": "Add Reflection",
                "cta_topic": "reflections",
                "supporting_stat_note": f"verified_count={v_count}, avg_eng={v_eng:.2f} vs unlinked={u_eng:.2f}",
            }
        )

    if q_count >= 1 and (q_unanswered >= 1 or q_avg_replies >= 1.0):
        insight_line = (
            f"Founders posted {q_count} open Questions {window_label}, and {q_unanswered} still wait for grounded peer input. "
            if q_unanswered >= 1
            else f"Specific Questions drew an average of {q_avg_replies:.1f} peer replies {window_label}. "
        )
        candidates.append(
            {
                "angle": "questions_peer_unblock",
                "insight_text": _single_paragraph(insight_line + "Drop your sharpest decision blocker for the room to weigh in."),
                "highlight_phrase": "Questions" if "Questions" in insight_line else "peer replies",
                "cta_label": "Ask the Room",
                "cta_topic": "questions",
                "supporting_stat_note": f"questions={q_count}, unanswered={q_unanswered}, avg_replies={q_avg_replies:.2f}",
            }
        )

    what_worked = by_topic.get("what-worked", {})
    tools = by_topic.get("tool-recommendations", {})
    if int(what_worked.get("posts") or 0) + int(tools.get("posts") or 0) >= 1:
        use_tools = int(tools.get("posts") or 0) > int(what_worked.get("posts") or 0)
        topic_slug = "tool-recommendations" if use_tools else "what-worked"
        label = "Tool Recommendations" if use_tools else "What Worked"
        cta = "Recommend a Tool" if use_tools else "Share What Worked"
        candidates.append(
            {
                "angle": f"playbook_{topic_slug.replace('-', '_')}",
                "insight_text": (
                    f"Founders comparing real execution stacks in {label} gave the room concrete plays to test {window_label}. "
                    "Share one repeatable tactic from your week."
                ),
                "highlight_phrase": label,
                "cta_label": cta,
                "cta_topic": topic_slug,
                "supporting_stat_note": f"what_worked={what_worked.get('posts', 0)}, tools={tools.get('posts', 0)}",
            }
        )

    if bottlenecks:
        top_b = bottlenecks[0]["title"][:55].rstrip(" .")
        candidates.append(
            {
                "angle": "recurring_room_bottleneck",
                "insight_text": _single_paragraph(
                    f"Across active Check-ups {window_label}, builders repeatedly ran into \"{top_b}\". "
                    "Share what unlocked traction for your customers today."
                ),
                "highlight_phrase": top_b,
                "cta_label": "Share What Worked",
                "cta_topic": "what-worked",
                "supporting_stat_note": f"top_bottleneck={top_b} ({bottlenecks[0]['count']}x)",
            }
        )

    for cand in candidates:
        if cand["angle"] not in prior_angles:
            return cand
    if candidates:
        return candidates[0]

    return {
        "angle": "reflections_momentum",
        "insight_text": (
            "Founders who shared a Reflection this week build clearer momentum than silent lurkers. "
            "Complete a mission step, write a reflection, share it here."
        ),
        "highlight_phrase": "Reflection",
        "cta_label": "Add Reflection",
        "cta_topic": "reflections",
        "supporting_stat_note": "Cold-start default when no public Build Room activity exists yet.",
    }


def _format_weekly_response(
    record_or_dict: Any,
    cached: bool = True,
    refreshing: bool = False,
    stale_week: bool = False,
) -> Dict[str, Any]:
    if isinstance(record_or_dict, dict):
        return {
            **record_or_dict,
            "cached": cached,
            "refreshing": refreshing,
            "stale_week": stale_week,
        }
    return {
        "week_key": record_or_dict.week_key,
        "insight_text": record_or_dict.insight_text,
        "highlight_phrase": record_or_dict.highlight_phrase,
        "angle": record_or_dict.angle,
        "cta_label": record_or_dict.cta_label,
        "cta_topic": record_or_dict.cta_topic,
        "model_used": record_or_dict.model_used,
        "source": record_or_dict.source,
        "window_days": record_or_dict.window_days,
        "updated_at": record_or_dict.updated_at.isoformat() if record_or_dict.updated_at else None,
        "cached": cached,
        "refreshing": refreshing,
        "stale_week": stale_week,
    }


def _format_weekly_user_prompt(snapshot: Dict[str, Any]) -> str:
    return (
        "Synthesize THIS WEEK'S INSIGHT for The Build Room sidebar from this verified snapshot:\n\n"
        + json.dumps(snapshot, ensure_ascii=False, indent=2)
    )


def _schedule_weekly_insight_background(background_tasks: Any, week_key: str) -> None:
    with _INFLIGHT_LOCK:
        if week_key in _INFLIGHT_WEEKS:
            return
        _INFLIGHT_WEEKS.add(week_key)
    try:
        background_tasks.add_task(ensure_weekly_buildroom_insight_background, week_key=week_key)
    except Exception:
        with _INFLIGHT_LOCK:
            _INFLIGHT_WEEKS.discard(week_key)
        raise


def ensure_weekly_buildroom_insight_background(week_key: Optional[str] = None) -> None:
    """BackgroundTask: generate & persist current week's Build Room insight via NVIDIA NIM."""
    from database.pg_connections import SessionLocal

    target_week = week_key or current_iso_week_key()
    db = SessionLocal()
    try:
        get_or_generate_weekly_insight(
            db=db,
            week_key=target_week,
            force_refresh=False,
            background_tasks=None,
            read_only_if_missing=False,
        )
    except Exception as exc:
        logger.warning("[WeeklyInsight] Background generation failed for %s: %s", target_week, exc)
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT_WEEKS.discard(target_week)
        db.close()


def get_or_generate_weekly_insight(
    db: Session,
    week_key: Optional[str] = None,
    force_refresh: bool = False,
    background_tasks: Any = None,
    read_only_if_missing: bool = False,
) -> Dict[str, Any]:
    """
    Fetch active weekly insight for `week_key`, or generate it via NVIDIA NIM
    (`nvidia/nemotron-3-ultra-550b-a55b` primary, Grok fallback).
    """
    ensure_weekly_insight_table(db)
    target_week = week_key or current_iso_week_key()

    existing = (
        db.query(BuildRoomWeeklyInsight)
        .filter(
            BuildRoomWeeklyInsight.week_key == target_week,
            BuildRoomWeeklyInsight.is_active == True,
        )
        .first()
    )

    if not force_refresh and existing is not None and existing.source in ("nvidia", "grok"):
        return _format_weekly_response(existing, cached=True, refreshing=False, stale_week=False)

    if read_only_if_missing and not force_refresh:
        if existing is not None:
            age_secs = (
                (datetime.now(timezone.utc) - (_as_utc(existing.updated_at) or datetime.now(timezone.utc))).total_seconds()
            )
            should_retry = background_tasks is not None and age_secs >= 3600
            if should_retry:
                _schedule_weekly_insight_background(background_tasks, target_week)
            return _format_weekly_response(
                existing,
                cached=True,
                refreshing=should_retry,
                stale_week=False,
            )
        if background_tasks is not None:
            _schedule_weekly_insight_background(background_tasks, target_week)
        prior_active = (
            db.query(BuildRoomWeeklyInsight)
            .filter(BuildRoomWeeklyInsight.is_active == True)
            .order_by(BuildRoomWeeklyInsight.created_at.desc(), BuildRoomWeeklyInsight.id.desc())
            .first()
        )
        if prior_active is not None:
            return _format_weekly_response(
                prior_active,
                cached=True,
                refreshing=background_tasks is not None,
                stale_week=True,
            )
        snapshot = build_weekly_buildroom_snapshot(db)
        fallback = build_weekly_insight_fallback(snapshot)
        return _format_weekly_response(
            {
                "week_key": target_week,
                "insight_text": fallback["insight_text"],
                "highlight_phrase": fallback["highlight_phrase"],
                "angle": fallback["angle"],
                "cta_label": fallback["cta_label"],
                "cta_topic": fallback["cta_topic"],
                "model_used": None,
                "source": "fallback",
                "window_days": snapshot["window_days"],
                "updated_at": snapshot["generated_at_utc"],
            },
            cached=False,
            refreshing=background_tasks is not None,
            stale_week=False,
        )

    snapshot = build_weekly_buildroom_snapshot(db)
    user_prompt = _format_weekly_user_prompt(snapshot)

    raw_content, model_used = call_voo_llm(
        system_prompt=BUILD_ROOM_WEEKLY_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        mode="buildroom_weekly_insight",
        temperature=0.35,
        max_tokens=900,
        use_web_search=False,
        primary_provider="nvidia",
    )

    parsed = _validate_weekly_insight(parse_json_object(raw_content or ""))
    if parsed and model_used:
        source = "nvidia" if "grok" not in model_used.lower() else "grok"
    else:
        if existing is not None and existing.source in ("nvidia", "grok"):
            return _format_weekly_response(existing, cached=True, refreshing=False, stale_week=False)
        parsed = build_weekly_insight_fallback(snapshot)
        source = "fallback"
        model_used = None

    stored_snapshot = {
        "window_days": snapshot["window_days"],
        "low_volume_7d": snapshot["low_volume_7d"],
        "window_7d_posts": snapshot["window_7d"]["total_posts"],
        "active_window": snapshot["active_window"],
    }

    if existing is not None:
        existing.insight_text = parsed["insight_text"]
        existing.highlight_phrase = parsed["highlight_phrase"]
        existing.angle = parsed["angle"]
        existing.cta_label = parsed["cta_label"]
        existing.cta_topic = parsed["cta_topic"]
        existing.supporting_stat_note = parsed["supporting_stat_note"]
        existing.evidence_snapshot = stored_snapshot
        existing.model_used = model_used
        existing.source = source
        existing.window_days = int(snapshot["window_days"])
        existing.updated_at = datetime.now(timezone.utc)
        record = existing
    else:
        record = BuildRoomWeeklyInsight(
            week_key=target_week,
            insight_text=parsed["insight_text"],
            highlight_phrase=parsed["highlight_phrase"],
            angle=parsed["angle"],
            cta_label=parsed["cta_label"],
            cta_topic=parsed["cta_topic"],
            supporting_stat_note=parsed["supporting_stat_note"],
            evidence_snapshot=stored_snapshot,
            model_used=model_used,
            source=source,
            window_days=int(snapshot["window_days"]),
            is_active=True,
        )
        db.add(record)

    try:
        db.commit()
        db.refresh(record)
        invalidate_weekly_insight_cache()
        return _format_weekly_response(record, cached=False, refreshing=False, stale_week=False)
    except Exception as exc:
        logger.warning("[WeeklyInsight] Failed to persist BuildRoomWeeklyInsight: %s", exc)
        db.rollback()
        return _format_weekly_response(
            {
                "week_key": target_week,
                "insight_text": parsed["insight_text"],
                "highlight_phrase": parsed["highlight_phrase"],
                "angle": parsed["angle"],
                "cta_label": parsed["cta_label"],
                "cta_topic": parsed["cta_topic"],
                "model_used": model_used,
                "source": source,
                "window_days": int(snapshot["window_days"]),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            cached=False,
            refreshing=False,
            stale_week=False,
        )


def get_cached_weekly_insight(db: Session, background_tasks: Any = None) -> Dict[str, Any]:
    """Read this week's Build Room insight with 120s memory caching."""
    week_key = current_iso_week_key()
    now = time.time()
    if (
        _WEEKLY_INSIGHT_CACHE["week_key"] == week_key
        and _WEEKLY_INSIGHT_CACHE["data"] is not None
        and _WEEKLY_INSIGHT_CACHE["expires_at"] > now
    ):
        return _WEEKLY_INSIGHT_CACHE["data"]

    result = get_or_generate_weekly_insight(
        db=db,
        week_key=week_key,
        force_refresh=False,
        background_tasks=background_tasks,
        read_only_if_missing=True,
    )
    if result.get("week_key") == week_key and not result.get("refreshing"):
        _WEEKLY_INSIGHT_CACHE["week_key"] = week_key
        _WEEKLY_INSIGHT_CACHE["data"] = result
        _WEEKLY_INSIGHT_CACHE["expires_at"] = now + 120.0
    return result
