from datetime import datetime, timezone
import logging
import math
import re
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import desc
from sqlalchemy.orm import Session

from api.routes.auth.login import get_current_user
from api.services.notification_service import NotificationService, PREF_KEY_BY_TYPE
from database.pg_connections import get_db
from database.pg_models import (
    BusinessAnalysis,
    NotificationHistory,
    Signal,
    User,
    UserNotification,
    UserSettings,
)
from decision_engine.voo_study import coerce_dict, coerce_list, flatten_roadmap_tasks

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/notifications", tags=["notifications"])

CATEGORY_PREF_MAP = {
    "people": {"replies", "cooked"},
    "chops": {"chops"},
    "voo": {"voo"},
    "lavoo": {"signal", "steps"},
}


class BatchReadRequest(BaseModel):
    ids: List[str]


def extract_user_id(current_user):
    if isinstance(current_user, dict):
        if "user" in current_user:
            user_data = current_user["user"]
            if isinstance(user_data, dict):
                return user_data.get("id") or user_data.get("user_id")
            elif hasattr(user_data, "id"):
                return user_data.id
            return user_data
        return current_user.get("id") or current_user.get("user_id") or current_user.get("sub")
    return current_user.id


def _normalize_notification_link(raw_link: Optional[str], n_type: str) -> str:
    """Rewrite legacy /dashboard/* notification destinations to canonical /l/* routes."""
    link = (raw_link or "").strip()
    if link:
        m_comm = re.match(r"^/dashboard/community/?\?(?:.*&)?discussionId=(\d+)", link)
        if m_comm:
            return f"/l/thebuildroom/posts/{m_comm.group(1)}"
        m_post = re.match(r"^/dashboard/community/post/(\d+)", link)
        if m_post:
            return f"/l/thebuildroom/posts/{m_post.group(1)}"
        if link.startswith("/dashboard/community"):
            return "/l/thebuildroom/posts"
        if link.startswith("/dashboard/earnings") or link.startswith("/dashboard/referrals") or link.startswith("/dashboard/builder-bonus"):
            return "/l/earnings"
        if link.startswith("/dashboard/upgrade"):
            return "/l/profile?tab=billing"
        if link.startswith("/dashboard/decision-engine/missions"):
            return "/l/decision-engine/missions"
        if link.startswith("/dashboard/decision-engine/result/"):
            return link.replace("/dashboard/decision-engine/result/", "/l/decision-engine/result/", 1)
        if link.startswith("/dashboard/blog"):
            return link.replace("/dashboard/blog", "/l/thesignal", 1)
        if link.startswith("/dashboard/profile"):
            return "/l/profile"
        if link.startswith("/dashboard/notifications"):
            return "/l/notifications"
        if link.startswith("/dashboard/opportunity-alerts"):
            return "/l/home-feed"
        return link

    defaults = {
        "mission_next_step": "/l/decision-engine/missions",
        "mission_overdue": "/l/decision-engine/missions",
        "daily_signal": "/l/thesignal",
        "signal_published": "/l/thesignal",
        "community_cooked": "/l/thebuildroom/posts",
        "community_reply": "/l/thebuildroom/posts",
        "community_spice": "/l/thebuildroom/posts",
        "user_tagged": "/l/thebuildroom/posts",
        "voo_checkin": "/l/thebuildroom/posts",
        "voo_followup": "/l/thebuildroom/posts",
        "community_chops": "/l/thebuildroom/posts",
        "chops_received": "/l/thebuildroom/posts",
        "referral_registered": "/l/earnings",
        "referral_subscription": "/l/earnings",
        "commission_earned": "/l/earnings",
        "payout_completed": "/l/earnings",
    }
    return defaults.get(n_type, "/l/home-feed")


