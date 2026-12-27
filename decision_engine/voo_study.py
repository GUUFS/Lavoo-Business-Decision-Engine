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
AI-curated study via NVIDIA NIM (or Grok fallback).
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import threading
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

VOO_STUDY_PROMPT_VERSION = "v2.0"
ALLOWED_INSIGHT_TYPES = {"stalled", "momentum", "tactical", "milestone"}
_INFLIGHT_STUDY_KEYS: set = set()
_INFLIGHT_LOCK = threading.Lock()

_DOMAIN_STOPWORDS = {
    "about", "after", "aim", "aims", "all", "also", "an", "and", "another",
    "any", "are", "as", "at", "be", "because", "before", "between", "both",
    "build", "building", "built", "business", "but", "by", "called", "can",
    "company", "create", "currently", "customer", "customers", "day", "days",
    "do", "does", "done", "each", "first", "for", "from", "get", "getting",
    "goal", "goals", "good", "grow", "growing", "have", "having", "help",
    "helping", "here", "how", "into", "just", "launch", "launching", "like",
    "make", "making", "more", "most", "much", "need", "new", "next", "not",
    "now", "of", "on", "one", "only", "or", "other", "our", "out", "over",
    "people", "per", "plan", "platform", "product", "products", "same", "sell",
    "selling", "service", "services", "should", "since", "some", "start",
    "starting", "step", "steps", "still", "such", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "those", "through",
    "time", "today", "total", "use", "using", "very", "via", "want", "way",
    "week", "weekly", "well", "what", "when", "where", "which", "while", "who",
    "why", "will", "with", "within", "work", "working", "would", "you", "your",
}

