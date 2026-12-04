"""
Longitudinal Voo Insight Study Engine.

Generates a private, personalized Voo Insight study for each user's active
Decision Engine mission by analyzing:
1. All previous Check-up analyses (business goals, bottlenecks, constraints,
   what-to-stop directives, strategic priorities, confidence progression).
2. Cross-mission execution patterns & observations (completed steps, stalled
   steps, schedule stretches, completion timestamps, reflections, roadmap notes).
3. Behavioral telemetry (login streaks, check-up streaks, step-completion
   streaks, overdue state, and execution score).

Results are cached by user + analysis + day + deterministic evidence hash so
identical snapshots serve immediately from storage while any new Check-up,
completed step, reflection, streak shift, or overdue change triggers a fresh
AI-curated study via Grok 4.3 (or NVIDIA NIM fallback).
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from database.pg_models import (
    BusinessAnalysis,
    CommunityDiscussion,
    DiscussionReply,
    User,
    VooMissionStudy,
)
from decision_engine.voo_llm import call_voo_llm, clean_dashes, parse_json_object

logger = logging.getLogger(__name__)

VOO_STUDY_PROMPT_VERSION = "v1.0"
ALLOWED_INSIGHT_TYPES = {"stalled", "momentum", "tactical", "milestone"}

VOO_STUDY_SYSTEM_PROMPT = """IDENTITY

You are Voo, Lavoo's independent thinking partner and diagnostic execution analyst.
You are writing a private Voo Insight inside a founder's Decision Engine workspace.

YOUR JOB

Produce an AI-curated longitudinal study for THIS specific user on THIS specific mission step, combining:
1. Their full Check-up history (business goals, recurring bottlenecks, constraints, what-to-stop alerts, and whether they are compounding on one business or jumping across ideas).
2. Their cross-mission execution observations (which steps they finish vs where past missions stalled, reflections they wrote, roadmap notes, and timeline stretches).
3. Their consistency telemetry (login streak vs actual check-up streak vs actual mission step-completion streak, and overdue hours on the current step).

HARD RULES

- NEVER write generic boilerplate that could apply to another user stopping at the same step number on a different analysis. Name concrete specifics from their dossier: their business goal, diagnosed bottleneck, exact step text, prior mission stall step or completed work, or reflection theme.
- NEVER invent external statistics, industry percentages, or benchmark claims (never say "cuts completion by 20%" or "puts you ahead of 70%"). Cite ONLY verified numbers from the user's own dossier provided below.
- If their login streak is high while mission steps sit unfinished, call out the gap between logging in or running new analyses and closing real-world execution steps.
- If a prior reflection or note mentions a real obstacle or negative market signal (for example 0 replies, price resistance, time blocker), factor that observation directly into the insight instead of blindly celebrating a streak.
- Plain, clear English. Direct, perceptive, grounded, warm underneath. Never lecture, flatter, or use buzzwords ("unlock", "game-changer", "leverage", "at the end of the day", "in today's world").
- Zero em dashes and zero en dashes. Use commas, colons, or full stops.

OUTPUT FORMAT

Return only one valid JSON object with exactly these keys:
{
  "badge": "2 to 3 uppercase words describing the dominant pattern, e.g. EXECUTION STUDY, STALL PATTERN, BOTTLENECK DRIFT, REFLECTION SIGNAL, FOCUS CHECK, MOMENTUM GAP",
  "type": "one of: stalled, momentum, tactical, milestone",
  "insight": "40 to 90 words in 2 to 3 crisp sentences for the main Voo Insight card. Connect their historical pattern across analyses/missions/streaks directly to today's active step.",
  "study_summary": "50 to 110 words synthesizing what their full Lavoo record shows about how they diagnose, decide, and execute.",
  "observations": [
    "Concise data-backed bullet from their Check-up history",
    "Concise data-backed bullet from their mission completions, stall points, or reflections",
    "Concise data-backed bullet from their streak and current step pacing"
  ],
  "next_move": "One concrete, verifiable action or test for the active step in under 30 words."
}
No markdown, no code fences, no extra fields.
"""


def coerce_dict(value: Any, field_name: str = "field") -> dict:
    """Safely coerce a JSON column or string payload into a Python dict."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        if not value.strip():
            return {}
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
            logger.warning("[VooStudy] %s parsed to non-dict %s", field_name, type(parsed).__name__)
            return {}
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("[VooStudy] %s unparseable dict string: %r", field_name, exc)
            return {}
    return {}