def _extract_meta(n: UserNotification) -> dict:
    """Parse structured display metadata from historical and newly emitted notifications."""
    t = (n.title or "").strip()
    m = (n.message or "").strip()
    ntype = (n.type or "").strip().lower()
    actor_name = None
    post_title = None
    amount = None
    mission_number = None

    if ntype == "community_cooked":
        m_actor = re.match(r"^(.+?)\s+thinks you cooked", t, re.IGNORECASE)
        if m_actor:
            actor_name = m_actor.group(1).strip()
        m_post = re.search(r"post\s+['\"“](.+?)['\"”]\s*$", m, re.IGNORECASE) or re.search(r"['\"“](.+?)['\"”]", m)
        if m_post:
            post_title = m_post.group(1).strip()
    elif ntype == "community_reply":
        m_actor = re.match(r"^(.+?)\s+replied to your post", t, re.IGNORECASE)
        if m_actor:
            actor_name = m_actor.group(1).strip()
    elif ntype == "community_spice":
        m_actor = re.match(r"^(.+?)\s+spiced your post", t, re.IGNORECASE)
        if m_actor:
            actor_name = m_actor.group(1).strip()
    elif ntype == "community_chops":
        m_gift = re.match(r"^(.+?)\s+gifted you\s+(\d+)\s+Chops", t, re.IGNORECASE)
        if m_gift:
            actor_name = m_gift.group(1).strip()
            amount = int(m_gift.group(2))
        m_post = re.search(r"['\"“](.+?)['\"”]", m)
        if m_post:
            post_title = m_post.group(1).strip()
    elif ntype == "user_tagged":
        m_tag = re.match(r"^(.+?)\s+tagged you in(?:\s+a reply on)?:\s*['\"“]?(.+?)['\"”]?\s*$", m, re.IGNORECASE)
        if m_tag:
            actor_name = m_tag.group(1).strip()
            post_title = m_tag.group(2).strip()
    elif ntype in ("voo_checkin", "voo_followup"):
        m_post = re.search(r"['\"“](.+?)['\"”]", m)
        if m_post:
            post_title = m_post.group(1).strip()
    elif ntype == "mission_next_step":
        m_num = re.search(r"Mission\s+(\d+)", t, re.IGNORECASE)
        if m_num:
            mission_number = int(m_num.group(1))
    elif ntype == "chops_received":
        amount = 5
        m_post = re.search(r"post\s+['\"“](.+?)['\"”]", m, re.IGNORECASE)
        if m_post:
            post_title = m_post.group(1).strip()
    elif ntype == "referral_registered":
        m_ref = re.match(r"^(.+?)\s+signed up with your referral", m, re.IGNORECASE)
        if m_ref:
            actor_name = m_ref.group(1).strip()

    pref_key = PREF_KEY_BY_TYPE.get(ntype, "other")
    return {
        "pref_key": pref_key,
        "actor_name": actor_name,
        "post_title": post_title,
        "amount": amount,
        "mission_number": mission_number,
    }


def _compact_avatar_url(user_id: Optional[int], raw_url: Optional[str]) -> Optional[str]:
    """Avoid repeating multi-MB base64 avatars across notification lists."""
    val = (raw_url or "").strip()
    if not val:
        return None
    if val.startswith("data:image/"):
        return f"/api/profile/avatar/{user_id}?v={len(val)}" if user_id else None
    return val


def format_notification_payload(
    n: UserNotification,
    actor_lookup: Optional[Dict[str, dict]] = None,
    db: Optional[Session] = None,
) -> dict:
    meta = _extract_meta(n)
    actor_name = meta.get("actor_name")
    if actor_name:
        info = None
        if actor_lookup is not None:
            info = actor_lookup.get(actor_name.lower())
        elif db is not None:
            u = db.query(User.id, User.name, User.avatar_url).filter(User.name.ilike(actor_name)).first()
            if u:
                info = {"avatar_url": _compact_avatar_url(u.id, u.avatar_url)}
        if info:
            meta["actor_avatar_url"] = info.get("avatar_url")

    created_iso = n.created_at.isoformat() if n.created_at else datetime.now(timezone.utc).isoformat()
    return {
        "id": f"notif_{n.id}",
        "internal_id": n.id,
        "source": "system",
        "type": n.type,
        "title": n.title,
        "message": n.message,
        "link": _normalize_notification_link(n.link, n.type),
        "is_read": bool(n.is_read),
        "created_at": created_iso,
        "meta": meta,
    }