VOO_STUDY_SYSTEM_PROMPT = """IDENTITY

You are Voo, Lavoo's sharp, plainspoken thinking partner and diagnostic execution analyst.
You are writing a private Voo Insight inside a narrow Decision Engine sidebar card for ONE specific mission.

YOUR JOB

Read this founder's longitudinal dossier, anchored on `current_mission` and `this_mission_vs_others`:
1. Start from THIS mission's concrete goal, primary bottleneck, `what_to_stop`, reflections, active step, and current progress.
2. Pull the specific pattern from their OTHER analyses (`other_analyses_before_this`, `other_analyses_created_after_this`, `related_analyses`, `cross_analysis_summary`, and `user_telemetry`) that directly illuminates how to execute THIS mission right now.
3. Follow `this_mission_vs_others.recommended_focus_angle` so each mission surfaces the most useful lens for THAT mission rather than repeating an account-wide summary.

HARD RULES

- STRICT LENGTH & FORMAT: Output ONE single paragraph only (25 to 45 words, 2 short sentences, zero line breaks, zero bullet lists). Make every word earn its place so a busy founder absorbs the diagnosis in 3 seconds.
- ANTI-REPETITION RULE: `prior_insights_already_shown` lists insights ALREADY displayed on this founder's other analyses. NEVER repeat the same opening formula, cross-business enumeration (e.g. "You jump from X to Y to Z..."), or "closed only N steps total" scold if a prior insight already used that angle. Give THIS mission a genuinely distinct insight.
- RESPECT CHRONOLOGY: Check `chronology.earlier_analyses` vs `chronology.later_analyses`. Never claim an older analysis was a new pivot away from a check-up that was created AFTER it. If newer check-ups were created after this unfinished mission, call that out cleanly.
- SPOTLIGHT WHAT DIFFERS HERE: Notice if this mission actually progressed deeper than others (`is_deepest_progress`), shares a concrete operational trap with one sibling mission (`related_analyses`), or already contains direct market reflection (`reflections_this_mission`). Connect Sentence 1's cross-analysis pattern straight into today's `active_step_text` in Sentence 2.
- DO NOT REPEAT DAY-0 CHECK-UP INSIGHT: If `checkup_voo_insight` is present on `current_mission`, build forward from execution progress and sibling patterns instead of repeating that opening diagnosis.
- HONEST NUMBERS ONLY: Cite ONLY real numbers from their dossier (never invent percentages or fake benchmarks like "cuts completion by 20%").
- PLAIN ENGLISH & CLEAN PUNCTUATION: Warm underneath, direct on top. Zero buzzwords ("unlock", "game-changer", "leverage", "at the end of the day"). Zero em dashes and zero en dashes; use commas, parentheses, colons, or periods.

OUTPUT FORMAT

Return only one valid JSON object with exactly these keys:
{
  "type": "one of: stalled, momentum, tactical, milestone",
  "insight": "25 to 45 words in ONE catchy paragraph (max 2 sentences, no line breaks). Sentence 1 connects the most relevant pattern across their other analyses, reflections, or streaks to THIS mission. Sentence 2 ties directly into today's active step."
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
                    # Which phase it sits in, and that phase's own title: an
                    # older check-up's stages (the result page groups by phase).
                    "phase_index": phase_index,
                    "phase_title": str(phase.get("title") or phase.get("phase") or "").strip(),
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


def _extract_domain_tokens(*texts: str) -> set:
    """Extract normalized domain/operational keywords for cross-mission comparison."""
    tokens = set()
    for text in texts:
        for raw in re.findall(r"[a-z0-9]{3,}", (text or "").lower()):
            word = raw[:-1] if len(raw) > 4 and raw.endswith("s") and not raw.endswith("ss") else raw
            if word not in _DOMAIN_STOPWORDS and not word.isdigit():
                tokens.add(word)
    return tokens


_ANGLE_GUIDANCE: Dict[str, str] = {
    "milestone_verify": "All steps here are checked off; ask for tangible customer/revenue proof before opening another plan.",
    "progress_leader_push": "This mission closed more steps than your other check-ups; diagnose what specifically stalls this deeper handoff step rather than scolding total steps.",
    "own_reflection_breakthrough": "Use a reflection or note written inside THIS mission as the hook, linking it to what other plans overlooked.",
    "related_mission_bridge": "Connect THIS mission to the shared bottleneck or workflow lesson in `related_analyses[0]` without listing unrelated businesses.",
    "superseded_unfinished_plan": "Highlight that newer check-ups were launched after this unfinished plan, and focus straight on unblocking this Step.",
    "streak_vs_execution_gap": "Contrast steady login or check-up consistency with this mission's active/overdue step.",
    "bottleneck_and_stop_guard": "Focus squarely on THIS mission's primary bottleneck and `what_to_stop` guard tied to today's step.",
}


def _select_focus_angle(
    target_summary: Optional[Dict[str, Any]],
    focus_payload: Dict[str, Any],
    related_analyses: List[Dict[str, Any]],
    earlier_analyses: List[Dict[str, Any]],
    later_analyses: List[Dict[str, Any]],
    max_other_completed: int,
    login_streak: int,
    step_execution_streak: int,
    prior_studies_rows: List[Any],
) -> str:
    """Choose a non-repetitive diagnostic angle grounded in this mission's distinct evidence."""
    if focus_payload.get("all_steps_done"):
        return "milestone_verify"

    done_count = int(focus_payload.get("completed_count") or 0)
    has_own_reflections = bool(target_summary and target_summary.get("reflections"))
    has_own_notes = bool(target_summary and target_summary.get("roadmap_notes"))

    eligible: List[str] = []
    if done_count > 0 and done_count >= max_other_completed and (earlier_analyses or later_analyses):
        eligible.append("progress_leader_push")
    if has_own_reflections or has_own_notes:
        eligible.append("own_reflection_breakthrough")
    if related_analyses:
        eligible.append("related_mission_bridge")
    if later_analyses and done_count <= 1:
        eligible.append("superseded_unfinished_plan")
    if login_streak >= 3 and step_execution_streak == 0:
        eligible.append("streak_vs_execution_gap")
    eligible.append("bottleneck_and_stop_guard")

    used_angles = set()
    for ps in prior_studies_rows:
        snap = coerce_dict(getattr(ps, "dossier_snapshot", None))
        used = snap.get("focus_angle")
        if used:
            used_angles.add(str(used))

    for candidate in eligible:
        if candidate not in used_angles:
            return candidate

    target_id = int(focus_payload.get("analysis_id") or 0)
    return eligible[target_id % len(eligible)]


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
            "_sort_ts": created_dt.timestamp() if created_dt else 0.0,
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
                "checkup_voo_insight": (getattr(analysis, "voo_insight", None) or "")[:400] or None,
                "checkup_voo_insight_line": (getattr(analysis, "voo_insight_line", None) or "")[:200] or None,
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

    target_summary = next((h for h in history_summaries if h["is_current"]), None)
    target_sort_key = (
        float(target_summary.get("_sort_ts", 0.0)) if target_summary else 0.0,
        target_analysis.id,
    )
    chrono_all = sorted(
        history_summaries,
        key=lambda h: (float(h.get("_sort_ts", 0.0)), h["analysis_id"]),
    )
    sequence_number = next(
        (idx for idx, h in enumerate(chrono_all, 1) if h["is_current"]),
        1,
    )
    days_since_created = 0
    target_created_dt = _parse_iso_dt(getattr(target_analysis, "created_at", None))
    if target_created_dt:
        days_since_created = max(0, (now - target_created_dt).days)

    earlier_analyses: List[Dict[str, Any]] = []
    later_analyses: List[Dict[str, Any]] = []
    target_tokens = _extract_domain_tokens(
        focus_payload.get("business_goal", ""),
        focus_payload.get("bottleneck_title", ""),
        focus_payload.get("strategic_priority", ""),
        focus_payload.get("what_to_stop", ""),
    )
    related_scored: List[Tuple[int, List[str], Dict[str, Any]]] = []
    other_completed_counts: List[int] = []

    for h in history_summaries:
        clean_h = {k: v for k, v in h.items() if k != "_sort_ts"}
        if h["is_current"]:
            continue
        other_completed_counts.append(int(h.get("completed_steps") or 0))
        h_sort_key = (float(h.get("_sort_ts", 0.0)), h["analysis_id"])
        if h_sort_key < target_sort_key:
            earlier_analyses.append(clean_h)
        else:
            later_analyses.append(clean_h)

        peer_tokens = _extract_domain_tokens(
            h.get("business_goal", ""),
            h.get("primary_bottleneck", ""),
            h.get("strategic_priority", ""),
            h.get("what_to_stop", ""),
        )
        overlap = sorted(target_tokens & peer_tokens)
        if overlap:
            related_scored.append((len(overlap), overlap, clean_h))

    related_scored.sort(key=lambda item: (-item[0], -item[2]["completed_steps"], -item[2]["analysis_id"]))
    related_analyses = [
        {
            "analysis_id": item[2]["analysis_id"],
            "created_at": item[2]["created_at"],
            "shared_themes": item[1][:5],
            "business_goal": item[2]["business_goal"],
            "primary_bottleneck": item[2]["primary_bottleneck"],
            "completed_steps": item[2]["completed_steps"],
            "total_steps": item[2]["total_steps"],
            "stopped_at_step": item[2]["stopped_at_step"],
            "reflections": item[2]["reflections"][:2],
        }
        for item in related_scored[:2]
    ]

    max_other_completed = max(other_completed_counts, default=0)
    this_completed = int(focus_payload.get("completed_count") or 0)
    is_deepest_progress = this_completed > 0 and this_completed >= max_other_completed and len(other_completed_counts) > 0

    focus_angle = _select_focus_angle(
        target_summary=target_summary,
        focus_payload=focus_payload,
        related_analyses=related_analyses,
        earlier_analyses=earlier_analyses,
        later_analyses=later_analyses,
        max_other_completed=max_other_completed,
        login_streak=login_streak,
        step_execution_streak=step_execution_streak,
        prior_studies_rows=prior_studies_rows,
    )

    clean_history_summaries = [{k: v for k, v in h.items() if k != "_sort_ts"} for h in history_summaries]
    this_mission_vs_others = {
        "recommended_focus_angle": focus_angle,
        "angle_guidance": _ANGLE_GUIDANCE.get(focus_angle, ""),
        "chronology": {
            "sequence_number": sequence_number,
            "total_analyses": len(clean_history_summaries),
            "days_since_created": days_since_created,
            "earlier_count": len(earlier_analyses),
            "later_count": len(later_analyses),
        },
        "progress_contrast": {
            "this_completed_steps": this_completed,
            "this_total_steps": int(focus_payload.get("total_steps") or 0),
            "max_completed_in_other_analyses": max_other_completed,
            "is_deepest_progress": is_deepest_progress,
        },
        "related_analyses": related_analyses,
        "earlier_analyses": earlier_analyses[:4],
        "later_analyses": later_analyses[:4],
    }

    target_fp = next((fp for fp in fingerprints if fp["id"] == target_analysis.id), {})
    target_state_input = {
        "prompt_version": VOO_STUDY_PROMPT_VERSION,
        "user_id": user.id,
        "target_analysis_id": target_analysis.id,
        "active_day": focus_payload.get("active_day", 1),
        "all_steps_done": focus_payload.get("all_steps_done", False),
        "overdue_bucket": overdue_bucket,
        "target_fp": target_fp,
    }
    target_state_sig = hashlib.sha256(
        json.dumps(target_state_input, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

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
        "target_state_sig": target_state_sig,
        "focus": focus_payload,
        "history": clean_history_summaries[:8],
        "this_mission_vs_others": this_mission_vs_others,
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
    vs_others = dossier.get("this_mission_vs_others", {})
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
            "checkup_voo_insight": focus.get("checkup_voo_insight"),
            "checkup_voo_insight_line": focus.get("checkup_voo_insight_line"),
            "reflections_this_mission": current_history.get("reflections", []) if current_history else [],
            "roadmap_notes_this_mission": current_history.get("roadmap_notes", []) if current_history else [],
        },
        "this_mission_vs_others": vs_others,
        "cross_analysis_summary": {
            "total_analyses": patterns.get("total_analyses"),
            "unique_goal_count": patterns.get("unique_goal_count"),
            "completed_missions": patterns.get("completed_missions"),
            "total_steps_closed": patterns.get("total_steps_closed"),
            "total_reflections": patterns.get("total_reflections"),
            "recurring_bottlenecks": patterns.get("recurring_bottlenecks"),
            "most_common_other_stop_day": patterns.get("most_common_other_stop_day"),
            "latest_reflection": patterns.get("latest_reflection"),
        },
        "prior_insights_already_shown": [
            {
                "analysis_id": obs.get("analysis_id"),
                "insight": obs.get("insight"),
            }
            for obs in dossier.get("prior_ai_observations", [])
            if obs.get("insight")
        ],
        "user_telemetry": telemetry,
    }
    return (
        "Analyze THIS mission in context of the founder's other Lavoo analyses and return ONE distinct, catchy Voo Insight JSON:\n\n"
        + json.dumps(compact_payload, ensure_ascii=False, indent=2)
    )


