"""
Tests for the ad checkup run before signup (decision_engine/guest_checkup.py
and api/routes/public_checkup.py).

  - Free limits: per browser, per internet address, and for everyone per day.
  - The visitor only gets the teaser: both problems in full, the action
    plan's titles, and nothing of what to stop doing or the Missions.
  - Every failure is logged; more than 3 in an hour emails the admin once.
  - Claiming copies the ad's UTM tags onto the new account.
  - Claiming after signup hands the analysis over, is safe to repeat, refuses
    another account, and doesn't use up a monthly or weekly checkup.
  - Unclaimed checkups are deleted after 7 days.

The analyzer (LLM) is faked; everything else runs against real Postgres.
"""
from tests.handler_call import run_handler
import asyncio
import itertools
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException
from starlette.requests import Request

from api.routes import public_checkup
from database.pg_models import BusinessAnalysis, CheckupFailure, CheckupUsage, GuestCheckup, User
from decision_engine import guest_checkup
from decision_engine.checkup_limits import checkup_allowance

_ids = itertools.count(1)


def make_user(db):
    """A signed-up user with no subscription yet."""
    n = next(_ids)
    user = User(name=f"Guest {n}", email=f"guest{n}@test.local", password="x", confirm_password="x")
    db.add(user)
    db.commit()
    return user


def finished_checkup(db, created_at=None, visitor="v-1", utm=(None, None)):
    """A guest checkup whose analysis (no owner) is saved."""
    analysis = BusinessAnalysis(
        user_id=None, business_goal="My bakery has no customers on weekdays",
        primary_bottleneck={"title": "Nobody knows you exist", "description": "No marketing",
                            "consequence": "Empty weekdays"},
        secondary_constraints=[{"title": "Prices", "description": "Too high for weekdays"}, "Opening hours"],
        action_plans=[{"title": "Post daily on Instagram", "what_to_do": ["Film the ovens at 6am"]},
                      {"action_title": "Start a loyalty card", "what_to_do": ["Print 200 cards"]},
                      {"what_to_do": ["Secret step"]}],
        what_to_stop="Stop paying for flyers",
        execution_roadmap=[{"phase": 1, "tasks": ["Film the ovens", "film the  ovens", "Print cards"]},
                           {"phase": 2, "tasks": ["Hand out cards"]}],
        recommended_tool_stacks=[{"tools": ["Canva", {"tool_name": "Mailchimp"}, "Canva"]}],
        estimated_days=30,
    )
    db.add(analysis)
    db.commit()
    row = guest_checkup.start(db, analysis.business_goal, visitor, "ip-1", *utm)
    guest_checkup.finish(db, row.id, analysis_id=analysis.id)
    db.refresh(row)
    if created_at:
        row.created_at = created_at
        db.commit()
    return row, analysis


@pytest.fixture(autouse=True)
def roomy_limits(monkeypatch):
    """Small, known limits for every test."""
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_VISITOR", 2)
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_IP", 3)
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_DAY", 1000)


# ── Limits ──────────────────────────────────────────────────────────────────

def test_a_browser_gets_two_free_checkups_a_day(db):
    guest_checkup.start(db, "Grow my shop please", "browser-a", "ip-a")
    guest_checkup.start(db, "Grow my shop please", "browser-a", "ip-a")
    with pytest.raises(HTTPException) as refused:
        guest_checkup.start(db, "Grow my shop please", "browser-a", "ip-a")
    assert refused.value.status_code == 429
    assert refused.value.detail["code"] == "guest_visitor_limit"


def test_finish_is_saved_even_when_the_session_let_go_of_the_row(db):
    """While the answer streams, the request's session no longer tracks the
    row (that is what happened live). The outcome must still be saved."""
    row = guest_checkup.start(db, "Grow my shop please", "browser-detached", "ip-x")
    row_id = row.id
    db.expunge(row)                                   # the session lets go of it
    guest_checkup.finish(db, row_id, error="LLM timeout")
    saved = db.get(GuestCheckup, row_id)
    assert (saved.status, saved.error) == ("failed", "LLM timeout")


def test_a_failed_checkup_is_given_back(db):
    row = guest_checkup.start(db, "Grow my shop please", "browser-b", "ip-b")
    guest_checkup.finish(db, row.id, error="LLM timeout")
    guest_checkup.start(db, "Grow my shop please", "browser-b", "ip-b")
    guest_checkup.start(db, "Grow my shop please", "browser-b", "ip-b")   # still allowed


