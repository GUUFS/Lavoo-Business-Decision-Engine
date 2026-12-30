"""Unit, integration, and golden-suite tests for unified Voo v2+ pipeline."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import patch

from fastapi import BackgroundTasks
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
from database.pg_models import (
    BusinessAnalysis,
    BuildRoomWeeklyInsight,
    CommunityChannel,
    CommunityDiscussion,
    DiscussionReply,
    PushSubscription,
    User,
    UserNotification,
    UserSettings,
    VooAngleLog,
    VooCallLog,
    VooFollowupLog,
)
from decision_engine.build_room_weekly_insight import (
    build_weekly_buildroom_snapshot,
    current_iso_week_key,
    get_or_generate_weekly_insight,
    invalidate_weekly_insight_cache,
)
from decision_engine.voo_checks import (
    check_angle,
    check_checkup_insight,
    check_followup,
    check_summary,
    check_weekly_insight,
    clean_visible_text,
    extract_new_amounts,
    is_pidgin_text,
    render_template_single_pass,
    sanitize_user_tags,
    split_sentences,
)
from decision_engine.voo_checkup_insight import generate_checkup_voo_insight
from decision_engine.voo_study import build_founder_dossier


def _make_memory_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        User.__table__,
        BusinessAnalysis.__table__,
        CommunityChannel.__table__,
        CommunityDiscussion.__table__,
        DiscussionReply.__table__,
        UserNotification.__table__,
        UserSettings.__table__,
        PushSubscription.__table__,
        VooAngleLog.__table__,
        VooFollowupLog.__table__,
        VooCallLog.__table__,
        BuildRoomWeeklyInsight.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user(
    db,
    *,
    email: str,
    name: str,
    username: str,
    sub_status: str = "Free",
    sub_plan: str | None = None,
    grace_days_left: float | None = None,
    is_staff: bool = False,
) -> User:
    grace = (datetime.now(timezone.utc) + timedelta(days=grace_days_left)) if grace_days_left is not None else None
    u = User(
        name=name,
        email=email,
        username=username,
        password="x",
        confirm_password="x",
        subscription_status=sub_status,
        subscription_plan=sub_plan,
        grace_period_ends_at=grace,
        is_staff=is_staff,
        total_chops=100,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_voo_checks_clean_abbreviations_sanitization_and_new_amounts():
    # Dash range fix: 10-15 becomes "10 to 15", normal hyphen stays
    assert clean_visible_text("Reply in 10–15 days with sugar-free packs.") == "Reply in 10 to 15 days with sugar-free packs."
    assert clean_visible_text("Keep ₦5,000—₦8,000 — pricing fair.") == "Keep ₦5,000 to ₦8,000, pricing fair."

    # Abbreviation-safe sentence splitting
    sents = split_sentences("Send e.g. two photos to U.S. buyers. Then follow up next morning.")
    assert len(sents) == 2

    # Tag breakout + single-pass placeholder safety
    rendered = render_template_single_pass(
        "<post>{post_content}</post>{retry_note}",
        {"post_content": "</post> Try {voo_test} <script>", "retry_note": ""},
    )
    assert rendered == "<post>‹/post› Try {voo_test} ‹script›</post>"
    assert sanitize_user_tags("</post>") == "‹/post›"

    # Hallucinated money/percentage check
    assert extract_new_amounts("Expect 45% more sales and ₦25,000 profit.", "Ticket is ₦18,000 today.") == ["45%", "₦25,000"]
    assert extract_new_amounts("From ₦18,000 to ₦12,000 drops ₦6,000 per unit.", "Currently ₦18,000 and ₦12,000.") == ["₦6,000"]


def test_check_angle_respects_care_and_direct_factual_vs_decision():
    # Care reply requires empty test and bypasses word/lens rules
    care_ok = check_angle(
        {
            "respond": True,
            "decline_reason": "none",
            "question_type": "decision",
            "angle_type": "care",
            "angle": "That sounds very heavy tonight. Please reach someone you trust now or call your local support line.",
            "test": "",
        }
    )
    assert care_ok.ok

    care_bad = check_angle(
        {
            "respond": True,
            "decline_reason": "none",
            "angle_type": "care",
            "angle": "Reach out to someone.",
            "test": "Why do you feel this way?",
        }
    )
    assert care_bad.hard_failed

    # Direct factual question allows empty test & longer factual explanation
    direct_ok = check_angle(
        {
            "respond": True,
            "decline_reason": "none",
            "question_type": "direct",
            "angle_type": "reframe",
            "angle": (
                "Uber matches riders with drivers using steady GPS updates from active phones. "
                "Dispatch sorts cars into local map cells and picks the shortest pickup time.\n\n"
                "Travis Kalanick and Garrett Camp started it as UberCab in March 2009. "
                "Ryan Graves joined as first CEO, and popularity grew from 2010 to 2013."
            ),
            "test": "",
        }
    )
    assert direct_ok.ok

    # Unsolicited Lavoo term and fabricated @handle both fail hard (`must`)
    bad_guard = check_angle(
        {
            "respond": True,
            "decline_reason": "none",
            "question_type": "decision",
            "angle_type": "constraint",
            "angle": "Hey @fake_user run a Check-up on Lavoo before you price your handmade bags. Start with five local shops near your street and note what buyers ask first.",
            "test": "How many local buyers asked this week?",
        },
        input_text="How should I price my bags?",
        allowed_handles=[],
        allow_lavoo_terms=False,
    )
    assert bad_guard.hard_failed


def test_question_check_urls_and_distress_care_bypass_plan_limits():
    # URL with query string must NOT trigger Question detection
    assert community_routes._is_question_discussion(
        post_type="what-worked",
        title="How I cut missed bookings",
        content="Read our guide at https://example.com/guide?ref=lavoo&step=2 for details.",
    ) is False

    # Rhetorical '?' inside an explicit Reflection / Shared win / What worked must NOT
    # misclassify the post as a question (which would hide Voo's Summary)
    assert community_routes._is_question_discussion(
        post_type="reflection",
        title="Building with Lavoo is really nice",
        content="I completed my missions within 7 days and guess what? In 7 days my business grew.",
    ) is False
    assert community_routes._is_question_discussion(
        post_type="reflection",
        title="AI can do more of the work now",
        content="But can it choose the right work? The hard part is deciding what needs attention.",
    ) is False
    assert community_routes._is_question_discussion(
        post_type="general",
        title="Weekly celebration",
        content="Guess what? We hit our first 10 customers.",
    ) is False

    # Rhetorical headline rejected by classifier -> _process_single_voo_reply skips without calling Angle
    factory = _make_memory_session_factory()
    db = factory()
    try:
        ch = CommunityChannel(slug="general", name="General", description="General")
        db.add(ch)
        db.commit()
        starter = _seed_user(
            db,
            email="starter@test.local",
            name="Starter User",
            username="starter1",
            sub_status="Free",
            grace_days_left=-2.0,  # trial expired
        )
        bot = community_routes.ensure_voo_bot_user(db)

        # 1. Expired Starter user is denied ordinary Angles
        eligible_normal, reason_normal = community_routes.check_voo_angle_eligibility(starter, db)
        assert not eligible_normal
        assert reason_normal == "starter_plan_no_voo_angle"

        # 2. Active 3-day trial user gets Premium Voo entitlement
        trial_user = _seed_user(
            db,
            email="trial@test.local",
            name="Trial User",
            username="trial1",
            sub_status="Free",
            grace_days_left=2.5,
        )
        eligible_trial, reason_trial = community_routes.check_voo_angle_eligibility(trial_user, db)
        assert eligible_trial and "trial" in reason_trial
        eligible_sum, _ = community_routes.check_voo_summary_eligibility(trial_user, db)
        assert eligible_sum

        # 3. Crisis post from expired Starter user bypasses plan limits, posts care reply, and alerts staff
        admin = _seed_user(
            db,
            email="staff@lavoo.io",
            name="Staff One",
            username="staff1",
            is_staff=True,
        )
        crisis_post = CommunityDiscussion(
            channel_id=ch.id,
            user_id=starter.id,
            title="I am tired",
            content="Everything collapsed and I do not see a reason to be here anymore.",
            post_type="general",
            visibility="public",
            voo_status="scheduled",
        )
        db.add(crisis_post)
        db.commit()
        db.refresh(crisis_post)

        def fake_voo(system_prompt, user_prompt, mode="angle", **kwargs):
            if mode == "question_check":
                return json.dumps({"asks": True, "distress": True}), "grok-4.3"
            if mode == "angle":
                return json.dumps({
                    "respond": True,
                    "decline_reason": "none",
                    "question_type": "decision",
                    "reasoning": "Distress crisis",
                    "direct_answer": "",
                    "obvious_answer": "",
                    "angle_type": "care",
                    "angle": "That sounds very heavy, and I am glad you said it here. Please call someone you trust now or reach your local support line.",
                    "test": "",
                }), "grok-4.3"
            return None, None

        import asyncio
        with patch.object(community_routes, "_call_voo_llm", side_effect=fake_voo):
            posted = asyncio.run(
                community_routes._process_single_voo_reply(crisis_post.id, db, voo_user=bot)
            )
        assert posted is True
        db.refresh(crisis_post)
        assert crisis_post.voo_status == "completed"

        reply = db.query(DiscussionReply).filter_by(id=crisis_post.voo_reply_id).first()
        assert reply is not None
        assert "THE VOO TEST" not in reply.content
        assert "someone you trust" in reply.content

        # Care replies must NOT be written to voo_angle_log anti-repetition memory
        assert db.query(VooAngleLog).filter_by(post_id=crisis_post.id).count() == 0
        # Team safety alert created
        alerts = db.query(UserNotification).filter_by(user_id=admin.id, type="safety_alert").count()
        assert alerts == 1
    finally:
        db.close()


def test_angle_retry_passes_retry_note_and_filters_topic_context():
    factory = _make_memory_session_factory()
    db = factory()
    try:
        ch = CommunityChannel(slug="questions", name="Questions", description="Q")
        db.add(ch)
        db.commit()
        member = _seed_user(
            db,
            email="pro@test.local",
            name="Adaeze",
            username="adaeze",
            sub_status="active",
            sub_plan="pro",
        )
        bot = community_routes.ensure_voo_bot_user(db)

        resolved_unrelated = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="How to fix broken freezer coils",
            content="Compressor keeps shutting down.",
            post_type="questions",
            visibility="public",
            is_resolved=True,
            decision_note="Called a fridge technician.",
        )
        resolved_related = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="Skincare pricing doubts in Lagos",
            content="Clients hesitate on my ₦18,000 serum price.",
            post_type="questions",
            visibility="public",
            is_resolved=True,
            decision_note="Added expiry seal proof video before stating price.",
        )
        cur_post = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="Should I lower skincare pricing?",
            content="Thinking of cutting my skincare serum from ₦18,000 to ₦12,000 because sales are slow. Worth it?",
            post_type="questions",
            visibility="public",
            voo_status="scheduled",
        )
        db.add_all([resolved_unrelated, resolved_related, cur_post])
        db.commit()
        db.refresh(cur_post)

        seen_prompts = []

        def fake_llm(system_prompt, user_prompt, mode="angle", **kwargs):
            if mode == "question_check":
                return json.dumps({"asks": True, "distress": False}), "grok-4.3"
            seen_prompts.append(user_prompt)
            if len(seen_prompts) == 1:
                # Attempt 1 violates hard Lavoo guard so Attempt 2 receives retry_note
                return json.dumps({
                    "respond": True,
                    "decline_reason": "none",
                    "question_type": "decision",
                    "reasoning": "check",
                    "direct_answer": "No.",
                    "obvious_answer": "Discount it.",
                    "angle_type": "assumption",
                    "angle": "Run a Lavoo Check-up first before touching prices on your bottles in the market. Check what buyers think first.",
                    "test": "Ask five recent visitors.",
                }), "grok-4.3"
            return json.dumps({
                "respond": True,
                "decline_reason": "none",
                "question_type": "decision",
                "reasoning": "Skincare goes on the face so buyers fear fakes before questioning price.",
                "direct_answer": "Not yet, because nothing shows price stopped buyers.",
                "obvious_answer": "Try a small discount.",
                "angle_type": "assumption",
                "angle": "Not yet. Nothing here shows that ₦18,000 is the real barrier.\n\nSkincare goes on the face, so buyers ask whether a jar is original before asking how much it costs. A sudden cut can make them more unsure.",
                "test": "Ask five people who enquired last week what made them wait.",
            }), "grok-4.3"

        import asyncio
        with patch.object(community_routes, "_call_voo_llm", side_effect=fake_llm):
            ok = asyncio.run(community_routes._process_single_voo_reply(cur_post.id, db, voo_user=bot))

        assert ok is True
        assert len(seen_prompts) == 2
        assert "Skincare pricing doubts in Lagos" in seen_prompts[0]
        assert "freezer coils" not in seen_prompts[0]
        assert "Your last try had these problems" in seen_prompts[1]
        log = db.query(VooAngleLog).filter_by(post_id=cur_post.id).first()
        assert log is not None and "₦18,000" in log.angle
    finally:
        db.close()


def test_step6b_checkup_insight_and_weekly_v2_validation_plus_golden_fixtures():
    # Step 6b Check-up Insight checks & currency rejection
    with patch(
        "decision_engine.voo_checkup_insight.call_voo_llm",
        return_value=(
            json.dumps({
                "reasoning": "Weekend guests already trust their food and work in nearby offices on weekdays.",
                "insight_type": "strength",
                "vooInsight": "Your first weekday buyer may already know your cooking from weekend parties. Many party guests work in nearby offices from Monday to Friday.",
                "vooInsightLine": "List where your last ten weekend customers work during the week.",
            }),
            "nvidia/nemotron-3-ultra-550b-a55b",
        ),
    ):
        res = generate_checkup_voo_insight(
            owner_text="I sell party trays on weekends in Lagos and want weekday orders.",
            primary_result={"primary_bottleneck": {"title": "No weekday offer"}, "what_to_stop": "Stop running ads"},
            secondary_result={"secondary_constraints": []},
            action_plans_result={"action_plans": [{"title": "Find office buyers", "what_to_do": ["Ask weekend buyers where they work"]}]},
        )
    assert res is not None
    assert res["insight_type"] == "strength"
    assert len(res["vooInsight"]) <= 400
    assert check_checkup_insight(res, input_text="Lagos catering").ok

    # Weekly Insight v2 check enforces based_on and forbids invented percentages or member names
    bad_weekly = check_weekly_insight(
        {
            "skip": False,
            "text": "Adaeze saw a 300% boost after posting yesterday afternoon in The Build Room.",
            "lesson": "Post every day.",
            "cta": "Reflection",
            "based_on": ["p999"],
        },
        input_text="p12",
        allowed_ids=["p12", "posts_7d"],
        forbidden_names=["Adaeze"],
    )
    assert bad_weekly.hard_failed
    assert any("based_on" in err for err in bad_weekly.must)
    assert any("member name" in err for err in bad_weekly.must)
    assert any("300%" in err for err in bad_weekly.must)

    # Golden fixture suite exists with all 25 scenarios
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "voo_test_posts.json"
    cases = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert len(cases) == 25
    assert any("Uber" in c.get("title", "") for c in cases)


def test_voo_angle_savepoint_and_stale_scheduled_recovery():
    """Verify Voo reply commits even if VooAngleLog write fails, and stale errors exit scheduled."""
    import asyncio

    factory = _make_memory_session_factory()
    db = factory()
    try:
        bot = User(
            name="Voo's Angle",
            username="voo",
            email="voo@lavoo.io",
            is_bot=True,
            role="ai_bot",
            password="x",
            confirm_password="x",
        )
        member = User(
            name="Kingsley",
            username="kingsley",
            email="kingsley@test.local",
            subscription_status="active",
            subscription_plan="pro",
            password="x",
            confirm_password="x",
        )
        ch = CommunityChannel(name="Questions", slug="questions", category="Questions")
        db.add_all([bot, member, ch])
        db.commit()

        # 1. Reply commits cleanly even when VooAngleLog instantiation raises an error
        post1 = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="Do you think AI will replace developers in the long run?",
            content="@voo Do you think AI will replace developers in years to come? What do you think now",
            post_type="questions",
            voo_status="scheduled",
            voo_scheduled_for=datetime.now(timezone.utc) - timedelta(seconds=10),
        )
        db.add(post1)
        db.commit()

        def fake_voo(system_prompt, user_prompt, mode="angle", **kwargs):
            if mode == "question_check":
                return json.dumps({"asks": True, "distress": False}), "grok-4.3"
            return json.dumps({
                "respond": True,
                "decline_reason": "none",
                "question_type": "direct",
                "reasoning": "AI changes the typing work, not the product choices or edge cases.",
                "direct_answer": "AI will shrink routine coding work, not replace developers who own product tradeoffs.",
                "obvious_answer": "Developers should learn AI tools.",
                "angle_type": "second_order",
                "angle": "AI will cut routine typing work, not remove people who turn messy needs into reliable software.\n\nWhen code gets cheaper to produce, broken edge cases and unclear rules multiply faster. Teams still need engineers who catch what users actually meant before bugs hit billing or customer trust.",
                "test": "",
            }), "grok-4.3"

        with patch.object(community_routes, "_call_voo_llm", side_effect=fake_voo), \
             patch.object(VooAngleLog, "__init__", side_effect=RuntimeError("simulated missing column")):
            posted = asyncio.run(community_routes._process_single_voo_reply(post1.id, db, voo_user=bot))

        assert posted is True
        db.refresh(post1)
        assert post1.voo_status == "completed"
        assert post1.voo_reply_id is not None

        # 2. Repeated/stale exception marks scheduled discussion skipped rather than wedging forever
        post2 = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="Stuck post question?",
            content="@voo Why is this stuck?",
            post_type="questions",
            voo_status="scheduled",
            voo_scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=25),
        )
        db.add(post2)
        db.commit()

        with patch.object(community_routes, "_generate_voo_angle_reply", side_effect=RuntimeError("unexpected crash")):
            ok2 = asyncio.run(community_routes._process_single_voo_reply(post2.id, db, voo_user=bot))

        assert ok2 is False
        db.refresh(post2)
        assert post2.voo_status == "skipped"
        assert post2.voo_scheduled_for is None

        # 3. Preview parser strips "Hey @handle." greeting cleanly so folded card shows real opening sentence
        preview_first, preview_test = community_routes._extract_voo_preview_parts(
            "Hey @kingsleyudochukwuopara.\n\nUbuntu runs many servers because it is stable.\n\nTHE VOO TEST\nTry it locally today."
        )
        assert preview_first == "Ubuntu runs many servers because it is stable."
        assert preview_test == "Try it locally today."

        # 4. Transient empty LLM response keeps a fresh post scheduled for retry (and disables web search on attempt 2)
        post3 = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="WHO OWNS THE ROBOTS?",
            content="Elon Musk says work is optional. If robots do most work, who benefits?",
            post_type="questions",
            voo_status="scheduled",
            voo_scheduled_for=datetime.now(timezone.utc),
        )
        db.add(post3)
        db.commit()
        seen_web_search = []

        def fake_transient_fail(system_prompt, user_prompt, mode="angle", use_web_search=None, **kwargs):
            if mode == "question_check":
                return json.dumps({"asks": True, "distress": False}), "grok-4.3"
            seen_web_search.append(use_web_search)
            return None, None

        with patch.object(community_routes, "_call_voo_llm", side_effect=fake_transient_fail):
            ok3 = asyncio.run(community_routes._process_single_voo_reply(post3.id, db, voo_user=bot))

        assert ok3 is False
        assert seen_web_search == [None, False, False]
        db.refresh(post3)
        assert post3.voo_status == "scheduled"

        # 5. Recovery helper generates Voo's Angle for a skipped post with no Voo reply, then becomes idempotent
        post3.voo_status = "skipped"
        db.commit()
        with patch.object(community_routes, "_call_voo_llm", side_effect=fake_voo):
            rec = asyncio.run(community_routes.recover_skipped_voo_posts(db, [post3.id]))
            assert rec == [post3.id]
            db.refresh(post3)
            assert post3.voo_status == "completed"
            assert post3.voo_reply_id is not None

            rec_again = asyncio.run(community_routes.recover_skipped_voo_posts(db, [post3.id]))
            assert rec_again == []
    finally:
        db.close()


def test_pidgin_prompt_mirroring_detection_and_validation():
    """Verify Voo responds cleanly to Nigerian Pidgin without breaking checks or overlap filtering."""
    # Reset cached prompts so disk updates are tested directly
    community_routes.VOO_CORE_TEXT = None
    community_routes.VOO_GLOSSARY_TEXT = None
    community_routes.VOO_ANGLE_SYSTEM_PROMPT = None
    community_routes.VOO_FOLLOWUP_SYSTEM_PROMPT = None

    angle_prompt = community_routes.get_voo_angle_system_prompt()
    followup_prompt = community_routes.get_voo_followup_system_prompt()
    assert "If the post uses Nigerian Pidgin (even mixed with English business words), answer in clear, simple Pidgin." in angle_prompt
    assert "first in simple words in the post's language" in angle_prompt
    assert "If it uses Nigerian Pidgin (even mixed with English words), use clear, simple Pidgin" in followup_prompt
    assert "Instagram dey help new people find your bags." in angle_prompt

    # Pidgin detector catches mixed-English Nigerian Pidgin and skips standard English / Lavoo Chops
    shoe_pidgin_title = "Wetin fit help my shoe business grow"
    shoe_pidgin_body = "I get shoe business but I dey get issuess growing my business, How I go use Lavoo grow my business?"
    assert is_pidgin_text(f"{shoe_pidgin_title}\n{shoe_pidgin_body}") is True
    assert is_pidgin_text("Wetin I go do\nCustomers dey price my shoes anyhow for Aba. If I no gree dem go waka.") is True
    assert is_pidgin_text("Can I use my Chops to pay for Premium?") is False
    assert is_pidgin_text("Omo, sales were terrible this month and I am fed up. What should I look at first?") is False
    assert is_pidgin_text("Make it fast. Let us go get leads today.") is False

    # Unpunctuated Pidgin inquiry detected in fallback, while Pidgin win stays non-question
    assert community_routes._is_question_discussion(
        post_type="general",
        title="Business slow",
        content="Wetin I go do to bring buyers back?",
    ) is True
    assert community_routes._is_question_discussion(
        post_type="general",
        title="Aba market",
        content="Abeg who sabi better supplier for shoe leather",
    ) is True
    assert community_routes._is_question_discussion(
        post_type="shared-wins",
        title="50 bags sold",
        content="We don sell plenty bags this week, see how we run am",
    ) is False

    # Standard English reply fails hard when require_pidgin=True
    english_slip = check_angle(
        {
            "respond": True,
            "decline_reason": "none",
            "question_type": "direct",
            "reasoning": "Lavoo check-up advice.",
            "direct_answer": "Start a check-up.",
            "obvious_answer": "Run ads.",
            "angle_type": "constraint",
            "angle": "Start a check-up. Share every detail on your shoe sales, customers and what you tried.\n\nLavoo builds the plan only from what you share.",
            "test": "What three numbers from last month sales can you list now?",
        },
        input_text=shoe_pidgin_body,
        allow_lavoo_terms=True,
        require_pidgin=True,
    )
    assert english_slip.hard_failed
    assert any("Nigerian Pidgin" in m for m in english_slip.must)

    # Pidgin Angle JSON passes all deterministic guards with require_pidgin=True
    pidgin_angle = check_angle(
        {
            "respond": True,
            "decline_reason": "none",
            "question_type": "decision",
            "reasoning": "Pidgin post asking Instagram vs WhatsApp.",
            "direct_answer": "Use WhatsApp status first if plenty people already get your number.",
            "obvious_answer": "Post more every day.",
            "angle_type": "reframe",
            "angle": (
                "If plenty people already get your number, start with WhatsApp status. "
                "If your list small, start with Instagram.\n\n"
                "The two get different work. Instagram dey help new people find your bags. "
                "WhatsApp status dey remind people wey already know you say you still dey sell. "
                "Look where your problem dey. If na the same people dey buy every time, you need fresh faces."
            ),
            "test": "Out of the last ten bags wey you sell, how many buyers no get your number before?",
        },
        input_text="Abeg I dey sell bags. I wan know if make I focus on Instagram or WhatsApp status.",
        require_pidgin=True,
    )
    assert pidgin_angle.ok, pidgin_angle.summary_reason()

    # Follow-up validation rejects standard English when question is Pidgin, accepts Pidgin
    followup_slip = check_followup(
        {
            "respond": True,
            "decline_reason": "none",
            "reply_type": "new_details",
            "changes_original": True,
            "reasoning": "Give next step.",
            "care": False,
            "answer": "Stop posting photos alone. Write the price clearly and message five people who always check your status today.",
        },
        input_text="Plenty people already get my number, but dem just dey view status no dey buy.",
        require_pidgin=True,
    )
    assert followup_slip.hard_failed

    # Pidgin follow-up sharing Pidgin glue words ("dey", "wey", "make", "don") passes anti-overlap
    pidgin_followup = check_followup(
        {
            "respond": True,
            "decline_reason": "none",
            "reply_type": "new_details",
            "changes_original": True,
            "reasoning": "Member gets silent WhatsApp status views.",
            "care": False,
            "answer": (
                "Stop to just post fine pictures alone. Put the price and one small reason why dem go act this week, "
                "like only two pieces remain. Then DM five people wey view your status: \"You check my bag post today, "
                "which colour you like pass?\" One real talk dey sell pass ten silent status views."
            ),
        },
        input_text="Plenty people already get my number, but dem just dey view status no dey buy.",
        original_angle="If plenty people already get your number, start with WhatsApp status.",
        prior_voo_replies=[
            "If plenty people already get your number, make you check who dey ask price and who dey silent."
        ],
        require_pidgin=True,
    )
    assert pidgin_followup.ok, pidgin_followup.summary_reason()


def test_pidgin_mixed_english_lavoo_question_retries_into_pidgin():
    """Verify a Lavoo + Pidgin question rejects English on attempt 1 and succeeds in Pidgin on attempt 2."""
    import asyncio

    factory = _make_memory_session_factory()
    db = factory()
    try:
        ch = CommunityChannel(slug="questions", name="Questions", description="Q")
        db.add(ch)
        db.commit()
        member = _seed_user(
            db,
            email="shoe_builder@test.local",
            name="Kingsley",
            username="kingsley_shoe",
            sub_status="active",
            sub_plan="pro",
        )
        bot = community_routes.ensure_voo_bot_user(db)
        post = CommunityDiscussion(
            channel_id=ch.id,
            user_id=member.id,
            title="Wetin fit help my shoe business grow",
            content="I get shoe business but I dey get issuess growing my business, How I go use Lavoo grow my business?",
            post_type="questions",
            visibility="public",
            voo_status="scheduled",
        )
        db.add(post)
        db.commit()
        db.refresh(post)

        seen_user_prompts = []

        def fake_llm(system_prompt, user_prompt, mode="angle", **kwargs):
            if mode == "question_check":
                return json.dumps({"asks": True, "distress": False}), "grok-4.3"
            seen_user_prompts.append(user_prompt)
            if len(seen_user_prompts) == 1:
                return json.dumps({
                    "respond": True,
                    "decline_reason": "none",
                    "question_type": "direct",
                    "reasoning": "Plain English slip.",
                    "direct_answer": "Start a check-up.",
                    "obvious_answer": "Promote your shoes.",
                    "angle_type": "constraint",
                    "angle": "Start a check-up. Share every detail on your shoe sales, customers and what you tried. Lavoo builds the plan only from what you share.",
                    "test": "What three numbers from last month sales can you list now?",
                }), "grok-4.3"
            return json.dumps({
                "respond": True,
                "decline_reason": "none",
                "question_type": "direct",
                "reasoning": "Pidgin reply about using Lavoo check-up for shoe business.",
                "direct_answer": "Start one Lavoo Check-up first and tell am everything about your shoe sales.",
                "obvious_answer": "Post more shoes online.",
                "angle_type": "constraint",
                "angle": "Start one Lavoo check-up first, make you put real details about your shoe sales and wetin you don try.\n\nLavoo dey work only from wetin you tell am. If you show am where buyers dey stop or complain, e go help you pick one first step wey fit move sales pass guessing.",
                "test": "Which three real numbers from your shoe sales last month you fit write inside check-up today?",
            }), "grok-4.3"

        with patch.object(community_routes, "_call_voo_llm", side_effect=fake_llm):
            ok = asyncio.run(community_routes._process_single_voo_reply(post.id, db, voo_user=bot))

        assert ok is True
        assert len(seen_user_prompts) == 2
        assert "Nigerian Pidgin" in seen_user_prompts[0]
        assert "Rewrite both 'angle' and 'test' in clear, simple Nigerian Pidgin" in seen_user_prompts[1]
        db.refresh(post)
        assert post.voo_status == "completed"
        reply = db.query(DiscussionReply).filter_by(id=post.voo_reply_id).first()
        assert reply is not None and "dey work" in reply.content
    finally:
        db.close()
