"""
User Settings API routes
Handles user preferences and settings management
"""

import logging
import os
from typing import Dict, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from database.pg_connections import get_db
from database.pg_models import User, UserSettings, PushSubscription
from api.routes.auth.login import get_current_user
from api.services.notification_service import DEFAULT_NOTIFICATION_PREFS, NotificationService

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])


# ===== Pydantic Models =====

class UserSettingsResponse(BaseModel):
    # Notification Settings
    emailNotifications: bool
    pushNotifications: bool
    analysisReminders: bool
    communityNotifications: bool
    notificationPrefs: Dict[str, bool] = dict(DEFAULT_NOTIFICATION_PREFS)

    # Decision Engine Settings
    activeConstraintMode: bool
    pendingTaskReminders: bool

    # Display Settings
    darkMode: bool
    compactView: bool

    # Privacy Settings
    profileVisibility: str
    showEarnings: bool

    # Community Settings
    showMissionCommentsInCommunity: bool = False


class UpdateSettingsRequest(BaseModel):
    # Notification Settings
    emailNotifications: Optional[bool] = None
    pushNotifications: Optional[bool] = None
    analysisReminders: Optional[bool] = None
    communityNotifications: Optional[bool] = None
    notificationPrefs: Optional[Dict[str, bool]] = None

    # Decision Engine Settings
    activeConstraintMode: Optional[bool] = None
    pendingTaskReminders: Optional[bool] = None

    # Display Settings
    darkMode: Optional[bool] = None
    compactView: Optional[bool] = None

    # Privacy Settings
    profileVisibility: Optional[str] = None
    showEarnings: Optional[bool] = None

    # Community Settings
    showMissionCommentsInCommunity: Optional[bool] = None


class PushSubscriptionRequest(BaseModel):
    endpoint: str
    keys: dict[str, str]
    userAgent: Optional[str] = None


# ===== Helper Functions =====

def get_or_create_settings(db: Session, user_id: int) -> UserSettings:
    """Get user settings or create with defaults if not exists"""
    settings = db.query(UserSettings).filter(UserSettings.user_id == user_id).first()

    if not settings:
        settings = UserSettings(
            user_id=user_id,
            email_notifications=True,
            push_notifications=True,
            analysis_reminders=True,
            community_notifications=True,
            notification_prefs=dict(DEFAULT_NOTIFICATION_PREFS),
            active_constraint_mode=True,
            pending_task_reminders=True,
            dark_mode=False,
            compact_view=False,
            profile_visibility='community',
            show_earnings=True,
            show_mission_comments_in_community=False,
        )
        db.add(settings)
        db.commit()
        db.refresh(settings)
        logger.info(f"Created default settings for user {user_id}")

    return settings


def _apply_notification_pref_updates(settings: UserSettings, request: UpdateSettingsRequest) -> None:
    """Keep granular v37 notificationPrefs and legacy settings booleans synchronized."""
    prefs = NotificationService.get_user_prefs(settings)
    changed = False

    if request.analysisReminders is not None:
        settings.analysis_reminders = request.analysisReminders
        prefs["steps"] = bool(request.analysisReminders)
        changed = True

    if request.communityNotifications is not None:
        settings.community_notifications = request.communityNotifications
        for k in ("replies", "cooked", "voo"):
            prefs[k] = bool(request.communityNotifications)
        changed = True

    if isinstance(request.notificationPrefs, dict):
        for k in DEFAULT_NOTIFICATION_PREFS:
            if k in request.notificationPrefs:
                prefs[k] = bool(request.notificationPrefs[k])
                changed = True
        if "steps" in request.notificationPrefs:
            settings.analysis_reminders = bool(prefs["steps"])
        if any(k in request.notificationPrefs for k in ("replies", "cooked", "voo")):
            settings.community_notifications = any(prefs[k] for k in ("replies", "cooked", "voo"))

    if changed or settings.notification_prefs is None:
        settings.notification_prefs = prefs
        flag_modified(settings, "notification_prefs")


# ===== API Endpoints =====

@router.get("", response_model=UserSettingsResponse)
def get_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get user settings (creates defaults if not exists)"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        return UserSettingsResponse(
            emailNotifications=settings.email_notifications,
            pushNotifications=settings.push_notifications,
            analysisReminders=settings.analysis_reminders,
            communityNotifications=settings.community_notifications,
            notificationPrefs=NotificationService.get_user_prefs(settings),
            activeConstraintMode=settings.active_constraint_mode,
            pendingTaskReminders=settings.pending_task_reminders,
            darkMode=settings.dark_mode,
            compactView=settings.compact_view,
            profileVisibility=settings.profile_visibility,
            showEarnings=settings.show_earnings,
            showMissionCommentsInCommunity=getattr(settings, 'show_mission_comments_in_community', False) or False,
        )
    except Exception as e:
        logger.error(f"Error fetching settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch settings")