def test_one_network_is_limited_even_with_new_browsers(db):
    for n in range(3):
        guest_checkup.start(db, "Grow my shop please", f"browser-c{n}", "ip-c")
    with pytest.raises(HTTPException) as refused:
        guest_checkup.start(db, "Grow my shop please", "browser-c9", "ip-c")
    assert refused.value.detail["code"] == "guest_ip_limit"


def test_everyone_together_has_a_daily_cap(db, monkeypatch):
    # Room for exactly one more, counting the same last-24-hours window the
    # limit does (older rows left in the test database must not count).
    since = datetime.now(UTC) - timedelta(hours=24)
    monkeypatch.setattr(guest_checkup, "GUEST_CHECKUPS_PER_DAY",
                        db.query(GuestCheckup).filter(GuestCheckup.created_at >= since,
                                                      GuestCheckup.status.in_(guest_checkup._COUNTED)).count() + 1)
    guest_checkup.start(db, "Grow my shop please", "browser-d", "ip-d")
    with pytest.raises(HTTPException) as refused:
        guest_checkup.start(db, "Grow my shop please", "browser-e", "ip-e")
    assert refused.value.detail["code"] == "guest_daily_limit"


def test_yesterdays_checkups_no_longer_count(db):
    for _ in range(2):
        row = guest_checkup.start(db, "Grow my shop please", "browser-f", "ip-f")
        row.created_at = datetime.now(UTC) - timedelta(hours=25)
        db.commit()
    guest_checkup.start(db, "Grow my shop please", "browser-f", "ip-f")   # a new day


def test_goal_must_be_a_sensible_length():
    with pytest.raises(HTTPException) as short:
        guest_checkup.clean_goal("  hi  ")
    assert short.value.status_code == 400
    with pytest.raises(HTTPException):
        guest_checkup.clean_goal("x" * 2001)
    assert guest_checkup.clean_goal("  I want to grow my shop  ") == "I want to grow my shop"


def test_no_check_up_runs_on_labels_alone():
    """UX review, 5 December 2026: a check-up ran with "What is working:" left blank."""
    # 1. Only the "+" labels and the stage line: refused.
    with pytest.raises(HTTPException) as empty:
        guest_checkup.clean_goal("What is working: \nWhat I want next: \n\nWhere I am: I run a business and I want to grow it.")
    assert empty.value.status_code == 400
    # 2. Their own words with an empty label: the empty label is dropped.
    goal = guest_checkup.clean_goal("I sell cakes in Lagos and sales are slow.\nWhat is working: \n\nWhere I am: I run a business.")
    assert "What is working" not in goal
    assert goal.startswith("I sell cakes in Lagos") and goal.endswith("Where I am: I run a business.")


def test_the_ip_is_never_stored_as_is():
    hashed = guest_checkup.hash_ip("1.2.3.4")
    assert hashed != "1.2.3.4" and len(hashed) == 64
    assert guest_checkup.hash_ip(None) is None


# ── Teaser ──────────────────────────────────────────────────────────────────

def test_teaser_shows_both_problems_and_the_plan_titles_with_first_steps(db):
    _, analysis = finished_checkup(db, visitor="v-teaser")
    teaser = guest_checkup.teaser(analysis)
    # 1. The Primary Problem and the Secondary Problems, in full.
    assert teaser["primary_problem"] == {"title": "Nobody knows you exist", "description": "No marketing",
                                         "consequence": "Empty weekdays"}
    assert teaser["secondary_problems"] == [
        {"number": "02", "title": "Prices", "description": "Too high for weekdays"},
        {"number": "03", "title": "Opening hours", "description": "Opening hours"},
    ]
    # 2. The action plan: titles (a missing title gets "Action N") and each first step.
    assert teaser["action_plan_titles"] == ["Post daily on Instagram", "Start a loyalty card", "Action 3"]
    assert [p["first_step"] for p in teaser["action_plan_previews"]] == ["Film the ovens at 6am", "Print 200 cards", "Secret step"]
    # 3. Behind the card: only that they exist (a repeated roadmap task counts once).
    assert teaser["locked"] == {"main_priority": False, "stop_doing": True, "missions": 3}
    # 4. None of the hidden content is in it.
    sent = json.dumps(teaser)
    for hidden in ("Stop paying for flyers", "Hand out cards", "Canva"):
        assert hidden not in sent


