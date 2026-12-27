"""
Dynamic Missions System
Missions are dynamically generated from user's business analyses
Each action plan becomes a trackable mission
"""
import logging
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session, undefer
from sqlalchemy.orm.attributes import flag_modified
import json

from decision_engine.voo_study import (
    coerce_dict as _ensure_dict,
    coerce_list as _ensure_list,
    flatten_roadmap_tasks as _flatten_roadmap_tasks,
    get_or_generate_voo_study,
)
from decision_engine.reflection_answers import clean_answers


def _parse_action_plans(analysis):
    if not analysis or getattr(analysis, 'action_plans', None) is None:
        return []
    plans = getattr(analysis, 'action_plans', [])
    plans = _ensure_list(plans, "action_plans")
    # Ensure every element is a dict — sometimes individual elements are JSON strings
    result = []
    for i, item in enumerate(plans):
        if isinstance(item, dict):
            result.append(item)
        elif isinstance(item, str):
            try:
                parsed = json.loads(item)
                result.append(parsed if isinstance(parsed, dict) else {})
            except (json.JSONDecodeError, ValueError):
                logger.error(f"[Missions] action_plans[{i}] is an unparseable string, skipping")
                result.append({})
        else:
            logger.warning(f"[Missions] action_plans[{i}] unexpected type {type(item).__name__}, skipping")
    return result


from pydantic import BaseModel

from database.pg_connections import get_db
from database.pg_models import User, BusinessAnalysis, CommunityDiscussion, CommunityChannel
from api.routes.auth.login import get_current_user
from api.routes.dependencies import subscriber_or_ad_checkup_owner

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Missions are part of the Decision Engine: Pro and Premium subscribers only.
router = APIRouter(prefix="/missions", tags=["missions"], dependencies=[Depends(subscriber_or_ad_checkup_owner)])


class MissionStepComplete(BaseModel):
    reflection: Optional[str] = None
    # The quick tapped questions (prototype v36): private, counted without names.
    answers: Optional[Dict[str, Any]] = None
    # Share the written reflection to The Build Room (None keeps the old
    # behaviour: shared unless sharing is turned off in settings).
    share: Optional[bool] = None


class MissionResponse(BaseModel):
    id: int
    analysis_id: int
    business_goal: str
    title: str
    description: str
    progress: float
    total_steps: int
    completed_steps: int
    points_reward: int
    status: str
    created_at: str
    steps: List[dict]


