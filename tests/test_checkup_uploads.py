"""
A check-up with uploaded pictures (api/routes/decision_engine/analyzer.py).

The bug: 4 screenshots were read by the vision model one after another,
holding up the whole server, before the reply started. The page gave up
after 2 minutes ("The server did not answer in time") and each retry read
them all again. Now:
  - the pictures are read at the same time, and a too-slow one is left out;
  - the reply starts (filler + "Reading your files") before they are read;
  - a retry with the same text and files joins the running check-up.

The vision model and the analyzer are faked; the rest runs against Postgres.
"""
import asyncio
import time
from unittest.mock import patch

from fastapi import BackgroundTasks
from starlette.requests import Request

from api.routes.decision_engine import analyzer as analyzer_route
from database.pg_models import CheckupUsage
from tests.test_checkup_limits import GatedAnalyzer, make_subscriber


class FakeVision:
    """Stands in for MultimodalHandler: reading a picture takes 0.5 s
    (3 s for one named slow.png); it 'finds' the file's name."""

    def __init__(self, **kwargs):
        pass

    def process_multimodal_query(self, user_query, image_bytes_list=None, document_bytes_list=None, **kwargs):
        images = []
        for _data, name in image_bytes_list or []:
            time.sleep(3 if name == "slow.png" else 0.5)
            images.append({"success": True, "text": f"seen {name}", "metadata": {"filename": name}})
        return {"extracted_content": {"images": images, "documents": []}}

    def _combine_context(self, user_query, found):
        return " | ".join(i["text"] for i in found["images"])


def test_pictures_are_read_at_the_same_time_and_a_slow_one_is_left_out(monkeypatch):
    monkeypatch.setattr("decision_engine.multimodal.handler.MultimodalHandler", FakeVision)
    monkeypatch.setattr(analyzer_route, "FILE_READ_SECONDS", 1.5)
    uploads = [(b"x", f"shot{i}.png", "image") for i in range(4)] + [(b"x", "slow.png", "image")]
    # 1. Five pictures: one after another this would take 5 s (+3 for the slow one).
    #    Timed inside the loop: what the check-up waits (the slow thread may
    #    still be finishing in the background after it was left out).
    async def timed():
        started = time.monotonic()
        result = await analyzer_route._read_uploads("Grow my agency", uploads)
        return result, time.monotonic() - started
    goal, took = asyncio.run(timed())
    # 2. Read together (well under 4 x 0.5 s + 3 s), the slow one left out.
    assert took < 2.5
    assert goal.startswith("Grow my agency")
    assert all(f"seen shot{i}.png" in goal for i in range(4))
    assert "slow.png" not in goal


def multipart_request(goal, files):
    """A POST like the page sends with files: business_goal + the files."""
    boundary = "lavooboundary"
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="business_goal"\r\n\r\n{goal}\r\n'.encode()]
    for name, data in files:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                     f'Content-Type: image/png\r\n\r\n'.encode() + data + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": "/",
                    "headers": [(b"content-type", f"multipart/form-data; boundary={boundary}".encode())]}, receive)


SHOTS = [("Screenshot 1.png", b"one"), ("Screenshot 2.png", b"two")]


def test_the_reply_starts_before_the_pictures_are_read_and_a_retry_joins_it(db):
    user = make_subscriber(db, "pro")
    analyzer = GatedAnalyzer()
    reading_may_end = None
    goals_seen = []

    async def slow_read(goal, uploads):
        """The vision model, slow: waits until the test lets it finish."""
        await reading_may_end.wait()
        goals_seen.append(goal)
        return goal + " [what the pictures show]"

    async def go():
        nonlocal reading_may_end
        reading_may_end = asyncio.Event()
        with patch.object(analyzer_route, "_read_uploads", slow_read), \
             patch("decision_engine.agentic_analyzer.create_analyzer", return_value=analyzer), \
             patch("decision_engine.founder_context.build_founder_context", return_value=""):
            # 1. The reply starts while the pictures are still being read:
            #    the filler, then "Reading your 2 files".
            first = await analyzer_route.analyze_business_goal_stream(
                multipart_request("Grow my agency", SHOTS), BackgroundTasks(), user, db)
            first_iter = first.body_iterator
            assert (await first_iter.__anext__()).startswith(":")
            assert "Reading your 2 files" in await first_iter.__anext__()
            # 2. The page gives up and sends the same text and files again: it joins.
            second = await analyzer_route.analyze_business_goal_stream(
                multipart_request("Grow my agency", SHOTS), BackgroundTasks(), user, db)

            async def read(it):
                return [chunk async for chunk in it]
            reader_one = asyncio.create_task(read(first_iter))
            reader_two = asyncio.create_task(read(second.body_iterator))
            await asyncio.sleep(0.05)
            # 3. The pictures are read, then the analysis finishes.
            reading_may_end.set()
            await asyncio.sleep(0.05)
            analyzer.gate.set()
            return await reader_one, await reader_two

    one, two = asyncio.run(go())
    # 4. Both pages get the result; the pictures were read once, one analysis, one check-up.
    assert any(c.startswith("event: result") for c in one)
    assert any(c.startswith("event: result") and "4343" in c for c in two)
    assert goals_seen == ["Grow my agency"]
    assert analyzer.runs == 1
    assert db.query(CheckupUsage).filter_by(user_id=user.id).count() == 1