def test_teaser_reads_sections_saved_as_json_text(db):
    """Many analyses store each section as JSON TEXT. The teaser must unpack
    it like the result page does, not treat each character as an item."""
    analysis = BusinessAnalysis(
        user_id=None, business_goal="I want an advertising business",
        primary_bottleneck=json.dumps({"title": "No defined offer", "description": "No package",
                                       "consequence": "Lost revenue"}),
        secondary_constraints=json.dumps([{"title": "No portfolio", "description": "Nothing to show"}]),
        action_plans=json.dumps([{"title": "Pick one niche", "what_to_do": ["Shown step", "Hidden step"]},
                                 {"title": "Build one package"}]),
        strategic_priority="Hidden priority",
    )
    db.add(analysis)
    db.commit()
    teaser = guest_checkup.teaser(analysis)
    assert teaser["primary_problem"]["title"] == "No defined offer"
    assert [p["title"] for p in teaser["secondary_problems"]] == ["No portfolio"]
    assert teaser["action_plan_titles"] == ["Pick one niche", "Build one package"]
    assert teaser["locked"]["main_priority"] is True
    # Only each plan's first step is shown; the second step and the priority are not sent.
    assert teaser["action_plan_previews"][0]["first_step"] == "Shown step"
    assert "Hidden step" not in json.dumps(teaser) and "Hidden priority" not in json.dumps(teaser)


# ── Failures ────────────────────────────────────────────────────────────────

def test_every_failure_is_logged_and_four_in_an_hour_alert_once(db, monkeypatch):
    sent = []
    monkeypatch.setattr(guest_checkup, "_send_failure_alert", lambda count, latest: sent.append(count))
    # Start from a clean hour, so other tests' failures don't count.
    db.query(CheckupFailure).delete()
    db.commit()
    # 1. Three failures: logged, no email yet.
    for n in range(3):
        assert guest_checkup.record_failure(db, "browser", f"Network dropped {n}", visitor_id="v-f") is False
    assert db.query(CheckupFailure).count() == 3
    # 2. The fourth: one email.
    assert guest_checkup.record_failure(db, "server", "LLM timeout") is True
    assert sent == [4]
    # 3. The fifth in the same hour: logged, but no second email.
    assert guest_checkup.record_failure(db, "server", "LLM timeout") is False
    assert sent == [4] and db.query(CheckupFailure).count() == 5


def test_a_visitor_closing_the_page_is_logged_but_never_alerts(db, monkeypatch):
    sent = []
    monkeypatch.setattr(guest_checkup, "_send_failure_alert", lambda count, latest: sent.append(count))
    db.query(CheckupFailure).delete()
    db.commit()
    for _ in range(6):
        guest_checkup.record_failure(db, "server", guest_checkup.VISITOR_LEFT)
    assert sent == [] and db.query(CheckupFailure).count() == 6


def test_a_failed_server_run_goes_in_the_failure_log(db):
    row = guest_checkup.start(db, "Grow my shop please", "browser-log", "ip-log")
    guest_checkup.finish(db, row.id, error="LLM timeout")
    logged = db.query(CheckupFailure).filter_by(checkup_id=row.id).one()
    assert (logged.source, logged.reason) == ("server", "LLM timeout")


# ── Claim ───────────────────────────────────────────────────────────────────

def test_claim_hands_the_analysis_over_without_using_a_checkup(db):
    row, analysis = finished_checkup(db, visitor="v-claim", utm=("facebook", "nov-launch"))
    user = make_user(db)
    # 1. The user becomes the owner.
    assert guest_checkup.claim(db, row.token, user) == analysis.id
    db.refresh(analysis)
    assert analysis.user_id == user.id and row.status == "claimed" and row.claimed_by == user.id
    # 2. It shows in their history as 'guest' and doesn't use up a checkup.
    usage = db.query(CheckupUsage).filter_by(user_id=user.id).one()
    assert (usage.status, usage.analysis_id) == ("guest", analysis.id)
    assert checkup_allowance(db, user)["used"] == 0
    # 3. The account remembers which ad brought them.
    db.refresh(user)
    assert (user.utm_source, user.utm_campaign) == ("facebook", "nov-launch")
    # 4. Claiming again is safe.
    assert guest_checkup.claim(db, row.token, user) == analysis.id
    assert db.query(CheckupUsage).filter_by(user_id=user.id).count() == 1


