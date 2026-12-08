"""
Code integrity: catches the mistakes that only show when a page is opened.

On 8 December 2026 a merge dropped two import lines from
api/routes/community/community.py. Every Build Room post page then failed
with NameError("name 'is_indexable' is not defined"), and Voo's fast reply
failed quietly (asyncio). The tests passed, because none opened that page.

  1. No file uses a name that is never defined or imported (pyflakes reads
     every file without running it, so every page is covered).
  2. The public Build Room post page answers.
"""
import asyncio
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

BACKEND = Path(__file__).resolve().parents[1]
# The folders with the app's own code (not tests, scripts or old examples).
CODE_FOLDERS = ["api", "decision_engine", "subscriptions", "emailing", "database"]
# Example files that are never imported by the app.
NOT_APP_CODE = ("decision_engine/multimodal/example_usage.py",)


def test_no_file_uses_a_name_that_is_never_defined():
    pytest.importorskip("pyflakes")
    # 1. Read every file of the app's code.
    found = subprocess.run([sys.executable, "-m", "pyflakes", *CODE_FOLDERS], cwd=BACKEND,
                           capture_output=True, text=True).stdout.splitlines()
    # 2. Only the mistakes that break a page when it runs.
    broken = [line for line in found if "undefined name" in line and not line.startswith(NOT_APP_CODE)]
    assert broken == [], "Names used but never defined or imported:\n" + "\n".join(broken)


def test_the_public_build_room_post_page_answers(db):
    from api.routes.community import community
    from tests.test_seo_tickets_2 import make_post, make_user

    post = make_post(db, make_user(db), content="How I priced my cakes. " * 40)
    db.commit()
    with patch.object(community, "get_cached", new=AsyncMock(return_value=None)), \
         patch.object(community, "set_cached", new=AsyncMock()):
        answer = asyncio.run(community.get_public_discussion(post.id, db))
    data = answer.get("data", answer)
    assert data["id"] == post.id and "indexable" in data
