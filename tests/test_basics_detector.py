"""
Tests for the micromodel's basics check: a tap question is asked only when
the description does not already say how long the business has run, who
does the work, or where most customers are.
"""
from decision_engine.basics_detector import basic_questions, missing_basics
from api.routes.decision_engine.analyzer import TAP_CHOICES


def test_a_full_description_needs_no_tap_question():
    text = "I have run my bakery in Lagos for five years. It is just me and I sell cakes to offices."
    assert missing_basics(text) == []


def test_only_the_missing_basics_are_asked():
    # 1. Nothing said: all three, in page order.
    assert missing_basics("I sell shoes and sales are slow.") == ["running", "team", "customers"]
    # 2. Staff and a city, but no age.
    assert missing_basics("We have 6 staff and our customers are in Abuja.") == ["running"]
    # 3. Not started yet, alone, no place.
    assert missing_basics("I want to start a catering business on my own.") == ["customers"]
    # 4. A start year counts as how long.
    assert "running" not in missing_basics("Started in 2021, my partner and I deliver in London.")


def test_the_buttons_are_the_words_the_server_accepts():
    for q in basic_questions("I sell shoes."):
        assert tuple(q["options"]) == TAP_CHOICES[q["id"]]