def test_another_account_cannot_claim_it(db):
    row, _ = finished_checkup(db, visitor="v-other")
    guest_checkup.claim(db, row.token, make_user(db))
    with pytest.raises(HTTPException) as refused:
        guest_checkup.claim(db, row.token, make_user(db))
    assert refused.value.status_code == 404


def test_unknown_or_unfinished_checkup_cannot_be_claimed(db, monkeypatch):
    # Claim waits for a running check-up; here it gives up at once.
    monkeypatch.setattr(guest_checkup, "CLAIM_WAIT_SECONDS", 0)
    user = make_user(db)
    with pytest.raises(HTTPException):
        guest_checkup.claim(db, "not-a-real-token-123", user)
    running = guest_checkup.start(db, "Grow my shop please", "v-running", "ip-r")
    with pytest.raises(HTTPException):
        guest_checkup.claim(db, running.token, user)


# ── Clean-up ────────────────────────────────────────────────────────────────

def test_unclaimed_checkups_are_deleted_after_seven_days(db):
    old = datetime.now(UTC) - timedelta(days=8)
    stale, stale_analysis = finished_checkup(db, created_at=old, visitor="v-old")
    kept, kept_analysis = finished_checkup(db, created_at=old, visitor="v-kept")
    fresh, _ = finished_checkup(db, visitor="v-new")
    guest_checkup.claim(db, kept.token, make_user(db))
    stale_id, stale_analysis_id = stale.id, stale_analysis.id

    assert guest_checkup.delete_unclaimed(db) >= 1
    # 1. The old unclaimed one and its ownerless analysis are gone.
    assert db.get(GuestCheckup, stale_id) is None
    assert db.get(BusinessAnalysis, stale_analysis_id) is None
    # 2. The claimed one and the new one stay.
    assert db.get(GuestCheckup, kept.id) is not None and db.get(BusinessAnalysis, kept_analysis.id) is not None
    assert db.get(GuestCheckup, fresh.id) is not None


# ── Through the real stream endpoint ────────────────────────────────────────

class FakeAnalyzer:
    """Stands in for AgenticAnalyzer: saves an ownerless analysis, or fails."""

    def __init__(self, db, fail=False):
        self.db, self.fail = db, fail

    async def analyze(self, **kwargs):
        assert kwargs["user_id"] is None
        if self.fail:
            raise RuntimeError("LLM timeout")
        analysis = BusinessAnalysis(user_id=None, business_goal=kwargs["user_query"],
                                    primary_bottleneck={"title": "Slow follow-up"},
                                    action_plans=[{"title": "Reply within an hour", "what_to_do": ["Hidden"]}])
        self.db.add(analysis)
        self.db.commit()
        return {"data": {"analysis_id": analysis.id, "recommended_tool_stacks": []}}


def _stream_request(visitor):
    """The body and request the check-up page sends."""
    body = public_checkup.GuestCheckupRequest(business_goal="My leads never reply to me", visitor_id=visitor,
                                              utm_source="facebook", utm_campaign="nov")
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                       "client": ("9.9.9.9", 1)})
    return body, request


def _parse(chunks):
    """Server-sent chunks as (event name, data) pairs."""
    events = []
    for chunk in chunks:
        if chunk.startswith("event:"):
            name, data = chunk.strip().split("\n", 1)
            events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


def run_stream(db, visitor, fail=False):
    """Call /api/public/checkup/stream and return its events as (name, data)."""
    async def go():
        body, request = _stream_request(visitor)
        with patch("decision_engine.agentic_analyzer.create_analyzer", return_value=FakeAnalyzer(db, fail)), \
             patch("decision_engine.tool_discovery.discover_tools_for_analysis", new=AsyncMock()), \
             patch.object(public_checkup, "_task_session", return_value=db):
            response = await public_checkup.run_guest_checkup(body, request, BackgroundTasks(), db)
            return [chunk async for chunk in response.body_iterator]
    return _parse(asyncio.run(go()))


