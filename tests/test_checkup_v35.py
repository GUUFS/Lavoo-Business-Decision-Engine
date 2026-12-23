"""
Tests for the version 3.5 check-up (decision_engine/checkup_v35.py) and the
version 3.5 Step 1 rule in the micromodel (clarity_reasoner.start_or_ask).

The AI is a fake that answers each step's prompt with a fixed reply, so no
API calls are made. The end-to-end test uses the local test Postgres.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from decision_engine.checkup_v35 import (
    CheckupV35,
    lavoo_facts_block,
    market_block,
    owner_notes,
    tap_market,
    to_legacy,
)
from decision_engine.clarity_reasoner import START_ASK_LINES, start_or_ask

OWNER = "I run a small catering business in Lagos. Weekends are full, weekdays are empty. I want steady weekday orders."

# ── The fake AI: one reply per step, picked from the prompt's own words ──────

STEP4 = {
    "business": "Small catering business in Lagos",
    "primary": {"title": "You sell for weekends, but have nothing made for weekdays.",
                "body": "Your weekends are full, so people already want your food. You likely offer weekday buyers the party menu, so they have no clear reason to order."},
    "kind": "fix", "about": "own", "market": "nigeria",
    "notes": {"asked": [], "goal": "steady weekday orders", "sums": [{"what": "left per plate", "sum": "4500 - 3000", "answer": 1600}],
              "tools_they_use": ["WhatsApp Business"]},
    "signal_topics": ["customers", "offer", "nonsense"],
}
STEP5 = {
    "secondary": {"title": "Weekday buyers may not know you can serve them.",
                  "body": "If people only see you at weekend parties, they think you only do parties. Quiet weekdays will not fill on their own."},
    "stop": [{"title": "Stop waiting for weekdays to fill.", "body": "More weekend work will not bring Tuesday orders."},
             {"title": "Hold off on cutting prices.", "body": "A lower price on the wrong menu is still the wrong menu."},
             {"title": "Do not add new dishes yet.", "body": "First find out what weekday buyers want."},
             {"title": "A fourth one.", "body": "Never four."}],
}
STEP6 = {
    "title": "From empty weekdays to regular weekday orders",
    "plans": [{"rank": 1, "title": "Find your weekday buyer", "chapter": "Know your buyer", "why": "Learn who would order on a weekday.", "missions": [0, 1, 2]},
              {"rank": 2, "title": "Build your weekday menu", "chapter": "Weekday menu", "why": "Make one small menu.", "missions": [3, 4]},
              {"rank": 3, "title": "Try it and decide", "chapter": "Real orders", "why": "Offer it, then decide.", "missions": [5, 6]}],
    "outline": [{"n": i + 1, "short": f"Mission short {i + 1}", "title": f"Mission {i + 1} title.", "done": f"Mission {i + 1} done.",
                 "waits_for": "", "used_in": None} for i in range(7)],
}


def step7(numbers):
    """Step 7's reply for one stage: three short steps per Mission. Mission 2
    gets a job (so Step 8 runs), Mission 1 gets a contraction to fix."""
    out = []
    for n in numbers:
        bites = [{"t": f"Do step {k} of mission {n}.", "how": f"Start with the first thing for step {k}."} for k in range(1, 4)]
        if n == 1:
            bites[0]["t"] = "Don't guess, list every weekday order you have had."
        out.append({"n": n, "why": f"Mission {n} matters now.", "bites": bites,
                    "wait": "Replies come back over a few days. You will use them in Mission 3." if n == 2 else "",
                    "jobs": ["collect answers from customers"] if n == 2 else []})
    return {"missions": out}


# Step 8 chooses tools step by step (Mission 2, steps 1 and 3; step 9 does not exist).
STEP8 = {"missions": [{"n": 2, "steps": [
    {"step": 1, "tools": [
        {"name": "Google Forms", "website": "x", "for": "for collecting the answers.",
         "scores": {"job_fit": 95, "fits_how_they_work": 60, "does_the_work": 70, "easy_to_start": 90, "low_cost": 100}},
        {"name": "Made Up Tool", "for": "doing magic",
         "scores": {"job_fit": 99, "fits_how_they_work": 99, "does_the_work": 99, "easy_to_start": 99, "low_cost": 99}},
    ]},
    {"step": 3, "tools": [
        {"name": "Google Sheets", "for": "keeping a list",
         "scores": {"job_fit": 40, "fits_how_they_work": 60, "does_the_work": 70, "easy_to_start": 90, "low_cost": 100}},
        {"name": "Google Forms", "for": "reading the answers back",
         "scores": {"job_fit": 80, "fits_how_they_work": 60, "does_the_work": 70, "easy_to_start": 90, "low_cost": 100}},
    ]},
    {"step": 9, "tools": [{"name": "Google Sheets", "for": "x",
        "scores": {"job_fit": 99, "fits_how_they_work": 99, "does_the_work": 99, "easy_to_start": 99, "low_cost": 99}}]},
], "auto": "This should be dropped, only one tool is left."}]}


class FakeLLM:
    """Answers every step's prompt; records which model each step used."""

    def __init__(self):
        self.models = {}
        self.prompts = []

    async def __call__(self, **kwargs):
        prompt = kwargs["messages"][0]["content"]
        self.prompts.append(prompt)
        if "Name the single problem" in prompt:
            step, reply = "4", STEP4
        elif "name the next thing holding this person back" in prompt:
            step, reply = "5", STEP5
        elif "build the plan that fixes it" in prompt:
            step, reply = "6", STEP6
        elif "write the small steps for the Missions in one stage" in prompt:
            stage = 1 if "WRITE ONLY STAGE 1" in prompt else 2 if "WRITE ONLY STAGE 2" in prompt else 3
            step, reply = f"7.{stage}", step7({1: [1, 2, 3], 2: [4, 5], 3: [6, 7]}[stage])
        elif "You are choosing tools" in prompt:
            step, reply = "8", STEP8
        elif "You are repairing part of a Lavoo business check-up" in prompt:
            step, reply = "9", {"repairs": []}
        else:
            raise AssertionError(f"unexpected prompt: {prompt[:80]}")
        self.models[step] = kwargs["model"]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="```json\n" + json.dumps(reply) + "\n```"))])