def coerce_list(value: Any, field_name: str = "field") -> list:
    """Safely coerce a JSON column or string payload into a Python list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        if not value.strip():
            return []
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
            return [parsed] if parsed else []
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("[VooStudy] %s unparseable list string: %r", field_name, exc)
            return []
    if isinstance(value, dict):
        return [value]
    return []


def flatten_roadmap_tasks(analysis: BusinessAnalysis) -> List[Dict[str, Any]]:
    """
    Flatten execution_roadmap phases into ordered mission steps (one per Day N),
    matching the deduplication rule used across frontend roadmap components.
    """
    if not analysis or getattr(analysis, "execution_roadmap", None) is None:
        return []
    roadmap = coerce_list(getattr(analysis, "execution_roadmap", []), "execution_roadmap")
    flattened: List[Dict[str, Any]] = []
    for phase_index, phase in enumerate(roadmap):
        if isinstance(phase, str):
            try:
                phase = json.loads(phase)
            except (json.JSONDecodeError, ValueError):
                continue
        if not isinstance(phase, dict):
            continue
        tasks = coerce_list(phase.get("tasks"), "phase.tasks")
        seen = set()
        task_index = 0
        for raw_task in tasks:
            text_val = str(raw_task)
            key = " ".join(text_val.lower().split())[:60]
            if key in seen:
                continue
            seen.add(key)
            flattened.append(
                {
                    "text": text_val,
                    "phase": phase.get("phase") or phase.get("title"),
                    "frontend_id": f"task-{phase_index}-{task_index}",
                }
            )
            task_index += 1
    return flattened[:7]


def _extract_bottleneck_title(raw_bottleneck: Any) -> str:
    if isinstance(raw_bottleneck, str):
        try:
            parsed = json.loads(raw_bottleneck)
            if isinstance(parsed, dict):
                return str(parsed.get("title") or parsed.get("description") or "").strip()
        except Exception:
            return raw_bottleneck.strip()
        return raw_bottleneck.strip()
    if isinstance(raw_bottleneck, dict):
        return str(raw_bottleneck.get("title") or raw_bottleneck.get("description") or "").strip()
    return ""


def _extract_bottleneck_description(raw_bottleneck: Any) -> str:
    if isinstance(raw_bottleneck, str):
        try:
            parsed = json.loads(raw_bottleneck)
            if isinstance(parsed, dict):
                return str(parsed.get("description") or parsed.get("title") or "").strip()
        except Exception:
            return raw_bottleneck.strip()
    if isinstance(raw_bottleneck, dict):
        return str(raw_bottleneck.get("description") or "").strip()
    return ""


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            normalized = raw.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            try:
                parsed_date = datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                return parsed_date
            except ValueError:
                return None
    return None


def _compute_consecutive_day_streak(dates: List[datetime], now: datetime) -> int:
    if not dates:
        return 0
    active_days = {dt.astimezone(timezone.utc).date() for dt in dates}
    today = now.astimezone(timezone.utc).date()
    check_date = today if today in active_days else today - timedelta(days=1)
    streak = 0
    while check_date in active_days:
        streak += 1
        check_date -= timedelta(days=1)
    return streak


def _server_overdue_estimate(
    mission_config: dict,
    steps: List[dict],
    step_day: int,
    now: datetime,
) -> Tuple[bool, float]:
    """Compute fallback overdue flag and hours if the client did not supply them."""
    if not mission_config.get("activated_at"):
        return False, 0.0
    step_obj = next((s for s in steps if s["day"] == step_day), None)
    if step_obj and step_obj.get("done"):
        return False, 0.0
    start_str = mission_config.get("start_date")
    if not start_str:
        return False, 0.0
    anchor = _parse_iso_dt(start_str)
    activated = _parse_iso_dt(mission_config.get("activated_at"))
    if not anchor:
        return False, 0.0
    if activated:
        anchor = anchor.replace(
            hour=activated.hour,
            minute=activated.minute,
            second=activated.second,
        )
    day_plans = coerce_list(mission_config.get("day_plans"), "day_plans")
    offset_days = 0
    for d in range(1, step_day + 1):
        plan = next((p for p in day_plans if isinstance(p, dict) and p.get("day") == d), None)
        offset_days += int(plan.get("durationDays", 1) or 1) if plan else 1
    due_at = anchor + timedelta(days=offset_days)
    if now <= due_at:
        return False, 0.0
    hours = round((now - due_at).total_seconds() / 3600.0, 1)
    return True, hours


def _overdue_bucket(is_overdue: bool, hours_overdue: float) -> str:
    if not is_overdue:
        return "on_track"
    if hours_overdue < 12:
        return "overdue_lt12h"
    if hours_overdue < 48:
        return "overdue_12_48h"
    return "overdue_48h_plus"


def build_founder_dossier(
    db: Session,
    user: User,
    target_analysis: BusinessAnalysis,
    day_num: Optional[int] = None,
    is_overdue: Optional[bool] = None,
    hours_overdue: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Build a compact longitudinal execution and diagnosis dossier across ALL of a
    user's BusinessAnalysis records, mission completions, reflections, and streaks.
    """
    now = datetime.now(timezone.utc)
    analyses = (
        db.query(BusinessAnalysis)
        .filter(BusinessAnalysis.user_id == user.id)
        .order_by(BusinessAnalysis.created_at.desc(), BusinessAnalysis.id.desc())
        .all()
    )

    if target_analysis.id not in {a.id for a in analyses}:
        analyses.insert(0, target_analysis)

    thirty_days_ago = now - timedelta(days=30)
    analysis_dates: List[datetime] = []
    step_completion_dates: List[datetime] = []
    bottleneck_counter: Counter = Counter()
    stop_day_counter: Counter = Counter()

    completed_missions = 0
    active_missions = 0
    not_started_missions = 0
    total_steps_closed = 0
    total_reflections = 0
    total_roadmap_notes = 0
    stretched_steps_total = 0

    history_summaries: List[Dict[str, Any]] = []
    focus_payload: Dict[str, Any] = {}
    fingerprints: List[dict] = []

    for analysis in analyses:
        created_dt = _parse_iso_dt(analysis.created_at)
        if created_dt:
            analysis_dates.append(created_dt)

        tasks = flatten_roadmap_tasks(analysis)
        if not tasks:
            plans = coerce_list(analysis.action_plans, "action_plans")
            tasks = [
                {
                    "text": str(p.get("title") or p.get("action_title") or f"Action {i}"),
                    "phase": None,
                    "frontend_id": f"plan-{i}",
                }
                for i, p in enumerate(plans, 1)
                if isinstance(p, dict)
            ]

        user_progress = coerce_dict(analysis.user_progress, f"user_progress[{analysis.id}]")
        completed_actions = set(coerce_list(user_progress.get("completed_actions"), "completed_actions"))
        reflections = coerce_dict(user_progress.get("reflections"), "reflections")
        completion_dates = coerce_dict(user_progress.get("completion_dates"), "completion_dates")
        roadmap_comments = coerce_dict(user_progress.get("roadmap_comments"), "roadmap_comments")
        mission_config = coerce_dict(user_progress.get("mission_config"), "mission_config")
        day_plans = coerce_list(mission_config.get("day_plans"), "day_plans")

        steps_data: List[Dict[str, Any]] = []
        done_count = 0
        for idx, task in enumerate(tasks, 1):
            step_id = f"{analysis.id}_action_{idx}"
            is_done = step_id in completed_actions
            if is_done:
                done_count += 1
            comp_dt = _parse_iso_dt(completion_dates.get(step_id))
            if comp_dt:
                step_completion_dates.append(comp_dt)
            refl_text = str(reflections.get(step_id) or "").strip()
            comments_list = coerce_list(roadmap_comments.get(task["frontend_id"]), "task_comments")
            plan_entry = next((p for p in day_plans if isinstance(p, dict) and p.get("day") == idx), None)
            dur_days = int(plan_entry.get("durationDays", 1) or 1) if plan_entry else 1
            if dur_days > 1:
                stretched_steps_total += 1
            if refl_text:
                total_reflections += 1
            total_roadmap_notes += len(comments_list)

            steps_data.append(
                {
                    "day": idx,
                    "text": task["text"],
                    "phase": task.get("phase"),
                    "done": is_done,
                    "duration_days": dur_days,
                    "completed_at": comp_dt.isoformat() if comp_dt else None,
                    "reflection": refl_text[:280] if refl_text else "",
                    "notes": [
                        str(c.get("text") or "")[:180]
                        for c in comments_list[-2:]
                        if isinstance(c, dict) and str(c.get("text") or "").strip()
                    ],
                }
            )

        total_steps = len(steps_data)
        total_steps_closed += done_count
        if total_steps > 0 and done_count >= total_steps:
            mission_status = "completed"
            completed_missions += 1
        elif done_count > 0 or mission_config.get("activated_at"):
            mission_status = "active"
            active_missions += 1
        else:
            mission_status = "not_started"
            not_started_missions += 1

        next_incomplete = next((s for s in steps_data if not s["done"]), None)
        if analysis.id != target_analysis.id and mission_status != "completed" and next_incomplete:
            stop_day_counter[next_incomplete["day"]] += 1

        bottleneck_title = _extract_bottleneck_title(analysis.primary_bottleneck)
        if bottleneck_title:
            bottleneck_counter[bottleneck_title] += 1

        fingerprints.append(
            {
                "id": analysis.id,
                "goal": (analysis.business_goal or "")[:120],
                "completed": sorted(completed_actions),
                "reflections": {k: str(v)[:200] for k, v in sorted(reflections.items())},
                "day_plans": day_plans,
                "activated": bool(mission_config.get("activated_at")),
                "comments_count": sum(len(coerce_list(v)) for v in roadmap_comments.values()),
            }
        )

        record_summary = {
            "analysis_id": analysis.id,
            "is_current": analysis.id == target_analysis.id,
            "created_at": created_dt.strftime("%Y-%m-%d") if created_dt else None,
            "business_goal": (analysis.business_goal or "")[:220],
            "primary_bottleneck": bottleneck_title[:160],
            "strategic_priority": (analysis.strategic_priority or "")[:160],
            "what_to_stop": (analysis.what_to_stop or "")[:160],
            "confidence_score": analysis.confidence_score,
            "status": mission_status,
            "completed_steps": done_count,
            "total_steps": total_steps,
            "stopped_at_step": (
                f"Step {next_incomplete['day']}: {next_incomplete['text'][:120]}"
                if next_incomplete
                else "All steps completed"
            ),
            "reflections": [
                {"day": s["day"], "reflection": s["reflection"]}
                for s in steps_data
                if s["reflection"]
            ],
            "roadmap_notes": [
                {"day": s["day"], "notes": s["notes"]}
                for s in steps_data
                if s["notes"]
            ],
        }
        history_summaries.append(record_summary)

        if analysis.id == target_analysis.id:
            if day_num is not None and steps_data:
                resolved_day = max(1, min(int(day_num), total_steps))
            elif next_incomplete:
                resolved_day = next_incomplete["day"]
            else:
                resolved_day = total_steps or 1

            active_step = next((s for s in steps_data if s["day"] == resolved_day), None)
            if is_overdue is None:
                srv_overdue, srv_hours = _server_overdue_estimate(mission_config, steps_data, resolved_day, now)
                resolved_overdue = srv_overdue
                resolved_hours = srv_hours if hours_overdue is None else float(hours_overdue)
            else:
                resolved_overdue = bool(is_overdue)
                resolved_hours = float(hours_overdue or 0.0)

            secondary_list = [
                str(c.get("title") or c.get("description") or c)
                if isinstance(c, dict)
                else str(c)
                for c in coerce_list(analysis.secondary_constraints, "secondary_constraints")
            ]

            focus_payload = {
                "analysis_id": analysis.id,
                "business_goal": (analysis.business_goal or "").strip(),
                "strategic_priority": (analysis.strategic_priority or "").strip(),
                "bottleneck_title": bottleneck_title,
                "bottleneck_description": _extract_bottleneck_description(analysis.primary_bottleneck)[:260],
                "secondary_constraints": [s[:120] for s in secondary_list[:3]],
                "what_to_stop": (analysis.what_to_stop or "").strip()[:220],
                "confidence_score": analysis.confidence_score,
                "completed_count": done_count,
                "total_steps": total_steps,
                "active_day": resolved_day,
                "active_step_text": active_step["text"] if active_step else (analysis.strategic_priority or ""),
                "active_step_phase": active_step.get("phase") if active_step else None,
                "active_step_done": bool(active_step["done"]) if active_step else False,
                "active_step_duration_days": active_step["duration_days"] if active_step else 1,
                "all_steps_done": total_steps > 0 and done_count >= total_steps,
                "is_overdue": resolved_overdue,
                "hours_overdue": round(resolved_hours, 1),
                "mission_activated": bool(mission_config.get("activated_at")),
                "opening_note": (mission_config.get("opening_note") or "")[:200],
                "steps": steps_data,
            }

    analyses_30d = sum(1 for dt in analysis_dates if dt >= thirty_days_ago)
    checkup_streak = _compute_consecutive_day_streak(analysis_dates, now)
    step_execution_streak = _compute_consecutive_day_streak(step_completion_dates, now)
    login_streak = int(getattr(user, "login_streak", 0) or 0)

    days_since_last_step: Optional[int] = None
    if step_completion_dates:
        latest_step_dt = max(step_completion_dates)
        days_since_last_step = max(0, (now - latest_step_dt).days)

    build_room_posts = (
        db.query(CommunityDiscussion.id)
        .filter(CommunityDiscussion.user_id == user.id)
        .count()
    )
    build_room_replies = (
        db.query(DiscussionReply.id)
        .filter(DiscussionReply.user_id == user.id)
        .count()
    )

    prior_studies_rows = (
        db.query(VooMissionStudy)
        .filter(
            VooMissionStudy.user_id == user.id,
            VooMissionStudy.analysis_id != target_analysis.id,
            VooMissionStudy.source == "ai",
        )
        .order_by(VooMissionStudy.updated_at.desc(), VooMissionStudy.id.desc())
        .limit(5)
        .all()
    )
    prior_ai_observations = [
        {
            "analysis_id": ps.analysis_id,
            "step_day": ps.step_day,
            "badge": ps.badge,
            "insight": (ps.insight_text or "")[:220],
            "observations": (ps.observations or [])[:3] if isinstance(ps.observations, list) else [],
        }
        for ps in prior_studies_rows
    ]

    conf_values = [float(a.confidence_score) for a in analyses if a.confidence_score is not None]
    avg_confidence = round(sum(conf_values) / len(conf_values), 1) if conf_values else 0.0
    streak_score = min(100, checkup_streak * 14)
    analyses_score = min(100, len(analyses) * 5)
    execution_score = int((avg_confidence * 0.35) + (streak_score * 0.30) + (analyses_score * 0.35))
    better_than_pct = min(98, execution_score + 10)

    unique_goals = []
    seen_goal_keys = set()
    for h in history_summaries:
        key = " ".join(h["business_goal"].lower().split())[:70]
        if key and key not in seen_goal_keys:
            seen_goal_keys.add(key)
            unique_goals.append(h["business_goal"])

    most_common_stop = stop_day_counter.most_common(1)[0] if stop_day_counter else None
    recurring_bottlenecks = [
        {"title": title, "count": cnt}
        for title, cnt in bottleneck_counter.most_common(3)
    ]

    latest_reflection = None
    for h in history_summaries:
        if h["reflections"]:
            latest_reflection = {
                "analysis_id": h["analysis_id"],
                "goal": h["business_goal"][:100],
                "day": h["reflections"][-1]["day"],
                "text": h["reflections"][-1]["reflection"],
            }
            break

    overdue_bucket = _overdue_bucket(
        focus_payload.get("is_overdue", False),
        focus_payload.get("hours_overdue", 0.0),
    )

    hash_input = {
        "prompt_version": VOO_STUDY_PROMPT_VERSION,
        "user_id": user.id,
        "target_analysis_id": target_analysis.id,
        "active_day": focus_payload.get("active_day", 1),
        "all_steps_done": focus_payload.get("all_steps_done", False),
        "overdue_bucket": overdue_bucket,
        "login_streak": login_streak,
        "checkup_streak": checkup_streak,
        "step_execution_streak": step_execution_streak,
        "analyses": fingerprints[:15],
    }
    evidence_hash = hashlib.sha256(
        json.dumps(hash_input, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    return {
        "evidence_hash": evidence_hash,
        "focus": focus_payload,
        "history": history_summaries[:8],
        "prior_ai_observations": prior_ai_observations,
        "patterns": {
            "total_analyses": len(analyses),
            "analyses_last_30_days": analyses_30d,
            "unique_goal_count": len(unique_goals),
            "recent_goals": unique_goals[:5],
            "completed_missions": completed_missions,
            "active_missions": active_missions,
            "not_started_missions": not_started_missions,
            "total_steps_closed": total_steps_closed,
            "total_reflections": total_reflections,
            "total_roadmap_notes": total_roadmap_notes,
            "stretched_steps_total": stretched_steps_total,
            "avg_confidence": avg_confidence,
            "recurring_bottlenecks": recurring_bottlenecks,
            "most_common_other_stop_day": most_common_stop[0] if most_common_stop else None,
            "most_common_other_stop_count": most_common_stop[1] if most_common_stop else 0,
            "latest_reflection": latest_reflection,
        },
        "telemetry": {
            "login_streak": login_streak,
            "checkup_streak": checkup_streak,
            "step_execution_streak": step_execution_streak,
            "days_since_last_step": days_since_last_step,
            "execution_score": execution_score,
            "better_than_pct": better_than_pct,
            "total_chops": int(getattr(user, "total_chops", 0) or 0),
            "venture_stage": (getattr(user, "venture_stage", None) or "").strip(),
            "current_goal": (getattr(user, "current_goal", None) or "").strip(),
            "build_room_contributions": build_room_posts + build_room_replies,
        },
    }


def _format_user_prompt(dossier: Dict[str, Any]) -> str:
    focus = dossier["focus"]
    patterns = dossier["patterns"]
    telemetry = dossier["telemetry"]
    prior_histories = [h for h in dossier["history"] if not h["is_current"]][:6]
    current_history = next((h for h in dossier["history"] if h["is_current"]), None)

    compact_payload = {
        "current_mission": {
            "analysis_id": focus.get("analysis_id"),
            "business_goal": focus.get("business_goal"),
            "strategic_priority": focus.get("strategic_priority"),
            "primary_bottleneck": focus.get("bottleneck_title"),
            "bottleneck_detail": focus.get("bottleneck_description"),
            "secondary_constraints": focus.get("secondary_constraints"),
            "what_to_stop": focus.get("what_to_stop"),
            "completed_steps": focus.get("completed_count"),
            "total_steps": focus.get("total_steps"),
            "active_day": focus.get("active_day"),
            "active_step_text": focus.get("active_step_text"),
            "active_step_done": focus.get("active_step_done"),
            "active_step_duration_days": focus.get("active_step_duration_days"),
            "all_steps_done": focus.get("all_steps_done"),
            "is_overdue": focus.get("is_overdue"),
            "hours_overdue": focus.get("hours_overdue"),
            "opening_note": focus.get("opening_note"),
            "reflections_this_mission": current_history.get("reflections", []) if current_history else [],
            "roadmap_notes_this_mission": current_history.get("roadmap_notes", []) if current_history else [],
        },
        "cross_analysis_summary": patterns,
        "previous_analyses": prior_histories,
        "previous_mission_ai_observations": dossier.get("prior_ai_observations", []),
        "user_telemetry": telemetry,
    }
    return (
        "Analyze this founder's longitudinal Lavoo execution dossier and generate their private Voo Insight JSON:\n\n"
        + json.dumps(compact_payload, ensure_ascii=False, indent=2)
    )


def _validate_and_clean_study(parsed: Optional[dict]) -> Optional[Dict[str, Any]]:
    if not isinstance(parsed, dict):
        return None
    insight = clean_dashes(str(parsed.get("insight") or "")).strip()
    if len(insight.split()) < 12:
        return None
    badge = clean_dashes(str(parsed.get("badge") or "EXECUTION STUDY")).upper().strip() or "EXECUTION STUDY"
    insight_type = str(parsed.get("type") or "tactical").strip().lower()
    if insight_type not in ALLOWED_INSIGHT_TYPES:
        insight_type = "tactical"
    study_summary = clean_dashes(str(parsed.get("study_summary") or insight)).strip()
    raw_obs = parsed.get("observations")
    observations = []
    if isinstance(raw_obs, list):
        for item in raw_obs[:4]:
            cleaned_item = clean_dashes(str(item or "")).strip()
            if cleaned_item:
                observations.append(cleaned_item)
    next_move = clean_dashes(str(parsed.get("next_move") or "")).strip()

    return {
        "badge": badge[:60],
        "type": insight_type,
        "insight": insight,
        "study_summary": study_summary,
        "observations": observations,
        "next_move": next_move,
    }


def build_personalized_fallback(dossier: Dict[str, Any]) -> Dict[str, Any]:
    """
    Generate a specific, non-generic fallback study from the user's real dossier
    whenever the LLM provider is unavailable. Never produces identical generic copy
    across different goals, bottlenecks, or execution histories.
    """
    focus = dossier["focus"]
    patterns = dossier["patterns"]
    telemetry = dossier["telemetry"]

    goal = focus.get("business_goal") or "your current business goal"
    short_goal = goal[:80].rstrip(" .")
    bottleneck = focus.get("bottleneck_title") or "your primary bottleneck"
    day_num = focus.get("active_day", 1)
    step_text = (focus.get("active_step_text") or "").strip()[:140]
    total_analyses = patterns.get("total_analyses", 1)
    unique_goals = patterns.get("unique_goal_count", 1)
    total_closed = patterns.get("total_steps_closed", 0)
    login_streak = telemetry.get("login_streak", 0)
    step_streak = telemetry.get("step_execution_streak", 0)
    is_overdue = focus.get("is_overdue", False)
    hours_overdue = focus.get("hours_overdue", 0.0)
    common_stop = patterns.get("most_common_other_stop_day")
    stop_count = patterns.get("most_common_other_stop_count", 0)
    latest_ref = patterns.get("latest_reflection")

    observations: List[str] = []
    if total_analyses > 1:
        if unique_goals >= 2:
            observations.append(
                f"You have run {total_analyses} Check-ups across {unique_goals} distinct goals, with {total_closed} mission steps closed overall."
            )
        else:
            observations.append(
                f"You have run {total_analyses} Check-ups iterating on {short_goal}, closing {total_closed} steps total."
            )
    else:
        observations.append(
            f"This is your first Check-up, targeting \"{short_goal}\" with primary bottleneck \"{bottleneck}\"."
        )

    if common_stop and stop_count >= 1:
        observations.append(
            f"{stop_count} prior incomplete mission{'s' if stop_count != 1 else ''} paused at Step {common_stop}."
        )
    elif latest_ref:
        observations.append(
            f"Latest reflection (Step {latest_ref['day']}): \"{latest_ref['text'][:110]}\"."
        )

    observations.append(
        f"Current streaks: {login_streak}-day login streak vs {step_streak}-day mission step streak."
    )

    if focus.get("all_steps_done"):
        badge = "MISSION COMPLETE"
        insight_type = "milestone"
        insight = clean_dashes(
            f"You closed all {focus.get('total_steps', 0)} steps for \"{short_goal}\" directly addressing \"{bottleneck}\". "
            f"Across {total_analyses} total Check-up{'s' if total_analyses != 1 else ''} ({total_closed} steps closed), compare your reflections against real customer outcomes before choosing your next Check-up."
        )
        next_move = f"Verify one measurable result linked to \"{bottleneck}\" before opening a new Check-up."
    elif is_overdue:
        badge = "STALL PATTERN" if common_stop == day_num else "EXECUTION STUDY"
        insight_type = "stalled"
        history_clause = (
            f"Across your {total_analyses} Check-ups, {stop_count} prior mission{'s' if stop_count != 1 else ''} stalled around Step {common_stop}, "
            if common_stop
            else f"On \"{short_goal}\", "
        )
        streak_clause = (
            f"even while keeping a {login_streak}-day login streak active"
            if login_streak > step_streak and login_streak >= 2
            else f"with Step {day_num} now {int(round(hours_overdue))}h overdue"
        )
        insight = clean_dashes(
            f"{history_clause}{streak_clause}. Your diagnosed bottleneck is \"{bottleneck}\". "
            f"Do not open another plan until you close a smaller proof version of Step {day_num}: {step_text}"
        )
        next_move = f"Spend 20 minutes completing the smallest real-world test of Step {day_num} and log what happened."
    elif latest_ref:
        badge = "REFLECTION SIGNAL"
        insight_type = "tactical"
        insight = clean_dashes(
            f"Your earlier note on Step {latest_ref['day']} (\"{latest_ref['text'][:90]}\") shapes how you should approach \"{bottleneck}\" on Step {day_num}. "
            f"Focus Step {day_num} ({step_text}) strictly on testing that lesson rather than repeating the same motion."
        )
        next_move = f"Apply your Step {latest_ref['day']} lesson directly inside Step {day_num} and write what changed."
    elif total_analyses > 1 and total_closed == 0 and login_streak >= 2:
        badge = "FOCUS CHECK"
        insight_type = "stalled"
        insight = clean_dashes(
            f"You have run {total_analyses} Check-ups across {unique_goals} goal{'s' if unique_goals != 1 else ''} and hold a {login_streak}-day login streak, yet 0 mission steps are closed. "
            f"Stay with \"{short_goal}\" today and break the diagnosis loop by finishing Step {day_num}: {step_text}"
        )
        next_move = f"Close Step {day_num} before running any new Check-up."
    else:
        badge = "EXECUTION STUDY"
        insight_type = "momentum" if step_streak >= 2 else "tactical"
        insight = clean_dashes(
            f"For \"{short_goal}\", your primary constraint is \"{bottleneck}\". "
            f"With a {login_streak}-day login streak and {total_closed} completed step{'s' if total_closed != 1 else ''} across {total_analyses} Check-up{'s' if total_analyses != 1 else ''}, use Step {day_num} ({step_text}) to produce verifiable external evidence."
        )
        next_move = f"Define the concrete outcome that proves Step {day_num} moved \"{bottleneck}\" today."

    study_summary = clean_dashes(
        f"Study across {total_analyses} Check-up{'s' if total_analyses != 1 else ''} ({unique_goals} goal{'s' if unique_goals != 1 else ''}), "
        f"{total_closed} completed mission step{'s' if total_closed != 1 else ''}, and {patterns.get('total_reflections', 0)} recorded reflection{'s' if patterns.get('total_reflections', 0) != 1 else ''}."
    )

    return {
        "badge": badge,
        "type": insight_type,
        "insight": insight,
        "study_summary": study_summary,
        "observations": observations,
        "next_move": next_move,
    }


def _format_study_response(
    record: VooMissionStudy,
    dossier: Dict[str, Any],
    cached: bool,
) -> Dict[str, Any]:
    return {
        "analysis_id": record.analysis_id,
        "step_day": record.step_day,
        "badge": record.badge,
        "type": record.insight_type,
        "insight": record.insight_text,
        "study_summary": record.study_summary or record.insight_text,
        "observations": record.observations if isinstance(record.observations, list) else [],
        "next_move": record.next_move or "",
        "source": record.source,
        "is_ai": record.source == "ai",
        "model_used": record.model_used,
        "evidence_hash": record.evidence_hash,
        "cached": cached,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
        "dossier_meta": {
            "total_analyses": dossier["patterns"]["total_analyses"],
            "unique_goal_count": dossier["patterns"]["unique_goal_count"],
            "completed_missions": dossier["patterns"]["completed_missions"],
            "total_steps_closed": dossier["patterns"]["total_steps_closed"],
            "total_reflections": dossier["patterns"]["total_reflections"],
            "login_streak": dossier["telemetry"]["login_streak"],
            "checkup_streak": dossier["telemetry"]["checkup_streak"],
            "step_execution_streak": dossier["telemetry"]["step_execution_streak"],
            "active_day": dossier["focus"].get("active_day", 1),
            "is_overdue": dossier["focus"].get("is_overdue", False),
        },
    }


def get_or_generate_voo_study(
    db: Session,
    user: User,
    analysis: BusinessAnalysis,
    day_num: Optional[int] = None,
    is_overdue: Optional[bool] = None,
    hours_overdue: Optional[float] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Retrieve a fresh Voo longitudinal study for (user, analysis, step_day) or
    generate and persist a new one via Grok 4.3 / NVIDIA fallback when state
    changes (different dossier hash) or when force_refresh is requested.
    """
    dossier = build_founder_dossier(
        db=db,
        user=user,
        target_analysis=analysis,
        day_num=day_num,
        is_overdue=is_overdue,
        hours_overdue=hours_overdue,
    )
    resolved_day = int(dossier["focus"].get("active_day", 1) or 1)
    evidence_hash = dossier["evidence_hash"]

    existing = (
        db.query(VooMissionStudy)
        .filter(
            VooMissionStudy.user_id == user.id,
            VooMissionStudy.analysis_id == analysis.id,
            VooMissionStudy.step_day == resolved_day,
        )
        .order_by(VooMissionStudy.updated_at.desc(), VooMissionStudy.id.desc())
        .first()
    )

    if (
        not force_refresh
        and existing
        and existing.evidence_hash == evidence_hash
        and existing.source == "ai"
    ):
        return _format_study_response(existing, dossier, cached=True)

    user_prompt = _format_user_prompt(dossier)
    raw_content, model_used = call_voo_llm(
        system_prompt=VOO_STUDY_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        mode="mission_study",
        temperature=0.45,
        max_tokens=900,
        use_web_search=False,
    )

    parsed = _validate_and_clean_study(parse_json_object(raw_content or ""))
    source = "ai"
    if not parsed:
        # If an AI study already exists for this exact snapshot and refresh failed,
        # prefer the earlier AI study over overwriting it with a fallback.
        if existing and existing.source == "ai" and existing.evidence_hash == evidence_hash:
            return _format_study_response(existing, dossier, cached=True)
        parsed = build_personalized_fallback(dossier)
        source = "fallback"
        model_used = None

    snapshot = {
        "patterns": dossier["patterns"],
        "telemetry": dossier["telemetry"],
        "active_day": resolved_day,
        "business_goal": dossier["focus"].get("business_goal"),
        "bottleneck_title": dossier["focus"].get("bottleneck_title"),
    }

    if existing:
        existing.evidence_hash = evidence_hash
        existing.badge = parsed["badge"]
        existing.insight_type = parsed["type"]
        existing.insight_text = parsed["insight"]
        existing.study_summary = parsed["study_summary"]
        existing.observations = parsed["observations"]
        existing.next_move = parsed["next_move"]
        existing.dossier_snapshot = snapshot
        existing.model_used = model_used
        existing.source = source
        existing.updated_at = datetime.now(timezone.utc)
        record = existing
    else:
        record = VooMissionStudy(
            user_id=user.id,
            analysis_id=analysis.id,
            step_day=resolved_day,
            evidence_hash=evidence_hash,
            badge=parsed["badge"],
            insight_type=parsed["type"],
            insight_text=parsed["insight"],
            study_summary=parsed["study_summary"],
            observations=parsed["observations"],
            next_move=parsed["next_move"],
            dossier_snapshot=snapshot,
            model_used=model_used,
            source=source,
        )
        db.add(record)

    try:
        db.commit()
        db.refresh(record)
    except Exception as exc:
        logger.warning("[VooStudy] Failed to persist VooMissionStudy: %s", exc)
        db.rollback()
        return {
            "analysis_id": analysis.id,
            "step_day": resolved_day,
            "badge": parsed["badge"],
            "type": parsed["type"],
            "insight": parsed["insight"],
            "study_summary": parsed["study_summary"],
            "observations": parsed["observations"],
            "next_move": parsed["next_move"],
            "source": source,
            "is_ai": source == "ai",
            "model_used": model_used,
            "evidence_hash": evidence_hash,
            "cached": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "dossier_meta": {
                "total_analyses": dossier["patterns"]["total_analyses"],
                "unique_goal_count": dossier["patterns"]["unique_goal_count"],
                "completed_missions": dossier["patterns"]["completed_missions"],
                "total_steps_closed": dossier["patterns"]["total_steps_closed"],
                "total_reflections": dossier["patterns"]["total_reflections"],
                "login_streak": dossier["telemetry"]["login_streak"],
                "checkup_streak": dossier["telemetry"]["checkup_streak"],
                "step_execution_streak": dossier["telemetry"]["step_execution_streak"],
                "active_day": resolved_day,
                "is_overdue": dossier["focus"].get("is_overdue", False),
            },
        }

    return _format_study_response(record, dossier, cached=False)