def test_stream_returns_only_the_token_and_teaser(db):
    events = run_stream(db, "v-stream")
    # 1. The token comes first, so a dropped connection can pick the result up later.
    assert events[0][0] == "started"
    name, data = events[-1]
    assert data["token"] == events[0][1]["token"]
    assert name == "result" and set(data) == {"token", "teaser"}
    assert data["teaser"]["primary_problem"]["title"] == "Slow follow-up"
    assert data["teaser"]["action_plan_titles"] == ["Reply within an hour"]
    assert data["teaser"]["action_plan_previews"][0]["first_step"] == "Hidden"
    row = guest_checkup.find(db, data["token"])
    assert (row.status, row.utm_source) == ("completed", "facebook")


def test_a_failed_stream_shows_a_plain_message(db):
    events = run_stream(db, "v-stream-fail", fail=True)
    assert events[-1] == ("error", {"message": "The check-up couldn't finish. Please try again."})


def test_a_dropped_connection_does_not_lose_the_check_up(db):
    """The page disconnects right after `started` (mobile data). The analysis
    keeps running, and the page can fetch the result by its token."""
    async def go():
        body, request = _stream_request("v-dropped")
        with patch("decision_engine.agentic_analyzer.create_analyzer", return_value=FakeAnalyzer(db)), \
             patch("decision_engine.tool_discovery.discover_tools_for_analysis", new=AsyncMock()), \
             patch.object(public_checkup, "_task_session", return_value=db):
            response = await public_checkup.run_guest_checkup(body, request, BackgroundTasks(), db)
            stream = response.body_iterator
            padding = await stream.__anext__()        # the 2 KB filler for mobile proxies
            assert padding.startswith(":") and len(padding) > 2048
            first = await stream.__anext__()          # then only the token arrives
            await stream.aclose()                     # then the connection drops
            await asyncio.gather(*public_checkup._running)   # the analysis carries on
            return first
    token = _parse([asyncio.run(go())])[0][1]["token"]
    found = public_checkup.get_checkup(token, db)["data"]
    assert found["status"] == "completed" and found["teaser"]["primary_problem"]["title"] == "Slow follow-up"


def test_a_retry_of_the_same_tap_picks_up_the_running_check_up(db):
    """Mobile data: the page's stream went quiet, so it retries the same tap
    (same browser id and event id). The server hands back the check-up that
    tap started, instead of starting and paying for a second one."""
    async def go():
        body, request = _stream_request("v-retry")
        body.event_id = "evt-retry-1"
        with patch("decision_engine.agentic_analyzer.create_analyzer", return_value=FakeAnalyzer(db)), \
             patch("decision_engine.tool_discovery.discover_tools_for_analysis", new=AsyncMock()), \
             patch.object(public_checkup, "_task_session", return_value=db):
            # 1. The first tap: the stream drops right after the token.
            first = await public_checkup.run_guest_checkup(body, request, BackgroundTasks(), db)
            stream = first.body_iterator
            chunks = [await stream.__anext__(), await stream.__anext__()]
            await stream.aclose()
            await asyncio.gather(*public_checkup._running)
            # 2. The retry of the same tap.
            again = await public_checkup.run_guest_checkup(body, request, BackgroundTasks(), db)
            return chunks, [chunk async for chunk in again.body_iterator]
    first_chunks, retry_chunks = asyncio.run(go())
    token = _parse(first_chunks)[0][1]["token"]
    # 3. Same token, marked as resumed, and only one check-up recorded.
    assert _parse(retry_chunks) == [("started", {"token": token, "resumed": True})]
    assert db.query(GuestCheckup).filter_by(visitor_id="v-retry").count() == 1


def test_status_shows_running_and_failed_without_a_teaser(db):
    running = guest_checkup.start(db, "Grow my shop please", "v-status", "ip-s")
    assert public_checkup.get_checkup(running.token, db)["data"] | {"token": None} == {
        "token": None, "status": "running", "claimed": False, "teaser": None}
    guest_checkup.finish(db, running.id, error="LLM timeout")
    assert public_checkup.get_checkup(running.token, db)["data"]["status"] == "failed"
    with pytest.raises(HTTPException):
        public_checkup.get_checkup("not-a-real-token-123", db)


