"""
The page an account was made on (users.signup_page) tells lavoo.io/register's
Facebook-ad sign-ups apart from its normal ones: the ad and a normal visit use
the same link, and only the ad click (fbclid, or utm_source=facebook) differs.

Covered here: only known page names are kept, the page goes from the pending
sign-up to the new account, Google's round trip keeps it, and the admin
acquisition report splits /register's sign-ups into "from the ad" and "normal".
"""
import itertools
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from fastapi import BackgroundTasks, Response

from api.routes.admin import users as admin_users
from api.routes.auth import google_oauth, signup
from api.services.acquisition import clean_signup_page
from database.pg_models import PendingSignup, User

_n = itertools.count(1)


def make_user(db, source, page):
    """An account made in the last day, with a channel and a page."""
    n = next(_n)
    user = User(
        name=f"Page test {n}", email=f"page{n}-{datetime.now().timestamp()}@test.local",
        password="x", confirm_password="x", acquisition_source=source, signup_page=page,
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    db.add(user)
    db.commit()
    return user


def register_counts(db):
    """The report's /register split, for the last 30 days."""
    report = admin_users.get_acquisition_funnel(days=30, current_user=None, db=db)
    return report["register_page_signups"]


def test_only_known_page_names_are_kept():
    # 1. The two pages, in any case or spacing.
    assert clean_signup_page("register") == "register"
    assert clean_signup_page(" Checkup ") == "checkup"
    # 2. Anything else (or nothing) is dropped, never stored as free text.
    assert clean_signup_page("evil<script>") is None
    assert clean_signup_page(None) is None


def test_the_page_and_the_ad_go_from_the_pending_signup_to_the_account(db, monkeypatch):
    # 1. No welcome email in tests.
    monkeypatch.setattr(signup.email_service, "send_welcome_email", lambda *a, **k: None)
    # 2. A sign-up on /register after a Facebook ad click, waiting for its code.
    db.add(PendingSignup(
        email="register-ad@test.local", name="Ad Builder", password_hash="h", confirm_password_hash="h",
        utm_source="facebook", signup_page="register", verification_code="123456",
        code_expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
    ))
    db.commit()
    # 3. The right code makes the account, which keeps both.
    signup.verify_signup(BackgroundTasks(), Response(), "register-ad@test.local", "123456", db)
    user = db.query(User).filter_by(email="register-ad@test.local").one()
    assert user.signup_page == "register"
    assert user.acquisition_source == "facebook_ad"


def test_google_keeps_the_page_through_its_round_trip(monkeypatch):
    # 1. Google is set up.
    monkeypatch.setattr(google_oauth, "GOOGLE_CLIENT_ID", "test-client")
    # 2. The Google button on /register after an ad click.
    answer = google_oauth.google_login(ref=None, utm_source="facebook", utm_campaign=None, signup_page="register")
    # 3. The page rides in Google's state, beside the ad's source.
    state = parse_qs(parse_qs(urlparse(answer.headers["location"]).query)["state"][0])
    assert state["signup_page"] == ["register"] and state["utm_source"] == ["facebook"]
    # 4. An unknown page is left out of the state.
    other = google_oauth.google_login(ref=None, utm_source=None, utm_campaign=None, signup_page="nope")
    assert "state" not in parse_qs(urlparse(other.headers["location"]).query)


def test_the_report_splits_register_signups_into_the_ad_and_normal(db):
    # 1. Where the counts start (other tests may have made accounts).
    before = register_counts(db)
    # 2. Two from the ad and one normal on /register; one ad sign-up on the
    #    check-up page, which is not a /register sign-up.
    make_user(db, "facebook_ad", "register")
    make_user(db, "facebook_ad", "register")
    make_user(db, "normal_signup", "register")
    make_user(db, "facebook_ad", "checkup")
    # 3. Only the /register ones move, split by the ad click.
    after = register_counts(db)
    assert after["from_ad"] - before["from_ad"] == 2
    assert after["normal"] - before["normal"] == 1
    assert after["total"] - before["total"] == 3
