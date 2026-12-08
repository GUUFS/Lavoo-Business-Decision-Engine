"""
Tests for the Decision Engine health check (decision_engine/health.py),
shown on the admin Engine Health page.

Runs the real checks against real Postgres and the real embedding model.
Only the LLM call is faked.
"""
import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import text

from database.pg_models import CheckupUsage, ClarityTeacherRun, User
from decision_engine import health
from decision_engine.health import run_health_checks


def by_key(result):
    """Checks keyed by their id, e.g. result['llm']."""
    return {c["key"]: c for c in result["checks"]}


def seed_healthy_engine(db):
    """Data a working engine has: searchable tools, trusted examples, a
    recent clean teacher run and a completed checkup."""
    vector = "[" + ",".join(["0.01"] * 384) + "]"
    db.execute(text("DELETE FROM ai_tools"))
    # No ad check-ups from other runs (only this test's data counts).
    db.execute(text("DELETE FROM guest_checkups"))
    db.execute(text("INSERT INTO ai_tools (name, description, embedding) VALUES "
                    "('Zapier', 'Automation', CAST(:v AS vector)), ('Notion', 'Docs', CAST(:v AS vector))"),
               {"v": vector})
    for i in range(25):
        db.execute(text(
            "INSERT INTO clarity_corpus (submission_text, needs_clarification, gap_types, questions, source, embedding) "
            "VALUES (:t, false, '[]', '[]', 'llm_seed', CAST(:v AS vector))"), {"t": f"example {i}", "v": vector})
    db.add(ClarityTeacherRun(trigger="scheduled", started_at=datetime.now(UTC) - timedelta(hours=1),
                             finished_at=datetime.now(UTC), reviewed=5, agreed=4))
    user = User(name="Health", email="health@test.local", password="x", confirm_password="x")
    db.add(user)
    db.flush()
    db.add(CheckupUsage(user_id=user.id, status="completed", created_at=datetime.now(UTC) - timedelta(hours=2)))
    # Committed to the test's savepoint: a failed check rolls back, and the
    # seeded data must survive that (it's still discarded after the test).
    db.commit()
    return user


def test_healthy_engine_reports_ok_everywhere(db, monkeypatch):
    seed_healthy_engine(db)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    # Every service set up, and no errors logged by earlier tests.
    for name in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "FLUTTERWAVE_SECRET_KEY",
                 "FLUTTERWAVE_WEBHOOK_SECRET", "RESEND_API_KEY", "META_PIXEL_ID", "META_CAPI_TOKEN"):
        monkeypatch.setenv(name, "set")
    from api.services import monitoring
    monitoring._errors.clear()
    monitoring._failed_requests.clear()
    result = asyncio.run(run_health_checks(db))
    checks = by_key(result)

    assert set(checks) == {"database", "tools", "embeddings", "micromodel", "examples",
                           "teacher", "llm", "files", "cache", "checkups", "ad_checkups",
                           "errors", "jobs", "email", "meta", "chops", "plans", "payments"}
    assert {c["group"] for c in result["checks"] if c["key"] in ("chops", "plans", "payments")} == {"integrity"}
    not_ok = {k: c["detail"] for k, c in checks.items() if c["status"] != "ok"}
    assert not_ok == {}
    assert result["status"] == "ok"
    assert "Sample prompt decided by" in checks["micromodel"]["detail"]


def test_problems_are_reported_not_crashed(db, monkeypatch):
    user = seed_healthy_engine(db)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    db.execute(text("UPDATE ai_tools SET embedding = NULL"))
    db.add(ClarityTeacherRun(trigger="scheduled", started_at=datetime.now(UTC), error="LLM down"))
    for _ in range(3):
        db.add(CheckupUsage(user_id=user.id, status="failed", error="xAI 503",
                            created_at=datetime.now(UTC) - timedelta(minutes=5)))
    db.flush()

    checks = by_key(asyncio.run(run_health_checks(db)))
    assert checks["llm"]["status"] == "fail" and "XAI_API_KEY" in checks["llm"]["detail"]
    assert checks["tools"]["status"] == "fail" and "none have embeddings" in checks["tools"]["detail"]
    assert checks["teacher"]["status"] == "fail" and "LLM down" in checks["teacher"]["detail"]
    assert checks["checkups"]["status"] == "fail"       # the last 3 all failed
    assert "4 account check-ups ran: 1 finished, 3 failed" in checks["checkups"]["detail"]
    assert checks["checkups"]["runs"][0]["error"] == "xAI 503"


def test_one_broken_check_does_not_break_the_rest(db, monkeypatch):
    seed_healthy_engine(db)
    monkeypatch.setenv("XAI_API_KEY", "test-key")

    def broken(_db):
        _db.execute(text("SELECT * FROM table_that_does_not_exist"))
    with patch.object(health, "_tools_catalog", broken):
        checks = by_key(asyncio.run(run_health_checks(db)))
    assert checks["tools"]["status"] == "fail" and "UndefinedTable" in checks["tools"]["detail"]
    # Database checks after the broken one still ran on a working session.
    assert checks["examples"]["status"] == "ok" and checks["checkups"]["status"] == "ok"


