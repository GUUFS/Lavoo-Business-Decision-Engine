from sqlalchemy.orm import Session
from datetime import datetime, timezone
from typing import Dict, Optional
from database.pg_models import UserNotification, UserSettings, PushSubscription
from api.routes.support.customer_service import notification_manager
import asyncio
import json
import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_NOTIFICATION_PREFS: Dict[str, bool] = {
    "steps": True,
    "signal": True,
    "replies": True,
    "cooked": True,
    "voo": True,
    "chops": True,
}

# Maps stored backend UserNotification.type values onto the 6 v37 preference keys.
PREF_KEY_BY_TYPE: Dict[str, str] = {
    "mission_next_step": "steps",
    "mission_overdue": "steps",
    "analysis_reminder": "steps",
    "analysis_ready": "steps",
    "daily_signal": "signal",
    "signal_published": "signal",
    "community_reply": "replies",
    "user_tagged": "replies",
    "community_resolved": "replies",
    "community_spice": "replies",
    "community_cooked": "cooked",
    "voo_checkin": "voo",
    "voo_followup": "voo",
    "community_chops": "chops",
    "chops_received": "chops",
    "referral_registered": "chops",
    "referral_subscription": "chops",
    "commission_earned": "chops",
    "payout_completed": "chops",
    "login_streak_reward": "chops",
    "badge_earned": "chops",
}


class NotificationService:
    @staticmethod
    def get_user_prefs(settings: Optional[UserSettings]) -> Dict[str, bool]:
        """Merge persisted granular notification switches with defaults."""
        prefs = dict(DEFAULT_NOTIFICATION_PREFS)
        if settings is None:
            return prefs

        raw = getattr(settings, "notification_prefs", None)
        if isinstance(raw, dict):
            for key in DEFAULT_NOTIFICATION_PREFS:
                if key in raw and isinstance(raw[key], bool):
                    prefs[key] = raw[key]
        else:
            # Backwards compatibility when only legacy toggles were ever changed
            if settings.analysis_reminders is False:
                prefs["steps"] = False
            if settings.community_notifications is False:
                prefs["replies"] = False
                prefs["cooked"] = False
                prefs["voo"] = False
        return prefs

    @staticmethod
    def _send_web_push(db: Session, user_id: int, payload: dict) -> None:
        """Deliver a native browser/PWA notification to registered devices."""
        private_key = os.getenv("VAPID_PRIVATE_KEY")
        subject = os.getenv("VAPID_SUBJECT", "mailto:security@lavoo.io")
        if not private_key:
            return

        settings = db.query(UserSettings).filter(UserSettings.user_id == user_id).first()
        if settings is not None and not settings.push_notifications:
            return

        try:
            from pywebpush import WebPushException, webpush
        except ImportError:
            logger.error("pywebpush is not installed; browser push delivery is unavailable")
            return

        subscriptions = db.query(PushSubscription).filter(PushSubscription.user_id == user_id).all()
        for subscription in subscriptions:
            try:
                webpush(
                    subscription_info={
                        "endpoint": subscription.endpoint,
                        "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
                    },
                    data=json.dumps(payload),
                    vapid_private_key=private_key,
                    vapid_claims={"sub": subject},
                )
            except WebPushException as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code in (404, 410):
                    db.delete(subscription)
                    db.commit()
                logger.warning("Web Push delivery failed for user=%s: %s", user_id, exc)
            except Exception as exc:
                logger.warning("Web Push delivery failed for user=%s: %s", user_id, exc)

    @staticmethod
    def _is_enabled(db: Session, user_id: int, notification_type: str) -> bool:
        """Check granular category preferences before creating an in-app notification."""
        settings = db.query(UserSettings).filter(UserSettings.user_id == user_id).first()
        if settings is None:
            return True

        pref_key = PREF_KEY_BY_TYPE.get(notification_type)
        prefs = NotificationService.get_user_prefs(settings)
        if pref_key and not prefs.get(pref_key, True):
            return False

        # Still honour explicit legacy community/check-up toggles if a user set them
        if notification_type in {"mission_next_step", "mission_overdue", "analysis_reminder", "analysis_ready"}:
            if not settings.analysis_reminders and not prefs.get("steps", True):
                return False
        return True

    @staticmethod
    def create_notification(
        db: Session,
        user_id: int,
        type: str,
        title: str,
        message: str,
        link: str = None,
    ):
        """Create a persisted notification row and dispatch WebSocket / Web Push updates."""
        try:
            if not NotificationService._is_enabled(db, user_id, type):
                logger.info("Notification suppressed by user preferences: user=%s type=%s", user_id, type)
                return None

            notification = UserNotification(
                user_id=user_id,
                type=type,
                title=title,
                message=message,
                link=link,
                created_at=datetime.now(timezone.utc),
            )
            db.add(notification)
            db.commit()
            db.refresh(notification)

            from api.routes.notifications import format_notification_payload

            formatted = format_notification_payload(notification, db=db)
            ws_payload = {
                "type": "new_notification",
                "payload": formatted,
            }

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(notification_manager.send_personal_message(json.dumps(ws_payload), user_id))
            except RuntimeError:
                # Safe when invoked from synchronous FastAPI worker threads / cron scripts
                pass

            NotificationService._send_web_push(db, user_id, formatted)
            return notification
        except Exception as e:
            logger.error(f"Error creating notification: {e}")
            db.rollback()
            return None