CATALOG = {"google forms": {"tool_name": "Google Forms", "url": "https://forms.google.com", "description": "Forms"},
           "google sheets": {"tool_name": "Google Sheets", "url": "https://sheets.google.com", "description": "Sheets"},
           "whatsapp business": {"tool_name": "WhatsApp Business", "url": "https://business.whatsapp.com", "description": "Chat"}}


def run_checkup(tap=None):
    """One full run of Steps 4 to 9 with the fake AI and a small catalog."""
    llm = FakeLLM()
    engine = CheckupV35(llm, OWNER, owner_notes(tap, "Lagos"), tap,
                        find_tools=lambda job: [CATALOG["google forms"], CATALOG["google sheets"]],
                        find_tool=lambda name: CATALOG.get(name.lower()), owner_location="Lagos")
    lines = []

    async def emit(pct, line):
        lines.append(line)

    async def insight(partial):
        return {"vooInsight": "Two sentences of insight.", "vooInsightLine": "Pick one weekday buyer first.", "insight_type": "x"}

    c = asyncio.run(engine.run(emit, voo_insight=insight))
    return c, llm, lines


# ── The whole run ────────────────────────────────────────────────────────────

def test_a_full_run_gives_three_stages_and_seven_missions_with_steps():
    c, llm, lines = run_checkup({"running": "1 to 3 years", "team": "Me and 1 to 3 people", "customers": "Nigeria"})
    # 1. The shape the new result page reads.
    assert c["title"] == "From empty weekdays to regular weekday orders"
    assert [p["missions"] for p in c["plans"]] == [[0, 1, 2], [3, 4], [5, 6]]
    assert len(c["missions"]) == 7 and all(2 <= len(m["bites"]) <= 4 for m in c["missions"])
    assert c["vooInsightLine"] == "Pick one weekday buyer first."
    # 2. Never more than three things to stop.
    assert len(c["stop"]) == 3
    # 3. Only the allowed Signal topics are kept.
    assert c["signal_topics"] == ["customers", "offer"]
    # 4. Thinking mode for Steps 4 and 6, quick mode for the rest.
    assert llm.models["4"].endswith("-reasoning") and not llm.models["4"].endswith("non-reasoning")
    assert llm.models["6"] == llm.models["4"]
    assert llm.models["5"].endswith("non-reasoning") and llm.models["7.1"].endswith("non-reasoning")
    # 5. The "Lavoo is looking closely" lines, with the real problem's title.
    assert "Found: You sell for weekends, but have nothing made for weekdays." in lines