@router.get("")
def get_user_missions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get all missions for the current user.
    Missions are generated from their business analyses.
    Each action plan in an analysis becomes a mission step.
    """
    try:
        # Get all user's analyses
        # (The v3.5 check-up column is deferred: load it in the same query,
        # because each plan row shows its diagnosis and Mission names.)
        analyses = db.query(BusinessAnalysis).options(undefer(BusinessAnalysis.checkup)).filter(
            BusinessAnalysis.user_id == current_user.id
        ).order_by(BusinessAnalysis.created_at.desc()).all()

        missions = []
        # Track which strategic priorities we've already turned into a mission.
        # analyses is ordered newest-first so we keep the latest run per goal.
        seen_priorities: set = set()

        for analysis in analyses:
            # Parse once — used three times in the original code (N+1 call smell)
            action_plans = _parse_action_plans(analysis)
            if not action_plans:
                continue

            # Deduplicate: skip missions whose strategic_priority / goal we already have.
            # Use the first 80 chars of goal as a normalised key so near-identical
            # re-runs of the same analysis don't appear as separate missions.
            priority_key = (analysis.strategic_priority or (analysis.business_goal or '')[:80]).strip().lower()
            if priority_key and priority_key in seen_priorities:
                continue
            if priority_key:
                seen_priorities.add(priority_key)

            # Get user progress from analysis metadata
            user_progress = _ensure_dict(analysis.user_progress, f"user_progress[{analysis.id}]")
            completed_steps = _ensure_list(user_progress.get('completed_actions', []), "completed_actions")
            reflections = _ensure_dict(user_progress.get('reflections', {}), "reflections")

            # Convert roadmap tasks to mission steps — one step per "Day N"
            # roadmap task (the same flattened D1..DN list shown on the
            # results page), not one per action plan.
            roadmap_tasks = _flatten_roadmap_tasks(analysis)
            # Fall back to one step per action plan only if the analysis has
            # no execution_roadmap at all.
            source_tasks = roadmap_tasks or [
                {'text': a.get('title') or a.get('action_title') or f'Action {i}'}
                for i, a in enumerate(action_plans, 1)
            ]
            steps = []
            for idx, task in enumerate(source_tasks, 1):
                step_id = f"{analysis.id}_action_{idx}"
                is_completed = step_id in completed_steps

                steps.append({
                    'id': step_id,
                    'day': idx,
                    'label': task['text'],
                    'description': task['text'],
                    'done': is_completed,
                    'active': not is_completed and (idx == len(completed_steps) + 1),
                    'points': 20,
                    'effort': 'MEDIUM',
                    'reflection': reflections.get(step_id)
                })

            # Calculate progress — total missions = number of individual roadmap
            # tasks (one per "Day N"), not the number of action plans.
            total_steps = len(roadmap_tasks) or len(steps)
            completed_count = len(completed_steps)
            progress_percentage = (completed_count / total_steps * 100) if total_steps > 0 else 0

            # Determine status
            if completed_count == 0:
                mission_status = "not_started"
            elif completed_count == total_steps:
                mission_status = "completed"
            else:
                mission_status = "active"

            missions.append({
                'id': analysis.id,
                'analysis_id': analysis.id,
                'business_goal': analysis.business_goal,
                'title': analysis.strategic_priority or f"Mission: {analysis.business_goal[:50]}",
                'description': "Complete mission steps and add reflections to earn chops",
                'progress': round(progress_percentage, 1),
                'total_steps': total_steps,
                'completed_steps': completed_count,
                'points_reward': total_steps * 20,
                'status': mission_status,
                'created_at': analysis.created_at.isoformat() if analysis.created_at else None,
                'steps': steps,
                'mission_config': _ensure_dict(user_progress.get('mission_config'), "mission_config") or None,
                # The Missions page (prototype v37): what the check-up found,
                # when the plan last moved, archive and focus, and for a v3.5
                # check-up its Mission names and three stages.
                **_plan_summary(analysis, user_progress),
            })

        # The plan in focus (the Missions page shows it on top).
        return {
            "success": True,
            "data": missions,
            "focus_id": _focus_plan_id(db, current_user),
        }

    except Exception as e:
        logger.error(f"[Missions] Error in get_user_missions: {type(e).__name__}: {e}", exc_info=True)
        logger.error(f"Error fetching missions: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch missions"
        )


def _plan_summary(analysis, user_progress: dict) -> dict:
    """The extra facts one plan row on the Missions page needs."""
    # 1. What the check-up found: the v3.5 primary problem, else the older
    #    primary bottleneck's title.
    checkup = _ensure_dict(analysis.checkup, "checkup") if analysis.checkup else {}
    primary = checkup.get('primary') if isinstance(checkup.get('primary'), dict) else {}
    bottleneck = analysis.primary_bottleneck if isinstance(analysis.primary_bottleneck, dict) else {}
    diagnosis = (primary.get('title') or bottleneck.get('title') or '').strip()
    # 2. When it last moved: the newest step completion, reflection or answer.
    return {
        'diagnosis': diagnosis,
        'checkup_title': (checkup.get('title') or '').strip() or None,
        'last_moved_at': _last_moved_at(user_progress),
        # 3. Archive and focus live in user_progress (no new columns needed).
        'archived': bool(user_progress.get('archived')),
        'focus_at': user_progress.get('focus_at'),
        # 4. A v3.5 check-up's Mission names and stages (None for older ones).
        'mission_names': [
            {'short': (m.get('short') or '').strip(), 'title': (m.get('title') or '').strip()}
            for m in (checkup.get('missions') or []) if isinstance(m, dict)
        ] or None,
        'stages': [
            {'title': (p.get('title') or '').strip(), 'missions': [i for i in (p.get('missions') or []) if isinstance(i, int)]}
            for p in (checkup.get('plans') or []) if isinstance(p, dict)
        ] or _older_stages(analysis),
    }


def _older_stages(analysis) -> Optional[List[dict]]:
    """An older check-up's stages: one per roadmap phase, as the result page
    shows them, so Progress counts the plan's real Missions (not a 3/2/2
    split of seven). None when there is no roadmap."""
    stages: List[dict] = []
    # Each flattened task is the next Mission index; tasks of one phase are one stage.
    for index, task in enumerate(_flatten_roadmap_tasks(analysis)):
        if not stages or stages[-1]['_phase'] != task.get('phase_index'):
            stages.append({'_phase': task.get('phase_index'), 'title': task.get('phase_title') or f"Stage {len(stages) + 1}", 'missions': []})
        stages[-1]['missions'].append(index)
    # Drop the helper key before sending.
    return [{'title': s['title'], 'missions': s['missions']} for s in stages] or None


def _last_moved_at(user_progress: dict) -> Optional[str]:
    """The newest moment the owner moved this plan forward, as ISO text."""
    times: List[str] = []
    # 1. Step completions.
    times += [t for t in _ensure_dict(user_progress.get('completion_dates', {}), "completion_dates").values() if isinstance(t, str)]
    # 2. The quick answers ('at').
    times += [a.get('at') for a in _ensure_dict(user_progress.get('answers', {}), "answers").values()
              if isinstance(a, dict) and isinstance(a.get('at'), str)]
    # 3. Reflections and comments under the steps.
    for comments in _ensure_dict(user_progress.get('roadmap_comments', {}), "roadmap_comments").values():
        for c in comments if isinstance(comments, list) else []:
            if isinstance(c, dict) and isinstance(c.get('createdAt'), str):
                times.append(c['createdAt'])
    # 4. ISO text sorts in time order; the newest wins.
    return max(times) if times else None


def _own_analysis(db: Session, user: User, analysis_id: int) -> BusinessAnalysis:
    """The owner's own analysis, or a 404."""
    analysis = db.query(BusinessAnalysis).filter(
        BusinessAnalysis.id == analysis_id, BusinessAnalysis.user_id == user.id
    ).first()
    if not analysis:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    return analysis


def _save_progress(db: Session, analysis: BusinessAnalysis, user_progress: dict) -> None:
    """Write user_progress back (JSON columns need flag_modified)."""
    analysis.user_progress = user_progress
    flag_modified(analysis, 'user_progress')
    db.commit()


class PlanArchiveRequest(BaseModel):
    archived: bool = True


