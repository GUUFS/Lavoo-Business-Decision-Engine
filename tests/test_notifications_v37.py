from datetime import UTC, datetime
import os
import sys
from types import ModuleType

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

if "database.pg_connections" not in sys.modules and not os.getenv("TEST_DATABASE_URL"):
    os.environ.setdefault("SECRET_KEY", "test-only-secret")
    _sqlite_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _sqlite_session_local = sessionmaker(autocommit=False, autoflush=False, bind=_sqlite_engine)
    _pg_stub = ModuleType("database.pg_connections")
    _pg_stub.Base = declarative_base()
    _pg_stub.engine = _sqlite_engine
    _pg_stub.SessionLocal = _sqlite_session_local
    _pg_stub.init_db = lambda: None
    _pg_stub.get_db_info = lambda: {"type": "sqlite", "host": "memory"}

    def _stub_get_db():
        db = _sqlite_session_local()
        try:
            yield db
        finally:
            db.close()

    _pg_stub.get_db = _stub_get_db
    sys.modules["database.pg_connections"] = _pg_stub

import api.routes.auth  # noqa: E402,F401
from api.routes.notifications import (  # noqa: E402
    BatchReadRequest,
    _extract_meta,
    _normalize_notification_link,
    ensure_daily_teaching_notifications,
    get_notifications,
    mark_batch_as_read,
)
from api.routes.user.settings import (  # noqa: E402
    UpdateSettingsRequest,
    get_notification_settings,
    update_notification_settings,
)
from api.services.notification_service import DEFAULT_NOTIFICATION_PREFS, NotificationService  # noqa: E402
from database.pg_models import (  # noqa: E402
    BusinessAnalysis,
    NotificationHistory,
    Signal,
    User,
    UserNotification,
    UserSettings,
)


