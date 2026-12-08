"""Unit tests for Customer Support Voice endpoints, prompt KB, and ticket safety."""

import asyncio
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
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

from api.routes.auth import login as auth_login  # noqa: F401 - initialize auth package before customer_service circular import
from api.routes.support import ai_support
from api.routes.support import customer_service as cs_routes
from database.pg_models import Ticket, TicketMessage, User, UserNotification


async def _inline_to_thread(fn, /, *args, **kwargs):
    return fn(*args, **kwargs)


def _run_async(coro):
    """Drive async endpoint coroutines inline without opening OS self-pipe sockets.
    A handler that is a plain `def` (database-only ones, December 2026) has already answered."""
    if not hasattr(coro, "send"):
        return coro
    with patch.object(asyncio, "to_thread", side_effect=_inline_to_thread):
        try:
            step = coro.send(None)
        except StopIteration as exc:
            return exc.value
        raise AssertionError(f"Unexpected Future suspension in unit test: {step!r}")


def _make_memory_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        User.__table__,
        Ticket.__table__,
        TicketMessage.__table__,
        UserNotification.__table__,
    ):
        table.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user(db, email: str, name: str, username: str, is_admin: bool = False) -> User:
    user = User(
        name=name,
        email=email,
        username=username,
        password="hashed-password",
        confirm_password="hashed-password",
        subscription_status="active",
        is_admin=is_admin,
        total_chops=100,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def test_voice_room_token_requires_livekit_env(monkeypatch):
    monkeypatch.delenv("LIVEKIT_URL", raising=False)
    monkeypatch.delenv("LIVEKIT_API_KEY", raising=False)
    monkeypatch.delenv("LIVEKIT_API_SECRET", raising=False)

    fake_user = SimpleNamespace(id=7, name="Ada Founder")
    with pytest.raises(HTTPException) as exc:
        _run_async(
            cs_routes.get_voice_room_token(
                cs_routes.VoiceTokenRequest(ticket_id=12),
                current_user=fake_user,
            )
        )
    assert exc.value.status_code == 503


def test_voice_room_token_generates_jwt_when_configured(monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://example.livekit.cloud")
    monkeypatch.setenv("LIVEKIT_API_KEY", "devkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "super-secret-key-for-livekit-testing-123456")

    fake_user = SimpleNamespace(id=7, name="Ada Founder")
    res = _run_async(
        cs_routes.get_voice_room_token(
            cs_routes.VoiceTokenRequest(ticket_id=42),
            current_user=fake_user,
        )
    )
    assert res["server_url"] == "wss://example.livekit.cloud"
    assert res["room_name"] == "support-ticket-42"
    assert res["identity"] == "user-7"
    assert isinstance(res["token"], str) and len(res["token"]) > 20


def test_clean_voice_reply_text_strips_think_markdown_and_dashes():
    raw = "<think>Check starter trial rules first.</think>\n**Starter** gives `1` check-up and a 3-day trial — try it today!"
    cleaned = cs_routes._clean_voice_reply_text(raw)
    assert "<think>" not in cleaned
    assert "Check starter trial rules first." not in cleaned
    assert "**" not in cleaned
    assert "`" not in cleaned
    assert "—" not in cleaned
    assert "Starter gives 1 check-up and a 3-day trial" in cleaned


def test_voice_chat_rejects_missing_or_foreign_ticket():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        owner = _seed_user(db, "owner@example.com", "Owner", "owner")
        intruder = _seed_user(db, "intruder@example.com", "Intruder", "intruder")
        ticket = Ticket(user_id=owner.id, issue="Login trouble", category="technical", status="open")
        db.add(ticket)
        db.commit()
        db.refresh(ticket)

        with pytest.raises(HTTPException) as exc_404:
            _run_async(
                cs_routes.process_voice_chat(
                    cs_routes.VoiceChatRequest(ticket_id=99999, user_speech="Hello?"),
                    db=db,
                    current_user=owner,
                )
            )
        assert exc_404.value.status_code == 404

        with pytest.raises(HTTPException) as exc_403:
            _run_async(
                cs_routes.process_voice_chat(
                    cs_routes.VoiceChatRequest(ticket_id=ticket.id, user_speech="Read my ticket"),
                    db=db,
                    current_user=intruder,
                )
            )
        assert exc_403.value.status_code == 403
    finally:
        db.close()


def test_voice_chat_uses_nvidia_primary_and_cleans_reply(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key")
    monkeypatch.delenv("XAI_API_KEY", raising=False)

    calls = []

    class _FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="<think>reason quietly</think>\n**Starter** includes one free check-up plus a 3-day full Premium trial."
                        )
                    )
                ]
            )

    class _FakeClient:
        def __init__(self, **kwargs):
            self.base_url = kwargs.get("base_url")
            self.chat = SimpleNamespace(completions=_FakeCompletions())

    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        user = _seed_user(db, "founder@example.com", "Founder", "founder")
        with patch("openai.OpenAI", side_effect=lambda **kw: _FakeClient(**kw)):
            res = _run_async(
                cs_routes.process_voice_chat(
                    cs_routes.VoiceChatRequest(
                        user_speech="What is included in Starter?",
                        conversation_history=[{"role": "user", "content": "Hi"}],
                    ),
                    db=db,
                    current_user=user,
                )
            )
        assert len(calls) == 1
        assert calls[0]["max_tokens"] == 900
        assert any(m.get("role") == "user" and m.get("content") == "Hi" for m in calls[0]["messages"])
        assert "<think>" not in res["reply"]
        assert "**" not in res["reply"]
        assert "3-day full Premium trial" in res["reply"]
        assert res["escalated"] is False
        assert res["ticket_id"] is None
    finally:
        db.close()