@router.post("/{analysis_id}/archive")
def archive_plan(
    analysis_id: int,
    body: PlanArchiveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Archive a plan (hidden from In progress) or bring it back.
    The plan in focus cannot be archived: the owner focuses another first."""
    # 1. Their own plan.
    analysis = _own_analysis(db, current_user, analysis_id)
    user_progress = _ensure_dict(analysis.user_progress, "user_progress")
    # 2. Archiving the plan in focus is refused (the prototype's rule).
    if body.archived and analysis_id == _focus_plan_id(db, current_user):
        raise HTTPException(status_code=400, detail="This plan is in focus. Focus on another plan before you archive it.")
    # 3. Save the flag.
    user_progress['archived'] = body.archived
    _save_progress(db, analysis, user_progress)
    return {"success": True, "data": {"analysis_id": analysis_id, "archived": body.archived}}


@router.post("/{analysis_id}/focus")
def focus_plan(
    analysis_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Put this plan in focus: the newest focus_at wins. Focusing an
    archived plan brings it back."""
    # 1. Their own plan.
    analysis = _own_analysis(db, current_user, analysis_id)
    user_progress = _ensure_dict(analysis.user_progress, "user_progress")
    # 2. Stamp it and take it out of the archive.
    user_progress['focus_at'] = datetime.now(timezone.utc).isoformat()
    user_progress['archived'] = False
    _save_progress(db, analysis, user_progress)
    return {"success": True, "data": {"analysis_id": analysis_id, "focus_at": user_progress['focus_at']}}


def _focus_plan_id(db: Session, user: User) -> Optional[int]:
    """Which plan is in focus: the one focused last; else the newest
    unarchived plan that is started but not finished; else the newest."""
    # 1. Every plan, newest first.
    rows = db.query(BusinessAnalysis).filter(BusinessAnalysis.user_id == user.id).order_by(BusinessAnalysis.created_at.desc()).all()
    plans = [(a, _ensure_dict(a.user_progress, "user_progress")) for a in rows if _parse_action_plans(a)]
    live = [(a, up) for a, up in plans if not up.get('archived')]
    # 2. The one focused last.
    focused = [(up.get('focus_at'), a.id) for a, up in live if isinstance(up.get('focus_at'), str)]
    if focused:
        return max(focused)[1]
    # 3. The newest one in progress, else the newest at all.
    for a, up in live:
        done = len(_ensure_list(up.get('completed_actions', []), "completed_actions"))
        total = len(_flatten_roadmap_tasks(a))
        if 0 < done < total or (up.get('mission_config') and done < total):
            return a.id
    return live[0][0].id if live else None


@router.get("/journal")
def get_mission_journal(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Progress and reflections (prototype v37): every reflection written
    under a Mission, newest first, plus every completed Mission's date (for
    the week chart and active days) and the Chops balance."""
    try:
        entries: List[dict] = []
        completions: List[dict] = []
        # 1. Every plan with its check-up (the Mission names live there).
        analyses = db.query(BusinessAnalysis).options(undefer(BusinessAnalysis.checkup)).filter(
            BusinessAnalysis.user_id == current_user.id
        ).all()
        for analysis in analyses:
            up = _ensure_dict(analysis.user_progress, "user_progress")
            tasks = _flatten_roadmap_tasks(analysis)
            if not tasks:
                continue
            checkup = _ensure_dict(analysis.checkup, "checkup") if analysis.checkup else {}
            names = [m for m in (checkup.get('missions') or []) if isinstance(m, dict)]
            plan_title = (checkup.get('title') or analysis.strategic_priority or analysis.business_goal or '').strip()
            comments = _ensure_dict(up.get('roadmap_comments', {}), "roadmap_comments")
            answers = _ensure_dict(up.get('answers', {}), "answers")
            dates = _ensure_dict(up.get('completion_dates', {}), "completion_dates")
            done_ids = set(_ensure_list(up.get('completed_actions', []), "completed_actions"))
            for day, task in enumerate(tasks, 1):
                step_id = f"{analysis.id}_action_{day}"
                short = (names[day - 1].get('short') or '').strip() if day <= len(names) else ''
                # 2. The completed Mission's date.
                if step_id in done_ids:
                    completions.append({'analysis_id': analysis.id, 'day': day, 'at': dates.get(step_id)})
                # 3. Its reflections (the top-level comments under the step);
                #    the quick answers go on the first one.
                step_comments = [c for c in (comments.get(task.get('frontend_id')) or [])
                                 if isinstance(c, dict) and (c.get('text') or '').strip()]
                for k, c in enumerate(step_comments):
                    entries.append({
                        'id': c.get('id') or f"{step_id}_{k}",
                        'analysis_id': analysis.id,
                        'day': day,
                        'mission_short': short or task.get('text') or f"Mission {day}",
                        'plan_title': plan_title,
                        'text': c['text'].strip(),
                        'at': c.get('createdAt'),
                        'shared': not c.get('private'),
                        # Only a step's first reflection earned Chops.
                        'chops': 20 if k == 0 else 0,
                        'answers': {k2: v for k2, v in answers.get(step_id, {}).items() if k2 != 'at'} if k == 0 and isinstance(answers.get(step_id), dict) else None,
                    })
        # 4. Newest first.
        entries.sort(key=lambda e: e.get('at') or '', reverse=True)
        return {"success": True, "data": {
            "entries": entries,
            "completions": completions,
            "total_chops": current_user.total_chops or 0,
            "focus_id": _focus_plan_id(db, current_user),
        }}
    except Exception as e:
        logger.error(f"[Missions] Error building the journal: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load your journal")


@router.post("/{analysis_id}/share-reflection/{day}")
def share_reflection(
    analysis_id: int,
    day: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Share a reflection that was kept private to The Build Room."""
    # 1. Their own plan and a real Mission.
    analysis = _own_analysis(db, current_user, analysis_id)
    tasks = _flatten_roadmap_tasks(analysis)
    if not (1 <= day <= len(tasks)):
        raise HTTPException(status_code=400, detail="Invalid Mission")
    up = _ensure_dict(analysis.user_progress, "user_progress")
    step_id = f"{analysis_id}_action_{day}"
    # 2. No longer private: the feed reads private_reflections and each
    #    comment's own flag.
    up['private_reflections'] = [s for s in _ensure_list(up.get('private_reflections', []), "private_reflections") if s != step_id]
    comments = _ensure_dict(up.get('roadmap_comments', {}), "roadmap_comments")
    for c in comments.get(tasks[day - 1].get('frontend_id')) or []:
        if isinstance(c, dict):
            c.pop('private', None)
    up['roadmap_comments'] = comments
    _save_progress(db, analysis, up)
    return {"success": True, "data": {"analysis_id": analysis_id, "day": day, "shared": True}}


@router.get("/active")
def get_active_missions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get only active (incomplete) missions"""
    try:
        analyses = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.user_id == current_user.id
        ).order_by(BusinessAnalysis.created_at.desc()).all()

        active_missions = []
        seen_active: set = set()

        for analysis in analyses:
            action_plans = _parse_action_plans(analysis)
            if not action_plans:
                continue

            priority_key = (analysis.strategic_priority or (analysis.business_goal or '')[:80]).strip().lower()
            if priority_key and priority_key in seen_active:
                continue
            if priority_key:
                seen_active.add(priority_key)

            user_progress = _ensure_dict(analysis.user_progress, f"user_progress[{analysis.id}]")
            completed_steps = _ensure_list(user_progress.get('completed_actions', []), "completed_actions")
            total_steps = len(_flatten_roadmap_tasks(analysis)) or len(action_plans)

            # Only include if not fully completed
            if len(completed_steps) < total_steps:
                active_missions.append({
                    'id': analysis.id,
                    'analysis_id': analysis.id,
                    'business_goal': analysis.business_goal or "Business Goal",
                    'title': analysis.strategic_priority or (analysis.business_goal[:50] if analysis.business_goal else "Business Goal"),
                    'progress': round(len(completed_steps) / total_steps * 100, 1) if total_steps > 0 else 0,
                    'total_steps': total_steps,
                    'completed_steps': len(completed_steps),
                    'next_action': action_plans[len(completed_steps)].get('title', '') if len(completed_steps) < len(action_plans) else None
                })

        return {
            "success": True,
            "data": active_missions
        }

    except Exception as e:
        logger.error(f"Error fetching active missions: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch active missions"
        )


@router.get("/constraints/active")
def get_active_constraints(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get all active constraints from user's analyses.
    These are bottlenecks and constraints that haven't been resolved yet.
    """
    try:
        analyses = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.user_id == current_user.id
        ).order_by(BusinessAnalysis.created_at.desc()).all()

        active_constraints = []

        for analysis in analyses:
            user_progress = _ensure_dict(analysis.user_progress, f"user_progress[{analysis.id}]")
            resolved_constraints = _ensure_list(user_progress.get('resolved_constraints', []), "resolved_constraints")

            # Add primary bottleneck if exists and not resolved
            if analysis.primary_bottleneck:
                constraint_id = f"{analysis.id}_primary"
                if constraint_id not in resolved_constraints:
                    active_constraints.append({
                        'id': constraint_id,
                        'analysis_id': analysis.id,
                        'type': 'primary_bottleneck',
                        'title': analysis.primary_bottleneck.get('title', 'Primary Bottleneck'),
                        'description': analysis.primary_bottleneck.get('description', ''),
                        'impact': analysis.primary_bottleneck.get('impact', 'high'),
                        'consequence': analysis.primary_bottleneck.get('consequence', ''),
                        'created_at': analysis.created_at.isoformat() if analysis.created_at else None
                    })

            # Add secondary constraints if not resolved
            if analysis.secondary_constraints:
                for idx, constraint in enumerate(analysis.secondary_constraints, 1):
                    constraint_id = f"{analysis.id}_constraint_{idx}"
                    if constraint_id not in resolved_constraints:
                        active_constraints.append({
                            'id': constraint_id,
                            'analysis_id': analysis.id,
                            'type': 'secondary_constraint',
                            'number': idx,
                            'title': constraint.get('title', f'Constraint {idx}'),
                            'description': constraint.get('description', ''),
                            'impact': constraint.get('impact', 'medium'),
                            'created_at': analysis.created_at.isoformat() if analysis.created_at else None
                        })

        return {
            "success": True,
            "data": active_constraints,
            "count": len(active_constraints)
        }

    except Exception as e:
        logger.error(f"Error fetching active constraints: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch active constraints"
        )


