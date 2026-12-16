"""
Tests: after a subscription ends, a user can still READ their own past
check-up results, but cannot run a new check-up or act on Missions
(api/routes/dependencies.py, reads_own_past_results).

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


@pytest.mark.parametrize("path", [
    "/api/business/analyses",
    "/api/business/analyses/{analysis_id}",
    "/api/missions/{analysis_id}",
])
def test_an_expired_user_can_still_read_past_results(db, path):
    user = expired_user(db)
    assert subscriber_or_ad_checkup_owner(_request(path), user, db) is user


@pytest.mark.parametrize("path,method", [
    ("/api/business/analyze", "POST"),                                   # run a check-up
    ("/api/business/analyze/stream", "POST"),                            # run a check-up (streamed)
    ("/api/business/clarify", "POST"),                                   # start a check-up
    ("/api/business/checkups/allowance", "GET"),                         # check-ups left (would mislead)
    ("/api/business/analyses/{analysis_id}", "DELETE"),                  # not a read
    ("/api/missions/{analysis_id}/activate", "POST"),                    # start Missions
    ("/api/missions/{analysis_id}/steps/{step_number}/complete", "POST"),  # do a Mission
    ("/api/missions/active", "GET"),                                     # live Missions, not a past result
])
def test_an_expired_user_cannot_run_or_change_anything(db, path, method):
    user = expired_user(db)
    with pytest.raises(HTTPException) as refused:
        subscriber_or_ad_checkup_owner(_request(path, method), user, db)
    assert refused.value.status_code == 403