def test_voice_chat_falls_back_to_grok_when_nvidia_fails(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key")
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")

    client_bases = []

    class _FailingCompletions:
        def create(self, **kwargs):
            raise RuntimeError("NVIDIA unavailable")

    class _GrokCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Pro includes 4 full check-ups per month.")
                    )
                ]
            )

    def _fake_openai(**kwargs):
        base = kwargs.get("base_url", "")
        client_bases.append(base)
        if "nvidia" in base:
            return SimpleNamespace(chat=SimpleNamespace(completions=_FailingCompletions()))
        return SimpleNamespace(chat=SimpleNamespace(completions=_GrokCompletions()))

    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        user = _seed_user(db, "grok@example.com", "Grok User", "grokuser")
        with patch("openai.OpenAI", side_effect=_fake_openai):
            res = _run_async(
                cs_routes.process_voice_chat(
                    cs_routes.VoiceChatRequest(user_speech="How many check-ups does Pro get?"),
                    db=db,
                    current_user=user,
                )
            )
        assert len(client_bases) == 2
        assert any("nvidia" in base for base in client_bases)
        assert any("x.ai" in base for base in client_bases)
        assert res["reply"] == "Pro includes 4 full check-ups per month."
    finally:
        db.close()


def test_voice_chat_escalates_sensitive_issue_and_creates_ticket(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key")

    class _FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="I have flagged this billing issue and escalated it to our team."
                        )
                    )
                ]
            )

    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        user = _seed_user(db, "billing@example.com", "Billing User", "billinguser")
        with patch(
            "openai.OpenAI",
            return_value=SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions())),
        ):
            res = _run_async(
                cs_routes.process_voice_chat(
                    cs_routes.VoiceChatRequest(
                        ticket_id=None,
                        user_speech="I was charged twice for my subscription and need a refund.",
                    ),
                    db=db,
                    current_user=user,
                )
            )
        assert res["escalated"] is True
        assert isinstance(res["ticket_id"], int)
        created = db.query(Ticket).filter(Ticket.id == res["ticket_id"]).first()
        assert created is not None
        assert created.user_id == user.id
        assert created.category == "billing"
        assert created.status == "open"
    finally:
        db.close()


def test_save_voice_transcript_enforces_ownership_and_persists_once():
    SessionLocal = _make_memory_session_factory()
    db = SessionLocal()
    try:
        owner = _seed_user(db, "towner@example.com", "Ticket Owner", "towner")
        other = _seed_user(db, "tother@example.com", "Other User", "tother")
        ticket = Ticket(user_id=owner.id, issue="Voice call", category="general", status="open")
        db.add(ticket)
        db.commit()
        db.refresh(ticket)

        with pytest.raises(HTTPException) as exc_403:
            _run_async(
                cs_routes.save_voice_transcript(
                    cs_routes.VoiceTranscriptRequest(
                        ticket_id=ticket.id,
                        transcript="You: hi",
                        duration_seconds=30,
                    ),
                    db=db,
                    current_user=other,
                )
            )
        assert exc_403.value.status_code == 403

        transcript = "You: Need help with missions\nLavoo Support AI: Happy to help."
        res = _run_async(
            cs_routes.save_voice_transcript(
                cs_routes.VoiceTranscriptRequest(
                    ticket_id=ticket.id,
                    transcript=transcript,
                    duration_seconds=65,
                ),
                db=db,
                current_user=owner,
            )
        )
        assert res["status"] == "success"
        assert res["ticket_id"] == ticket.id

        rows = db.query(TicketMessage).filter(TicketMessage.ticket_id == ticket.id).all()
        assert len(rows) == 1
        assert rows[0].sender_id == owner.id
        assert rows[0].sender_role == "system"
        assert "01:05" in rows[0].message
        assert "Need help with missions" in rows[0].message
    finally:
        db.close()


def test_lavoo_knowledge_base_uses_updated_3_day_trial():
    assert "3-day full Premium trial" in ai_support.LAVOO_KNOWLEDGE_BASE
    assert "7-day trial" not in ai_support.LAVOO_KNOWLEDGE_BASE
    assert "7-day full" not in ai_support.LAVOO_KNOWLEDGE_BASE
    assert "$29" not in ai_support.LAVOO_KNOWLEDGE_BASE
    assert "$79" not in ai_support.LAVOO_KNOWLEDGE_BASE
