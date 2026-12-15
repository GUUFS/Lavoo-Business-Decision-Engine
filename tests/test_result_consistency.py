"""
Tests for decision_engine/result_consistency.py: a check-up result must
  1. use the founder's currency (₦ in, ₦ out), and
  2. name, in its steps and roadmap, the tools it actually recommends.
No LLM and no database: small hand-made results and a small tool catalog.
"""
from decision_engine.recommender_db import compile_catalog_name_pattern
from decision_engine.result_consistency import (
    check_result,
    currency_rule,
    fix_currency,
    money_mentions,
    submission_currencies,
    sync_tool_names,
    tool_mentions,
)

# A small tool catalog, with two tools that are also ordinary words.
CATALOG = compile_catalog_name_pattern(
    ["Typeform", "Tally", "Zapier", "Shopify", "Klaviyo", "Google Sheets", "Adjust", "Make", "Airtable AI"]
)


# ---------------------------------------------------------------- currency

def test_finds_every_way_money_is_written():
    # 1. Symbols, codes, the Nigerian "N", and words.
    text = "₦2,500,000 a month, N500k on ads, USD 40, 3 million naira, £1.5m, 20 dollars"
    codes = [m.code for m in money_mentions(text)]
    # 2. Each one is found once, with the right currency.
    assert codes == ["NGN", "NGN", "USD", "NGN", "GBP", "USD"]
    assert submission_currencies(text) == ["NGN", "USD", "GBP"]


def test_no_rule_when_the_founder_names_no_currency():
    assert currency_rule("We run a bakery and sales are slow") == ""


def test_rule_names_the_founders_currency():
    rule = currency_rule("We make about ₦2,500,000 a month")
    assert "naira" in rule and "₦" in rule


def test_founders_figure_in_the_wrong_currency_is_put_back():
    # 1. The founder wrote naira; the LLM wrote their figure with $.
    user = "Revenue is ₦2,500,000 a month but ad spend is N500k"
    result = {"primary_bottleneck": {"title": "Your $2,500,000 revenue leaks through $500k of ads"}}
    report = {"fixed": [], "mismatches": []}
    fixed = fix_currency(result, user, report)
    # 2. Both figures are back in naira.
    assert fixed["primary_bottleneck"]["title"] == "Your ₦2,500,000 revenue leaks through ₦500k of ads"
    assert len(report["fixed"]) == 2 and report["mismatches"] == []


def test_a_made_up_figure_in_another_currency_is_reported_not_guessed():
    user = "We make ₦2,500,000 a month"
    result = {"action_plans": [{"what_to_do": ["Spend about $200 a week on ads"]}]}
    report = {"fixed": [], "mismatches": []}
    fixed = fix_currency(result, user, report)
    # The text is unchanged (converting needs a rate), and the problem is reported.
    assert fixed["action_plans"][0]["what_to_do"][0] == "Spend about $200 a week on ads"
    assert len(report["mismatches"]) == 1 and "USD" in report["mismatches"][0]


def test_tool_prices_and_the_founders_words_are_left_alone():
    user = "We make ₦2,500,000 a month"
    result = {
        "business_goal": user,
        "action_plans": [{"what_to_do": ["Set up your ₦ price list"],
                          "step_tools": [{"tool_name": "Tally", "what_it_helps": "Free, Pro is $29 a month"}]}],
    }
    report = {"fixed": [], "mismatches": []}
    fix_currency(result, user, report)
    assert report == {"fixed": [], "mismatches": []}


def test_no_currency_from_the_founder_means_nothing_is_checked():
    result = {"x": "about $200 a week"}
    report = {"fixed": [], "mismatches": []}
    assert fix_currency(result, "sales are slow", report) == result
    assert report["mismatches"] == []


# ---------------------------------------------------------------- tool names

def test_ordinary_words_are_not_tools():
    # "make" and a sentence-starting "Adjust" are words; a mid-sentence "Adjust" is the tool.
    assert tool_mentions("Make a list and make it short.", CATALOG) == []
    assert tool_mentions("Adjust your prices.", CATALOG) == []
    assert [n for n, _, _ in tool_mentions("Track installs in Adjust.", CATALOG)] == ["Adjust"]


def _result(step: str, card_tool: str, roadmap_task: str, goal: str = "Sales are slow") -> dict:
    """A one-plan, one-step result with one tool card and one roadmap task."""
    return {
        "business_goal": goal,
        "action_plans": [{
            "what_to_do": [step],
            "step_tools": [{"tool_name": card_tool, "what_it_helps": f"Use it like Typeform to collect answers"}],
            "step_stacks": [None],
        }],
        "execution_roadmap": [{"phase": "Days 1-2", "tasks": [roadmap_task]}],
    }


