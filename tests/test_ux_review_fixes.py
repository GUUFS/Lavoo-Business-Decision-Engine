"""
The fixes from the UX review of 5 December 2026 and the speed work after it.

  - A crash answers with a real message the website can read (it used to
    reach the browser as "Failed to fetch" on sign-up).
  - The business link: checked, read safely, added as notes, and named in
    the "Based on: ..." line (or named as not opened).
  - "Email me my check-up": sends the teaser, at most 3 times per check-up.
  - Stage 3 writes the plans at the same time (one outline call, then one
    call per plan) and keeps them in rank order.
  - The Build Room feed's insight and reflection cards come on the first page
    only (every page used to repeat all of them).
  - Handlers that only use the database run as plain `def` (worker threads),
    so one slow query no longer holds up every other request.
"""
import asyncio
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.testclient import TestClient

from decision_engine import business_link
from tests.test_guest_checkup import finished_checkup


# ── 1. A crash answers with a readable message, with CORS headers ─────────────

def test_a_crash_answers_500_with_cors_headers():
    from fastapi.middleware.cors import CORSMiddleware

    from api.main import _CrashAnswerMiddleware

    # 1. A small app set up like the real one: the crash catcher inside CORS.
    app = FastAPI()

    @app.post("/boom")
    def boom():
        raise RuntimeError("database went away")

    app.add_middleware(_CrashAnswerMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=["https://lavoo.io"], allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"])
    # 2. The browser gets a 500 it is allowed to read, with words to show.
    answer = TestClient(app, raise_server_exceptions=False).post("/boom", headers={"Origin": "https://lavoo.io"})
    assert answer.status_code == 500
    assert answer.headers.get("access-control-allow-origin") == "https://lavoo.io"
    assert answer.json() == {"detail": "Something went wrong on our side. Please try again."}


# ── 2. The business link ───────────────────────────────────────────────────

def test_a_link_is_cleaned_or_refused():
    assert business_link.clean_link("") is None
    assert business_link.clean_link("  mybakery.com ") == "https://mybakery.com"
    assert business_link.clean_link("https://instagram.com/cakesbyade") == "https://instagram.com/cakesbyade"
    for bad in ("LinkedIn", "my shop", "http://nodot"):
        with pytest.raises(ValueError):
            business_link.clean_link(bad)
    assert business_link.site_name("https://www.instagram.com/cakesbyade/reels") == "instagram.com/cakesbyade"


def test_a_page_that_was_read_is_used_and_named():
    page = {"url": "https://mybakery.com", "title": "Ade's Bakery", "text": "Fresh bread every morning. " * 20}
    with patch.object(business_link, "fetch_page", new=AsyncMock(return_value=page)):
        found = asyncio.run(business_link.read_link("https://mybakery.com"))
    # 1. Read: its text goes in the notes, marked as the business's own words.
    assert found["read"] is True
    notes = business_link.link_notes(found)
    assert "From the business's own page, mybakery.com" in notes and "Fresh bread" in notes
    # 2. The line on the result names it, and the files.
    assert business_link.based_on_line(found, 2) == "Based on: what you told us, your page (mybakery.com) and your 2 files."
    assert business_link.based_on_line(None) == "Based on: what you told us."


def test_a_page_that_could_not_be_read_is_never_guessed():
    # 1. A login wall: almost no text.
    login_wall = {"url": "https://linkedin.com/in/ade", "title": "Sign in", "text": "Sign in to continue"}
    with patch.object(business_link, "fetch_page", new=AsyncMock(return_value=login_wall)):
        found = asyncio.run(business_link.read_link("https://linkedin.com/in/ade"))
    assert found["read"] is False
    # 2. The notes tell the model not to guess; the line says it wasn't used.
    assert "do not guess" in business_link.link_notes(found)
    assert business_link.based_on_line(found) == "Based on: what you told us. We couldn't open linkedin.com/in, so it isn't included."
    # 3. A failed request is the same (no error reaches the check-up).
    with patch.object(business_link, "fetch_page", new=AsyncMock(side_effect=ValueError("not public"))):
        assert asyncio.run(business_link.read_link("https://10.0.0.1"))["read"] is False


def test_a_check_up_needs_the_persons_own_words_even_with_files(db):
    """No check-up runs until the business prompt is typed (owner's decision, 7 December 2026)."""
    from api.routes.decision_engine import analyzer as analyzer_route
    from tests.test_checkup_limits import make_subscriber
    from tests.test_checkup_uploads import multipart_request

    user = make_subscriber(db, "pro")
    with pytest.raises(HTTPException) as refused:
        asyncio.run(analyzer_route.analyze_business_goal_stream(
            multipart_request("", [("shot.png", b"x")]), BackgroundTasks(), user, db))
    assert refused.value.status_code == 400
    assert "Tell us about your business first" in refused.value.detail


# ── 3. "Email me my check-up" ───────────────────────────────────────────────

def test_a_check_up_can_be_emailed_three_times(db):
    from api.routes import public_checkup

    row, _analysis = finished_checkup(db, visitor="v-email")
    sent = []
    with patch("emailing.email_service.email_service.send_checkup_summary",
               side_effect=lambda to, teaser, link: sent.append((to, teaser, link))):
        # 1. Three sends work; each goes after the answer, with a link back.
        for _ in range(3):
            tasks = BackgroundTasks()
            answer = public_checkup.email_checkup(row.token, public_checkup.EmailRequest(email="ade@example.com"), tasks, db)
            assert answer["success"] is True
            asyncio.run(tasks())
        # 2. A fourth is refused.
        with pytest.raises(HTTPException) as refused:
            public_checkup.email_checkup(row.token, public_checkup.EmailRequest(email="ade@example.com"), BackgroundTasks(), db)
    assert refused.value.status_code == 429
    assert len(sent) == 3 and sent[0][0] == "ade@example.com"
    assert sent[0][2].endswith(f"/checkup?resume={row.token}")
    assert sent[0][1]["action_plan_previews"][0]["first_step"] == "Film the ovens at 6am"
    db.refresh(row)
    assert (row.contact_email, row.emailed_count) == ("ade@example.com", 3)


def test_the_email_escapes_what_the_analysis_wrote():
    from emailing.email_service import email_service

    teaser = {"primary_problem": {"title": "<script>x</script>", "description": "d", "consequence": "c"},
              "secondary_problems": [], "action_plan_previews": [{"title": "Plan", "first_step": "Step & go"}]}
    with patch.object(email_service, "_send_email") as send:
        email_service.send_checkup_summary("ade@example.com", teaser, "https://lavoo.io/checkup?resume=t")
    html = send.call_args.args[3]
    assert "<script>" not in html and "&lt;script&gt;" in html and "Step &amp; go" in html


# ── 4. Stage 3: the plans written at the same time ────────────────────────────

def _answer(payload):
    """A fake model answer holding this JSON."""
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def test_stage3_writes_each_plan_at_the_same_time(monkeypatch):
    from decision_engine.agentic_analyzer import AgenticAnalyzer

    monkeypatch.setenv("XAI_API_KEY", "test-key")
    analyzer = AgenticAnalyzer(None)
    running, most_at_once, prompts = 0, 0, []

    async def fake_llm(**kwargs):
        """The outline first; then each plan, slowly, counting how many run at once."""
        nonlocal running, most_at_once
        prompt = kwargs["messages"][0]["content"]
        prompts.append(prompt)
        if "Only the ranked outline now" in prompt:
            return _answer({"action_plans": [{"id": 1, "title": "Write one offer", "focus": "f", "effort_level": "Low"},
                                             {"id": 2, "title": "Call ten past clients", "focus": "f", "effort_level": "Medium"}],
                            "exclusions_note": "Ads: too early."})
        running += 1
        most_at_once = max(most_at_once, running)
        await asyncio.sleep(0.2)
        running -= 1
        title = "Write one offer" if "WRITE PLAN #1" in prompt else "Call ten past clients"
        return _answer({"what_to_do": [f"First step of {title}"], "why_it_matters": ["You will see it."]})

    monkeypatch.setattr(analyzer, "_llm", fake_llm)
    primary = {"primary_bottleneck": {"title": "No repeatable offer"}}
    secondary = {"secondary_constraints": [{"title": "No follow-up"}]}
    result = asyncio.run(analyzer._stage3_action_plans("I sell cakes in Lagos", primary, secondary, assign_tools=False))
    # 1. Both plans were written at the same time, in rank order, with their steps.
    assert most_at_once == 2
    assert [(p["id"], p["title"], p["what_to_do"][0]) for p in result["action_plans"]] == [
        (1, "Write one offer", "First step of Write one offer"),
        (2, "Call ten past clients", "First step of Call ten past clients")]
    assert result["exclusions_note"] == "Ads: too early."
    # 2. Every prompt carries the truth rules; each plan's prompt names the other plan.
    assert all("TRUTH RULES" in p for p in prompts)
    assert "- Call ten past clients" in next(p for p in prompts if "WRITE PLAN #1" in p)


def test_the_decision_engine_page_gets_the_plans_before_the_result(db):
    """The problem and each plan's first step are sent as soon as the plans are
    written, before the tools and roadmap (the full result) are ready."""
    from api.routes.decision_engine.analyzer import analyze_business_goal_stream, plan_preview
    from tests.test_checkup_limits import json_request, make_subscriber

    class PreviewFirst:
        """Sends the early preview, then the full result."""
        async def analyze(self, **kwargs):
            await kwargs["preview_callback"]({
                "primary_bottleneck": {"title": "No repeat buyers"},
                "action_plans": [{"title": "Win back old buyers", "what_to_do": ["Text last month's buyers", "Hidden"]},
                                 {"title": "Add a loyalty card", "what_to_do": [{"step": "Print 50 cards"}]}]})
            return {"data": {"analysis_id": 4343, "recommended_tool_stacks": []}}

    async def go():
        with patch("decision_engine.agentic_analyzer.create_analyzer", return_value=PreviewFirst()), \
             patch("decision_engine.founder_context.build_founder_context", return_value=""), \
             patch("decision_engine.tool_discovery.discover_tools_for_analysis", new=AsyncMock()):
            response = await analyze_business_goal_stream(
                json_request("How do I get my cake buyers to come back?"), BackgroundTasks(),
                make_subscriber(db, "pro"), db)
            return [chunk async for chunk in response.body_iterator]

    events = [(c.split("\n")[0].removeprefix("event: "), json.loads(c.split("\n")[1].removeprefix("data: ")))
              for c in asyncio.run(go()) if c.startswith("event:")]
    names = [name for name, _ in events]
    # 1. The preview comes before the result.
    assert names.index("preview") < names.index("result")
    # 2. It holds the problem and each plan's first step only (text or {"step": ...}).
    assert dict(events)["preview"] == {"problem": "No repeat buyers", "plans": [
        {"title": "Win back old buyers", "first_step": "Text last month's buyers"},
        {"title": "Add a loyalty card", "first_step": "Print 50 cards"}]}
    assert plan_preview({}) == {"problem": "", "plans": []}


# ── 5. The Build Room feed ────────────────────────────────────────────────────

def test_later_feed_pages_do_not_repeat_the_cards(db):
    from starlette.requests import Request

    from api.routes.community import community
    from tests.test_seo_tickets_2 import make_post, make_user

    # 1. Ten posts, and one insight card and one reflection card on offer.
    author = make_user(db)
    for _ in range(10):
        make_post(db, author)
    cards = {"insight": {"id": "insight_1", "type": "founder_insight"},
             "reflection": {"id": "mr_1", "type": "mission_reflection", "mission_task": "t", "created_at": "2026-12-01"}}
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("9.9.9.9", 1)})

    def card_ids(offset):
        """The card ids on the feed page at this offset (no cache)."""
        with patch.object(community, "_get_geo_weighted_insights", return_value=[cards["insight"]]), \
             patch.object(community, "_get_cached_mission_reflections", return_value=[cards["reflection"]]), \
             patch.object(community, "get_cached", new=AsyncMock(return_value=None)), \
             patch.object(community, "set_cached", new=AsyncMock()):
            # Named arguments: get_discussions has gained parameters (topic, q, saved_only) since.
            items = asyncio.run(community.get_discussions(
                request, country=None, channel_id=None, topic=None, limit=5, offset=offset,
                current_user=None, db=db, q=None, saved_only=False))["data"]
        return {i["id"] for i in items if isinstance(i.get("id"), str)}

    # 2. The first page has both cards; the next page repeats neither.
    assert card_ids(0) == {"insight_1", "mr_1"}
    assert card_ids(5) == set()


# ── 6. Database-only handlers run on worker threads ──────────────────────────

def test_database_only_handlers_are_plain_functions():
    from api.routes.community import community
    from api.routes.signals import signals
    from api.routes.support import reviews

    # A few of the 218 switched; the nightly job's handler stays async (it is awaited).
    for handler in (signals.get_signal, signals.list_signals, reviews.get_displayed_reviews):
        assert not inspect.iscoroutinefunction(handler), handler.__name__
    assert inspect.iscoroutinefunction(community.cron_process_pending_reflections)
