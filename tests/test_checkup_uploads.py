"""
A check-up with uploaded pictures and documents (api/routes/decision_engine/analyzer.py).

The bugs:
  - 4 screenshots were read one after another, holding up the whole server,
    before the reply started; the page gave up after 2 minutes;
  - then a picture slower than 120 s was left out;
  - the server never used the vision model (no key was passed), and PDF,
    Word, Excel and CSV files could not be read at all;
  - with many files the joined text was cut at 50,000 characters, so the
    last pictures were lost.
Now every file is read, at the same time, with retries; one that still
cannot be read is named; the reply starts before they are read; a retry
with the same text and files joins the running check-up.

The vision model and the analyzer are faked; the rest runs against Postgres.
"""
import asyncio
import io
import time
from unittest.mock import patch

from fastapi import BackgroundTasks
from starlette.requests import Request

from api.routes.decision_engine import analyzer as analyzer_route
from database.pg_models import CheckupUsage
from decision_engine.multimodal import handler as handler_module
from tests.test_checkup_limits import GatedAnalyzer, make_subscriber


class FakeVision:
    """Stands in for the vision model: reading a picture takes 0.5 s.
    slow.png hangs on its first try; broken.png never reads.
    tries counts the calls per picture (and model)."""

    tries = []

    def read_picture(self, data, filename, user_query="", model=None):
        FakeVision.tries.append((filename, model))
        if filename == "broken.png":
            return {"success": False, "text": "", "error": "model error"}
        if filename == "slow.png" and sum(1 for n, _ in FakeVision.tries if n == "slow.png") == 1:
            time.sleep(3)  # longer than the (shortened) time limit
        else:
            time.sleep(0.5)
        return {"success": True, "text": f"seen {filename}", "metadata": {"filename": filename}}


def read_with_fake_vision(monkeypatch, uploads, tries=None):
    """_read_uploads with the fake vision model; returns (goal, seconds waited)."""
    FakeVision.tries = []
    monkeypatch.setattr(handler_module.MultimodalHandler, "read_picture", FakeVision.read_picture)
    monkeypatch.setattr(handler_module.MultimodalHandler, "__init__", lambda self, **kw: None)
    if tries:
        monkeypatch.setattr(analyzer_route, "PICTURE_TRIES", tries)

    # Timed inside the loop: what the check-up waits.
    async def timed():
        started = time.monotonic()
        goal = await analyzer_route._read_uploads("Grow my agency", uploads)
        return goal, time.monotonic() - started
    return asyncio.run(timed())


def test_pictures_are_read_at_the_same_time_and_a_slow_one_is_retried_and_kept(monkeypatch):
    uploads = [(b"x", f"shot{i}.png", "image") for i in range(4)] + [(b"x", "slow.png", "image")]
    # 1. Five pictures; slow.png hangs on its first try (limit 1.5 s), then reads.
    goal, took = read_with_fake_vision(monkeypatch, uploads, tries=(("fast", 1.5), ("fast", 1.5), ("careful", 3)))
    # 2. Read together (one after another: 5 x 0.5 s + 3 s), slow.png kept.
    assert took < 2.8
    assert goal.startswith("Grow my agency")
    assert all(f"seen shot{i}.png" in goal for i in range(4))
    assert "seen slow.png" in goal
    assert [m for n, m in FakeVision.tries if n == "slow.png"] == ["fast", "fast"]


def test_a_picture_that_never_reads_gets_3_tries_and_is_named(monkeypatch):
    uploads = [(b"x", "shot.png", "image"), (b"x", "broken.png", "image")]
    goal, _ = read_with_fake_vision(monkeypatch, uploads, tries=(("fast", 2), ("fast", 2), ("careful", 2)))
    # 1. Three tries, the last on the careful model.
    assert [m for n, m in FakeVision.tries if n == "broken.png"] == ["fast", "fast", "careful"]
    # 2. The check-up still sees the other picture, and is told this one exists.
    assert "seen shot.png" in goal
    assert "broken.png" in goal and "could not be read" in goal


def test_a_slow_picture_gets_a_second_copy_and_the_first_answer_wins(monkeypatch):
    # 1. slow.png's first try hangs 3 s (inside its 10 s limit); a second
    #    copy is sent after 0.5 s (25 s in real use).
    monkeypatch.setattr(analyzer_route, "PICTURE_SECOND_COPY_SECONDS", 0.5)
    uploads = [(b"x", "slow.png", "image")]
    goal, took = read_with_fake_vision(monkeypatch, uploads, tries=(("fast", 10), ("fast", 10), ("careful", 10)))
    # 2. The second copy answered at about 1 s, without waiting for the first,
    #    and the careful model was never needed.
    assert "seen slow.png" in goal
    assert took < 2
    assert [m for n, m in FakeVision.tries if n == "slow.png"] == ["fast", "fast"]


def test_many_pictures_are_all_kept(monkeypatch):
    # 1. 30 pictures with long answers (3,000 characters each, 90,000 in all,
    #    over the 50,000 limit): the old way cut off the last ones.
    def long_read(self, data, filename, user_query="", model=None):
        return {"success": True, "text": f"seen {filename} " + "x" * 3000, "metadata": {"filename": filename}}
    monkeypatch.setattr(handler_module.MultimodalHandler, "read_picture", long_read)
    monkeypatch.setattr(handler_module.MultimodalHandler, "__init__", lambda self, **kw: None)
    uploads = [(b"x", f"shot{i}.png", "image") for i in range(30)]
    goal = asyncio.run(analyzer_route._read_uploads("Grow my agency", uploads))
    # 2. Every picture is in it, each trimmed to its share.
    assert all(f"seen shot{i}.png" in goal for i in range(30))
    assert len(goal) < 52_000


def test_documents_are_read():
    # 1. A CSV, an Excel workbook and a Word document.
    import docx
    import pandas as pd
    workbook = io.BytesIO()
    pd.DataFrame({"month": ["Jan"], "revenue": [4343]}).to_excel(workbook, index=False)
    word = io.BytesIO()
    page = docx.Document()
    page.add_paragraph("Our churn rate is 7 percent and rising every month.")
    page.save(word)
    uploads = [(b"month,revenue\nFeb,5151\n", "sales.csv", "document"),
               (workbook.getvalue(), "sales.xlsx", "document"),
               (word.getvalue(), "notes.docx", "document")]
    # 2. What each one says is in the goal.
    goal = asyncio.run(analyzer_route._read_uploads("Grow my agency", uploads))
    assert "5151" in goal and "4343" in goal and "churn rate is 7 percent" in goal


def test_the_vision_key_comes_from_the_environment(monkeypatch):
    # The check-up builds the handler without a key: it must still use vision.
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    assert handler_module.MultimodalHandler().xai_api_key == "test-key"


def test_a_big_picture_is_sent_smaller():
    from PIL import Image
    big = io.BytesIO()
    Image.new("RGBA", (4000, 3000), "white").save(big, "PNG")
    small = Image.open(io.BytesIO(handler_module.shrink_picture(big.getvalue())))
    assert small.format == "JPEG" and max(small.size) == 2048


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

    async def slow_read(goal, uploads, on_progress=None, raw=False):
        """The vision model, slow: waits until the test lets it finish.
        raw=True (version 3.5): each picture's notes, for Step 2."""
        await reading_may_end.wait()
        goals_seen.append(goal)
        if raw:
            return [("image", {"success": True, "text": "what the picture shows", "metadata": {"filename": name}})
                    for name, _data in SHOTS]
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