def test_live_llm_check_makes_one_small_call(db, monkeypatch):
    seed_healthy_engine(db)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    reply = MagicMock()
    reply.choices = [MagicMock(message=MagicMock(content="ok"))]
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=reply)
    with patch("openai.AsyncOpenAI", return_value=client):
        checks = by_key(asyncio.run(run_health_checks(db, live=True)))
    assert checks["llm"]["status"] == "ok" and "answered 'ok'" in checks["llm"]["detail"]
    assert client.chat.completions.create.await_args.kwargs["max_tokens"] == 3


# ── Check-ups: how many ran and how each went ────────────────────────────────

def test_one_failed_ad_check_up_in_three_needs_attention_not_broken(db):
    """What the page showed on 8 December: 2 account check-ups finished and 1
    ad check-up failed made the whole engine 'not working'."""
    from database.pg_models import GuestCheckup
    user = seed_healthy_engine(db)
    db.add(CheckupUsage(user_id=user.id, status="completed", created_at=datetime.now(UTC) - timedelta(hours=1),
                        finished_at=datetime.now(UTC) - timedelta(hours=1) + timedelta(seconds=48)))
    db.add(GuestCheckup(token="t-health-1", business_goal="Grow my shop", status="failed", error="Stage 3 timed out",
                        created_at=datetime.now(UTC) - timedelta(hours=3)))
    db.flush()
    account, ad = health._account_checkups(db), health._ad_checkups(db)
    # 1. Account check-ups: both finished, with the time each took.
    assert account[0] == "ok"
    assert account[1].startswith("In the last 24 hours 2 account check-ups ran: 2 finished, 0 failed.")
    assert ["Time to finish (typical / slowest, 7 days)", "48 s / 48 s"] in account[2]["facts"]
    # 2. Ad check-ups: one failed, so "needs attention", with the reason listed.
    assert ad[0] == "warn"
    assert ad[1].startswith("In the last 24 hours 1 ad check-ups ran: 0 finished, 1 failed.")
    assert ad[2]["runs"][0] == {"at": ad[2]["runs"][0]["at"], "status": "Failed", "seconds": None,
                                "error": "Stage 3 timed out"}


def test_many_failures_in_a_day_is_not_working(db):
    user = seed_healthy_engine(db)
    for i, status in enumerate(["completed", "failed", "completed", "failed", "completed", "failed"]):
        db.add(CheckupUsage(user_id=user.id, status=status, created_at=datetime.now(UTC) - timedelta(minutes=10 + i)))
    db.flush()
    status, detail, extra = health._account_checkups(db)
    assert status == "fail" and "(57% worked)" in detail and extra["fix"]


# ── Data integrity ───────────────────────────────────────────────────────────

def test_chops_integrity_finds_refunds_not_taken_back_and_owed_months(db, monkeypatch):
    from decimal import Decimal

    from api.services import chops_ledger
    # Payments from 40 days ago count as made under the ledger here.
    monkeypatch.setattr(chops_ledger, "LEDGER_START", datetime(2026, 1, 1, tzinfo=UTC))

    from database.pg_models import ChopsAward, Subscriptions
    user = seed_healthy_engine(db)
    now = datetime.now(UTC)

    def payment(status, plan="quarterly", days_ago=40):
        sub = Subscriptions(user_id=user.id, subscription_plan=plan, plan_tier="pro", transaction_id=f"hc-{status}-{plan}",
                            tx_ref=f"hc-ref-{status}-{plan}", amount=Decimal("30"), currency="USD", status=status,
                            payment_provider="stripe", created_at=now - timedelta(days=days_ago),
                            start_date=now - timedelta(days=days_ago), end_date=now + timedelta(days=50))
        db.add(sub)
        db.flush()
        return sub
    # 1. A paid quarterly plan 40 days in, given only month 1 (month 2 is owed).
    paid = payment("completed")
    db.add(ChopsAward(user_id=user.id, amount=3000, reason="plan_month", subscription_id=paid.id, month_number=1))
    db.flush()
    status, detail, extra = health._chops_integrity(db)
    assert status == "warn" and "1 paid plan(s) are owed a month of chops" in detail
    # 2. A refunded payment whose chops are still there: not working.
    refunded = payment("refunded", plan="monthly")
    db.add(ChopsAward(user_id=user.id, amount=3000, reason="plan_month", subscription_id=refunded.id, month_number=1))
    db.flush()
    status, detail, extra = health._chops_integrity(db)
    assert status == "fail" and "1 award(s) from refunded payments were not taken back" in detail
    assert ["Refunded awards not taken back", "1"] in extra["facts"]


def test_a_member_shown_as_paid_without_a_payment_is_found(db):
    user = seed_healthy_engine(db)
    user.subscription_status = "active"
    db.flush()
    status, detail, _ = health._plans_match_payments(db)
    assert status == "warn" and f"user ids {user.id}" in detail


def test_the_payout_check_shows_its_last_result_without_calling_the_providers(db):
    from subscriptions.payout_service import PayoutService
    with patch.object(PayoutService, "check_payout_system_integrity", side_effect=AssertionError("no live call")), \
         patch.object(PayoutService, "_last_integrity_result", {
             "status": "broken", "checked_at": "2026-12-08T10:00:00+00:00",
             "checks": [{"name": "Stripe transactions recorded", "status": "critical", "detail": "1 missing"},
                        {"name": "Balance monitor", "status": "ok", "detail": "fine"}]}):
        status, detail, extra = health._payments_integrity(db)
    assert status == "fail" and detail.startswith("1 of 2 payment and payout checks need attention (checked 2026-12-08 10:00")
    assert extra["facts"] == [["Stripe transactions recorded", "1 missing"]]
