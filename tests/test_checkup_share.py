"""
Shared check-up cards: the link people post shows the prototype's card with
their diagnosis. Covered here: the server makes the card's text (private
details hidden), only for the owner's own check-up; the first move and first
name only when chosen; the same card keeps its key; and the public read gives
only what the card shows.
"""
import itertools
import json

import pytest
from fastapi import HTTPException

from api.routes.decision_engine import checkup_share
from database.pg_models import BusinessAnalysis, CheckupShare, User

_n = itertools.count(1)

CHECKUP = {
    "business": "Ada Studio",
    "title": "From guesswork to a repeatable sale",
    "primary": {"title": "Ada Studio loses 40% of leads because Ada answers every DM herself", "body": "x"},
    "secondary": {"title": "s", "body": "s"},
    "stop": [],
    "plans": [{"rank": 1, "title": "Clarify the offer", "why": "w", "missions": [1]}],
    "missions": [],
}


def make_owner(db):
    """A member with a referral code, and a v3.5 check-up of theirs."""
    n = next(_n)
    user = User(name=f"Ada Okafor{n}", email=f"share{n}@test.local", password="x", confirm_password="x",
                referral_code=f"SH{n:06d}", company_name="Ada Studio", acquisition_source="normal_signup")
    db.add(user)
    db.commit()
    analysis = BusinessAnalysis(user_id=user.id, business_goal="More customers", checkup=json.dumps(CHECKUP))
    db.add(analysis)
    db.commit()
    return user, analysis


def test_redact_hides_names_numbers_money_links_and_emails():
    t = checkup_share.redact("Ada Studio made $4,000 (20%) — mail ada@x.com or see https://ada.io", ["Ada Studio"])
    assert "Ada Studio" not in t and "4,000" not in t and "20" not in t
    assert "ada@x.com" not in t and "https://" not in t and "•••" in t


def test_the_owner_gets_a_key_and_the_card_hides_private_details(db):
    user, analysis = make_owner(db)
    # 1. The owner asks for a dark card with the first move, no name.
    out = checkup_share.create_share(analysis.id, checkup_share.ShareRequest(theme="dark", show_move=True, show_name=False), {"id": user.id}, db)
    assert out["referral_code"] == user.referral_code and len(out["key"]) == 8
    # 2. The public read: the diagnosis with the business name and number hidden.
    card = checkup_share.read_share(out["key"], db)
    assert "Ada Studio" not in card["quote"] and "40" not in card["quote"]
    assert card["move"] == "Clarify the offer" and card["first_name"] is None and card["theme"] == "dark"
    assert card["referral_code"] == user.referral_code
    # 3. Nothing else about the check-up or the person is in it.
    assert set(card) == {"quote", "move", "first_name", "theme", "referral_code"}


def test_the_first_name_and_move_only_when_chosen_and_the_same_card_keeps_its_key(db):
    user, analysis = make_owner(db)
    with_name = checkup_share.ShareRequest(theme="light", show_move=False, show_name=True)
    a = checkup_share.create_share(analysis.id, with_name, {"id": user.id}, db)
    card = checkup_share.read_share(a["key"], db)
    assert card["first_name"] == user.name.split()[0] and card["move"] is None and card["theme"] == "light"
    # The same choices again: the same key, no new row.
    b = checkup_share.create_share(analysis.id, with_name, {"id": user.id}, db)
    assert b["key"] == a["key"]
    assert db.query(CheckupShare).filter_by(analysis_id=analysis.id).count() == 1


def test_someone_else_cannot_share_your_checkup(db):
    _, analysis = make_owner(db)
    other, _ = make_owner(db)
    with pytest.raises(HTTPException) as refused:
        checkup_share.create_share(analysis.id, checkup_share.ShareRequest(), {"id": other.id}, db)
    assert refused.value.status_code == 404


def test_an_unknown_or_malformed_key_is_not_found(db):
    for key in ["NOPE1234", "../etc", ""]:
        with pytest.raises(HTTPException) as missing:
            checkup_share.read_share(key, db)
        assert missing.value.status_code == 404