def test_the_early_result_can_be_emailed_while_running_and_after_a_restart(db, monkeypatch):
    """The ad page shows an early result before the full analysis is saved.
    "Email me my check-up" used to answer "can't be found" then (8 December
    2026). Now the early result is kept and can be emailed and reopened."""
    sent = []
    from emailing.email_service import email_service
    monkeypatch.setattr(email_service, "send_checkup_summary", lambda to, shown, link: sent.append(shown))
    early = {"primary_problem": {"title": "Slow follow-up"}, "action_plan_titles": ["Reply within an hour"]}
    # 1. Still running, with the early result already shown.
    row = guest_checkup.start(db, "Grow my shop please", "v-early", "ip-e")
    guest_checkup.save_teaser(db, row.id, early)
    assert public_checkup.get_checkup(row.token, db)["data"]["teaser"] == early
    tasks = BackgroundTasks()
    public_checkup.email_checkup(row.token, public_checkup.EmailRequest(email="a@example.com"), tasks, db)
    asyncio.run(tasks())
    assert sent == [early]
    # 2. The server restarted mid-run: it failed, but the visitor's result still sends.
    guest_checkup.finish(db, row.id, error="Never finished (the server restarted mid-run)")
    assert public_checkup.get_checkup(row.token, db)["data"] == {
        "token": row.token, "status": "failed", "claimed": False, "teaser": early}
    tasks = BackgroundTasks()
    public_checkup.email_checkup(row.token, public_checkup.EmailRequest(email="a@example.com"), tasks, db)
    asyncio.run(tasks())
    assert sent == [early, early]


def test_a_check_up_with_nothing_shown_still_cannot_be_emailed(db):
    row = guest_checkup.start(db, "Grow my shop please", "v-none", "ip-n")
    with pytest.raises(HTTPException) as caught:
        public_checkup.email_checkup(row.token, public_checkup.EmailRequest(email="a@example.com"), BackgroundTasks(), db)
    assert caught.value.status_code == 404


def test_shutdown_waits_for_running_check_ups(monkeypatch):
    """A deploy stops the old server: it now lets running check-ups finish
    (up to a limit) instead of cutting them off."""
    from api import main
    finished = []

    async def go():
        async def checkup():
            await asyncio.sleep(0.05)
            finished.append("done")
        task = asyncio.create_task(checkup())
        public_checkup._running.add(task)
        try:
            return await main._wait_for_running_checkups(limit=2)
        finally:
            public_checkup._running.discard(task)
    assert asyncio.run(go()) == 1 and finished == ["done"]


# ── Browser failures and Meta events ────────────────────────────────────────

def test_the_page_can_report_a_failure(db):
    public_checkup.report_failure(public_checkup.FailureReport(reason="Network dropped", visitor_id="v-page"), db)
    assert db.query(CheckupFailure).filter_by(source="browser", visitor_id="v-page").count() == 1


def _track(db, event, event_id):
    """POST /api/public/checkup/track; returns the background tasks it queued (Meta sends)."""
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("9.9.9.9", 1)})
    tasks = BackgroundTasks()
    public_checkup.track_event(public_checkup.TrackRequest(event=event, event_id=event_id), request, tasks, db)
    return tasks.tasks


def test_only_the_ad_pages_events_are_relayed_to_meta(db):
    assert len(_track(db, "ViewGate", "e-1")) == 1
    with pytest.raises(HTTPException) as refused:
        _track(db, "Purchase", "e-2")
    assert refused.value.status_code == 400


def test_page_opened_is_saved_but_never_sent_to_meta(db):
    """LandingOpen is for our admin funnel only (Meta gets PageView instead)."""
    from database.pg_models import AcquisitionEvent
    assert _track(db, "LandingOpen", "open-1") == []
    assert db.query(AcquisitionEvent).filter_by(event_id="open-1", event_name="LandingOpen").count() == 1


def test_the_same_result_view_reaches_meta_once(db):
    """ViewResult's id comes from the check-up token: a refresh sends the same
    id, which is saved once and sent to Meta once."""
    assert len(_track(db, "ViewResult", "ViewResult-tok-1")) == 1
    assert _track(db, "ViewResult", "ViewResult-tok-1") == []


def test_funnel_counts_opened_and_engaged_visitors(db):
    """A new ViewContent means the visitor engaged; LandingOpen means opened."""
    from api.routes.admin.users import get_acquisition_funnel
    from database.pg_models import AcquisitionEvent
    db.add_all([
        AcquisitionEvent(event_id="o-1", event_name="LandingOpen", visitor_id="v-a"),
        AcquisitionEvent(event_id="o-2", event_name="LandingOpen", visitor_id="v-b"),
        AcquisitionEvent(event_id="c-1", event_name="ViewContent", visitor_id="v-a"),
    ])
    db.flush()
    stages = run_handler(get_acquisition_funnel(days=1, current_user=None, db=db))["stages"]
    assert stages["landing_page_opened"] >= 2
    assert stages["landing_page_engaged"] >= 1


