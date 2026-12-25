"""Unit tests for v37 Rewards Hub (Earnings overview & Momentum leaderboard)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import sys
from types import ModuleType

import pytest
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

from api.routes.community import community as community_routes
from api.services.rewards_service import compute_momentum_leaderboard, compute_rewards_overview
from database.pg_models import (
    BusinessAnalysis,
    ChopsAward,
    Commission,
    CommunityActivity,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    PayoutAccount,
    Referral,
    Subscriptions,
    User,
)


def _run_async(coro):
    if not hasattr(coro, "send"):
        return coro
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Unexpected suspension in unit test coroutine")


def _make_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in (
        User.__table__,
        Subscriptions.__table__,
        Referral.__table__,
        Commission.__table__,
        PayoutAccount.__table__,
        ChopsAward.__table__,
        BusinessAnalysis.__table__,
        CommunityChannel.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        DiscussionLike.__table__,
        DiscussionPollVote.__table__,
        CommunityActivity.__table__,
    ):
        tbl.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def test_rewards_overview_separates_currencies_builds_strips_and_preserves_partner_rates(monkeypatch):
    monkeypatch.setattr(community_routes, "get_cached", lambda *_a, **_kw: _async_val(None))
    db = _make_memory_db()
    now = datetime.now(timezone.utc)

    referrer = User(
        name="Ada Founder",
        email="ada@lavoo.io",
        username="ada",
        password="x",
        confirm_password="x",
        location="Lagos, Nigeria",
        subscription_status="active",
        subscription_plan="monthly",
        total_chops=2500,
        referral_code="ADA100",
        is_partner=True,
        is_staff=True,
        is_active=True,
    )
    db.add(referrer)
    db.flush()

    db.add(Subscriptions(
        user_id=referrer.id,
        subscription_plan="monthly",
        plan_tier="premium",
        transaction_id="tx_ref_own",
        tx_ref="ref_own",
        amount=Decimal("12500"),
        currency="NGN",
        status="completed",
        subscription_status="active",
        payment_provider="flutterwave",
        created_at=now - timedelta(days=90),
        start_date=now - timedelta(days=90),
        end_date=now + timedelta(days=30),
    ))
    db.add(PayoutAccount(
        user_id=referrer.id,
        payment_method="flutterwave",
        bank_name="GTBank",
        account_number="0123459560",
        account_name="Ada Founder",
        bank_code="058",
        is_verified=True,
    ))

    paying_ngn = User(
        name="Chiamaka E.",
        email="chiamaka@test.com",
        username="chiamaka",
        password="x",
        confirm_password="x",
        location="Lagos",
        subscription_status="active",
        is_active=True,
    )
    paying_gbp = User(
        name="Hannah K.",
        email="hannah@test.com",
        username="hannah",
        password="x",
        confirm_password="x",
        location="Manchester",
        subscription_status="active",
        is_active=True,
    )
    free_ref = User(
        name="Bola A.",
        email="bola@test.com",
        username="bola",
        password="x",
        confirm_password="x",
        location="Ibadan",
        subscription_status="Free",
        is_active=True,
    )
    db.add_all([paying_ngn, paying_gbp, free_ref])
    db.flush()

    db.add_all([
        Referral(referrer_id=referrer.id, referred_user_id=paying_ngn.id, chops_awarded=100, created_at=now - timedelta(days=65)),
        Referral(referrer_id=referrer.id, referred_user_id=paying_gbp.id, chops_awarded=80, created_at=now - timedelta(days=65)),
        Referral(referrer_id=referrer.id, referred_user_id=free_ref.id, chops_awarded=80, created_at=now - timedelta(days=10)),
    ])

    sub_ngn_1 = Subscriptions(
        user_id=paying_ngn.id,
        subscription_plan="monthly",
        plan_tier="pro",
        transaction_id="tx_ngn_1",
        tx_ref="ref_ngn_1",
        amount=Decimal("7500"),
        currency="NGN",
        status="successful",
        subscription_status="active",
        payment_provider="flutterwave",
        created_at=now - timedelta(days=40),
        start_date=now - timedelta(days=40),
        end_date=now - timedelta(days=10),
    )
    sub_ngn_2 = Subscriptions(
        user_id=paying_ngn.id,
        subscription_plan="monthly",
        plan_tier="pro",
        transaction_id="tx_ngn_2",
        tx_ref="ref_ngn_2",
        amount=Decimal("7500"),
        currency="NGN",
        status="successful",
        subscription_status="active",
        payment_provider="flutterwave",
        created_at=now - timedelta(days=5),
        start_date=now - timedelta(days=5),
        end_date=now + timedelta(days=25),
    )
    sub_gbp_1 = Subscriptions(
        user_id=paying_gbp.id,
        subscription_plan="yearly",
        plan_tier="pro",
        transaction_id="tx_gbp_1",
        tx_ref="ref_gbp_1",
        amount=Decimal("50"),
        currency="GBP",
        status="completed",
        subscription_status="active",
        payment_provider="stripe",
        created_at=now - timedelta(days=10),
        start_date=now - timedelta(days=10),
        end_date=now + timedelta(days=355),
    )
    db.add_all([sub_ngn_1, sub_ngn_2, sub_gbp_1])
    db.flush()

    db.add_all([
        Commission(
            user_id=referrer.id,
            referred_user_id=paying_ngn.id,
            subscription_id=sub_ngn_1.id,
            amount=Decimal("3750.00"),
            original_amount=Decimal("7500.00"),
            currency="NGN",
            commission_rate=Decimal("50.00"),
            status="paid",
            created_at=now - timedelta(days=40),
        ),
        Commission(
            user_id=referrer.id,
            referred_user_id=paying_ngn.id,
            subscription_id=sub_ngn_2.id,
            amount=Decimal("3750.00"),
            original_amount=Decimal("7500.00"),
            currency="NGN",
            commission_rate=Decimal("50.00"),
            status="pending",
            created_at=now - timedelta(days=5),
        ),
        Commission(
            user_id=referrer.id,
            referred_user_id=paying_gbp.id,
            subscription_id=sub_gbp_1.id,
            amount=Decimal("25.00"),
            original_amount=Decimal("50.00"),
            currency="GBP",
            commission_rate=Decimal("50.00"),
            status="paid",
            created_at=now - timedelta(days=10),
        ),
    ])
    db.commit()

    overview = compute_rewards_overview(db, referrer)

    assert overview["commission_rate"] == 50
    assert overview["is_partner_or_staff"] is True
    assert overview["home_currency"] == "NGN"
    assert overview["funnel"] == {"joined": 3, "paying": 2, "not_paying": 1}

    cur_map = {c["code"]: c for c in overview["currencies"]}
    assert cur_map["NGN"]["paid"] == 3750
    assert cur_map["NGN"]["pending"] == 3750
    assert cur_map["NGN"]["paying_invites"] == 1
    assert cur_map["GBP"]["paid"] == 25.0
    assert cur_map["GBP"]["pending"] == 0.0
    assert "USD" not in cur_map  # only shows currencies user actually operates in or earns in

    # Level keeps 51-level thresholds (2500 chops = Level 3 Apprentice) with 6-card band (Levels 1..6)
    assert overview["level"]["level"] == 3
    assert overview["level"]["level_title"] == "Apprentice"
    assert len(overview["level"]["track"]) == 6
    # Prototype v37: the cards start one level before yours (level 3 -> levels 2 to 7).
    assert overview["level"]["track"][0]["level"] == 2

    # Paying strips
    paying_by_name = {i["name"]: i for i in overview["paying_invites"]}
    assert paying_by_name["Chiamaka E."]["strip"][:2] == ["paid", "pending"]
    assert len(paying_by_name["Chiamaka E."]["strip"]) == 6
    assert paying_by_name["Hannah K."]["yearly"] is True
    assert paying_by_name["Hannah K."]["strip"] == ["paid"]


async def _async_val(val):
    return val


def test_momentum_leaderboard_computes_real_scores_and_preserves_staff_badge(monkeypatch):
    monkeypatch.setattr(community_routes, "get_cached", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(community_routes, "set_cached", lambda *_a, **_kw: _async_val(None))
    db = _make_memory_db()
    now = datetime.now(timezone.utc)

    staff_u = User(
        name="TimelessWealth",
        email="timeless@lavoo.io",
        username="timeless",
        password="x",
        confirm_password="x",
        subscription_status="active",
        total_chops=100,  # +10 pts
        is_staff=True,
        is_active=True,
        last_login=now,  # +6 pts (1 active day)
    )
    pro_u = User(
        name="Adaeze",
        email="adaeze@test.com",
        username="adaeze",
        password="x",
        confirm_password="x",
        subscription_status="active",
        total_chops=200,  # +20 pts
        is_staff=False,
        is_active=True,
    )
    voo_bot = User(
        name="Voo's Angle",
        email="voo@lavoo.io",
        username="voo",
        password="x",
        confirm_password="x",
        is_bot=True,
        is_active=True,
        total_chops=999999,
    )
    new_ref = User(
        name="Fresh Invite",
        email="fresh@test.com",
        username="fresh",
        password="x",
        confirm_password="x",
        subscription_status="active",
        is_active=True,
    )
    db.add_all([staff_u, pro_u, voo_bot, new_ref])
    db.flush()

    db.add(Subscriptions(
        user_id=pro_u.id,
        subscription_plan="monthly",
        plan_tier="pro",
        transaction_id="tx_pro_1",
        tx_ref="ref_pro_1",
        amount=Decimal("7500"),
        currency="NGN",
        status="successful",
        subscription_status="active",
        payment_provider="flutterwave",
        created_at=now,
        start_date=now,
        end_date=now + timedelta(days=30),
    ))

    ch = CommunityChannel(name="General", slug="general", category="General", is_public=True)
    db.add(ch)
    db.flush()

    # staff_u creates 2 posts (+8 pts) on 2 different days (+12 pts including last_login = 2 days total)
    p1 = CommunityDiscussion(
        channel_id=ch.id,
        user_id=staff_u.id,
        title="Pricing test",
        content="Body",
        created_at=now - timedelta(days=2),
        visibility="public",
    )
    p2 = CommunityDiscussion(
        channel_id=ch.id,
        user_id=staff_u.id,
        title="Follow-up",
        content="Body",
        created_at=now - timedelta(days=2),
        visibility="public",
    )
    db.add_all([p1, p2])
    db.flush()

    # pro_u replies (+1 engage to pro_u, +1 engage received to staff_u)
    db.add(DiscussionReply(discussion_id=p1.id, user_id=pro_u.id, content="Helpful!", created_at=now - timedelta(days=1)))
    # staff_u brings in new_ref who is active/paying (+12 joined + 20 paying = +32)
    db.add(Referral(referrer_id=staff_u.id, referred_user_id=new_ref.id, via_staff_pool=False, chops_awarded=80))
    db.commit()

    res = _run_async(community_routes.get_leaderboard(limit=2, q=None, current_user=pro_u, db=db))
    assert res["success"] is True
    assert res["total_builders"] == 3  # staff_u, pro_u, new_ref (bot excluded)

    names = [r["name"] for r in res["data"]]
    assert "Voo's Angle" not in names

    # Check TimelessWealth: chops 100 (+10) + active 2 days (+12) + posts 2 (+8) + engage 1 (+1) + joined 1 (+12) + paying 1 (+20) = 63
    top = res["data"][0]
    assert top["name"] == "TimelessWealth"
    assert top["is_staff"] is True
    assert top["momentum"] == 63
    assert top["rank"] == 1

    # Check `me` & `above` overlay when pro_u is ranked below limit or second
    assert res["me"]["name"] == "Adaeze"
    assert res["me"]["plan_tier"] == "pro"
    assert res["me"]["momentum"] == 20 + 6 + 1  # 200 chops (20) + 1 active day (6) + 1 reply (1) = 27
    assert res["above"]["name"] == "TimelessWealth"


def test_level_cards_show_the_level_before_and_the_next_four():
    """Prototype v37: six cards from the level before yours, and every level for "See all"."""
    from api.services.rewards_service import _build_level_band
    from api.routes.user.stats import LEVELS
    # 1. Level 1: the window starts at level 1 (there is nothing before it).
    assert [t["level"] for t in _build_level_band(0)["track"]] == [1, 2, 3, 4, 5, 6]
    # 2. Level 3 (2,000 Chops): from level 2 to level 7.
    band = _build_level_band(2_000)
    assert [t["level"] for t in band["track"]] == [2, 3, 4, 5, 6, 7]
    assert next(t for t in band["track"] if t["state"] == "now")["level"] == 3
    # 3. The top level: the last six.
    top = _build_level_band(LEVELS[-1]["min_chops"])
    assert [t["level"] for t in top["track"]] == [l["level"] for l in LEVELS[-6:]]
    # 4. Every level is there for the full list.
    assert len(band["all_levels"]) == len(LEVELS) == 51