def test_steps_are_checked_and_fixed_by_code():
    c, _, _ = run_checkup()
    # A contraction is written out in full without asking the AI.
    assert c["missions"][0]["bites"][0]["t"].startswith("Do not guess")
    # A wrong sum in the Step 4 notes is worked out again and corrected.
    assert c["notes"]["sums"][0]["answer"] == 1500
    assert any("4500 - 3000" in s for s in c["checks"]["sums_fixed"])


def test_tools_must_be_in_the_catalog_and_pass_the_bars():
    c, _, _ = run_checkup()
    m2 = c["missions"][1]
    # Made Up Tool is not in the catalog; Google Sheets is below the job-fit bar.
    assert [t["name"] for t in m2["tools"]] == ["Google Forms"]
    assert m2["tools"][0]["for"] == "collecting the answers"           # no "for", no full stop
    assert m2["tools"][0]["website"] == "https://forms.google.com"      # from the catalog
    assert m2["auto"] == ""                                            # one tool: nothing runs together
    # Tools sit on the steps that use them: step 1 and step 3 (Sheets cut,
    # Forms kept at job fit 80, above the new bar of 75); step 2 has none,
    # and the made-up step 9 is ignored.
    assert [t["name"] for t in m2["bites"][0]["tools"]] == ["Google Forms"]
    assert m2["bites"][1]["tools"] == []
    assert [t["for"] for t in m2["bites"][2]["tools"]] == ["reading the answers back"]
    # A Mission the AI gave no tools to has none ("No tool needed").
    assert c["missions"][0]["tools"] == []
    assert all(b["tools"] == [] for b in c["missions"][0]["bites"])


def test_the_tap_answer_sets_the_market_and_only_its_sheet_is_sent():
    _, llm, _ = run_checkup({"customers": "United Kingdom"})
    step5 = next(p for p in llm.prompts if "name the next thing holding this person back" in p)
    assert "UNITED KINGDOM (checked December 2026)" in step5 and "NIGERIA (checked" not in step5


def test_without_a_tap_answer_step4_sees_every_sheet_then_its_pick_is_used():
    c, llm, _ = run_checkup(None)
    step4 = next(p for p in llm.prompts if "Name the single problem" in p)
    assert all(f"{name} (checked December 2026)" in step4 for name in ("NIGERIA", "UNITED KINGDOM", "UNITED STATES"))
    step5 = next(p for p in llm.prompts if "name the next thing holding this person back" in p)
    assert "NIGERIA (checked" in step5 and "UNITED KINGDOM (checked" not in step5
    assert c["market"] == "nigeria"


# ── Step 9 checks ────────────────────────────────────────────────────────────

def _engine(market="nigeria"):
    engine = CheckupV35(FakeLLM(), "I sell cakes", "", None)
    engine.market = market
    return engine


def _small_checkup():
    c = {"business": "Cakes", "title": "A clear path", "primary": {"title": "Your price comes too early.", "body": "Short body."},
         "secondary": {"title": "Few people see you.", "body": "Short."},
         "stop": [{"title": "Pause ads.", "body": "Not yet."}, {"title": "Hold off discounts.", "body": "Not yet."}],
         "plans": [{"rank": k + 1, "title": "Find the buyer", "chapter": "Buyer", "why": "Why.", "missions": m}
                   for k, m in enumerate([[0, 1, 2], [3, 4], [5, 6]])],
         "missions": [{"n": i + 1, "short": "Short", "title": "Title.", "done": "Done.", "why": "Why.",
                       "bites": [{"t": "Do it.", "how": "Start here."}, {"t": "Do more.", "how": "Then here."}],
                       "wait": "", "auto": "", "tools": []} for i in range(7)], "about": "own"}
    return c


def test_a_clean_checkup_passes_every_check():
    assert _engine().problems(_small_checkup()) == []


def test_hard_words_long_text_times_and_foreign_money_are_caught():
    c = _small_checkup()
    c["primary"]["title"] = "Your conversion is low and your revenue fell by 20 percent."
    c["missions"][0]["bites"][0]["t"] = "Spend 10 minutes listing buyers."
    c["missions"][1]["bites"][0]["how"] = "Charge $25 a box."
    c["missions"][2]["title"] = " ".join(["word"] * 30) + "."
    found = {f["path"]: f["why"] for f in _engine().problems(c)}
    assert "conversion" in found["primary.title"] and "revenue" in found["primary.title"]
    assert "how long" in found["missions[0].bites[0].t"]
    assert "not this market" in found["missions[1].bites[0].how"]
    assert "the limit is 14 words" in found["missions[2].title"]