def _batch_actor_lookup(db: Session, rows: List[UserNotification]) -> Dict[str, dict]:
    actor_names = {
        (meta.get("actor_name") or "").strip().lower()
        for meta in (_extract_meta(r) for r in rows)
        if meta.get("actor_name")
    }
    if not actor_names:
        return {}
    from sqlalchemy import func
    matched = (
        db.query(User.id, User.name, User.avatar_url)
        .filter(func.lower(User.name).in_(list(actor_names)))
        .all()
    )
    return {
        (u.name or "").strip().lower(): {"avatar_url": _compact_avatar_url(u.id, u.avatar_url)}
        for u in matched
        if u.name
    }


def _pick_next_mission_step(db: Session, user_id: int) -> Optional[tuple]:
    """Return (step_number_1_based, step_text, analysis_id) for the active incomplete mission."""
    analyses = (
        db.query(
            BusinessAnalysis.id,
            BusinessAnalysis.strategic_priority,
            BusinessAnalysis.business_goal,
            BusinessAnalysis.action_plans,
            BusinessAnalysis.execution_roadmap,
            BusinessAnalysis.user_progress,
        )
        .filter(BusinessAnalysis.user_id == user_id)
        .order_by(desc(BusinessAnalysis.created_at))
        .limit(6)
        .all()
    )
    seen_priorities = set()
    for analysis in analyses:
        plans = coerce_list(getattr(analysis, "action_plans", None), "action_plans")
        if not plans:
            continue
        user_progress = coerce_dict(getattr(analysis, "user_progress", None), "user_progress")
        if user_progress.get("archived"):
            continue
        priority_key = (analysis.strategic_priority or (analysis.business_goal or "")[:80]).strip().lower()
        if priority_key and priority_key in seen_priorities:
            continue
        if priority_key:
            seen_priorities.add(priority_key)

        roadmap_tasks = flatten_roadmap_tasks(analysis)
        source_tasks = roadmap_tasks or [
            {"text": (a.get("title") or a.get("action_title") or f"Step {i}") if isinstance(a, dict) else str(a)}
            for i, a in enumerate(plans, 1)
        ]
        if not source_tasks:
            continue

        completed = set(coerce_list(user_progress.get("completed_actions", []), "completed_actions"))
        for idx, task in enumerate(source_tasks, 1):
            step_id = f"{analysis.id}_action_{idx}"
            if step_id not in completed:
                step_text = str(task.get("text") if isinstance(task, dict) else task).strip()
                if step_text:
                    return idx, step_text[:280], analysis.id
    return None


def ensure_daily_teaching_notifications(db: Session, user_id: int) -> None:
    """
    Lazily ensure today's teaching notifications exist in Postgres (idempotent, max 1
    Today's Signal + 1 Mission next step per UTC calendar day per user):
      - daily_signal: crisp line from latest published Signal
      - mission_next_step: first incomplete step of active Mission
    """
    try:
        settings = db.query(UserSettings).filter(UserSettings.user_id == user_id).first()
        prefs = NotificationService.get_user_prefs(settings)
        today_iso = datetime.now(timezone.utc).date().isoformat()
        sig_key = f"daily_signal:{today_iso}"
        step_key = f"mission_step:{today_iso}"

        existing_keys = {
            r[0]
            for r in db.query(NotificationHistory.notification_type)
            .filter(
                NotificationHistory.user_id == user_id,
                NotificationHistory.notification_type.in_([sig_key, step_key]),
            )
            .all()
        }
        created_any = False

        if sig_key not in existing_keys and prefs.get("signal", True):
            latest_signal = (
                db.query(
                    Signal.id,
                    Signal.slug,
                    Signal.title,
                    Signal.excerpt,
                    Signal.editorial_meta,
                )
                .filter(Signal.status == "published")
                .order_by(desc(Signal.is_pinned), Signal.published_at.desc().nullslast())
                .first()
            )
            if latest_signal is not None:
                from api.routes.signals.signals import _crisp_daily_line

                daily_line = _crisp_daily_line(latest_signal)
                if daily_line:
                    db.add(
                        UserNotification(
                            user_id=user_id,
                            type="daily_signal",
                            title="Today’s signal",
                            message=daily_line,
                            link=f"/l/thesignal/{latest_signal.id}/{latest_signal.slug}",
                            created_at=datetime.now(timezone.utc),
                        )
                    )
                    db.add(NotificationHistory(user_id=user_id, notification_type=sig_key))
                    created_any = True

        allow_steps = prefs.get("steps", True) and (settings is None or settings.analysis_reminders is not False)
        if step_key not in existing_keys and allow_steps:
            next_step = _pick_next_mission_step(db, user_id)
            if next_step is not None:
                step_num, step_text, _analysis_id = next_step
                db.add(
                    UserNotification(
                        user_id=user_id,
                        type="mission_next_step",
                        title=f"Mission {step_num}: your next step",
                        message=step_text,
                        link="/l/decision-engine/missions",
                        created_at=datetime.now(timezone.utc),
                    )
                )
                db.add(NotificationHistory(user_id=user_id, notification_type=step_key))
                created_any = True

        if created_any:
            db.commit()
    except Exception as exc:
        logger.warning("[notifications] failed ensuring daily teaching notifications for user=%s: %s", user_id, exc)
        db.rollback()


