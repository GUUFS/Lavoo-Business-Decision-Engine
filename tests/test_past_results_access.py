"""
Tests: after a subscription ends, a user can still read their own past
check-up results and keep doing their Missions (tick off days, reflections,
comments), but cannot run a new check-up or call the LLM again
(api/routes/dependencies.py, OWN_CHECKUP_ROUTES).

The real routes are used (mounted as api/main.py mounts them), so a change
to an address that would silently lock results again is caught here.
"""
import itertools
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from api.routes.decision_engine import analyzer
from api.routes.dependencies import subscriber_or_ad_checkup_owner
from api.routes.user import missions
from database.pg_models import User

_ids = itertools.count(1)

# The app's routes, mounted the same way as api/main.py.
_app = FastAPI()
_app.include_router(analyzer.router)
_app.include_router(missions.router, prefix="/api")


def _route(path: str, method: str):
    """The real route for this address pattern and method."""
    for r in _app.routes:
        if getattr(r, "path", None) == path and method in getattr(r, "methods", set()):
            return r
    raise AssertionError(f"no route {method} {path}")


def _request(path: str, method: str = "GET", analysis_id: int = 1) -> Request:
    """A request that FastAPI matched to that route."""
    scope = {"type": "http", "method": method, "path": path, "headers": [],
             "route": _route(path, method), "path_params": {"analysis_id": str(analysis_id)}}
    return Request(scope)


def expired_user(db):
    """An account whose subscription ended long ago (no trial either)."""
    n = next(_ids)
    user = User(name=f"Lapsed {n}", email=f"lapsed{n}-{datetime.now().timestamp()}@test.local",
                password="x", confirm_password="x", subscription_status="expired")
    db.add(user)
    db.commit()
    user.created_at = datetime.now(UTC) - timedelta(days=400)
    db.commit()
    return user


@pytest.mark.parametrize("path,method", [
    ("/api/business/analyses", "GET"),
    ("/api/business/analyses/{analysis_id}", "GET"),
    ("/api/missions", "GET"),
    ("/api/missions/active", "GET"),
    ("/api/missions/{analysis_id}", "GET"),
    ("/api/missions/{analysis_id}/activate", "POST"),
    ("/api/missions/{analysis_id}/adjust", "POST"),
    ("/api/missions/{analysis_id}/steps/{step_number}/complete", "POST"),
    ("/api/missions/{analysis_id}/roadmap-comment", "POST"),
    ("/api/missions/{analysis_id}/roadmap-comment/{comment_id}", "DELETE"),
])
def test_an_expired_user_can_still_use_past_checkups(db, path, method):
    user = expired_user(db)
    assert subscriber_or_ad_checkup_owner(_request(path, method), user, db) is user


@pytest.mark.parametrize("path,method", [
    ("/api/business/analyze", "POST"),                                   # run a check-up
    ("/api/business/analyze/stream", "POST"),                            # run a check-up (streamed)
    ("/api/business/clarify", "POST"),                                   # start a check-up
    ("/api/business/checkups/allowance", "GET"),                         # check-ups left (would mislead)
    ("/api/business/analyses/{analysis_id}", "DELETE"),                  # not part of using it
    ("/api/missions/{analysis_id}/voo-insight/refresh", "POST"),         # calls the LLM again
])
def test_an_expired_user_cannot_run_a_new_checkup(db, path, method):
    user = expired_user(db)
    with pytest.raises(HTTPException) as refused:
        subscriber_or_ad_checkup_owner(_request(path, method), user, db)
    assert refused.value.status_code == 403