@router.put("")
def update_settings(
    request: UpdateSettingsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update user settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        # Update only provided fields
        if request.emailNotifications is not None:
            settings.email_notifications = request.emailNotifications
        if request.pushNotifications is not None:
            settings.push_notifications = request.pushNotifications
        _apply_notification_pref_updates(settings, request)
        if request.activeConstraintMode is not None:
            settings.active_constraint_mode = request.activeConstraintMode
        if request.pendingTaskReminders is not None:
            settings.pending_task_reminders = request.pendingTaskReminders
        if request.darkMode is not None:
            settings.dark_mode = request.darkMode
        if request.compactView is not None:
            settings.compact_view = request.compactView
        if request.profileVisibility is not None:
            if request.profileVisibility not in ['public', 'community', 'private']:
                raise HTTPException(status_code=400, detail="Invalid profile visibility value")
            settings.profile_visibility = request.profileVisibility
        if request.showEarnings is not None:
            settings.show_earnings = request.showEarnings
        if request.showMissionCommentsInCommunity is not None:
            settings.show_mission_comments_in_community = request.showMissionCommentsInCommunity

        db.commit()
        db.refresh(settings)

        logger.info(f"Updated settings for user {current_user.id}")

        return {
            "success": True,
            "message": "Settings updated successfully",
            "data": UserSettingsResponse(
                emailNotifications=settings.email_notifications,
                pushNotifications=settings.push_notifications,
                analysisReminders=settings.analysis_reminders,
                communityNotifications=settings.community_notifications,
                notificationPrefs=NotificationService.get_user_prefs(settings),
                activeConstraintMode=settings.active_constraint_mode,
                pendingTaskReminders=settings.pending_task_reminders,
                darkMode=settings.dark_mode,
                compactView=settings.compact_view,
                profileVisibility=settings.profile_visibility,
                showEarnings=settings.show_earnings,
                showMissionCommentsInCommunity=getattr(settings, 'show_mission_comments_in_community', False) or False,
            )
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to update settings")


@router.get("/notifications")
def get_notification_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get notification-specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        return {
            "success": True,
            "data": {
                "emailNotifications": settings.email_notifications,
                "pushNotifications": settings.push_notifications,
                "analysisReminders": settings.analysis_reminders,
                "communityNotifications": settings.community_notifications,
                "notificationPrefs": NotificationService.get_user_prefs(settings),
            }
        }
    except Exception as e:
        logger.error(f"Error fetching notification settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch notification settings")


@router.put("/notifications")
def update_notification_settings(
    request: UpdateSettingsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update notification-specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        if request.emailNotifications is not None:
            settings.email_notifications = request.emailNotifications
        if request.pushNotifications is not None:
            settings.push_notifications = request.pushNotifications
        _apply_notification_pref_updates(settings, request)

        db.commit()
        db.refresh(settings)

        return {
            "success": True,
            "data": {
                "emailNotifications": settings.email_notifications,
                "pushNotifications": settings.push_notifications,
                "analysisReminders": settings.analysis_reminders,
                "communityNotifications": settings.community_notifications,
                "notificationPrefs": NotificationService.get_user_prefs(settings),
            }
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating notification settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to update notification settings")


@router.get("/push/public-key")
def get_push_public_key():
    """Return the public VAPID key used by browsers to subscribe to Web Push."""
    public_key = os.getenv("VAPID_PUBLIC_KEY")
    if not public_key:
        raise HTTPException(status_code=503, detail="Browser push notifications are not configured")
    return {"publicKey": public_key}


@router.post("/push/subscriptions")
def register_push_subscription(
    request: PushSubscriptionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Register or refresh one browser/device Web Push endpoint."""
    p256dh = request.keys.get("p256dh")
    auth = request.keys.get("auth")
    if not request.endpoint or not p256dh or not auth:
        raise HTTPException(status_code=400, detail="Invalid push subscription")

    subscription = db.query(PushSubscription).filter(PushSubscription.endpoint == request.endpoint).first()
    if subscription is None:
        subscription = PushSubscription(endpoint=request.endpoint)
        db.add(subscription)
    subscription.user_id = current_user.id
    subscription.p256dh = p256dh
    subscription.auth = auth
    subscription.user_agent = request.userAgent
    db.commit()
    return {"success": True}


@router.delete("/push/subscriptions")
def unregister_push_subscription(
    request: PushSubscriptionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    subscription = db.query(PushSubscription).filter(
        PushSubscription.endpoint == request.endpoint,
        PushSubscription.user_id == current_user.id,
    ).first()
    if subscription:
        db.delete(subscription)
        db.commit()
    return {"success": True}


@router.get("/privacy")
def get_privacy_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get privacy-specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        return {
            "success": True,
            "data": {
                "profileVisibility": settings.profile_visibility,
                "showEarnings": settings.show_earnings
            }
        }
    except Exception as e:
        logger.error(f"Error fetching privacy settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch privacy settings")


@router.put("/privacy")
def update_privacy_settings(
    request: UpdateSettingsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update privacy-specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        if request.profileVisibility is not None:
            if request.profileVisibility not in ['public', 'community', 'private']:
                raise HTTPException(status_code=400, detail="Invalid profile visibility value")
            settings.profile_visibility = request.profileVisibility
        if request.showEarnings is not None:
            settings.show_earnings = request.showEarnings

        db.commit()
        db.refresh(settings)

        return {
            "success": True,
            "data": {
                "profileVisibility": settings.profile_visibility,
                "showEarnings": settings.show_earnings
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating privacy settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to update privacy settings")


@router.get("/display")
def get_display_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get display-specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        return {
            "success": True,
            "data": {
                "darkMode": settings.dark_mode,
                "compactView": settings.compact_view
            }
        }
    except Exception as e:
        logger.error(f"Error fetching display settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch display settings")


@router.put("/display")
def update_display_settings(
    request: UpdateSettingsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update display-specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        if request.darkMode is not None:
            settings.dark_mode = request.darkMode
        if request.compactView is not None:
            settings.compact_view = request.compactView

        db.commit()
        db.refresh(settings)

        return {
            "success": True,
            "data": {
                "darkMode": settings.dark_mode,
                "compactView": settings.compact_view
            }
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating display settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to update display settings")


@router.get("/decision-engine")
def get_decision_engine_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get decision engine specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        return {
            "success": True,
            "data": {
                "activeConstraintMode": settings.active_constraint_mode,
                "pendingTaskReminders": settings.pending_task_reminders
            }
        }
    except Exception as e:
        logger.error(f"Error fetching decision engine settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to fetch decision engine settings")


@router.put("/decision-engine")
def update_decision_engine_settings(
    request: UpdateSettingsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update decision engine specific settings"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        if request.activeConstraintMode is not None:
            settings.active_constraint_mode = request.activeConstraintMode
        if request.pendingTaskReminders is not None:
            settings.pending_task_reminders = request.pendingTaskReminders

        db.commit()
        db.refresh(settings)

        return {
            "success": True,
            "data": {
                "activeConstraintMode": settings.active_constraint_mode,
                "pendingTaskReminders": settings.pending_task_reminders
            }
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating decision engine settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to update decision engine settings")


@router.post("/reset")
def reset_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Reset all user settings to defaults"""
    try:
        settings = get_or_create_settings(db, current_user.id)

        settings.email_notifications = True
        settings.push_notifications = True
        settings.analysis_reminders = True
        settings.community_notifications = True
        settings.notification_prefs = dict(DEFAULT_NOTIFICATION_PREFS)
        flag_modified(settings, "notification_prefs")
        settings.active_constraint_mode = True
        settings.pending_task_reminders = True
        settings.dark_mode = False
        settings.compact_view = False
        settings.profile_visibility = 'community'
        settings.show_earnings = True

        db.commit()
        db.refresh(settings)

        logger.info(f"Reset settings to defaults for user {current_user.id}")

        return {
            "success": True,
            "message": "Settings reset to defaults",
            "data": UserSettingsResponse(
                emailNotifications=settings.email_notifications,
                pushNotifications=settings.push_notifications,
                analysisReminders=settings.analysis_reminders,
                communityNotifications=settings.community_notifications,
                notificationPrefs=NotificationService.get_user_prefs(settings),
                activeConstraintMode=settings.active_constraint_mode,
                pendingTaskReminders=settings.pending_task_reminders,
                darkMode=settings.dark_mode,
                compactView=settings.compact_view,
                profileVisibility=settings.profile_visibility,
                showEarnings=settings.show_earnings
            )
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Error resetting settings: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to reset settings")