@router.post("/constraints/{constraint_id}/resolve")
def resolve_constraint(
    constraint_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Mark a constraint as resolved"""
    try:
        # Extract analysis_id from constraint_id (format: {analysis_id}_primary or {analysis_id}_constraint_{idx})
        analysis_id = int(constraint_id.split('_')[0])

        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()

        if not analysis:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Analysis not found"
            )

        user_progress = _ensure_dict(analysis.user_progress, "user_progress")
        if 'resolved_constraints' not in user_progress:
            user_progress['resolved_constraints'] = []
        if not isinstance(user_progress['resolved_constraints'], list):
            user_progress['resolved_constraints'] = []

        if constraint_id not in user_progress['resolved_constraints']:
            user_progress['resolved_constraints'].append(constraint_id)

            # Award chops for resolving constraint
            current_user.total_chops = (current_user.total_chops or 0) + 30

        analysis.user_progress = user_progress
        flag_modified(analysis, 'user_progress')
        db.commit()

        return {
            "success": True,
            "message": "Constraint marked as resolved",
            "data": {
                'constraint_id': constraint_id,
                'resolved': True,
                'chops_earned': 30,
                'total_chops': current_user.total_chops
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error resolving constraint: {str(e)}")
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to resolve constraint"
        )


class MissionActivateRequest(BaseModel):
    mission_name: Optional[str] = None
    start_date: Optional[str] = None
    day_plans: Optional[list] = None  # [{"day": 1, "durationDays": 1}, ...]
    opening_note: Optional[str] = None

@router.post("/{analysis_id}/activate")
def activate_mission(
    analysis_id: int,
    body: MissionActivateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Store mission activation configuration"""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()

        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis not found")

        user_progress = _ensure_dict(analysis.user_progress, "user_progress")

        # Default to the server's UTC date only if the client didn't send one.
        # Trust a client-supplied date as-is — it reflects the user's LOCAL
        # calendar day, which can legitimately be a day ahead or behind the
        # server's UTC date depending on the user's timezone. Re-validating
        # it against UTC "today" would silently overwrite a correct local
        # date with an off-by-one UTC date.
        start_date = datetime.now(timezone.utc).date()
        if body.start_date:
            try:
                start_date = datetime.strptime(body.start_date, "%Y-%m-%d").date()
            except ValueError:
                pass

        user_progress['mission_config'] = {
            'mission_name': body.mission_name,
            'start_date': start_date.isoformat(),
            'day_plans': body.day_plans or [],
            'opening_note': body.opening_note,
            'activated_at': datetime.now(timezone.utc).isoformat()
        }

        if 'completed_actions' not in user_progress:
            user_progress['completed_actions'] = []
        if 'reflections' not in user_progress:
            user_progress['reflections'] = {}
        if 'completion_dates' not in user_progress:
            user_progress['completion_dates'] = {}

        analysis.user_progress = user_progress
        flag_modified(analysis, 'user_progress')
        db.commit()

        return {
            "success": True,
            "message": "Mission activated",
            "data": {"analysis_id": analysis_id, "mission_config": user_progress['mission_config']}
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error activating mission: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to activate mission")


class MissionAdjustRequest(BaseModel):
    start_date: Optional[str] = None
    day_plans: Optional[list] = None  # [{"day": 1, "durationDays": 1}, ...]


@router.post("/{analysis_id}/adjust")
def adjust_mission(
    analysis_id: int,
    body: MissionAdjustRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Adjust an already-activated mission's start date and/or per-mission day allocations."""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()

        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis not found")

        user_progress = _ensure_dict(analysis.user_progress, "user_progress")
        mission_config = _ensure_dict(user_progress.get('mission_config'), "mission_config")

        if not mission_config:
            raise HTTPException(status_code=400, detail="Mission has not been activated yet")

        if body.start_date:
            try:
                datetime.strptime(body.start_date, "%Y-%m-%d")
                mission_config['start_date'] = body.start_date
            except ValueError:
                raise HTTPException(status_code=400, detail="start_date must be in YYYY-MM-DD format")

        if body.day_plans is not None:
            mission_config['day_plans'] = body.day_plans

        user_progress['mission_config'] = mission_config
        analysis.user_progress = user_progress
        flag_modified(analysis, 'user_progress')
        db.commit()

        return {
            "success": True,
            "message": "Mission adjusted",
            "data": {"analysis_id": analysis_id, "mission_config": mission_config}
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error adjusting mission: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to adjust mission")


class RoadmapCommentRequest(BaseModel):
    task_id: str
    text: str
    parent_id: Optional[str] = None

@router.post("/{analysis_id}/roadmap-comment")
def add_roadmap_comment(
    analysis_id: int,
    body: RoadmapCommentRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Add a comment to an execution roadmap task"""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()

        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis not found")

        user_progress = _ensure_dict(analysis.user_progress, "user_progress")
        if 'roadmap_comments' not in user_progress:
            user_progress['roadmap_comments'] = {}

        task_comments = user_progress['roadmap_comments'].get(body.task_id, [])

        comment_id = f"comment-{datetime.now(timezone.utc).timestamp()}"
        new_comment = {
            'id': comment_id,
            'text': body.text,
            'author': {'name': current_user.name or 'You', 'initials': (current_user.name or 'YO')[:2].upper()},
            'createdAt': datetime.now(timezone.utc).isoformat(),
            'parent_id': body.parent_id,
        }

        if body.parent_id:
            for comment in task_comments:
                if comment['id'] == body.parent_id:
                    if 'replies' not in comment:
                        comment['replies'] = []
                    comment['replies'].append(new_comment)
                    break
        else:
            task_comments.append(new_comment)

        user_progress['roadmap_comments'][body.task_id] = task_comments
        analysis.user_progress = user_progress
        flag_modified(analysis, 'user_progress')

        # Award chops for engaging with the roadmap via comments/replies
        chops_earned = 20
        current_user.total_chops = (current_user.total_chops or 0) + chops_earned

        db.commit()

        return {
            "success": True,
            "data": {**new_comment, "chops_earned": chops_earned, "total_chops": current_user.total_chops},
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error adding roadmap comment: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to add comment")


@router.delete("/{analysis_id}/roadmap-comment/{comment_id}")
def delete_roadmap_comment(
    analysis_id: int,
    comment_id: str,
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a roadmap comment"""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()
        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis not found")

        user_progress = _ensure_dict(analysis.user_progress, "user_progress")
        if 'roadmap_comments' in user_progress:
            task_comments = user_progress['roadmap_comments'].get(task_id, [])
            user_progress['roadmap_comments'][task_id] = [c for c in task_comments if c['id'] != comment_id]
            analysis.user_progress = user_progress
            flag_modified(analysis, 'user_progress')
            db.commit()

        return {"success": True, "message": "Comment deleted"}

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to delete comment")


class VooInsightRefreshRequest(BaseModel):
    day: Optional[int] = None
    is_overdue: Optional[bool] = None
    hours_overdue: Optional[float] = None


@router.get("/{analysis_id}/voo-insight")
def get_mission_voo_insight(
    analysis_id: int,
    day: Optional[int] = Query(default=None, ge=1, le=30),
    is_overdue: Optional[bool] = Query(default=None),
    hours_overdue: Optional[float] = Query(default=None, ge=0.0),
    force: bool = Query(default=False),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return an AI-curated longitudinal Voo Insight study for this mission."""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id,
        ).first()
        if not analysis:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Mission not found",
            )
        study = get_or_generate_voo_study(
            db=db,
            user=current_user,
            analysis=analysis,
            day_num=day,
            is_overdue=is_overdue,
            hours_overdue=hours_overdue,
            force_refresh=force,
            background_tasks=background_tasks,
        )
        return {"success": True, "data": study}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("[Missions] Error generating Voo Insight for analysis %s: %s", analysis_id, exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate Voo Insight",
        )


@router.post("/{analysis_id}/voo-insight/refresh")
def refresh_mission_voo_insight(
    analysis_id: int,
    body: Optional[VooInsightRefreshRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Force-regenerate the AI-curated Voo Insight study for this mission."""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id,
        ).first()
        if not analysis:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Mission not found",
            )
        req = body or VooInsightRefreshRequest()
        study = get_or_generate_voo_study(
            db=db,
            user=current_user,
            analysis=analysis,
            day_num=req.day,
            is_overdue=req.is_overdue,
            hours_overdue=req.hours_overdue,
            force_refresh=True,
        )
        return {"success": True, "data": study}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("[Missions] Error refreshing Voo Insight for analysis %s: %s", analysis_id, exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to refresh Voo Insight",
        )


@router.get("/{analysis_id}")
def get_mission_details(
    analysis_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get detailed mission information for a specific analysis"""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()

        if not analysis:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Mission not found"
            )

        # Each individual roadmap task is one mission ("Day N" / D-number) —
        # not each action_plan. The number of missions is whatever the LLM's
        # execution_roadmap actually contains, however many that is.
        roadmap_tasks = _flatten_roadmap_tasks(analysis)
        logger.info(f"[Missions] get_mission_details: analysis {analysis_id} has {len(roadmap_tasks)} roadmap tasks")

        if not roadmap_tasks:
            return {
                "success": True,
                "data": {
                    'id': analysis.id,
                    'title': 'No actions available',
                    'steps': []
                }
            }

        user_progress = _ensure_dict(analysis.user_progress, "user_progress")
        logger.info(f"[Missions] user_progress keys: {list(user_progress.keys())}")

        completed_steps = _ensure_list(user_progress.get('completed_actions', []), "completed_actions")
        completion_dates = _ensure_dict(user_progress.get('completion_dates', {}), "completion_dates")
        reflections = _ensure_dict(user_progress.get('reflections', {}), "reflections")
        roadmap_comments = _ensure_dict(user_progress.get('roadmap_comments', {}), "roadmap_comments")
        mission_config = _ensure_dict(user_progress.get('mission_config'), "mission_config") or None
        # The quick answers, the reflections kept private, and the drafts.
        saved_answers = _ensure_dict(user_progress.get('answers', {}), "answers")
        private = set(_ensure_list(user_progress.get('private_reflections', []), "private_reflections"))
        writes = _ensure_dict(user_progress.get('writes', {}), "writes")

        primary_bottleneck = _ensure_dict(analysis.primary_bottleneck, "primary_bottleneck")

        steps = []
        for idx, task in enumerate(roadmap_tasks, 1):
            step_id = f"{analysis.id}_action_{idx}"
            is_completed = step_id in completed_steps

            steps.append({
                'id': step_id,
                'number': idx,
                'day': idx,
                'label': task['text'],
                'description': task['text'],
                'phase': task.get('phase'),
                'effort': 'MEDIUM',
                'done': is_completed,
                'active': not is_completed and (idx == len(completed_steps) + 1),
                'points': 20,
                'completed_at': completion_dates.get(step_id),
                'reflection': reflections.get(step_id),
                'comments': roadmap_comments.get(task['frontend_id'], []),
                'answers': saved_answers.get(step_id),
                'shared': step_id not in private,
            })

        total = len(roadmap_tasks)
        done_count = len(completed_steps)
        logger.info(f"[Missions] analysis {analysis_id}: {done_count}/{total} steps done, mission_config={'present' if mission_config else 'absent'}")

        return {
            "success": True,
            "data": {
                'id': analysis.id,
                'analysis_id': analysis.id,
                'business_goal': analysis.business_goal,
                'title': analysis.strategic_priority or analysis.business_goal,
                'description': primary_bottleneck.get('description', ''),
                'strategic_priority': analysis.strategic_priority,
                'progress': round(done_count / total * 100, 1),
                'total_steps': total,
                'completed_steps': done_count,
                'points_reward': total * 20,
                'status': 'completed' if done_count == total else ('active' if done_count > 0 else 'not_started'),
                'steps': steps,
                'mission_config': mission_config,
                # "Write it for me" drafts, by Mission number (private).
                'writes': writes,
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Missions] Error in get_mission_details for analysis {analysis_id}: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch mission details"
        )


@router.post("/{analysis_id}/steps/{step_number}/complete")
def complete_mission_step(
    analysis_id: int,
    step_number: int,
    body: MissionStepComplete,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Mark a mission step as complete and optionally add reflection"""
    try:
        analysis = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.id == analysis_id,
            BusinessAnalysis.user_id == current_user.id
        ).first()

        if not analysis:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Mission not found"
            )

        roadmap_tasks = _flatten_roadmap_tasks(analysis)
        if not roadmap_tasks or step_number > len(roadmap_tasks):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid step number"
            )

        # Parse user_progress safely — JSON columns can come back as strings
        user_progress = _ensure_dict(analysis.user_progress, "user_progress")
        if 'completed_actions' not in user_progress:
            user_progress['completed_actions'] = []
        if 'completion_dates' not in user_progress:
            user_progress['completion_dates'] = {}
        if 'reflections' not in user_progress:
            user_progress['reflections'] = {}
        # Ensure completed_actions is a list (might be stored as something else)
        if not isinstance(user_progress['completed_actions'], list):
            user_progress['completed_actions'] = []

        step_id = f"{analysis_id}_action_{step_number}"
        logger.info(f"[Missions] Completing step {step_id}, current completed: {user_progress['completed_actions']}")

        chops_this_call = 0

        # 1. Mark as completed (idempotent: safe to call again with a reflection).
        #    Completing a step earns nothing by itself; a reflection earns 20.
        if step_id not in user_progress['completed_actions']:
            user_progress['completed_actions'].append(step_id)

            if 'completion_dates' not in user_progress:
                user_progress['completion_dates'] = {}
            user_progress['completion_dates'][step_id] = datetime.now(timezone.utc).isoformat()

        # 2. A reflection: saved, shown under the step's task in All Tasks (as
        #    its comment, so the app needs only this one call), and worth
        #    exactly 20 chops, once per step. Before, the app also posted it
        #    as a roadmap comment (another 20), so one reflection earned 40.
        if body.reflection and body.reflection.strip():
            text = body.reflection.strip()
            if 'reflections' not in user_progress:
                user_progress['reflections'] = {}
            is_new_reflection = not user_progress['reflections'].get(step_id)
            user_progress['reflections'][step_id] = text
            # 2a. Shown under the step's task.
            task_id = roadmap_tasks[step_number - 1]['frontend_id']
            comments = _ensure_dict(user_progress.get('roadmap_comments', {}), "roadmap_comments")
            comments.setdefault(task_id, []).append({
                'id': f"comment-{datetime.now(timezone.utc).timestamp()}",
                'text': text,
                'author': {'name': current_user.name or 'You', 'initials': (current_user.name or 'YO')[:2].upper()},
                'createdAt': datetime.now(timezone.utc).isoformat(),
                'parent_id': None,
            })
            user_progress['roadmap_comments'] = comments
            # 2b. 20 chops for the step's first reflection.
            if is_new_reflection:
                current_user.total_chops = (current_user.total_chops or 0) + 20
                chops_this_call += 20
                logger.info(f"[Missions] Awarded 20 reflection chops for {step_id}")
            # 2c. Kept private when they turned "Share to The Build Room" off:
            #     the feed skips it (api/routes/community/community.py).
            private = [s for s in _ensure_list(user_progress.get('private_reflections', []), "private_reflections") if s != step_id]
            if body.share is False:
                private.append(step_id)
                comments[task_id][-1]['private'] = True
            user_progress['private_reflections'] = private

        # 3. The quick tapped answers: private, saved by step so they can be
        #    counted. Only answers the form can give are kept.
        answers = clean_answers(body.answers)
        if answers:
            saved_answers = _ensure_dict(user_progress.get('answers', {}), "answers")
            saved_answers[step_id] = {**answers, 'at': datetime.now(timezone.utc).isoformat()}
            user_progress['answers'] = saved_answers

        # Update analysis with new progress
        analysis.user_progress = user_progress
        # flag_modified forces SQLAlchemy to issue an UPDATE even when the same
        # dict object is mutated in-place (JSON columns are not tracked by default).
        flag_modified(analysis, 'user_progress')

        # Check if mission completed
        is_mission_completed = len(user_progress['completed_actions']) == len(roadmap_tasks)

        db.commit()
        logger.info(f"[Missions] Persisted: {step_id} completed={step_id in user_progress['completed_actions']}, total_done={len(user_progress['completed_actions'])}")

        return {
            "success": True,
            "message": "Step completed successfully",
            "data": {
                'step_id': step_id,
                'completed': True,
                'chops_earned': chops_this_call,
                'mission_completed': is_mission_completed,
                'total_chops': current_user.total_chops
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error completing mission step: {str(e)}")
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to complete mission step"
        )


# ===== Write it for me (Premium, prototype v37) =====
# A Mission whose main job is words carries a "write" tag. A Premium owner
# asks Lavoo to write those words; Lavoo writes a draft from the check-up and
# saves it, private, by Mission (user_progress["writes"]). The owner edits,
# copies and sends it themselves. Lavoo never sends anything.

# Plans that may use it: Premium, and the Lavoo team (who test it).
WRITE_TIERS = {"premium", "admin", "staff"}


class WriteRequest(BaseModel):
    where: str = ""     # where it will go (WhatsApp, Email ...); empty for a guide
    note: str = ""      # anything new since the check-up (optional)
    change: str = ""    # "Make it shorter" / "Make it warmer and more personal", or empty
    last: str = ""      # the draft being changed (only with "change")


class WriteSaveRequest(BaseModel):
    text: Optional[str] = None   # the owner's edited draft
    copied: Optional[bool] = None


def _writing_mission(db: Session, user: User, analysis_id: int, day: int):
    """The analysis, its v3.5 check-up and the Mission for a writing request.
    Raises a clear error when any of them is missing."""
    # 1. Their own analysis.
    analysis = db.query(BusinessAnalysis).filter(
        BusinessAnalysis.id == analysis_id, BusinessAnalysis.user_id == user.id
    ).first()
    if not analysis:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mission not found")
    # 2. A v3.5 check-up with that Mission, and the Mission has a writing job.
    checkup = _ensure_dict(analysis.checkup, "checkup")
    missions = checkup.get("missions") if isinstance(checkup.get("missions"), list) else []
    if not (1 <= day <= len(missions)) or not isinstance(missions[day - 1], dict) or not missions[day - 1].get("write"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This Mission has nothing to write")
    return analysis, checkup, missions[day - 1]


def _require_premium(db: Session, user: User) -> None:
    """Write it for me is part of Premium (Starter and Pro see it locked)."""
    from decision_engine.checkup_limits import checkup_allowance
    if checkup_allowance(db, user)["tier"] not in WRITE_TIERS:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Write it for me is part of Premium.")


@router.post("/{analysis_id}/write/{day}")
async def write_mission_words(
    analysis_id: int,
    day: int,
    body: WriteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Writes (or rewrites) the draft for one Mission with the Step 7b prompt."""
    from decision_engine.agentic_analyzer import create_analyzer
    from decision_engine.write_for_me import CHANGES, WRITE_KINDS, write_draft, writing_model_ask

    # 1. Premium only, their own Mission, and it has a writing job.
    _require_premium(db, current_user)
    analysis, checkup, mission = _writing_mission(db, current_user, analysis_id, day)

    # 2. The answers from the form, checked: where it goes must fit the kind
    #    (a guide has no "where"), and a change is one of the two buttons.
    places = WRITE_KINDS.get(mission["write"].get("kind"), [])
    where = body.where.strip()
    if places and where not in places:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Choose where it will go, so Lavoo can fit the length and tone.")
    if not places:
        where = ""
    change = body.change.strip()
    if change and change not in CHANGES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown change")
    note = body.note.strip()[:300]
    last = body.last.strip()[:3000] if change else ""

    # 3. One call to the model. Anything unusable is an error, never a guess.
    try:
        analyzer = create_analyzer(db)
        text = await write_draft(
            writing_model_ask(analyzer), checkup=checkup, told=analysis.business_goal or "",
            mission=mission, market=checkup.get("market"), owner=current_user.name,
            where=where, note=note, change=change, last=last,
        )
    except Exception as e:
        logger.error(f"[Write] draft failed for analysis {analysis_id} Mission {day}: {type(e).__name__}: {e}")
        text = None
    if not text:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="That did not work. Try again in a moment.")

    # 4. Save it, private, by Mission number.
    user_progress = _ensure_dict(analysis.user_progress, "user_progress")
    writes = _ensure_dict(user_progress.get('writes', {}), "writes")
    writes[str(day)] = {**writes.get(str(day), {}), 'where': where, 'note': note, 'text': text,
                        'edited': False, 'at': datetime.now(timezone.utc).isoformat()}
    user_progress['writes'] = writes
    analysis.user_progress = user_progress
    flag_modified(analysis, 'user_progress')
    db.commit()
    return {"success": True, "data": writes[str(day)]}


@router.put("/{analysis_id}/write/{day}")
def save_mission_words(
    analysis_id: int,
    day: int,
    body: WriteSaveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Saves the owner's changes to a draft (or that it was copied)."""
    # 1. Premium only, their own Mission, and a draft to change.
    _require_premium(db, current_user)
    analysis, _, _ = _writing_mission(db, current_user, analysis_id, day)
    user_progress = _ensure_dict(analysis.user_progress, "user_progress")
    writes = _ensure_dict(user_progress.get('writes', {}), "writes")
    draft = dict(writes.get(str(day)) or {})
    if not draft:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No draft yet")
    # 2. Their words, and whether it was copied.
    if body.text is not None:
        draft['text'] = body.text[:3000]
        draft['edited'] = True
    if body.copied:
        draft['copied'] = True
    draft['at'] = datetime.now(timezone.utc).isoformat()
    # 3. Save.
    writes[str(day)] = draft
    user_progress['writes'] = writes
    analysis.user_progress = user_progress
    flag_modified(analysis, 'user_progress')
    db.commit()
    return {"success": True, "data": draft}