def test_meta_events_do_nothing_until_set_up(monkeypatch):
    from services import meta_capi
    monkeypatch.delenv("META_PIXEL_ID", raising=False)
    monkeypatch.delenv("META_CAPI_TOKEN", raising=False)
    assert meta_capi.send_event("ViewContent", "e-3") is False


def test_meta_event_hashes_the_email(monkeypatch):
    from services import meta_capi
    monkeypatch.setenv("META_PIXEL_ID", "123")
    monkeypatch.setenv("META_CAPI_TOKEN", "tok")
    posted = {}

    class Ok:
        status_code = 200

    def fake_post(url, params, json, timeout):
        posted.update(url=url, body=json)
        return Ok()

    monkeypatch.setattr(meta_capi.requests, "post", fake_post)
    assert meta_capi.send_event("CompleteRegistration", "e-4", email=" Ada@Example.com ") is True
    event = posted["body"]["data"][0]
    assert posted["url"].endswith("/123/events") and event["event_id"] == "e-4"
    assert event["user_data"]["em"] == [meta_capi._sha256("ada@example.com")]
    assert "Ada@Example.com" not in str(posted)


# ── A free account can open its claimed ad check-up ─────────────────────────

def _request_for(analysis_id):
    """A request whose address names this analysis (as /analyses/{analysis_id} does)."""
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    request.scope["path_params"] = {"analysis_id": str(analysis_id)}
    return request


def test_a_free_account_can_open_and_run_its_claimed_ad_check_up(db):
    from api.routes.dependencies import subscriber_or_ad_checkup_owner
    row, analysis = finished_checkup(db, visitor="v-free-open")
    user = make_user(db)                      # no subscription, no free trial
    user.subscription_status = "Free"
    user.created_at = datetime.now(UTC) - timedelta(days=400)
    db.commit()
    guest_checkup.claim(db, row.token, user)
    # 1. Their own claimed check-up: allowed (result page and Missions).
    assert subscriber_or_ad_checkup_owner(_request_for(analysis.id), user, db) is user


def test_the_exception_covers_only_that_check_up(db):
    from api.routes.dependencies import subscriber_or_ad_checkup_owner
    row, analysis = finished_checkup(db, visitor="v-free-other")
    owner, stranger = make_user(db), make_user(db)
    for user in (owner, stranger):
        user.subscription_status = "Free"
        user.created_at = datetime.now(UTC) - timedelta(days=400)
    db.commit()
    guest_checkup.claim(db, row.token, owner)
    # 1. Someone else asking for it: refused.
    with pytest.raises(HTTPException) as refused:
        subscriber_or_ad_checkup_owner(_request_for(analysis.id), stranger, db)
    assert refused.value.status_code == 403
    # 2. The owner on any other Decision Engine address (no analysis named): refused.
    plain = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    with pytest.raises(HTTPException):
        subscriber_or_ad_checkup_owner(plain, owner, db)


# ── Sign-ups on the check-up (ad) page ──────────────────────────────────────

def _page_funnel(db):
    """The admin funnel's check-up-page sign-ups for the last day."""
    from api.routes.admin.users import get_acquisition_funnel
    result = run_handler(get_acquisition_funnel(days=1, current_user=None, db=db))
    return result["stages"]["signed_up_on_checkup_page"], result["checkup_page_signups"]


