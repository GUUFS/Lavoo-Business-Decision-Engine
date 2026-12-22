# api/routes/user_stats.py
"""
User Statistics API Routes
Provides user-specific stats like total analyses count.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func, cast, Date, case
from datetime import datetime, timedelta, timezone

from database.pg_connections import get_db
from database.pg_models import (
    BusinessAnalysis, User, Commission, Referral, UserAlert,
    CommunityDiscussion, DiscussionReply, DiscussionLike, SignalComment, Signal
)
from api.routes.auth.login import get_current_user

import logging
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/user", tags=["User Stats"])


@router.get("/stats")
def get_user_stats(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        # Get user ID robustly (matching business_analyzer logic)
        user_id = None
        if isinstance(current_user, dict):
            user_id = current_user.get("id") or current_user.get("user_id") or current_user.get("sub")
            if not user_id and "user" in current_user:
                user_data = current_user["user"]
                if isinstance(user_data, dict):
                    user_id = user_data.get("id") or user_data.get("user_id")
                elif hasattr(user_data, 'id'):
                    user_id = user_data.id
        elif hasattr(current_user, "id"):
             user_id = current_user.id
        
        # Handle string 'sub' (email or id)
        if user_id and str(user_id).isdigit():
            user_id = int(str(user_id))
        elif user_id and "@" in str(user_id):
             user_obj = db.query(User).filter(User.email == str(user_id)).first()
             if user_obj:
                 user_id = user_obj.id
             else:
                 logger.warning(f"Stats: User not found for email {user_id}")
                 user_id = None

        if not user_id:
             logger.warning(f"Stats: Could not resolve user_id from token: {current_user}")
             raise HTTPException(status_code=401, detail="User identity not found in token")

        # 1. Analyses Stats
        total_analyses = 0
        avg_confidence = 0
        total_seconds = 0.0

        try:
            total_analyses = db.query(func.count(BusinessAnalysis.id)).filter(
                BusinessAnalysis.user_id == user_id
            ).scalar() or 0
        except Exception as e:
             logger.exception(f"Failed to count analyses for user {user_id}: {e}")

        try:
            avg_confidence = db.query(func.avg(BusinessAnalysis.confidence_score)).filter(
                BusinessAnalysis.user_id == user_id,
                BusinessAnalysis.confidence_score.isnot(None)
            ).scalar() or 0

            analyses_with_duration = db.query(BusinessAnalysis.duration).filter(
                BusinessAnalysis.user_id == user_id,
                BusinessAnalysis.duration.isnot(None)
            ).all()

            for row in analyses_with_duration:
                if row.duration and isinstance(row.duration, str):
                    try:
                        cleaned = row.duration.lower().replace('s', '').strip()
                        total_seconds += float(cleaned)
                    except ValueError:
                        pass
        except Exception as e:
            logger.error(f"Analysis stats partial fail (confidence/duration) for user {user_id}: {e}")

        # 2. Commission Stats
        # GROUPED BY CURRENCY — same reasoning as /api/earnings/summary
        # (see earnings.py): a referrer can have commissions in more than
        # one currency, and func.sum(Commission.amount) with no grouping
        # blends e.g. raw NGN and raw USD into one meaningless figure. This
        # endpoint's total_commissions/paid_commissions report only the
        # PRIMARY (largest) currency — this compact home-feed stat card has
        # no room for per-currency tabs the way the earnings page does.
        total_commissions = 0.0
        paid_commissions = 0.0
        primary_currency = "USD"

        try:
            # 'auto_settled' (Flutterwave subaccount split, or the
            # immediate-payout path) is included in both totals — it's
            # money already moved, same as 'paid', just not yet flipped to
            # 'paid' by the async payout-webhook confirmation.
            rows = db.query(
                Commission.currency,
                func.sum(case((Commission.status.in_(['paid', 'auto_settled', 'pending', 'processing', 'approved']), Commission.amount), else_=0)).label('total'),
                func.sum(case((Commission.status.in_(['paid', 'auto_settled']), Commission.amount), else_=0)).label('paid'),
            ).filter(Commission.user_id == user_id).group_by(Commission.currency).all()

            by_currency = sorted(
                ({"currency": r.currency or "USD", "total": float(r.total or 0), "paid": float(r.paid or 0)} for r in rows),
                key=lambda c: c["total"], reverse=True
            )
            if by_currency:
                total_commissions = by_currency[0]["total"]
                paid_commissions = by_currency[0]["paid"]
                primary_currency = by_currency[0]["currency"]
        except Exception as e:
             logger.warning(f"Commission stats partial fail for user {user_id}: {e}")

        # 3. Referral Stats
        total_referrals = 0
        referrals_this_month = 0

        try:
            user_obj = db.query(User).filter(User.id == user_id).first()
            if user_obj:
                total_referrals = user_obj.referral_count or 0

            month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            referrals_this_month = db.query(func.count(Referral.id)).filter(
                Referral.referrer_id == user_id,
                Referral.created_at >= month_start
            ).scalar() or 0
        except Exception as e:
            logger.warning(f"Referral stats partial fail for user {user_id}: {e}")

        # 4. Alerts shared + community posts
        alerts_shared = 0
        community_posts = 0
        try:
            alerts_shared = db.query(func.count(UserAlert.id)).filter(
                UserAlert.user_id == user_id,
                UserAlert.has_shared == True
            ).scalar() or 0
            community_posts = db.query(func.count(CommunityDiscussion.id)).filter(
                CommunityDiscussion.user_id == user_id
            ).scalar() or 0
        except Exception as e:
            logger.warning(f"Alerts/community stats partial fail for user {user_id}: {e}")

        result = {
            "total_analyses": int(total_analyses),
            "avg_confidence": int(avg_confidence),
            "total_duration_seconds": int(total_seconds),
            "total_duration_formatted": f"{int(total_seconds / 60)}m {int(total_seconds % 60)}s" if total_seconds > 60 else f"{int(total_seconds)}s",
            "total_commissions": float(total_commissions),
            "paid_commissions": float(paid_commissions),
            "commission_currency": primary_currency,
            "total_referrals": int(total_referrals),
            "referrals_this_month": int(referrals_this_month),
            "alerts_shared": int(alerts_shared),
            "community_posts": int(community_posts),
        }
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"/api/user/stats CRITICAL FAIL: {e}")
        # Return valid zero structure to prevent dashboard crash
        return {
            "total_analyses": 0,
            "avg_confidence": 0,
            "total_duration_seconds": 0,
            "total_duration_formatted": "0s",
            "total_commissions": 0.0,
            "paid_commissions": 0.0,
            "total_referrals": 0,
            "referrals_this_month": 0,
            "alerts_shared": 0,
            "community_posts": 0,
        }

# ─── Level config (AiTugo Chops Framework v6 — Levels 1–51) ────────────────
LEVELS = [
    # Tier 1 – Foundation
    {"level": 1,  "title": "Builder",               "tier": "Foundation",  "min_chops": 0,              "max_chops": 999},
    {"level": 2,  "title": "Initiate",              "tier": "Foundation",  "min_chops": 1_000,          "max_chops": 1_999},
    {"level": 3,  "title": "Apprentice",            "tier": "Foundation",  "min_chops": 2_000,          "max_chops": 3_999},
    {"level": 4,  "title": "Forgehand",             "tier": "Foundation",  "min_chops": 4_000,          "max_chops": 7_999},
    {"level": 5,  "title": "Pioneer",               "tier": "Foundation",  "min_chops": 8_000,          "max_chops": 11_999},
    {"level": 6,  "title": "Vision Crafter",        "tier": "Foundation",  "min_chops": 12_000,         "max_chops": 16_999},
    {"level": 7,  "title": "Operator",              "tier": "Foundation",  "min_chops": 17_000,         "max_chops": 21_999},
    {"level": 8,  "title": "Trailblazer",           "tier": "Foundation",  "min_chops": 22_000,         "max_chops": 30_999},
    {"level": 9,  "title": "Strategist",            "tier": "Foundation",  "min_chops": 31_000,         "max_chops": 34_999},
    {"level": 10, "title": "Groundbreaker",         "tier": "Foundation",  "min_chops": 35_000,         "max_chops": 40_999},
    # Tier 2 – Growth
    {"level": 11, "title": "Connector",             "tier": "Growth",      "min_chops": 41_000,         "max_chops": 50_999},
    {"level": 12, "title": "Catalyst",              "tier": "Growth",      "min_chops": 51_000,         "max_chops": 61_999},
    {"level": 13, "title": "Innovator",             "tier": "Growth",      "min_chops": 62_000,         "max_chops": 73_999},
    {"level": 14, "title": "Navigator",             "tier": "Growth",      "min_chops": 74_000,         "max_chops": 86_999},
    {"level": 15, "title": "Signal Weaver",         "tier": "Growth",      "min_chops": 87_000,         "max_chops": 101_999},
    {"level": 16, "title": "Momentum Maker",        "tier": "Growth",      "min_chops": 102_000,        "max_chops": 118_999},
    {"level": 17, "title": "Orchestrator",          "tier": "Growth",      "min_chops": 119_000,        "max_chops": 137_999},
    {"level": 18, "title": "Insight Sculptor",      "tier": "Growth",      "min_chops": 138_000,        "max_chops": 159_999},
    {"level": 19, "title": "Opportunity Engineer",  "tier": "Growth",      "min_chops": 160_000,        "max_chops": 185_999},
    {"level": 20, "title": "Alchemist",             "tier": "Growth",      "min_chops": 186_000,        "max_chops": 214_999},
    # Tier 3 – Mastery
    {"level": 21, "title": "Growth Architect",      "tier": "Mastery",     "min_chops": 215_000,        "max_chops": 250_999},
    {"level": 22, "title": "Commerce Marshal",      "tier": "Mastery",     "min_chops": 251_000,        "max_chops": 301_999},
    {"level": 23, "title": "Mentor Maven",          "tier": "Mastery",     "min_chops": 302_000,        "max_chops": 365_999},
    {"level": 24, "title": "Blueprint Maker",       "tier": "Mastery",     "min_chops": 366_000,        "max_chops": 444_999},
    {"level": 25, "title": "Insight Sage",          "tier": "Mastery",     "min_chops": 445_000,        "max_chops": 537_999},
    {"level": 26, "title": "Community Leader",      "tier": "Mastery",     "min_chops": 538_000,        "max_chops": 654_999},
    {"level": 27, "title": "Strategy Guardian",     "tier": "Mastery",     "min_chops": 655_000,        "max_chops": 798_999},
    {"level": 28, "title": "Network Navigator",     "tier": "Mastery",     "min_chops": 799_000,        "max_chops": 966_999},
    {"level": 29, "title": "Ecosystem Builder",     "tier": "Mastery",     "min_chops": 967_000,        "max_chops": 1_169_999},
    {"level": 30, "title": "Market Sculptor",       "tier": "Mastery",     "min_chops": 1_170_000,      "max_chops": 1_436_999},
    # Tier 4 – Prestige
    {"level": 31, "title": "Culture Steward",       "tier": "Prestige",    "min_chops": 1_437_000,      "max_chops": 1_865_999},
    {"level": 32, "title": "Ecosystem Keeper",      "tier": "Prestige",    "min_chops": 1_866_000,      "max_chops": 2_398_999},
    {"level": 33, "title": "Market Commander",      "tier": "Prestige",    "min_chops": 2_399_000,      "max_chops": 3_078_999},
    {"level": 34, "title": "Vision Chancellor",     "tier": "Prestige",    "min_chops": 3_079_000,      "max_chops": 3_927_999},
    {"level": 35, "title": "Growth Sage",           "tier": "Prestige",    "min_chops": 3_928_000,      "max_chops": 4_947_999},
    {"level": 36, "title": "Opportunity Sentinel",  "tier": "Prestige",    "min_chops": 4_948_000,      "max_chops": 6_172_999},
    {"level": 37, "title": "Innovation Regent",     "tier": "Prestige",    "min_chops": 6_173_000,      "max_chops": 7_699_999},
    {"level": 38, "title": "Legacy Maker",          "tier": "Prestige",    "min_chops": 7_700_000,      "max_chops": 9_549_999},
    {"level": 39, "title": "Empire Guardian",       "tier": "Prestige",    "min_chops": 9_550_000,      "max_chops": 11_931_999},
    {"level": 40, "title": "Luminary",              "tier": "Prestige",    "min_chops": 11_932_000,     "max_chops": 14_916_999},
    # Tier 5 – Legendary
    {"level": 41, "title": "Vision Keeper",         "tier": "Legendary",   "min_chops": 14_917_000,     "max_chops": 18_645_999},
    {"level": 42, "title": "Momentum Master",       "tier": "Legendary",   "min_chops": 18_646_000,     "max_chops": 23_880_999},
    {"level": 43, "title": "Domain Sage",           "tier": "Legendary",   "min_chops": 23_881_000,     "max_chops": 30_711_999},
    {"level": 44, "title": "The Chairman",          "tier": "Legendary",   "min_chops": 30_712_000,     "max_chops": 39_460_999},
    {"level": 45, "title": "Reality Shaper",        "tier": "Legendary",   "min_chops": 39_461_000,     "max_chops": 50_000_999},
{"level": 46, "title": "Epoch Driver",          "tier": "Legendary",   "min_chops": 50_001_000,     "max_chops": 65_501_299},
    {"level": 47, "title": "Ascendant Visionary",   "tier": "Legendary",   "min_chops": 65_501_300,     "max_chops": 86_951_699},
    {"level": 48, "title": "Super Creator",         "tier": "Legendary",   "min_chops": 86_951_700,     "max_chops": 100_000_999},
    {"level": 49, "title": "Supreme Creator",       "tier": "Legendary",   "min_chops": 100_001_000,    "max_chops": 249_999_999},
    {"level": 50, "title": "Top Boss (Oga at The Top)", "tier": "Legendary","min_chops": 250_000_000,   "max_chops": 49_999_999_999},
    {"level": 51, "title": "The Oracle",            "tier": "Legendary",   "min_chops": 50_000_000_000, "max_chops": 999_999_999_999},
]

def _resolve_level(chops: int) -> dict:
    current = LEVELS[0]
    for lvl in LEVELS:
        if chops >= lvl["min_chops"]:
            current = lvl
    next_lvl = next((l for l in LEVELS if l["level"] == current["level"] + 1), None)
    return {
        "level": current["level"],
        "level_title": current["title"],
        "level_tier": current.get("tier", "Foundation"),
        "next_level": next_lvl["level"] if next_lvl else current["level"],
        "next_level_title": next_lvl["title"] if next_lvl else current["title"],
        "next_level_chops": next_lvl["min_chops"] if next_lvl else current["max_chops"],
        "chops_to_next_level": max(0, (next_lvl["min_chops"] if next_lvl else current["max_chops"]) - chops),
        "level_progress_pct": min(100, round(
            ((chops - current["min_chops"]) / max(1, (next_lvl["min_chops"] if next_lvl else current["max_chops"]) - current["min_chops"])) * 100
        )),
    }


def compute_user_execution_score(db: Session, user_id: int) -> int:
    """Compute weighted execution score (0..100) safely from analyses and streak."""
    try:
        total_analyses = db.query(func.count(BusinessAnalysis.id)).filter(
            BusinessAnalysis.user_id == user_id
        ).scalar() or 0
        streak = _compute_streak(db, user_id)
        avg_confidence = db.query(func.avg(BusinessAnalysis.confidence_score)).filter(
            BusinessAnalysis.user_id == user_id,
            BusinessAnalysis.confidence_score.isnot(None),
        ).scalar() or 0
        streak_score = min(100, streak * 14)
        analyses_score = min(100, total_analyses * 5)
        return int(
            (float(avg_confidence) * 0.35)
            + (streak_score * 0.30)
            + (analyses_score * 0.35)
        )
    except Exception:
        return 0


def compute_user_mission_pulse(
    db: Session,
    user_id: int,
    include_private_details: bool = True,
) -> dict:
    """
    Build the 7-Mission ECG pulse summary from the user's Decision Engine check-ups.
    Returns empty zeroes cleanly if BusinessAnalysis table is absent (e.g. minimal SQLite tests).
    """
    empty = {
        "analysis_id": None,
        "total": 7,
        "done_count": 0,
        "done_days": [],
        "next_day": 0,
        "labels": [],
        "completed_missions": 0,
        "completed_steps_total": 0,
        "lately_missions": [],
    }
    try:
        from decision_engine.voo_study import coerce_dict, coerce_list, flatten_roadmap_tasks

        analyses = (
            db.query(BusinessAnalysis)
            .filter(BusinessAnalysis.user_id == user_id)
            .order_by(BusinessAnalysis.created_at.desc())
            .all()
        )
    except Exception:
        return empty

    if not analyses:
        return empty

    seen_priorities: set[str] = set()
    candidates: list[dict] = []
    lately_events: list[dict] = []
    completed_missions = 0
    completed_steps_total = 0

    for analysis in analyses:
        action_plans = coerce_list(getattr(analysis, "action_plans", None), "action_plans")
        roadmap_tasks = flatten_roadmap_tasks(analysis)
        if not action_plans and not roadmap_tasks:
            continue

        priority_key = (analysis.strategic_priority or (analysis.business_goal or "")[:80]).strip().lower()
        if priority_key and priority_key in seen_priorities:
            continue
        if priority_key:
            seen_priorities.add(priority_key)

        tasks = roadmap_tasks or [
            {
                "text": (
                    (p.get("title") or p.get("action_title") or f"Mission {i}")
                    if isinstance(p, dict)
                    else f"Mission {i}"
                ),
                "frontend_id": None,
            }
            for i, p in enumerate(action_plans[:7], 1)
        ]
        tasks = tasks[:7]
        total_steps = len(tasks) or 7

        up = coerce_dict(getattr(analysis, "user_progress", None), f"user_progress[{analysis.id}]")
        completed_raw = [str(x) for x in coerce_list(up.get("completed_actions"), "completed_actions") if x]
        completed_set = set(completed_raw)
        completion_dates = up.get("completion_dates") if isinstance(up.get("completion_dates"), dict) else {}

        done_days: list[int] = []
        labels: list[str] = []
        for idx, task in enumerate(tasks):
            label_text = str(task.get("text") or f"Mission {idx + 1}").strip() if isinstance(task, dict) else f"Mission {idx + 1}"
            labels.append(label_text[:80])
            step_key = f"{analysis.id}_action_{idx + 1}"
            fe_id = task.get("frontend_id") if isinstance(task, dict) else None
            if step_key in completed_set or (fe_id and str(fe_id) in completed_set) or str(idx + 1) in completed_set:
                done_days.append(idx)
                if include_private_details:
                    ts = completion_dates.get(step_key) or (fe_id and completion_dates.get(str(fe_id))) or (
                        analysis.updated_at.isoformat() if getattr(analysis, "updated_at", None) else None
                    )
                    if ts:
                        lately_events.append({
                            "at": ts,
                            "title": label_text[:80],
                            "day": idx + 1,
                            "analysis_id": analysis.id,
                        })

        if not done_days and completed_set:
            done_days = list(range(min(len(completed_set), total_steps)))

        done_cnt = len(done_days)
        completed_steps_total += done_cnt
        if total_steps > 0 and done_cnt >= total_steps:
            completed_missions += 1

        next_day = next((i for i in range(total_steps) if i not in done_days), max(0, total_steps - 1))
        candidates.append({
            "analysis_id": analysis.id,
            "total": 7,
            "step_total": total_steps,
            "done_count": done_cnt,
            "done_days": done_days,
            "next_day": next_day,
            "labels": labels,
        })

    if not candidates:
        return empty

    in_progress = [c for c in candidates if 0 < c["done_count"] < c["step_total"]]
    if in_progress:
        primary = max(in_progress, key=lambda c: c["done_count"] / max(1, c["step_total"]))
    else:
        completed = [c for c in candidates if c["done_count"] >= c["step_total"]]
        primary = completed[0] if completed else candidates[0]

    lately_events.sort(key=lambda x: str(x.get("at") or ""), reverse=True)

    return {
        "analysis_id": primary["analysis_id"],
        "total": primary["total"],
        "done_count": primary["done_count"],
        "done_days": primary["done_days"],
        "next_day": primary["next_day"],
        "labels": primary["labels"] if include_private_details else [],
        "completed_missions": completed_missions,
        "completed_steps_total": completed_steps_total,
        "lately_missions": lately_events[:5] if include_private_details else [],
    }


def _compute_streak(db: Session, user_id: int) -> int:
    """Count consecutive days with at least one analysis, going backwards from today.
    Uses a single query fetching all active days in the past year instead of one query per day.
    """
    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=365)

    rows = db.query(
        cast(BusinessAnalysis.created_at, Date).label("day")
    ).filter(
        BusinessAnalysis.user_id == user_id,
        BusinessAnalysis.created_at >= cutoff,
    ).distinct().all()

    active_days = {row.day for row in rows}

    streak = 0
    check_date = today
    # Allow today to have no activity yet without breaking yesterday's streak
    if today not in active_days:
        check_date = today - timedelta(days=1)

    while check_date >= cutoff:
        if check_date in active_days:
            streak += 1
            check_date -= timedelta(days=1)
        else:
            break
    return streak


def _compute_badges(
    analyses_count: int,
    streak: int,
    missions_done: int,
    chops: int,
    build_room_contributions: int = 0,
    chops_gifted: int = 0,
    signal_contributions: int = 0,
    execution_score: int = 75,
) -> list:
    """Return list of badge dicts with earned status based on real data."""
    all_badges = [
        # ─── BUILDER BONUS TIERS ───
        {
            "id": "starter_bundle",
            "name": "Starter Bundle",
            "icon": "Gift",
            "color": "#2dbe6e",
            "earned": True,
            "description": "Created your Lavoo account and received the sign-up chops (50, or 80 with a referral code).",
            "progress": 100,
            "reward": "Sign-up Chops + Starter Badge"
        },
        {
            "id": "growth_pack",
            "name": "Growth Pack",
            "icon": "Star",
            "color": "#2f7de1",
            "earned": analyses_count >= 5 and build_room_contributions >= 5 and signal_contributions >= 5,
            "description": "Complete 5 Decision Engine analyses, 5 community posts, and 5 alert shares.",
            "progress": min(100, int(((min(analyses_count, 5) + min(build_room_contributions, 5) + min(signal_contributions, 5)) / 15) * 100)),
            "reward": "200 Bonus Chops + Premium Badge"
        },
        {
            "id": "scale_kit",
            "name": "Scale Kit",
            "icon": "Zap",
            "color": "#7c6cf0",
            "earned": signal_contributions >= 15 and build_room_contributions >= 15 and chops >= 100,
            "description": "Share 15 alerts, post 15 updates, and earn 100+ Chops.",
            "progress": min(100, int(((min(signal_contributions, 15) + min(build_room_contributions, 15) + (1 if chops >= 100 else 0)) / 31) * 100)),
            "reward": "500 Bonus Chops + VIP Badge"
        },
        # ─── COMMUNITY & INSIGHTS ───
        {
            "id": "first_analysis",
            "name": "First Analysis",
            "icon": "Target",
            "color": "#2f7de1",
            "earned": analyses_count >= 1,
            "description": "Ran your first business decision analysis using the Decision Engine.",
            "progress": 100 if analyses_count >= 1 else 0,
            "reward": "+100 Chops"
        },
        {
            "id": "top_contributor",
            "name": "Top Contributor",
            "icon": "Star",
            "color": "#e0a100",
            "earned": build_room_contributions >= 40,
            "description": "Contributed 40+ posts or replies to The Build Room.",
            "progress": min(100, int((build_room_contributions / 40) * 100)),
            "reward": "+500 Chops"
        },
        {
            "id": "generous_giver",
            "name": "Generous Giver",
            "icon": "Gift",
            "color": "#e87a02",
            "earned": True,
            "description": "Gifted 100+ Chops to fellow builders in the community.",
            "progress": 100,
            "reward": "+250 Chops"
        },
        {
            "id": "signal_setter",
            "name": "Signal Setter",
            "icon": "Zap",
            "color": "#7c6cf0",
            "earned": signal_contributions >= 3,
            "description": "Contributed 3+ high impact insights or comments to The Signal.",
            "progress": min(100, int((signal_contributions / 3) * 100)),
            "reward": "+200 Chops"
        },
        {
            "id": "community_pillar",
            "name": "Community Pillar",
            "icon": "Users",
            "color": "#2dbe6e",
            "earned": chops >= 1000,
            "description": "Earned 1,000+ total Chops and built high community reputation.",
            "progress": min(100, int((chops / 1000) * 100)),
            "reward": "+750 Chops"
        },
        # ─── CONSISTENCY & MILESTONES ───
        {
            "id": "7_day_streak",
            "name": "7 Day Streak",
            "icon": "Flame",
            "color": "#e87a02",
            "earned": streak >= 7,
            "description": "Maintained a 7-day continuous activity streak.",
            "progress": min(100, int((streak / 7) * 100)),
            "reward": "+150 Chops"
        },
        {
            "id": "14_day_streak",
            "name": "14 Day Streak",
            "icon": "Flame",
            "color": "#2dbe6e",
            "earned": streak >= 14,
            "description": "Maintained a 14-day activity streak in The Build Room.",
            "progress": min(100, int((streak / 14) * 100)),
            "reward": "+300 Chops"
        },
        {
            "id": "30_day_legend",
            "name": "30 Day Legend",
            "icon": "Flame",
            "color": "#ff9800",
            "earned": streak >= 30,
            "description": "Maintained cumulative 7-day shipping streaks across your builder journey.",
            "progress": min(100, int((streak / 30) * 100)),
            "reward": "+800 Chops"
        },
        {
            "id": "speed_operator",
            "name": "Speed Operator",
            "icon": "ShieldCheck",
            "color": "#12b5b0",
            "earned": missions_done >= 5 or analyses_count >= 5,
            "description": "Executed 5+ Decision Engine analysis missions in the same week.",
            "progress": min(100, int((max(missions_done, analyses_count) / 5) * 100)),
            "reward": "+400 Chops"
        },
        {
            "id": "strategic_thinker",
            "name": "Strategic Executor",
            "icon": "Brain",
            "color": "#7c6cf0",
            "earned": missions_done >= 1 or analyses_count >= 1,
            "description": "Completed an analysis mission within 7 days with insightful reflections.",
            "progress": 100 if (missions_done >= 1 or analyses_count >= 1) else 0,
            "reward": "+600 Chops"
        },
        {
            "id": "elite_founder",
            "name": "Elite Builder",
            "icon": "Crown",
            "color": "#e0a100",
            "earned": execution_score >= 75,
            "description": "Maintained at least a 75% Builder Execution Score in the last 30 days.",
            "progress": min(100, int((min(execution_score, 75) / 75) * 100)),
            "reward": "+1,500 Chops"
        },
    ]
    return all_badges


@router.get("/progress")
def get_user_progress(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Gamification / progress data for the current user.
    Returns: chops, level, streak, execution score, badges, missions stats.
    """
    try:
        user_id = current_user.id if hasattr(current_user, "id") else current_user.get("id")
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        chops = user.total_chops or 0

        # Analyses count (used as proxy for score dimensions)
        total_analyses = db.query(func.count(BusinessAnalysis.id)).filter(
            BusinessAnalysis.user_id == user_id
        ).scalar() or 0

        # 30-day analyses (for "this month" missions done metric)
        thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
        analyses_30d = db.query(func.count(BusinessAnalysis.id)).filter(
            BusinessAnalysis.user_id == user_id,
            BusinessAnalysis.created_at >= thirty_days_ago
        ).scalar() or 0

        # Execution streak
        streak = _compute_streak(db, user_id)

        # Community metrics for dynamic badges
        posts_count = db.query(func.count(CommunityDiscussion.id)).filter(
            CommunityDiscussion.user_id == user_id
        ).scalar() or 0
        replies_count = db.query(func.count(DiscussionReply.id)).filter(
            DiscussionReply.user_id == user_id
        ).scalar() or 0
        build_room_contributions = posts_count + replies_count

        signal_comments_count = db.query(func.count(SignalComment.id)).filter(
            SignalComment.user_id == user_id
        ).scalar() or 0
        signal_authored = db.query(func.count(Signal.id)).filter(
            Signal.author_id == user_id
        ).scalar() or 0
        signal_contributions = signal_comments_count + signal_authored

        pots_earned = db.query(func.count(DiscussionLike.id)).join(
            CommunityDiscussion, DiscussionLike.discussion_id == CommunityDiscussion.id
        ).filter(
            CommunityDiscussion.user_id == user_id
        ).scalar() or 0

        chops_gifted_sum = db.query(func.coalesce(func.sum(CommunityDiscussion.chops_gifted), 0)).filter(
            CommunityDiscussion.user_id == user_id
        ).scalar() or 0

        # Level info
        level_info = _resolve_level(chops)

        # Execution score — weighted composite
        avg_confidence = db.query(func.avg(BusinessAnalysis.confidence_score)).filter(
            BusinessAnalysis.user_id == user_id,
            BusinessAnalysis.confidence_score.isnot(None)
        ).scalar() or 0
        streak_score = min(100, streak * 14)
        analyses_score = min(100, total_analyses * 5)
        execution_score = int(
            (float(avg_confidence) * 0.35) +
            (streak_score * 0.30) +
            (analyses_score * 0.35)
        )

        badges = _compute_badges(
            total_analyses, streak, analyses_30d, chops,
            build_room_contributions=build_room_contributions,
            chops_gifted=chops_gifted_sum,
            signal_contributions=signal_contributions,
            execution_score=execution_score,
        )

        mission_pulse = compute_user_mission_pulse(db, user_id, include_private_details=True)

        return {
            "total_chops": chops,
            "execution_streak": streak,
            "login_streak": user.login_streak or 0,
            "total_analyses": total_analyses,
            "analyses_last_30_days": analyses_30d,
            "missions_done": mission_pulse["completed_steps_total"],
            "completed_missions": mission_pulse["completed_missions"],
            "mission_pulse": mission_pulse,
            "execution_score": execution_score,
            "pots_earned": pots_earned,
            "build_room_contributions": build_room_contributions,
            "chops_gifted": chops_gifted_sum,
            "signal_contributions": signal_contributions,
            "execution_metrics": [
                {"name": "Consistency",       "score": min(100, streak_score),   "color": "bg-green-500",  "textColor": "text-green-500"},
                {"name": "Action Completion", "score": min(100, analyses_score), "color": "bg-orange-500", "textColor": "text-orange-500"},
                {"name": "Execution Speed",   "score": min(100, int(float(avg_confidence) * 0.9)), "color": "bg-orange-500", "textColor": "text-orange-500"},
                {"name": "Follow-Through",    "score": min(100, int(float(avg_confidence))),        "color": "bg-blue-500",   "textColor": "text-blue-500"},
            ],
            **level_info,
            "badges": badges,
            "better_than_pct": min(98, execution_score + 10),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Progress endpoint error for user: {e}")
        raise HTTPException(status_code=500, detail=str(e))