def test_a_shared_title_with_a_number_is_caught():
    c = _small_checkup()
    c["title"] = "From 3 orders to 30"
    assert any(f["path"] == "title" and "number" in f["why"] for f in _engine().problems(c))


def test_not_their_own_business_never_says_your_customers():
    c = _small_checkup()
    c["about"] = "other"
    c["missions"][0]["why"] = "Your customers leave early."
    assert any(f["path"] == "missions[0].why" for f in _engine().problems(c))


def test_a_long_field_the_repair_could_not_fix_is_cut_at_a_full_sentence():
    c = _small_checkup()
    c["missions"][0]["bites"][0]["how"] = "Start with the chats from last month. " + " ".join(["more"] * 30) + "."
    asyncio.run(_engine().step9_check_and_repair(c))
    assert c["missions"][0]["bites"][0]["how"] == "Start with the chats from last month."


# ── The older fields ────────────────────────────────────────────────────────

def test_to_legacy_gives_seven_mission_days_in_three_phases():
    c, _, _ = run_checkup()
    legacy = to_legacy(c)
    tasks = [t for phase in legacy["execution_roadmap"] for t in phase["tasks"]]
    assert len(legacy["execution_roadmap"]) == 3 and len(tasks) == 7
    assert tasks[0] == "Mission short 1: Mission 1 title."
    assert legacy["primary_bottleneck"]["title"] == c["primary"]["title"]
    assert legacy["secondary_constraints"][0]["description"] == c["secondary"]["body"]
    assert legacy["what_to_stop"].startswith("Stop waiting for weekdays to fill.")
    assert len(legacy["action_plans"]) == 7 and legacy["estimated_days"] == 7


# ── OWNER NOTES and the blocks ──────────────────────────────────────────────

def test_owner_notes_send_skipped_answers_as_not_shared():
    notes = owner_notes(None, None)
    assert "How long the business has been running: Not shared" in notes
    assert "Where the owner is: Not shared" in notes
    assert "PAST CHECK-UPS" not in notes


def test_tap_markets():
    assert tap_market({"customers": "Nigeria"}) == "nigeria"
    assert tap_market({"customers": "Another country"}) == "general"
    assert tap_market({"customers": "More than one country"}) is None
    assert "GENERAL" in market_block("general") and "NIGERIA" not in market_block("general")


def test_lavoo_facts_only_when_lavoo_is_mentioned():
    assert lavoo_facts_block("I sell shoes") == ""
    assert "LAVOO FACTS" in lavoo_facts_block("Can Lavoo replace my consultant?")


# ── Step 1: start or ask (the micromodel) ───────────────────────────────────

TEST_SHEET = [
    # From the prompt pack's Step 1 examples, its test sheet and its "answers to correct".
    ("My Shopify store sells handmade candles, about 2,000 visits a month, very few buy", True),
    ("We print T-shirts, 40 orders a week. One in ten comes out wrong and we print it again.", True),
    ("My gym is full in January and quiet by March.", True),
    ("How do I grow my accounting firm?", True),
    ("I want to open a car hire company", True),
    ("I want to start a business but I do not know which one", True),
    ("I have three business ideas and cannot pick one. I have about six months of savings.", True),
    ("My cousin wants us to open a farm together. Should I put my savings in?", True),
    ("Can Lavoo replace the consultant I pay?", True),
    ("Laundry pickup for students: hire a sales person or run ads?", True),
    ("Restaurant busy on weekends, empty Monday to Thursday", True),
    ("Car wash in Accra, 25 cars a day, wants 50", True),
    ("Delivery startup with 12 bikes, slow deliveries", True),
    ("PlayStation center, salon or car wash", True),
    ("Meal kits, fitness app or tutoring marketplace", True),
    ("I want to go into agri business but I have not settled on the product yet", True),
    ("I want to make a hit game but I do not know what kind", True),
    ("Customers have stopped coming", False),
    ("I own a company called Brightpath", False),
    ("My business needs money", False),
    ("Should I marry him?", False),
    ("How do I cancel my plan?", False),
    ("hello test", False),
    ("My sales are low", False),
    ("Quit my job to go full time on my business?", False),
    ("Second branch or selling online?", False),
    ("I am into web3", False),
]


@pytest.mark.parametrize("prompt, start", TEST_SHEET)
def test_start_or_ask_matches_the_prompt_pack(prompt, start):
    assert start_or_ask(prompt)["enough"] is start