def test_a_new_account_that_claims_a_checkup_counts_as_a_page_signup(db):
    """A direct visit (no ad tag) still counts, labelled 'other'; an ad
    visit counts as 'from_ad'. An old account logging in to claim does not."""
    before_stage, before = _page_funnel(db)
    # 1. An old account (made before the check-up) logs in and claims: not counted.
    old = make_user(db)
    row_old, _ = finished_checkup(db, visitor="v-page-old")
    row_old.created_at = datetime.now(UTC)
    old.created_at = datetime.now(UTC) - timedelta(days=3)
    db.commit()
    guest_checkup.claim(db, row_old.token, old)
    # 2. A direct visitor signs up after their check-up: counted as 'other'.
    row_direct, _ = finished_checkup(db, visitor="v-page-direct", created_at=datetime.now(UTC) - timedelta(minutes=5))
    direct = make_user(db)
    guest_checkup.claim(db, row_direct.token, direct)
    # 3. An ad visitor signs up after their check-up: counted as 'from_ad'.
    row_ad, _ = finished_checkup(db, visitor="v-page-ad", created_at=datetime.now(UTC) - timedelta(minutes=5),
                                 utm=("facebook", "dec-ad"))
    ad_user = make_user(db)
    guest_checkup.claim(db, row_ad.token, ad_user)
    db.refresh(ad_user)
    assert ad_user.acquisition_source == "facebook_ad"
    stage, split = _page_funnel(db)
    assert stage - before_stage == 2
    assert split["from_ad"] - before["from_ad"] == 1
    assert split["other"] - before["other"] == 1


def test_the_sign_up_tab_records_a_new_account_once_and_never_a_login(db):
    """POST /signed-up: a new account counts once; an old account never."""
    before_stage, before = _page_funnel(db)
    body = public_checkup.PageSignUpRequest(visitor_id="v-tab", campaign=None)
    # 1. A brand-new account: recorded, and a repeat is ignored.
    new = make_user(db)
    assert public_checkup.record_page_signup(body, current_user=new, db=db)["recorded"] is True
    assert public_checkup.record_page_signup(body, current_user=new, db=db)["recorded"] is False
    # 2. An account made days ago (a login): not recorded.
    old = make_user(db)
    old.created_at = datetime.now(UTC) - timedelta(days=3)
    db.commit()
    assert public_checkup.record_page_signup(body, current_user=old, db=db)["recorded"] is False
    stage, split = _page_funnel(db)
    assert stage - before_stage == 1
    assert split["other"] - before["other"] == 1


def test_teaser_carries_the_new_format_without_anything_hidden():
    """The new layout on lavoo.io/checkup (owner's request, 31 December
    2026): the problems in full, each stage's title and first Mission's name,
    and only counts for the rest. Nothing hidden is sent."""
    # 1. A new-format check-up (prompt v3.5) as the analyzer saves it.
    checkup = {
        "primary": {"title": "Nobody can find you", "body": "No listing anywhere"},
        "secondary": {"title": "Prices are unclear", "body": "No price list"},
        "stop": [{"title": "Stop flyers", "body": "Hidden stop reason"}, {"title": "Stop discounts", "body": "Why"}],
        "plans": [
            {"rank": 1, "title": "Get found", "why": "Hidden stage reason", "missions": [0, 1, 2]},
            {"rank": 2, "title": "Win the first sale", "why": "Hidden", "missions": [3, 4]},
            {"rank": 3, "title": "Bring them back", "why": "Hidden", "missions": [5, 6]},
        ],
        "missions": [{"n": i + 1, "short": f"Mission name {i + 1}", "title": f"Hidden mission line {i + 1}",
                      "bites": [{"t": "Hidden bite", "how": "Hidden how"}], "tools": [{"name": "HiddenTool"}]}
                     for i in range(7)],
        "vooInsight": "Hidden insight",
    }
    teaser = guest_checkup.teaser_from_data({"primary_bottleneck": {"title": "Nobody can find you"}, "checkup": checkup})
    c = teaser["checkup"]
    # 2. The problems in full, and counts for the rest.
    assert c["primary"] == {"title": "Nobody can find you", "body": "No listing anywhere"}
    assert c["secondary"] == {"title": "Prices are unclear", "body": "No price list"}
    assert (c["stop_count"], c["mission_count"]) == (2, 7)
    # 3. Each stage: its title, its Mission count, its first Mission's name and number.
    assert [(s["title"], s["missions"], s["first_mission"], s["first_number"]) for s in c["stages"]] == [
        ("Get found", 3, "Mission name 1", 1), ("Win the first sale", 2, "Mission name 4", 4),
        ("Bring them back", 2, "Mission name 6", 6)]
    # 4. Nothing hidden: other Missions, steps, tools, reasons, things to stop, the insight.
    sent = json.dumps(teaser)
    for hidden in ("Hidden", "Mission name 2", "Stop flyers"):
        assert hidden not in sent
    # 5. No usable new-format check-up: None (the page builds the layout from the older fields).
    assert guest_checkup.teaser_from_data({"checkup": {"primary": {"title": "x"}}})["checkup"] is None
