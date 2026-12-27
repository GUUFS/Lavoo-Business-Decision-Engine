from datetime import UTC, datetime
import os
import sys
from types import ModuleType

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

if "database.pg_connections" not in sys.modules and not os.getenv("TEST_DATABASE_URL"):
    os.environ.setdefault("SECRET_KEY", "test-only-secret")
    _sqlite_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _sqlite_session_local = sessionmaker(autocommit=False, autoflush=False, bind=_sqlite_engine)
    _pg_stub = ModuleType("database.pg_connections")
    _pg_stub.Base = declarative_base()
    _pg_stub.engine = _sqlite_engine
    _pg_stub.SessionLocal = _sqlite_session_local
    _pg_stub.init_db = lambda: None
    _pg_stub.get_db_info = lambda: {"type": "sqlite", "host": "memory"}

    def _stub_get_db():
        db = _sqlite_session_local()
        try:
            yield db
        finally:
            db.close()

    _pg_stub.get_db = _stub_get_db
    sys.modules["database.pg_connections"] = _pg_stub

from api.routes.signals import signals as signals_routes
from database.pg_models import Signal, SignalLike, User
from tests.handler_call import run_handler


def _make_signal_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in (User.__table__, Signal.__table__, SignalLike.__table__):
        tbl.create(bind=engine, checkfirst=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return Session()


def test_signal_cook_awards_zero_chops_and_preserves_edit_date():
    db = _make_signal_db()
    edited_at = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    author = User(
        name="Editorial",
        email="ed@signal-dec23.test",
        password="x",
        confirm_password="x",
        total_chops=50,
    )
    reader = User(
        name="Reader",
        email="reader@signal-dec23.test",
        password="x",
        confirm_password="x",
        total_chops=20,
        signal_like_chops=0,
    )
    db.add_all([author, reader])
    db.flush()

    post = Signal(
        author_id=author.id,
        title="Price the problem, not the hours",
        slug="price-the-problem-test",
        excerpt="Stop selling hours when clients buy outcomes.",
        content="<p>Full briefing content here.</p>",
        status="published",
        published_at=edited_at,
        updated_at=edited_at,
        like_count=0,
    )
    db.add(post)
    db.flush()

    # Cook post -> 0 Chops awarded to clicker or author
    cook_res = run_handler(signals_routes.toggle_like(post.id, reader, db))
    db.refresh(post)
    db.refresh(reader)
    db.refresh(author)
    assert cook_res["liked"] is True
    assert cook_res["like_count"] == 1
    assert cook_res["chops_awarded"] == 0
    assert cook_res["message"] == "Marked as cooked."
    assert reader.total_chops == 20
    assert reader.signal_like_chops == 0
    assert author.total_chops == 50
    assert post.updated_at.replace(tzinfo=None) == edited_at.replace(tzinfo=None)

    # Un-cook -> count returns to 0 and Chops stay unchanged
    uncook_res = run_handler(signals_routes.toggle_like(post.id, reader, db))
    db.refresh(post)
    db.refresh(reader)
    assert uncook_res["liked"] is False
    assert uncook_res["like_count"] == 0
    assert uncook_res["message"] == "Removed cook."
    assert reader.total_chops == 20


def test_crisp_daily_line_and_speech_script_cleaning():
    db = _make_signal_db()
    author = User(
        name="Mod",
        email="mod@signal-dec23.test",
        password="x",
        confirm_password="x",
    )
    db.add(author)
    db.flush()

    long_thesis = (
        "This intentionally long opening thesis has far too many words for a desktop hero headline so it needs trimming cleanly."
    )
    post = Signal(
        author_id=author.id,
        title="Audit your week",
        slug="audit-your-week-test",
        excerpt="Measure real output instead of busywork.",
        content=(
            "<h2>Step One</h2><p>Stop quoting links like https://example.com/secret-path directly. "
            "Read [the breakdown](https://lavoo.io/l/thesignal) instead.</p>"
            "::signal{id=9}"
        ),
        editorial_meta={"key_line": long_thesis, "decision": "Cut low-margin work first."},
        status="published",
    )
    db.add(post)
    db.flush()

    crisp = signals_routes._crisp_daily_line(post)
    assert len(crisp) <= 85

    script = signals_routes.build_signal_speech_text(post)
    assert "Audit your week." in script
    assert "Measure real output instead of busywork." in script
    assert "Cut low-margin work first." in script
    assert "Step One." in script
    assert "https://" not in script
    assert "::signal" not in script
    assert "the breakdown" in script


def test_signal_audio_edge_tts_caches_mp3_and_handles_missing(tmp_path, monkeypatch):
    db = _make_signal_db()
    monkeypatch.setattr(signals_routes, "_SIGNAL_AUDIO_CACHE_DIR", tmp_path)
    signals_routes._SIGNAL_AUDIO_LOCKS.clear()

    author = User(
        name="AudioMod",
        email="audio@signal-dec23.test",
        password="x",
        confirm_password="x",
    )
    db.add(author)
    db.flush()

    draft_post = Signal(
        author_id=author.id,
        title="Unpublished Draft",
        slug="draft-audio-test",
        content="<p>Not public yet.</p>",
        status="draft",
    )
    pub_post = Signal(
        author_id=author.id,
        title="Calm Operator Audio",
        slug="calm-operator-audio-test",
        content="<p>Keep your cash cycle tight and predictable.</p>",
        status="published",
    )
    db.add_all([draft_post, pub_post])
    db.flush()

    # Draft returns 404
    with pytest.raises(HTTPException) as exc404:
        run_handler(signals_routes.get_signal_audio(draft_post.id, voice=None, db=db))
    assert exc404.value.status_code == 404

    calls = {"count": 0}

    class FakeCommunicate:
        def __init__(self, text, voice=None):
            calls["count"] += 1
            self.voice = voice

        async def stream(self):
            yield {"type": "audio", "data": b"ID3-FAKE-MP3-BYTES"}

    fake_mod = ModuleType("edge_tts")
    fake_mod.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake_mod)

    resp1 = run_handler(signals_routes.get_signal_audio(pub_post.id, voice=None, db=db))
    assert resp1.media_type == "audio/mpeg"
    assert resp1.body == b"ID3-FAKE-MP3-BYTES"
    assert calls["count"] == 1

    # Second call uses disk cache instead of calling edge_tts again
    resp2 = run_handler(signals_routes.get_signal_audio(pub_post.id, voice=None, db=db))
    assert resp2.body == b"ID3-FAKE-MP3-BYTES"
    assert calls["count"] == 1