def _make_notif_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in (
        User.__table__,
        UserSettings.__table__,
        UserNotification.__table__,
        NotificationHistory.__table__,
        Signal.__table__,
        BusinessAnalysis.__table__,
    ):
        tbl.create(bind=engine, checkfirst=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return Session()


def test_normalize_links_and_extract_meta():
    assert _normalize_notification_link("/dashboard/community/post/42", "community_reply") == "/l/thebuildroom/posts/42"
    assert _normalize_notification_link("/dashboard/community?discussionId=19", "community_cooked") == "/l/thebuildroom/posts/19"
    assert _normalize_notification_link("/dashboard/earnings", "commission_earned") == "/l/earnings"
    assert _normalize_notification_link("/dashboard/upgrade", "alert") == "/l/profile?tab=billing"
    assert _normalize_notification_link("/dashboard/notifications", "alert") == "/l/notifications"
    assert _normalize_notification_link(None, "mission_next_step") == "/l/decision-engine/missions"
    assert _normalize_notification_link(None, "daily_signal") == "/l/thesignal"

    cooked = UserNotification(
        user_id=1,
        type="community_cooked",
        title="Imade thinks you cooked!",
        message="Imade thinks you cooked with your post '2026 was a good year'",
    )
    meta = _extract_meta(cooked)
    assert meta["pref_key"] == "cooked"
    assert meta["actor_name"] == "Imade"
    assert meta["post_title"] == "2026 was a good year"


def test_daily_teaching_notifications_idempotent_and_pref_gated():
    db = _make_notif_db()
    user = User(name="Ada", email="ada@notif.test", password="x", confirm_password="x")
    mod = User(name="Mod", email="mod@notif.test", password="x", confirm_password="x", role="moderator")
    db.add_all([user, mod])
    db.flush()

    sig = Signal(
        author_id=mod.id,
        title="Decide what failure looks like before money goes in",
        slug="decide-what-failure-looks-like",
        excerpt="Decide what failure looks like before the money goes in.",
        content="Full body paragraph.",
        editorial_meta={"decision": "Decide what failure looks like before the money goes in."},
        status="published",
        published_at=datetime.now(UTC),
    )
    analysis = BusinessAnalysis(
        user_id=user.id,
        business_goal="Grow steady referral revenue",
        strategic_priority="Referrals",
        action_plans=[
            {"title": "List the last 10 people who came to you through a referral."},
            {"title": "Call the top 3 this afternoon."},
        ],
        user_progress={"completed_actions": []},
    )
    db.add_all([sig, analysis])
    db.commit()

    # First call generates exactly 1 Today's signal + 1 Mission 1 step
    first = get_notifications(page=1, limit=30, unread_only=False, category=None, current_user=user, db=db)
    types = [n["type"] for n in first["notifications"]]
    assert types.count("daily_signal") == 1
    assert types.count("mission_next_step") == 1
    assert first["unread_count"] == 2
    assert first["notification_prefs"] == DEFAULT_NOTIFICATION_PREFS

    # Second call on the same day is strictly idempotent
    second = get_notifications(page=1, limit=30, unread_only=False, category=None, current_user=user, db=db)
    assert second["total"] == 2

    # Batch read marks both read in DB
    ids = [n["id"] for n in second["notifications"]]
    mark_batch_as_read(BatchReadRequest(ids=ids), current_user=user, db=db)
    third = get_notifications(page=1, limit=30, unread_only=False, category=None, current_user=user, db=db)
    assert third["unread_count"] == 0

    # Turning off signal preference hides signal alerts and blocks new creations
    update_notification_settings(
        UpdateSettingsRequest(notificationPrefs={"signal": False}),
        current_user=user,
        db=db,
    )
    prefs_res = get_notification_settings(current_user=user, db=db)
    assert prefs_res["data"]["notificationPrefs"]["signal"] is False
    assert prefs_res["data"]["notificationPrefs"]["steps"] is True
    assert NotificationService.create_notification(
        db=db, user_id=user.id, type="daily_signal", title="X", message="Y"
    ) is None

    ensure_daily_teaching_notifications(db, user.id)
    filtered = get_notifications(page=1, limit=30, unread_only=False, category=None, current_user=user, db=db)
    assert [n["type"] for n in filtered["notifications"]] == ["mission_next_step"]


def test_fan_out_signal_notification_notifies_active_users_once(monkeypatch):
    from api.routes.signals import signals as signals_routes

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in (
        User.__table__,
        UserSettings.__table__,
        UserNotification.__table__,
        NotificationHistory.__table__,
        Signal.__table__,
    ):
        tbl.create(bind=engine, checkfirst=True)
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(sys.modules["database.pg_connections"], "SessionLocal", LocalSession)

    db = LocalSession()
    mod = User(name="Editor", email="ed@fanout.test", password="x", confirm_password="x", role="moderator", is_active=True, is_bot=False)
    u_on = User(name="Reader One", email="r1@fanout.test", password="x", confirm_password="x", is_active=True, is_bot=False)
    u_off = User(name="Reader Off", email="r2@fanout.test", password="x", confirm_password="x", is_active=True, is_bot=False)
    u_bot = User(name="Voo", email="bot@fanout.test", password="x", confirm_password="x", is_active=True, is_bot=True)
    db.add_all([mod, u_on, u_off, u_bot])
    db.flush()
    db.add(UserSettings(user_id=u_off.id, notification_prefs={"signal": False}))
    sig = Signal(
        author_id=mod.id,
        title="Price before you scale",
        slug="price-before-you-scale",
        excerpt="Raise price before adding headcount.",
        content="Body copy.",
        editorial_meta={"decision": "Raise price before adding headcount."},
        status="published",
        published_at=datetime.now(UTC),
    )
    db.add(sig)
    db.commit()
    sig_id = sig.id
    r1_id, r2_id, bot_id = u_on.id, u_off.id, u_bot.id
    db.close()

    signals_routes._fan_out_signal_notification(sig_id)
    signals_routes._fan_out_signal_notification(sig_id)  # second run stays idempotent

    check = LocalSession()
    r1_notifs = check.query(UserNotification).filter(UserNotification.user_id == r1_id).all()
    r2_notifs = check.query(UserNotification).filter(UserNotification.user_id == r2_id).all()
    bot_notifs = check.query(UserNotification).filter(UserNotification.user_id == bot_id).all()
    assert len(r1_notifs) == 1
    assert r1_notifs[0].type == "daily_signal"
    assert r1_notifs[0].message == "Raise price before adding headcount."
    assert len(r2_notifs) == 0
    assert len(bot_notifs) == 0
    check.close()


def test_notification_compacts_data_uri_avatar_and_serves_cached_bytes():
    import base64
    from api.routes.notifications import _compact_avatar_url
    from api.routes.user.profile import get_user_avatar

    raw_bytes = b"\x89PNG\r\n\x1a\nfake-png"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    data_uri = f"data:image/png;base64,{b64}"

    assert _compact_avatar_url(7, data_uri) == f"/api/profile/avatar/7?v={len(data_uri)}"
    assert _compact_avatar_url(7, "https://lh3.googleusercontent.com/a/avatar") == "https://lh3.googleusercontent.com/a/avatar"
    assert _compact_avatar_url(7, None) is None

    db = _make_notif_db()
    actor = User(
        name="TimelessWealth",
        email="tw@avatar.test",
        password="x",
        confirm_password="x",
        avatar_url=data_uri,
    )
    recipient = User(
        name="Kingsley",
        email="k@avatar.test",
        password="x",
        confirm_password="x",
    )
    db.add_all([actor, recipient])
    db.flush()
    db.add(
        UserNotification(
            user_id=recipient.id,
            type="community_spice",
            title="TimelessWealth spiced your post",
            message="Interesting share",
            link="/l/thebuildroom/posts/99",
        )
    )
    db.commit()

    res = get_notifications(page=1, limit=25, unread_only=False, category=None, current_user=recipient, db=db)
    assert len(res["notifications"]) == 1
    avatar = res["notifications"][0]["meta"]["actor_avatar_url"]
    assert avatar == f"/api/profile/avatar/{actor.id}?v={len(data_uri)}"
    assert not avatar.startswith("data:")

    img_resp = get_user_avatar(actor.id, db=db)
    assert img_resp.status_code == 200
    assert img_resp.media_type == "image/png"
    assert img_resp.headers.get("cache-control") == "public, max-age=86400"
    assert img_resp.body == raw_bytes


