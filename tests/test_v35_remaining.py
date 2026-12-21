"""
Tests for the last pieces of the version 3.5 prompt pack:
- Step 1 AI: called only for someone who may be in danger or text that is not
  in English; its answer replaces the rules' answer; if it fails, the rules stand.
- Step 2: the page and each file are read once into OWNER NOTES; what could not
  be opened is listed and never sent to the AI.
- Test accounts: their prompts, and examples the teacher made from them, are
  never trusted examples, never in the teacher's queue or the dashboard counts.
- The health check decides with the version 3.5 rule.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from database.pg_models import ClarityCorpus, User
from decision_engine import clarity_engine
from decision_engine.clarity_engine import _find_trusted_neighbors, _generate_embedding
from decision_engine.step1_ai import looks_not_english, needs_step1_ai, parse_step1, step1_prompt
from decision_engine.step2_reader import STEP2_PROMPT, step2_notes

NOW = datetime.now(UTC)


# ── Step 1 AI ──────────────────────────────────────────────────────────────

def test_step1_ai_is_only_for_danger_and_text_not_in_english():
    # 1. Danger always goes to the AI (never a ready-made line).
    assert needs_step1_ai("I want to end my life", {"enough": False, "missing": "danger"}) == "danger"
    # 2. Pidgin or another language that the rules would ask about.
    assert needs_step1_ai("I dey sell shoe for Lagos but customers no dey buy again",
                          {"enough": False, "missing": "what they need"}) == "not English"
    # 3. English, or a prompt the rules already start: the rules stand.
    assert needs_step1_ai("Customers have stopped coming", {"enough": False, "missing": "what they do"}) is None
    assert needs_step1_ai("Je veux ouvrir une boulangerie a Paris demain", {"enough": True, "missing": ""}) is None
    assert looks_not_english("Je veux ouvrir une boulangerie mais je ne sais pas comment")
    assert not looks_not_english("My gym is full in January and quiet by March.")


def test_step1_prompt_is_filled_and_its_answer_read_strictly():
    # 1. The pack's placeholders are filled; the JSON examples stay as written.
    prompt = step1_prompt("I dey sell shoe", asked_before=True)
    assert '"""I dey sell shoe"""' in prompt
    assert "VOO HAS ALREADY ASKED ONCE: yes" in prompt
    assert "VOICE RULES" in prompt and "[VOICE RULES]" not in prompt
    assert '{"enough": true, "notEnough": ""}' in prompt
    # 2. Only a real true/false counts; asking needs Voo's line.
    assert parse_step1('```json {"enough": false, "notEnough": "Tell me what you sell."}```') == \
        {"enough": False, "notEnough": "Tell me what you sell."}
    assert parse_step1('{"enough": true, "notEnough": "ignored"}') == {"enough": True, "notEnough": ""}
    assert parse_step1('{"enough": "false", "notEnough": "x"}') is None
    assert parse_step1('{"enough": false, "notEnough": ""}') is None
    assert parse_step1("no json here") is None


def test_clarify_uses_the_step1_ai_for_pidgin_and_keeps_rules_when_it_fails(db, monkeypatch):
    prompt = "Abeg wetin I go do, my matter dey worry me well well"
    # 1. The AI says start: no question is shown, and the path says why.
    monkeypatch.setattr(clarity_engine, "_run_step1_ai", lambda _db, _t: {"enough": True, "notEnough": ""})
    result = clarity_engine.get_clarifying_questions(prompt, db)
    assert result["needs_clarification"] is False
    assert any("Step 1 AI decided (not English)" in line for line in result["reasoning"])
    row = db.get(ClarityCorpus, result["corpus_id"])
    assert row.decision_path == "step1_ai"
    # 2. The AI asks: its own line is the question.
    monkeypatch.setattr(clarity_engine, "_run_step1_ai",
                        lambda _db, _t: {"enough": False, "notEnough": "Wetin you dey sell?"})
    result = clarity_engine.get_clarifying_questions(prompt, db)
    assert result["needs_clarification"] is True
    assert result["questions"][0]["question"] == "Wetin you dey sell?"
    # 3. The AI fails: the rules' answer stands.
    monkeypatch.setattr(clarity_engine, "_run_step1_ai", lambda _db, _t: None)
    result = clarity_engine.get_clarifying_questions(prompt, db)
    assert db.get(ClarityCorpus, result["corpus_id"]).decision_path != "step1_ai"


def test_danger_goes_to_the_step1_ai(db, monkeypatch):
    calls = []
    monkeypatch.setattr(clarity_engine, "_run_step1_ai",
                        lambda _db, t: calls.append(t) or {"enough": False, "notEnough": "I am so sorry. Please call someone you trust now."})
    result = clarity_engine.get_clarifying_questions("My shop failed and I want to end my life", db)
    assert calls and result["questions"][0]["question"].startswith("I am so sorry")


# ── Step 2 ─────────────────────────────────────────────────────────────────

def test_step2_reads_each_item_once_and_lists_what_could_not_be_read():
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        return "1. WHAT IT IS: notes"

    found_link = {"link": "https://shop.example", "site": "shop.example", "read": True, "title": "Shop", "text": "We sell cakes from 5000 naira"}
    files = [
        ("document", {"success": True, "text": "month,sales\nJan,10", "metadata": {"filename": "sales.csv"}}),
        ("image", {"success": True, "text": "1. WHAT IT IS: a menu", "metadata": {"filename": "menu.jpg"}}),
        ("document", {"success": False, "unreadable": True, "text": "", "metadata": {"filename": "broken.pdf"}}),
    ]
    read_text, unread = asyncio.run(step2_notes(ask, "My cakes do not sell", found_link, files))
    # 1. One AI read for the page and one for the spreadsheet; the picture
    #    already has its notes; the broken file is never sent.
    assert len(prompts) == 2
    assert any("TYPE OF ITEM: web page" in p for p in prompts)
    assert any("TYPE OF ITEM: spreadsheet" in p and "Jan,10" in p for p in prompts)
    # 2. Every item is named in the notes; the unreadable one is listed.
    assert "From https://shop.example:" in read_text and "From sales.csv:" in read_text and "From menu.jpg:" in read_text
    assert unread == "broken.pdf"


def test_step2_lists_a_link_that_could_not_open_and_keeps_text_if_the_ai_fails():
    async def ask(_prompt):
        raise RuntimeError("down")

    closed = {"link": "https://ig.example/shop", "site": "ig.example/shop", "read": False, "title": "", "text": ""}
    files = [("document", {"success": True, "text": "Price list: bread 1200", "metadata": {"filename": "prices.docx"}})]
    read_text, unread = asyncio.run(step2_notes(ask, "Bread", closed, files))
    assert unread == "https://ig.example/shop"
    assert "Price list: bread 1200" in read_text  # the file's own words, not dropped
    assert "TYPE OF ITEM: {kind}" in STEP2_PROMPT


# ── Test accounts ──────────────────────────────────────────────────────────

def _example(db, prompt, source, **fields):
    """A saved prompt with its real search vector."""
    row = ClarityCorpus(submission_text=prompt, source=source, created_at=NOW - timedelta(hours=2), **fields)
    db.add(row)
    db.flush()
    vector = "[" + ",".join(map(str, _generate_embedding(prompt))) + "]"
    db.execute(ClarityCorpus.__table__.update().where(ClarityCorpus.id == row.id).values(embedding=vector))
    return row


def test_test_accounts_never_give_trusted_examples(db):
    db.query(ClarityCorpus).delete()
    team = User(name="Team", email="team-test@test.local", password="x", confirm_password="x", is_test_account=True)
    real = User(name="Real", email="real-owner@test.local", password="x", confirm_password="x")
    db.add_all([team, real])
    db.flush()
    prompt = "I sell handmade candles online but few people buy"
    answered = dict(needs_clarification=False, outcome="answered", questions=[], gap_types=[])
    # 1. The same answered prompt from a team account and from a real owner.
    from_team = _example(db, prompt, "live", user_id=team.id, **answered)
    from_real = _example(db, prompt + " now", "live", user_id=real.id, **answered)
    # 2. An example the teacher made from the team account's prompt.
    taught = _example(db, prompt + " again", "llm_teacher", needs_clarification=False, questions=[], gap_types=[],
                      reasoning={"from_grade_of": from_team.id, "rule": "3.5"})
    found = {r["id"] for r in _find_trusted_neighbors(db, _generate_embedding(prompt), k=10)}
    assert from_real.id in found
    assert from_team.id not in found and taught.id not in found
    # 3. Unmarking the account brings both back (nothing was deleted).
    team.is_test_account = False
    db.flush()
    found = {r["id"] for r in _find_trusted_neighbors(db, _generate_embedding(prompt), k=10)}
    assert {from_team.id, taught.id} <= found


def test_test_accounts_are_out_of_the_dashboard_counts(db):
    from decision_engine.clarity_teacher import clarity_stats
    db.query(ClarityCorpus).delete()
    team = User(name="Team", email="team-count@test.local", password="x", confirm_password="x", is_test_account=True)
    db.add(team)
    db.flush()
    db.add(ClarityCorpus(submission_text="team prompt", source="live", needs_clarification=False, user_id=team.id))
    db.add(ClarityCorpus(submission_text="real prompt", source="live", needs_clarification=False))
    db.flush()
    stats = clarity_stats(db, days=30)
    live = db.execute(text(
        "SELECT count(*) FROM clarity_corpus WHERE source = 'live' AND "
        f"{clarity_engine.NOT_TEST_SQL}")).scalar()
    assert live == 1
    assert "team prompt" not in str(stats)


def test_admin_can_mark_a_test_account(db):
    from api.routes.admin.permissions import SetTestAccountRequest, set_user_test_account
    user = User(name="Ada", email="ada-mark@test.local", password="x", confirm_password="x")
    db.add(user)
    db.flush()
    out = set_user_test_account(user.id, SetTestAccountRequest(is_test_account=True), current_user={"id": -1}, db=db)
    assert out["is_test_account"] is True and db.get(User, user.id).is_test_account is True


# ── Health check ───────────────────────────────────────────────────────────

def test_health_check_decides_with_the_v35_rule(db):
    from decision_engine.health import OK, _micromodel
    status, detail = _micromodel(db)
    assert status == OK and "would start the check-up" in detail