def _single_paragraph(text: str) -> str:
    """Collapse line breaks and redundant spaces so the insight renders as one paragraph."""
    cleaned = clean_dashes(text or "")
    return " ".join(cleaned.split()).strip()


def _validate_and_clean_study(parsed: Optional[dict]) -> Optional[Dict[str, Any]]:
    if not isinstance(parsed, dict):
        return None
    insight = _single_paragraph(str(parsed.get("insight") or ""))
    if len(insight.split()) < 8:
        return None
    badge = clean_dashes(str(parsed.get("badge") or "VOO INSIGHT")).upper().strip() or "VOO INSIGHT"
    insight_type = str(parsed.get("type") or "tactical").strip().lower()
    if insight_type not in ALLOWED_INSIGHT_TYPES:
        insight_type = "tactical"
    study_summary = _single_paragraph(str(parsed.get("study_summary") or ""))
    raw_obs = parsed.get("observations")
    observations = []
    if isinstance(raw_obs, list):
        for item in raw_obs[:4]:
            cleaned_item = _single_paragraph(str(item or ""))
            if cleaned_item:
                observations.append(cleaned_item)
    next_move = _single_paragraph(str(parsed.get("next_move") or ""))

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
    Generate a concise, catchy, non-generic single-paragraph fallback from the
    user's real dossier whenever the LLM provider is unavailable. Tailors the
    diagnosis to `this_mission_vs_others` so different analyses never receive
    identical boilerplate.
    """
    focus = dossier["focus"]
    patterns = dossier["patterns"]
    telemetry = dossier["telemetry"]
    vs_others = dossier.get("this_mission_vs_others", {})
    focus_angle = vs_others.get("recommended_focus_angle", "")
    progress_contrast = vs_others.get("progress_contrast", {})
    related = vs_others.get("related_analyses", [])
    chronology = vs_others.get("chronology", {})

    goal = focus.get("business_goal") or "your current business goal"
    short_goal = goal[:60].rstrip(" .")
    bottleneck = (focus.get("bottleneck_title") or "your primary bottleneck")[:70].rstrip(" .")
    day_num = focus.get("active_day", 1)
    short_step = (focus.get("active_step_text") or "").strip()[:80].rstrip(" .")
    total_analyses = patterns.get("total_analyses", 1)
    total_closed = patterns.get("total_steps_closed", 0)
    login_streak = telemetry.get("login_streak", 0)
    step_streak = telemetry.get("step_execution_streak", 0)
    is_overdue = focus.get("is_overdue", False)
    hours_overdue = focus.get("hours_overdue", 0.0)
    common_stop = patterns.get("most_common_other_stop_day")
    stop_count = patterns.get("most_common_other_stop_count", 0)
    latest_ref = patterns.get("latest_reflection")
    step_cue = short_step or f"Step {day_num}"

    if focus.get("all_steps_done"):
        badge = "MISSION COMPLETE"
        insight_type = "milestone"
        insight = _single_paragraph(
            f"All {focus.get('total_steps', 0)} steps for \"{short_goal}\" are closed against \"{bottleneck}\". "
            f"Verify real customer traction across your {total_analyses} Check-up{'s' if total_analyses != 1 else ''} before opening your next plan."
        )
    elif focus_angle == "progress_leader_push" and progress_contrast.get("this_completed_steps", 0) > 0:
        badge = "MOMENTUM EDGE"
        insight_type = "momentum"
        done_here = progress_contrast.get("this_completed_steps", 0)
        insight = _single_paragraph(
            f"Closing {done_here} steps puts \"{short_goal}\" ahead of your other plans, and Step {day_num} targets \"{bottleneck}\" directly. "
            f"Ship \"{step_cue}\" today to turn progress into proof."
        )
    elif focus_angle == "related_mission_bridge" and related:
        badge = "SHARED PATTERN"
        insight_type = "tactical"
        peer = related[0]
        peer_b = (peer.get("primary_bottleneck") or "a prior plan")[:45].rstrip(" .")
        insight = _single_paragraph(
            f"\"{short_goal}\" hits \"{bottleneck}\" alongside your related plan (\"{peer_b}\"). "
            f"Use Step {day_num} ({step_cue}) today to validate payment or demand upfront."
        )
    elif focus_angle == "superseded_unfinished_plan" and chronology.get("later_count", 0) > 0:
        badge = "UNFINISHED THREAD"
        insight_type = "stalled"
        later_count = chronology.get("later_count", 0)
        insight = _single_paragraph(
            f"You launched {later_count} newer Check-up{'s' if later_count != 1 else ''} after \"{short_goal}\" while \"{bottleneck}\" remained open at Step {day_num}. "
            f"Close \"{step_cue}\" today before branching further."
        )
    elif is_overdue:
        badge = "EXECUTION STUDY"
        insight_type = "stalled"
        overdue_tag = f"{int(round(hours_overdue))}h overdue" if hours_overdue >= 1 else "overdue"
        streak_gap = (
            f" despite a {login_streak}-day login streak"
            if login_streak > step_streak and login_streak >= 2
            else ""
        )
        if common_stop and stop_count >= 1:
            insight = _single_paragraph(
                f"You paused around Step {common_stop} in prior runs{streak_gap}, and \"{short_goal}\" ({bottleneck}) is now {overdue_tag}. "
                f"Shrink Step {day_num} ({step_cue}) into a 20-minute real test today."
            )
        else:
            insight = _single_paragraph(
                f"For \"{short_goal}\"{streak_gap}, \"{bottleneck}\" sits {overdue_tag} on Step {day_num}. "
                f"Ship a smaller proof of \"{step_cue}\" before touching anything else."
            )
    elif latest_ref:
        badge = "REFLECTION SIGNAL"
        insight_type = "tactical"
        insight = _single_paragraph(
            f"Your Step {latest_ref['day']} note (\"{latest_ref['text'][:65]}\") points straight at \"{bottleneck}\". "
            f"Turn Step {day_num} ({step_cue}) into a live test of that fix today."
        )
    elif total_analyses > 1 and total_closed == 0 and login_streak >= 2:
        badge = "FOCUS CHECK"
        insight_type = "stalled"
        insight = _single_paragraph(
            f"{total_analyses} Check-ups and a {login_streak}-day login streak show consistency, yet \"{bottleneck}\" remains untested on \"{short_goal}\". "
            f"Finish Step {day_num} ({step_cue}) today to break the planning loop."
        )
    else:
        badge = "EXECUTION STUDY"
        insight_type = "momentum" if step_streak >= 2 else "tactical"
        insight = _single_paragraph(
            f"On \"{short_goal}\", \"{bottleneck}\" is the core constraint blocking traction. "
            f"Use Step {day_num} ({step_cue}) today to pull back one concrete external proof."
        )

    return {
        "badge": badge,
        "type": insight_type,
        "insight": insight,
        "study_summary": "",
        "observations": [],
        "next_move": "",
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


def _schedule_background_refresh(
    background_tasks: Any,
    user_id: int,
    analysis_id: int,
    day_num: int,
    is_overdue: Optional[bool],
    hours_overdue: Optional[float],
) -> None:
    """Queue a deduplicated background regeneration when only ambient telemetry drifted."""
    task_key = (user_id, analysis_id, day_num)
    with _INFLIGHT_LOCK:
        if task_key in _INFLIGHT_STUDY_KEYS:
            return
        _INFLIGHT_STUDY_KEYS.add(task_key)
    try:
        background_tasks.add_task(
            refresh_voo_study_background,
            user_id=user_id,
            analysis_id=analysis_id,
            day_num=day_num,
            is_overdue=is_overdue,
            hours_overdue=hours_overdue,
        )
    except Exception:
        with _INFLIGHT_LOCK:
            _INFLIGHT_STUDY_KEYS.discard(task_key)
        raise


def refresh_voo_study_background(
    user_id: int,
    analysis_id: int,
    day_num: Optional[int] = None,
    is_overdue: Optional[bool] = None,
    hours_overdue: Optional[float] = None,
) -> None:
    """BackgroundTask: refresh an outdated or newly created VooMissionStudy without blocking UI."""
    from database.pg_connections import SessionLocal

    task_key = (user_id, analysis_id, day_num or 1)
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        analysis = (
            db.query(BusinessAnalysis)
            .filter(BusinessAnalysis.id == analysis_id, BusinessAnalysis.user_id == user_id)
            .first()
        )
        if not user or not analysis:
            return
        get_or_generate_voo_study(
            db=db,
            user=user,
            analysis=analysis,
            day_num=day_num,
            is_overdue=is_overdue,
            hours_overdue=hours_overdue,
            force_refresh=False,
            background_tasks=None,
        )
    except Exception as exc:
        logger.warning(
            "[VooStudy] Background refresh failed for user=%s analysis=%s: %s",
            user_id,
            analysis_id,
            exc,
        )
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT_STUDY_KEYS.discard(task_key)
        db.close()


def prewarm_voo_study_background(user_id: int, analysis_id: Optional[int]) -> None:
    """BackgroundTask: pre-generate initial Step 1 VooMissionStudy right after Check-up creation."""
    if not analysis_id:
        return
    refresh_voo_study_background(
        user_id=user_id,
        analysis_id=int(analysis_id),
        day_num=1,
        is_overdue=False,
        hours_overdue=0.0,
    )


def get_or_generate_voo_study(
    db: Session,
    user: User,
    analysis: BusinessAnalysis,
    day_num: Optional[int] = None,
    is_overdue: Optional[bool] = None,
    hours_overdue: Optional[float] = None,
    force_refresh: bool = False,
    background_tasks: Any = None,
) -> Dict[str, Any]:
    """
    Retrieve a fresh Voo longitudinal study for (user, analysis, step_day) or
    generate and persist a new one via NVIDIA NIM (or Grok fallback) when state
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
    target_state_sig = dossier.get("target_state_sig")
    focus_angle = dossier.get("this_mission_vs_others", {}).get("recommended_focus_angle")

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

    if not force_refresh and existing and existing.source == "ai":
        if existing.evidence_hash == evidence_hash:
            return _format_study_response(existing, dossier, cached=True)
        prev_snapshot = coerce_dict(getattr(existing, "dossier_snapshot", None), "dossier_snapshot")
        if (
            background_tasks is not None
            and prev_snapshot.get("prompt_version") == VOO_STUDY_PROMPT_VERSION
            and prev_snapshot.get("target_state_sig") == target_state_sig
        ):
            _schedule_background_refresh(
                background_tasks=background_tasks,
                user_id=user.id,
                analysis_id=analysis.id,
                day_num=resolved_day,
                is_overdue=dossier["focus"].get("is_overdue"),
                hours_overdue=dossier["focus"].get("hours_overdue"),
            )
            return _format_study_response(existing, dossier, cached=True)

    user_prompt = _format_user_prompt(dossier)
    raw_content, model_used = call_voo_llm(
        system_prompt=VOO_STUDY_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        mode="mission_study",
        temperature=0.45,
        max_tokens=350,
        use_web_search=False,
        primary_provider="nvidia",
    )

    parsed = _validate_and_clean_study(parse_json_object(raw_content or ""))
    source = "ai"
    if not parsed:
        # Prefer an existing AI study over overwriting it with a fallback.
        if existing and existing.source == "ai":
            return _format_study_response(existing, dossier, cached=True)
        parsed = build_personalized_fallback(dossier)
        source = "fallback"
        model_used = None

    snapshot = {
        "prompt_version": VOO_STUDY_PROMPT_VERSION,
        "target_state_sig": target_state_sig,
        "focus_angle": focus_angle,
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
