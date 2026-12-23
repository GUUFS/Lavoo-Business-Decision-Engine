"""
Tests for showing older check-ups (before v3.5) in the new layout: the
earlier fields are fitted into the v3.5 shape, Missions stay in the same
order as saved progress, and a v3.5 check-up is left as it is.
"""
from api.routes.decision_engine.analyzer import format_analysis_for_frontend
from database.pg_models import BusinessAnalysis, User

ROADMAP = [
    {"phase": "Week 1", "title": "Get clear", "tasks": ["Day 1: Price list: Write down every price you charge", "Day 2: Ask three customers what they value"]},
    {"phase": "Week 2", "title": "Sell more", "tasks": ["Day 3: Post the new offer on WhatsApp status", "Day 4: Follow up with every reply"]},
]
PLANS = [
    {"title": "Fix your prices", "what_to_do": ["Write down every price you charge", "Compare each price with its cost"],
     "why_it_matters": ["Prices that are too low eat your profit."], "step_tools": [None, {"name": "Google Sheets", "url": "https://sheets.google.com"}],
     "tools": [{"tool_name": "Google Sheets", "website": "https://sheets.google.com"}]},
    {"title": "Promote the offer", "what_to_do": ["Post the new offer on WhatsApp status"], "why_it_matters": ["People buy what they see."]},
]


def _old(db, email):
    """A founder with one older check-up (no v3.5 "checkup")."""
    user = User(name="Old Founder", email=email, password="x", confirm_password="x")
    db.add(user)
    db.flush()
    a = BusinessAnalysis(user_id=user.id, business_goal="I sell shoes", strategic_priority="Raise your prices",
                         primary_bottleneck={"title": "Your prices are too low.", "description": "Each sale makes little."},
                         secondary_constraints=[{"title": "Few people see you.", "description": "Only friends know."}],
                         what_to_stop="Stop giving discounts. Stop posting every hour.",
                         action_plans=PLANS, execution_roadmap=ROADMAP)
    db.add(a)
    db.flush()
    return a


def test_an_older_check_up_gets_the_new_shape(db):
    c = format_analysis_for_frontend(_old(db, "legacy@shape.test"))["checkup"]
    # 1. The problem, what else holds them back, what to stop.
    assert c["primary"] == {"title": "Your prices are too low.", "body": "Each sale makes little."}
    assert c["secondary"]["title"] == "Few people see you."
    assert [s["title"] for s in c["stop"]] == ["Stop giving discounts.", "Stop posting every hour."]
    assert c["derived"] is True and c["title"] == "Raise your prices"
    # 2. Missions in roadmap order (the order progress is saved against), "Day N:" dropped.
    assert [m["short"] for m in c["missions"]][:1] == ["Price list"]
    assert c["missions"][1]["title"] == "Ask three customers what they value"
    # 3. A task that matches one plan takes its steps and step tools.
    m1 = c["missions"][0]
    assert [b["t"] for b in m1["bites"]] == ["Write down every price you charge", "Compare each price with its cost"]
    assert m1["bites"][1]["tools"][0]["name"] == "Google Sheets"
    assert m1["why"] == "Prices that are too low eat your profit."
    # 4. The two roadmap phases become the stages.
    assert [(p["title"], p["missions"]) for p in c["plans"]] == [("Get clear", [0, 1]), ("Sell more", [2, 3])]


def test_a_v35_check_up_is_left_as_it_is(db):
    a = _old(db, "legacy@keep.test")
    a.checkup = {"primary": {"title": "Real one", "body": ""}, "plans": [{"missions": [0]}], "missions": [{"n": 1}]}
    db.flush()
    assert format_analysis_for_frontend(a)["checkup"]["primary"]["title"] == "Real one"