@router.get("")
def get_notifications(
    page: int = Query(1, ge=1),
    limit: int = Query(30, ge=1, le=100),
    unread_only: bool = Query(False),
    category: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Paginated notifications for the current user.
    Returns { notifications, total, unread_count, page, pages, notification_prefs }.
    """
    user_id = extract_user_id(current_user)
    if page == 1:
        ensure_daily_teaching_notifications(db, user_id)

    settings = db.query(UserSettings).filter(UserSettings.user_id == user_id).first()
    prefs = NotificationService.get_user_prefs(settings)

    # Exclude categories turned off by user preferences so header badge & lists reflect live switches
    disabled_types = [t for t, pref_k in PREF_KEY_BY_TYPE.items() if not prefs.get(pref_k, True)]

    base = db.query(UserNotification).filter(UserNotification.user_id == user_id)
    if disabled_types:
        base = base.filter(~UserNotification.type.in_(disabled_types))

    unread_count = base.filter(UserNotification.is_read == False).count()

    filtered = base
    if unread_only:
        filtered = filtered.filter(UserNotification.is_read == False)
    if category and category in CATEGORY_PREF_MAP:
        allowed_pref_keys = CATEGORY_PREF_MAP[category]
        allowed_types = [t for t, pref_k in PREF_KEY_BY_TYPE.items() if pref_k in allowed_pref_keys]
        if allowed_types:
            filtered = filtered.filter(UserNotification.type.in_(allowed_types))

    total = filtered.count()
    pages = max(1, math.ceil(total / limit))
    skip = (page - 1) * limit

    rows = (
        filtered.order_by(UserNotification.created_at.desc(), UserNotification.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    actor_lookup = _batch_actor_lookup(db, rows)
    return {
        "notifications": [format_notification_payload(n, actor_lookup=actor_lookup) for n in rows],
        "total": total,
        "unread_count": unread_count,
        "page": page,
        "pages": pages,
        "has_more": page < pages,
        "notification_prefs": prefs,
    }


@router.post("/read-all")
def mark_all_as_read(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user_id = extract_user_id(current_user)
    db.query(UserNotification).filter(
        UserNotification.user_id == user_id,
        UserNotification.is_read == False,
    ).update({"is_read": True}, synchronize_session=False)
    db.commit()
    return {"status": "success"}


@router.post("/read-batch")
def mark_batch_as_read(
    body: BatchReadRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user_id = extract_user_id(current_user)
    internal_ids = []
    for raw_id in body.ids:
        cleaned = str(raw_id or "").replace("notif_", "").strip()
        if cleaned.isdigit():
            internal_ids.append(int(cleaned))
    if internal_ids:
        db.query(UserNotification).filter(
            UserNotification.user_id == user_id,
            UserNotification.id.in_(internal_ids),
        ).update({"is_read": True}, synchronize_session=False)
        db.commit()
    return {"status": "success", "updated": len(internal_ids)}


@router.post("/{notification_id}/read")
def mark_as_read(
    notification_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user_id = extract_user_id(current_user)
    cleaned = str(notification_id or "").replace("notif_", "").strip()
    if cleaned.isdigit():
        db.query(UserNotification).filter(
            UserNotification.id == int(cleaned),
            UserNotification.user_id == user_id,
        ).update({"is_read": True}, synchronize_session=False)
        db.commit()
    return {"status": "success"}