def test_asking_uses_one_fixed_line_and_never_asks_for_numbers():
    r = start_or_ask("My sales are low")
    assert r["missing"] == "what they do" and r["line"] == START_ASK_LINES["what they do"]
    assert "how many" not in r["line"].lower() and "?" not in r["line"]


def test_after_one_ask_it_always_starts_unless_not_business():
    assert start_or_ask("My sales are low", asked_before=True)["enough"] is True
    assert start_or_ask("Should I marry him?", asked_before=True)["enough"] is False


def test_someone_in_danger_gets_help_not_questions():
    r = start_or_ask("my shop failed and I want to end my life")
    assert r["missing"] == "danger" and "emergency" in r["line"]


# ── The real analyzer: saved, returned to the result page, seven Mission days ─

def test_analyze_saves_the_v35_checkup_and_the_older_fields(db, monkeypatch):
    from unittest.mock import patch

    from api.routes.decision_engine.analyzer import format_analysis_for_frontend
    from database.pg_models import BusinessAnalysis
    from decision_engine import agentic_analyzer
    from decision_engine.agentic_analyzer import AgenticAnalyzer
    from decision_engine.voo_study import flatten_roadmap_tasks
    from tests.test_chops_rules import make_user

    monkeypatch.delenv("LAVOO_CHECKUP_PROMPTS", raising=False)
    user = make_user(db)
    db.commit()  # the analyzer rolls back unsaved work before it saves
    # 1. An analyzer with the fake AI (the safety check passes).
    fake = FakeLLM()

    async def llm(**kwargs):
        if "You are the safety filter for Lavoo" in kwargs["messages"][0]["content"]:
            reply = {"is_safe": True, "reason": "catering", "message": ""}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(reply)))])
        return await fake(**kwargs)

    analyzer = AgenticAnalyzer.__new__(AgenticAnalyzer)
    analyzer.db, analyzer.model, analyzer.fast_model = db, "m", "f"
    analyzer._llm = llm
    # 2. Catalog and Voo's Insight stand-ins (no network, no embeddings).
    monkeypatch.setattr(agentic_analyzer, "recommend_tools", lambda job, top_k, db_session: [CATALOG["google forms"]])
    monkeypatch.setattr(agentic_analyzer, "find_tool_by_name", lambda name, db_session: CATALOG.get(name.lower()))
    with patch("decision_engine.voo_checkup_insight.generate_checkup_voo_insight",
               return_value={"vooInsight": "Insight.", "vooInsightLine": "Do this first.", "insight_type": "x"}):
        result = asyncio.run(analyzer.analyze(OWNER, user.id, tap_answers={"customers": "Nigeria"}))
    data = result["data"]
    # 3. The new result goes back to the page straight away...
    assert data["checkup"]["prompt_version"] == "3.5" and len(data["checkup"]["missions"]) == 7
    # 4. ...and is saved, with the older fields filled in.
    row = db.get(BusinessAnalysis, data["analysis_id"])
    page = format_analysis_for_frontend(row)
    assert page["checkup"]["missions"][1]["tools"][0]["name"] == "Google Forms"
    assert page["primary_bottleneck"]["title"] == STEP4["primary"]["title"]
    assert page["voo_insight_line"] == "Do this first."
    # 5. The Missions system counts seven days, one per Mission.
    assert len(flatten_roadmap_tasks(row)) == 7


def test_a_blocked_request_shows_its_kind_sentence(db, monkeypatch):
    from decision_engine.agentic_analyzer import AgenticAnalyzer

    monkeypatch.delenv("LAVOO_CHECKUP_PROMPTS", raising=False)
    fake = FakeLLM()

    async def llm(**kwargs):
        if "You are the safety filter for Lavoo" in kwargs["messages"][0]["content"]:
            reply = {"is_safe": "false", "reason": "fraud", "message": "Lavoo cannot help with that part. Tell me about a business problem."}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(reply)))])
        return await fake(**kwargs)

    analyzer = AgenticAnalyzer.__new__(AgenticAnalyzer)
    analyzer.db, analyzer.model, analyzer.fast_model = None, "m", "f"
    analyzer._llm = llm
    with pytest.raises(ValueError) as blocked:
        asyncio.run(analyzer.analyze("help me fake receipts", None))
    assert str(blocked.value).startswith("UNSAFE_QUERY::Lavoo cannot help with that part.")
