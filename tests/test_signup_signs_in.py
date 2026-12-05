"""
A new user who types the right email code is signed in at once:
/signup/verify answers with the same sign-in details as /login (a token and
the user's details) and sets the sign-in cookies, so the website opens their
account instead of sending them to the sign-in page.
"""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import BackgroundTasks, HTTPException, Response

from api.routes.auth import signup
from api.routes.auth.login import ALGORITHM, SECRET_KEY
from database.pg_models import PendingSignup, User


def make_pending(db, email, code="123456"):
    """A signup waiting for its email code (what /signup leaves behind)."""
    pending = PendingSignup(
        email=email, name="New Builder", password_hash="hashed", confirm_password_hash="hashed",
        verification_code=code, code_expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
    )
    db.add(pending)
    db.commit()
    return pending


def test_the_right_code_signs_the_new_user_in(db, monkeypatch):
    # 1. No welcome email in tests.
    monkeypatch.setattr(signup.email_service, "send_welcome_email", lambda *a, **k: None)
    make_pending(db, "signs-in@test.local")
    response = Response()
    # 2. The right code.
    answer = signup.verify_signup(BackgroundTasks(), response, "signs-in@test.local", "123456", db)
    # 3. The account exists, and the answer carries a token for it.
    user = db.query(User).filter_by(email="signs-in@test.local").one()
    claims = jwt.decode(answer["access_token"], SECRET_KEY, algorithms=[ALGORITHM])
    assert claims["id"] == user.id and claims["sub"] == user.email
    assert answer["id"] == user.id and answer["email"] == user.email and answer["token_type"] == "bearer"
    # 4. The sign-in cookies are set, like /login does.
    cookies = response.headers.getlist("set-cookie")
    assert any(c.startswith("access_token=") for c in cookies)
    assert any(c.startswith("refresh_token=") for c in cookies)
    # 5. The old fields are still there.
    assert answer["user_id"] == user.id and answer["referral_code"]


def test_a_wrong_code_signs_nobody_in(db):
    make_pending(db, "wrong-code@test.local")
    response = Response()
    with pytest.raises(HTTPException) as refused:
        signup.verify_signup(BackgroundTasks(), response, "wrong-code@test.local", "000000", db)
    assert refused.value.status_code == 400
    assert not response.headers.getlist("set-cookie")
    assert db.query(User).filter_by(email="wrong-code@test.local").count() == 0