def test_step_naming_a_tool_that_lost_is_rewritten_to_the_card_tool():
    # 1. The step says Typeform; Tally won the match.
    data = _result("Build a 3-question survey in Typeform and send it to buyers.", "Tally",
                   "Open Typeform and draft your three questions.")
    assert check_result(data, CATALOG)["tools"]  # out of sync before
    changes = sync_tool_names(data, CATALOG, user_text=data["business_goal"])
    # 2. Step, card explanation and roadmap now all say Tally.
    assert data["action_plans"][0]["what_to_do"][0] == "Build a 3-question survey in Tally and send it to buyers."
    assert "Typeform" not in data["action_plans"][0]["step_tools"][0]["what_it_helps"]
    assert data["execution_roadmap"][0]["tasks"][0] == "Open Tally and draft your three questions."
    assert changes and check_result(data, CATALOG)["ok"]


def test_a_tool_the_founder_uses_is_never_swapped():
    # The founder sells on Shopify; the step works inside Shopify and the card is Klaviyo.
    data = _result("Export last month's buyers from Shopify.", "Klaviyo",
                   "Export your buyers from Shopify.", goal="We sell on Shopify and repeat orders are low")
    sync_tool_names(data, CATALOG, user_text=data["business_goal"])
    assert "Shopify" in data["action_plans"][0]["what_to_do"][0]


def test_a_step_naming_two_tools_is_not_guessed_at():
    data = _result("Collect answers in Typeform and send them to Google Sheets with Zapier.", "Tally", "x")
    before = data["action_plans"][0]["what_to_do"][0]
    sync_tool_names(data, CATALOG, user_text="")
    assert data["action_plans"][0]["what_to_do"][0] == before


def test_a_step_already_naming_its_card_tool_is_left_alone():
    data = _result("Build the survey in Tally.", "Tally", "Open Tally.")
    assert sync_tool_names(data, CATALOG, user_text="") == []


def test_a_stack_card_counts_as_the_steps_tools():
    data = {
        "business_goal": "",
        "action_plans": [{
            "what_to_do": ["Collect answers in Typeform."],
            "step_tools": [None],
            "step_stacks": [{"tools": [{"tool_name": "Tally"}, {"tool_name": "Zapier"}]}],
        }],
        "execution_roadmap": [],
    }
    sync_tool_names(data, CATALOG, user_text="")
    assert data["action_plans"][0]["what_to_do"][0] == "Collect answers in Tally."


def test_check_result_reports_both_problems():
    # 1. A result with a tool the plan never recommends, and dollars from a naira founder.
    data = _result("Build the survey in Tally.", "Tally", "Set up Zapier to send every answer to you.",
                   goal="We make ₦2,500,000 a month")
    data["action_plans"][0]["step_tools"][0]["what_it_helps"] = "Collects answers"
    data["primary_bottleneck"] = {"title": "Your $2,500,000 a month is flat"}
    report = check_result(data, CATALOG)
    # 2. Both are listed, and nothing in the result was changed.
    assert any("Zapier" in p for p in report["tools"])
    assert any("$2,500,000" in p for p in report["currency"])
    assert report["ok"] is False
    assert data["primary_bottleneck"]["title"] == "Your $2,500,000 a month is flat"


# ---------------------------------------------------------------- lookalike names

def test_same_tool_only_matches_whole_words():
    from decision_engine.result_consistency import same_tool
    assert same_tool("WhatsApp", "WhatsApp Business")
    assert same_tool("Notion", "Notion AI")
    assert not same_tool("Loom", "Interloom Technologies")
    assert not same_tool("Square POS", "Squarespace")


def test_a_step_whose_card_is_a_lookalike_is_reported():
    # The step says Loom; the card is Interloom (a different product).
    catalog = compile_catalog_name_pattern(["Loom", "Interloom Technologies", "Manychat", "WhatsApp"])
    data = {
        "business_goal": "",
        "action_plans": [{
            "what_to_do": ["Record a short demo in Loom and send it to buyers."],
            "step_tools": [{"tool_name": "Interloom Technologies", "what_it_helps": "Record the demo."}],
        }],
        "execution_roadmap": [],
    }
    assert any("names Loom" in p for p in check_result(data, catalog)["tools"])
    # A card mentioning what its own tool works with is fine.
    data["action_plans"][0]["what_to_do"] = ["Answer buyer questions automatically."]
    data["action_plans"][0]["step_tools"][0] = {"tool_name": "Manychat",
                                                "what_it_helps": "Answers your messages on WhatsApp."}
    assert check_result(data, catalog)["ok"]


def test_lookup_never_turns_a_named_tool_into_a_lookalike(db):
    # 1. A catalog with lookalikes of tools that are missing from it.
    from database.pg_models import AITool
    from decision_engine.recommender_db import find_tool_by_name
    for name in ["WorldPress", "Interloom Technologies", "Google Sheets", "Notion AI", "Mailchimp"]:
        db.add(AITool(name=name, description=f"{name} description", main_category="AI Productivity Tools"))
    db.flush()
    # 2. Lookalikes are not matches.
    assert find_tool_by_name("WordPress", db) is None
    assert find_tool_by_name("Loom", db) is None
    # 3. The same tool written differently still is.
    assert find_tool_by_name("Google Sheet", db)["tool_name"] == "Google Sheets"
    assert find_tool_by_name("Notion", db)["tool_name"] == "Notion AI"
    assert find_tool_by_name("Mail Chimp", db)["tool_name"] == "Mailchimp"
