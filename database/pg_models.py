# db/pg_models.py
"""
PostgreSQL database models - works with both PostgreSQL and SQLite.
This file contains all ORM models for the application.
"""

from pydantic import BaseModel, ConfigDict, EmailStr
from sqlalchemy import Column, Date, DateTime, Float, Integer, String, Text, ForeignKey, JSON, Boolean, DECIMAL, Enum, Numeric, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID, INET, JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import deferred, relationship, synonym
from sqlalchemy.sql import func
from sqlalchemy.sql.sqltypes import VARCHAR
from datetime import datetime, timezone
from decimal import Decimal

from .pg_connections import Base

import enum
from uuid import uuid4
from typing import Optional, List, Dict

class UserRole(enum.Enum):
    """Community role for a user. Maps to User.role (stored as plain string).
    Staff is a SEPARATE flag (User.is_staff), not a third value here — a
    user can be both moderator and staff at once, which a single-select
    column can't represent."""
    NORMAL = "normal_user"
    MODERATOR = "moderator"

class User(Base):
    """
    User model for authentication and user management.
    Stores user account information.
    """

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=False)
    password = Column(String(255), nullable=False)  # Hashed password
    confirm_password = Column(String(255), nullable=False)  # For validation
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Password reset fields
    password_reset_token = Column(String(255), nullable=True, unique=True)
    password_reset_expires = Column(DateTime(timezone=True), nullable=True)
    password_reset_used_at = Column(DateTime(timezone=True), nullable=True)

    # Chops system (Clinton's feature)
    total_chops = Column(Integer, default=0)
    alert_reading_chops = Column(Integer, default=0)
    alert_sharing_chops = Column(Integer, default=0)
    insight_reading_chops = Column(Integer, default=0)
    insight_sharing_chops = Column(Integer, default=0)
    referral_chops = Column(Integer, default=0)
    referral_count = Column(Integer, default=0)
    signal_like_chops = Column(Integer, default=0)
    signal_comment_chops = Column(Integer, default=0)

    # Admin, bot, and subscription
    is_admin = Column(Boolean, default=False)
    is_bot = Column(Boolean, default=False, server_default="false")
    # A team member's account used for testing (version 3.5 prompt pack):
    # its check-ups stay saved, but are kept out of the micromodel's trusted
    # examples and out of the dashboard counts (clarity_engine.NOT_TEST_SQL).
    is_test_account = Column(Boolean, default=False, server_default="false", nullable=False)
    is_partner = Column(Boolean, default=False)   # partners/staff receive 50% payout; display shows 40% — a COMMISSION-RATE flag, unrelated to is_staff below
    # Set on the admin Permissions page (subscriptions/partner_service.py):
    # the day they became a partner, and the end of the free Premium that
    # comes with it (6 calendar months from partner_since).
    partner_since = Column(DateTime(timezone=True), nullable=True)
    partner_premium_until = Column(DateTime(timezone=True), nullable=True)
    # Premium forever, without paying (subscriptions/lifetime_premium.py).
    lifetime_premium = Column(Boolean, default=False, server_default="false", nullable=False)
    is_active = Column(Boolean, default=True)
    user_status = Column(String(20), server_default="active", nullable=False)

    # A Lavoo team member — elevated trust/visibility (shown as a badge on
    # their profile), with NO admin panel access and NO effect on commission
    # rate. Independent of is_admin and is_partner (do not confuse this with
    # is_partner above, an unrelated 50%-payout flag), and independent of
    # role below too — a user can be moderator AND staff at once, so this is
    # its own flag rather than a third value of that single-select column.
    is_staff = Column(Boolean, default=False)

    # Admin team (api/services/admin_access.py): which admin role this
    # admin has (what they may see and do in the admin panel), and their job
    # title ("Backend Developer", "CFO"). An admin with no role is an Owner
    # (full access), so the original admin keeps working as before.
    admin_role_id = Column(Integer, ForeignKey("admin_roles.id", ondelete="RESTRICT"), nullable=True, index=True)
    admin_title = Column(String(120), nullable=True)

    # Community role — distinct from is_admin (platform access vs. community standing).
    # Valid values: UserRole.NORMAL ("normal_user"), UserRole.MODERATOR ("moderator").
    role = Column(String(20), nullable=False, server_default=UserRole.NORMAL.value, default=UserRole.NORMAL.value)

    last_login = Column(DateTime(timezone=True), nullable=True)

    # Daily login streak (Lavoo chops): consecutive calendar days logged in.
    # Resets to 0 the moment a 7-day streak is rewarded (next login starts a
    # fresh cycle at 1); also resets to 0/1 if a day is missed.
    login_streak = Column(Integer, default=0)
    login_streak_date = Column(Date, nullable=True)

    subscription_status = Column(String, default="Free")
    subscription_plan = Column(String, nullable=True)

    # Referral system (Clinton's feature)
    referral_code = Column(String, unique=True, index=True)
    referrer_code = Column(String, nullable=True)

    # User profile fields
    department = Column(String(100), nullable=True)
    location = Column(String(100), nullable=True)
    bio = Column(Text, nullable=True)
    two_factor_enabled = Column(Boolean, default=False)
    email_notifications = Column(Boolean, default=True)
    share_reflections = Column(Boolean, default=True, server_default="true")

    # Beta and Stripe Columns
    is_beta_user = Column(Boolean, default=False)
    beta_joined_at = Column(DateTime(timezone=True), nullable=True)
    grace_period_ends_at = Column(DateTime(timezone=True), nullable=True)
    stripe_customer_id = Column(String(255), nullable=True)
    stripe_payment_method_id = Column(String(255), nullable=True)
    card_last4 = Column(String(4), nullable=True)
    card_brand = Column(String(50), nullable=True)
    card_exp_month = Column(Integer, nullable=True)
    card_exp_year = Column(Integer, nullable=True)
    card_saved_at = Column(DateTime(timezone=True), nullable=True)
    subscription_expires_at = Column(DateTime(timezone=True), nullable=True)
    # Flutterwave card token — captured from data.card.token in the verify
    # response so the card can be charged off-session for renewals.
    flutterwave_card_token = Column(String(500), nullable=True)
    # The customer ticked "Save my card and renew automatically" on their
    # latest payment (subscriptions/card_consent.py). Off = no card is kept
    # and nothing is ever charged without them.
    auto_renew = Column(Boolean, nullable=False, default=False, server_default="false")
    # When their Stripe subscriptions were last set not to renew by themselves
    # (card_consent.sweep_unconsented); empty = still to check.
    renewals_stopped_at = Column(DateTime(timezone=True), nullable=True)
    # Founding members: everyone who paid a founding price (any payment
    # before SystemSettings.founding_monthly_ends_at). founding_number is
    # their place in line (1 = first). See subscriptions/founding.py.
    is_founding_member = Column(Boolean, default=False, server_default="false")
    founding_number = Column(Integer, nullable=True, unique=True)
    founding_member_at = Column(DateTime(timezone=True), nullable=True)
    # What a beta user picked when saving their card (charged at launch by
    # subscriptions/beta_billing.py). subscription_plan holds the period.
    preferred_currency = Column(String(3), nullable=True)
    preferred_plan_tier = Column(String(20), nullable=True)
    # Which ad brought this person (copied from their ad check-up when they claim it).
    utm_source = Column(String(100), nullable=True)
    utm_campaign = Column(String(150), nullable=True)
    # First-touch signup channel used by the admin acquisition report.
    # facebook_ad | referral | normal_signup
    acquisition_source = Column(String(32), nullable=False, default="normal_signup", server_default="normal_signup")
    # The page the account was made on: register (lavoo.io/register) or
    # checkup (the ad check-up page's Sign up tab). Empty for older accounts.
    signup_page = Column(String(16), nullable=True)

    # Business profile fields
    company_name = Column(String(255), nullable=True)
    industry = Column(String(100), nullable=True)
    avatar_url = Column(Text, nullable=True)

    # Refined Profile & Privacy Fields
    username = Column(String(100), unique=True, index=True, nullable=True)
    pinned_profile_post_ids = Column(JSON, nullable=True, default=list)
    hide_public_metrics = Column(Boolean, default=False)
    expertise = Column(JSON, nullable=True, default=list)
    open_to = Column(JSON, nullable=True, default=list)
    recent_wins = Column(JSON, nullable=True, default=list)
    current_goal = Column(Text, nullable=True)
    venture_stage = Column(String(100), nullable=True)

    # User Settings and Metadata
    user_metadata = Column(JSON, nullable=True)  # Stores user settings, preferences, and other metadata

    # Relationships
    subscriptions = relationship("Subscriptions", back_populates="user")
    tickets = relationship("Ticket", back_populates="user")
    user_alerts = relationship("UserAlert", back_populates="user")
    user_insights = relationship("UserInsight", back_populates="user")
    pinned_insights = relationship("UserPinnedInsight", back_populates="user")
    pinned_alerts = relationship("UserPinnedAlert", back_populates="user")
    referrals = relationship("Referral", foreign_keys="Referral.referrer_id", back_populates="referrer")
    referred_by = relationship("Referral", foreign_keys="Referral.referred_user_id", back_populates="referred_user")
    commissions_earned = relationship("Commission", foreign_keys="Commission.user_id", back_populates="user")
    payouts = relationship("Payout", back_populates="user")
    payout_account = relationship("PayoutAccount", back_populates="user", uselist=False)
    user_missions = relationship("UserMission", cascade="all, delete-orphan")
    settings = relationship("UserSettings", uselist=False, cascade="all, delete-orphan")



class AITool(Base):
    """
    AI Tool model for storing the catalog of AI tools.
    This replaces the CSV file with database storage.
    """

    __tablename__ = "ai_tools"

    id = Column(Integer, primary_key=True, index=True)

    # Basic Information
    name = Column(String(255), unique=True, index=True, nullable=False)
    url = Column(String(500))
    description = Column(Text, nullable=False)
    summary = Column(Text)

    # Categorization
    main_category = Column(String(255), index=True)
    sub_category = Column(String(255), index=True)
    ai_categories = Column(Text)  # JSON string of categories

    # Pricing and Ratings
    pricing = Column(Text)
    ratings = Column(Float, default=0.0)

    # Features
    key_features = Column(Text)  # JSON string of features
    pros = Column(Text)  # Pipe-separated list
    cons = Column(Text)  # Pipe-separated list

    # Usage Information
    who_should_use = Column(Text)  # JSON string of use cases
    compatibility_integration = Column(Text)  # JSON string of integrations

    # Where the row came from: "catalog" (the original list) or "discovered"
    # (added by decision_engine/tool_discovery.py from an analysis).
    source = Column(String(40), default="catalog", server_default="catalog", nullable=True)

    # Vector embedding for semantic search (pgvector, 384 dims).
    # Populated by scripts/generate_tool_embeddings.py (or on import via cache clear + reload).
    # Used by decision_engine/vector_recommender.py and generate script.
    # We store/assign as "[0.123, -0.45, ...]" string; Postgres vector type handles it.
    embedding = Column("embedding", nullable=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class ToolDiscovery(Base):
    """One tool name an analysis suggested that the catalog didn't have, and
    what decision_engine/tool_discovery.py did about it: added, already in
    the catalog, rejected, not found, or failed (with the reason in words)."""

    __tablename__ = "tool_discoveries"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)                       # as the analysis wrote it
    name_key = Column(String(255), unique=True, index=True, nullable=False)  # lower case, one row per tool
    status = Column(String(30), nullable=False, default="pending", index=True)
    reason = Column(Text, nullable=True)                             # why it ended in that status
    times_suggested = Column(Integer, nullable=False, default=1)
    attempts = Column(Integer, nullable=False, default=0)
    website = Column(String(500), nullable=True)                     # the official site its columns came from
    directory = Column(String(40), nullable=True)                    # "wikidata" or "website"
    directory_url = Column(String(500), nullable=True)               # the directory entry, when there is one
    tool_id = Column(Integer, ForeignKey("ai_tools.id", ondelete="SET NULL"), nullable=True)
    first_analysis_id = Column(Integer, nullable=True)
    last_analysis_id = Column(Integer, nullable=True)
    # Analyses whose saved result got this tool's website link written in (tool_discovery.link_into_analyses).
    linked_analyses = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)


class ClarityCorpus(Base):
    """
    The zero-LLM clarifying-questions engine's reference corpus (see
    decision_engine/clarity_engine.py). Each row is one real or
    LLM-generated example of a business submission, what gap-types it had,
    and what clarifying questions (if any) were judged appropriate for it.
    At runtime a new submission is matched against this corpus by embedding
    similarity (nearest neighbors) rather than calling an LLM — the LLM's
    judgment is baked into these rows ahead of time (source='llm_seed' /
    'llm_teacher'), not invoked per request.

    source: 'llm_seed' (bootstrap), 'llm_teacher' (periodic low-confidence
        enrichment job), or 'live' (a real user submission, logged at
        decision time).
    outcome: for source='live' rows where questions were actually shown —
        'answered' or 'skipped', filled in once known (see /analyze's
        clarity_corpus_id handling). Null until then, and always null for
        llm_seed/llm_teacher rows and for live rows where no clarification
        was triggered.
    confidence: the top neighbor-similarity score this row's OWN decision
        was made with (null for llm_seed/llm_teacher rows, which ARE the
        precedent rather than a lookup against it). Low-confidence live
        rows are what the periodic teacher job prioritizes for enrichment.
    """
    __tablename__ = "clarity_corpus"

    id = Column(Integer, primary_key=True, index=True)
    submission_text = Column(Text, nullable=False)
    # Same raw-Column pattern as AITool.embedding above — Postgres's
    # vector(384) type handles the "[0.1,-0.2,...]" string we assign.
    embedding = Column("embedding", nullable=True)
    needs_clarification = Column(Boolean, nullable=False, default=False)
    gap_types = Column(JSON, nullable=False, default=list)
    questions = Column(JSON, nullable=False, default=list)
    source = Column(String(20), nullable=False)
    outcome = Column(String(20), nullable=True)
    confidence = Column(Float, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Why the micromodel decided what it did (facts found, step notes).
    reasoning = Column(JSON, nullable=True)
    # How it decided: 'neighbor' (copied a similar example), 'blend'
    # (its own thinking with an example's wording), or 'reasoner' (its own
    # thinking only).
    decision_path = Column(String(20), nullable=True)
    # The user's answers: [{"question", "answer"}].
    answers = Column(JSON, nullable=True)
    # When the LLM checked this decision, and whether it agreed.
    teacher_reviewed_at = Column(DateTime(timezone=True), nullable=True)
    teacher_agreed = Column(Boolean, nullable=True)
    # Which diagnosis (business_analyses row) this checkup produced. Lets us
    # see whether asking questions led to better advice.
    analysis_id = Column(Integer, ForeignKey("business_analyses.id", ondelete="SET NULL"), nullable=True)
    # A person's verdict on an LLM answer: None (not looked at yet), 'good',
    # or 'wrong'. A 'wrong' answer is never copied or trained on again.
    person_verdict = Column(String(20), nullable=True)
    person_note = Column(Text, nullable=True)
    person_checked_at = Column(DateTime(timezone=True), nullable=True)
    person_checked_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Can a founder's answers be copied for other founders? (answer_trust.py)
    # None: not answered, or saved before this check. False: not trusted, and
    # answer_flag says why ('junk: keyboard mash', 'over_daily_limit').
    answer_trusted = Column(Boolean, nullable=True)
    answer_flag = Column(String(60), nullable=True)


class ClarityTeacherRun(Base):
    """One run of the teacher job (decision_engine/clarity_teacher.py), so
    the admin can see when the LLM last checked the micromodel and how it
    went. trigger: 'scheduled' (every 3 hours) or 'manual' (admin button)."""
    __tablename__ = "clarity_teacher_runs"

    id = Column(Integer, primary_key=True, index=True)
    trigger = Column(String(20), nullable=False, default="scheduled")
    started_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    candidates = Column(Integer, nullable=False, default=0)
    reviewed = Column(Integer, nullable=False, default=0)
    agreed = Column(Integer, nullable=False, default=0)
    llm_calls = Column(Integer, nullable=False, default=0)
    new_precedents = Column(Integer, nullable=False, default=0)
    errors = Column(Integer, nullable=False, default=0)
    # Set when the whole run failed (not just one prompt).
    error = Column(Text, nullable=True)
    # Why the run did or didn't call the LLM, in plain words (e.g. "Nothing
    # to check: 2 decisions under 15 minutes old"). Shown on the admin page.
    note = Column(Text, nullable=True)


class ClarityTeacherCall(Base):
    """One decision the teacher checked: what the micromodel said (and asked),
    what the LLM said (and asked), and whether they agreed. called_llm is False when an earlier
    LLM answer for the exact same prompt was reused (no new LLM call)."""
    __tablename__ = "clarity_teacher_calls"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(Integer, ForeignKey("clarity_teacher_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    corpus_id = Column(Integer, ForeignKey("clarity_corpus.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    submission_text = Column(Text, nullable=False)
    called_llm = Column(Boolean, nullable=False, default=True)
    micromodel_asked = Column(Boolean, nullable=True)
    micromodel_questions = Column(JSON, nullable=True)
    micromodel_confidence = Column(Float, nullable=True)
    decision_path = Column(String(20), nullable=True)
    llm_asked = Column(Boolean, nullable=True)
    llm_questions = Column(JSON, nullable=True)
    # How closely the micromodel's questions match the LLM's in meaning
    # (0-1, clarity_teacher.question_match); None if either asked nothing.
    question_match = Column(Float, nullable=True)
    agreed = Column(Boolean, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    error = Column(Text, nullable=True)
    # Why the LLM checked this decision: 'unsure' (the micromodel wasn't
    # sure) or 'random' (it was sure; picked at random to catch confident
    # mistakes).
    why_checked = Column(String(20), nullable=False, default="unsure", server_default="unsure")


class ClarityGrade(Base):
    """The LLM's grade for the questions the micromodel asked (or didn't ask)
    in one finished check-up (decision_engine/question_grader.py).

    Every check-up is graded once, in the background, after its diagnosis is
    saved: should the micromodel have asked at all, was each question useful,
    not needed, or already answered in the prompt, what important question
    was missing, and did the founder's answers change the diagnosis.
    The grade also becomes a corrected example the micromodel copies next
    time (example_id)."""
    __tablename__ = "clarity_grades"

    id = Column(Integer, primary_key=True, index=True)
    # The micromodel's decision that was graded, and the diagnosis it led to.
    corpus_id = Column(Integer, ForeignKey("clarity_corpus.id", ondelete="CASCADE"), nullable=False, unique=True)
    analysis_id = Column(Integer, ForeignKey("business_analyses.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    # What the micromodel did, and what the LLM says it should have done.
    micromodel_asked = Column(Boolean, nullable=True)
    should_have_asked = Column(Boolean, nullable=True)
    # [{"question", "verdict": useful|not_needed|already_answered, "reason"}]
    question_verdicts = Column(JSON, nullable=True)
    # [{"question", "why"}]: important questions it didn't ask (at most 3)
    missing_questions = Column(JSON, nullable=True)
    # Did the founder's answers change the diagnosis? (None: no answers)
    answers_changed_diagnosis = Column(Boolean, nullable=True)
    # True when the micromodel got it right: same ask/don't-ask call, every
    # question useful, nothing important missing.
    agreed = Column(Boolean, nullable=True)
    # The corrected example made from this grade (a clarity_corpus row).
    example_id = Column(Integer, ForeignKey("clarity_corpus.id", ondelete="SET NULL"), nullable=True)
    note = Column(Text, nullable=True)
    model = Column(String(60), nullable=True)
    duration_ms = Column(Integer, nullable=True)
    error = Column(Text, nullable=True)


class MicromodelPractice(Base):
    """A practice example for training the micromodel's own model
    (decision_engine/practice_examples.py).

    The LLM writes a realistic founder prompt (many industries and
    countries, vague to detailed), the micromodel decides on it (without
    saving or showing it to anyone), and the LLM grades that decision the
    same way it grades real check-ups (question_grader.py). Training data
    only: never copied into a founder's check-up."""
    __tablename__ = "micromodel_practice"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    # Which run made it, and what kind of business and prompt it is.
    batch = Column(String(40), nullable=False, index=True)
    industry = Column(String(120), nullable=True)
    country = Column(String(60), nullable=True)
    detail_level = Column(String(20), nullable=True)  # vague | some_detail | detailed
    prompt = Column(Text, nullable=False)
    # What the micromodel did.
    micromodel_asked = Column(Boolean, nullable=True)
    micromodel_questions = Column(JSON, nullable=True)
    # The LLM's grade (same shape as ClarityGrade).
    should_have_asked = Column(Boolean, nullable=True)
    question_verdicts = Column(JSON, nullable=True)
    missing_questions = Column(JSON, nullable=True)
    agreed = Column(Boolean, nullable=True)
    model = Column(String(60), nullable=True)
    error = Column(Text, nullable=True)


class MicromodelExamQuestion(Base):
    """One question in the micromodel's weekly exam: a founder's prompt and
    the right answer, written by an admin (should it ask questions, and
    which ones). See decision_engine/micromodel_exam.py."""
    __tablename__ = "micromodel_exam_questions"

    id = Column(Integer, primary_key=True, index=True)
    prompt = Column(Text, nullable=False)
    should_ask = Column(Boolean, nullable=False)
    # The questions it should ask (wording can differ; meaning is compared).
    expected_questions = Column(JSON, nullable=False, default=list)
    note = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # A removed question stays (old results mention it) but isn't asked again.
    active = Column(Boolean, nullable=False, default=True, server_default="true")


class MicromodelExamResult(Base):
    """One sitting of the exam: how many questions the micromodel got right.
    marking: for each question, what it answered and whether that was right."""
    __tablename__ = "micromodel_exam_results"

    id = Column(Integer, primary_key=True, index=True)
    # 'weekly' (the automatic job) or 'manual' (the admin's "Run exam now").
    trigger = Column(String(20), nullable=False, default="weekly")
    taken_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    total = Column(Integer, nullable=False, default=0)
    # Right about WHETHER to ask.
    right_decision = Column(Integer, nullable=False, default=0)
    # Right about whether to ask AND asked the right questions.
    fully_right = Column(Integer, nullable=False, default=0)
    marking = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)


class CheckupUsage(Base):
    """One Decision Engine checkup a user started, used to enforce the weekly
    limit (decision_engine/checkup_limits.py): Pro 1 and Premium 2 per 7
    days, on every billing period. Kept separate from BusinessAnalysis on
    purpose: deleting an analysis must not give the checkup back.
    status: 'started' -> 'completed' (analysis saved, analysis_id set), or
    'failed' / 'cancelled', which don't count toward the limit. The admin
    Engine Health page uses these rows for its success/failure numbers."""
    __tablename__ = "checkup_usage"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    status = Column(String(20), nullable=False, default="started", server_default="started")
    analysis_id = Column(Integer, nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    error = Column(Text, nullable=True)


class BusinessAnalysis(Base):
    """
    Stores complete business analysis results from AI analyzer.
    NEW SCHEMA (redesigned 2026-01-14):
    - Primary bottleneck with consequences
    - Secondary constraints
    - What to stop
    - Strategic priority
    - Ranked action plans with toolkits
    - Execution roadmap with timeline
    - Exclusions note
    - LLM-generated motivational quote
    """
    __tablename__ = "business_analyses"

    id = Column(Integer, primary_key=True, index=True)
    # Empty only for an ad checkup run before signup (GuestCheckup), until the visitor signs up and claims it.
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Original user input
    business_goal = Column(Text, nullable=False)  # Original user query

    # NEW UNIFIED SCHEMA
    primary_bottleneck = Column(JSON, nullable=True)  # {title, description, consequence}
    secondary_constraints = Column(JSON, nullable=True)  # [{id, title, description}]
    what_to_stop = Column(Text, nullable=True)  # Critical action to discontinue
    strategic_priority = Column(Text, nullable=True)  # Main strategic focus
    action_plans = Column(JSON, nullable=True)  # [{id, title, what_to_do, why_it_matters, effort_level, toolkit}]
    recommended_tool_stacks = Column(JSON, nullable=True)  # [{stack_id, stack_name, tools, setup_order, automation_logic, ...}]
    total_phases = Column(Integer, nullable=True)  # Number of delivery phases
    estimated_days = Column(Integer, nullable=True)  # Total days for execution
    execution_roadmap = Column(JSON, nullable=True)  # [{phase, days, title, tasks}]
    roadmap_task_summaries = Column(JSON, nullable=True)  # {task_frontend_id: word-capped summary} — reflection post titles, computed once and cached here
    exclusions_note = Column(Text, nullable=True)  # What was excluded and why
    based_on = Column(Text, nullable=True)  # "Based on: what you told us and your website (example.com)", shown on the result
    motivational_quote = Column(Text, nullable=True)  # LLM-generated quote
    # Step 6b second-opinion Voo's Insight (NVIDIA primary, Grok backup; share-safe without money/names)
    voo_insight = deferred(Column(Text, nullable=True))
    voo_insight_line = deferred(Column(Text, nullable=True))
    voo_insight_type = deferred(Column(String(40), nullable=True))
    # The version 3.5 check-up (checkup_v35.py): business, title, primary,
    # secondary, stop, plans (3 stages), missions (7, with steps and tools),
    # kind, about, market, signal_topics, notes. Empty for older check-ups.
    checkup = deferred(Column(JSON, nullable=True))

    # Admin Monitoring Fields
    confidence_score = Column(Integer, nullable=True)  # 0-100 confidence score
    recommendation_mode = Column(String, nullable=True)  # "single_tool" | "automation_stack"
    single_tool_recommendation = Column(JSON, nullable=True)  # {tool_name, description, website, price}
    duration = Column(String(50), nullable=True)  # e.g., "2.5s"
    analysis_type = Column(String(100), nullable=True)  # agentic
    insights_count = Column(Integer, default=0)  # Number of insights generated
    recommendations_count = Column(Integer, default=0)  # Number of recommendations

    # User Progress Tracking (for missions system)
    user_progress = Column(JSON, nullable=True)  # {completed_actions: [], reflections: {}, resolved_constraints: [], completion_dates: {}}

    # Metadata
    status = Column(String(50), default="completed")  # pending, completed, failed
    ai_model_used = Column(String(100), default="grok-4-1-fast-reasoning")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    user = relationship("User", backref="business_analyses")


# Pydantic models for API validation and serialization


class ShowUser(BaseModel):
    """Pydantic model for user login request"""

    email: str
    password: str


class SaveCardRequest(BaseModel):
    payment_method_id: str
    currency: str           # required — USD | GBP | NGN
    plan_type: str          # required — monthly | quarterly | yearly
    plan_tier: str = "pro"  # pro | premium
    # Off unless the customer ticked the box: charge this period only, never auto-renew.
    save_card: bool = False


class UserResponse(BaseModel):
    """Pydantic model for user response"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    role: Optional[str] = None   # "normal_user" | "moderator" | None
    subscription_status: str
    total_chops: int
    alert_reading_chops: int
    alert_sharing_chops: int
    insight_reading_chops: int
    insight_sharing_chops: int
    referral_chops: int
    referral_count: int
    referral_code: Optional[str] = None
    # Add new fields
    is_beta_user: Optional[bool] = False
    subscription_plan: Optional[str] = None
    subscription_expires_at: Optional[datetime] = None
    stripe_customer_id: Optional[str] = None
    stripe_payment_method_id: Optional[str] = None
    card_last4: Optional[str] = None
    card_brand: Optional[str] = None
    card_exp_month: Optional[int] = None
    card_exp_year: Optional[int] = None


class AIToolBase(BaseModel):
    """Base Pydantic model for AI Tool"""

    name: str
    description: str
    main_category: str | None = None
    sub_category: str | None = None
    pricing: str | None = None
    ratings: float | None = 0.0
    url: str | None = None


class AIToolCreate(AIToolBase):
    """Pydantic model for creating AI Tool"""

    key_features: str | None = None
    pros: str | None = None
    cons: str | None = None
    who_should_use: str | None = None
    compatibility_integration: str | None = None


class AIToolResponse(AIToolBase):
    """Pydantic model for AI Tool response"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    key_features: str | None = None
    pros: str | None = None
    cons: str | None = None
    who_should_use: str | None = None
    compatibility_integration: str | None = None


class ToolRecommendation(BaseModel):
    """Pydantic model for tool recommendation response"""

    tool_name: str
    similarity_score: float
    description: str


class BusinessAnalysisRequest(BaseModel):
    """Request model for business analysis"""
    business_goal: str  # User's goal (e.g., "Grow AI newsletter to 10k subs")


class IntentAnalysis(BaseModel):
    """Parsed intent from user goal"""
    objective: str
    capabilities_needed: list[str]
    stages: list[str]
    success_metrics: list[str]


class ToolComboResponse(BaseModel):
    """Single tool combination recommendation"""
    combo_name: str
    tools: list[dict]  # [{id, name, pricing}]
    synergy_score: float
    integration_flow: dict
    setup_difficulty: str
    total_monthly_cost: float
    why_this_combo: str
    expected_outcome: str


class RoadmapStageResponse(BaseModel):
    """Single roadmap stage"""
    stage_number: int
    stage_name: str
    duration_weeks: int
    tasks: list[str]
    deliverables: list[str]
    metrics: list[str]
    cost_this_stage: float


class BusinessAnalysisResponse(BaseModel):
    """Complete business analysis response"""
    analysis_id: int
    business_goal: str
    intent_analysis: IntentAnalysis
    tool_combinations: list[ToolComboResponse]
    roadmap: list[RoadmapStageResponse]
    estimated_cost: float
    timeline_weeks: int
    created_at: str

class AuthResponse(BaseModel):
    """Pydantic model for authentication token response"""
    access_token: str
    token_type: str
    id: int
    name: str
    email: str
    role: str
    subscription_status: str | None = None
    subscription_plan: str | None = None
    referral_code: str | None = None
    department: str | None = None
    location: str | None = None
    bio: str | None = None
    two_factor_enabled: bool | None = None
    email_notifications: bool | None = None
    created_at: datetime | None = None
    # Add new fields
    is_beta_user: bool | None = False
    subscription_expires_at: datetime | None = None
    stripe_customer_id: str | None = None
    stripe_payment_method_id: str | None = None
    card_last4: str | None = None
    card_brand: str | None = None
    card_exp_month: int | None = None
    card_exp_year: int | None = None
    # May they use the Decision Engine right now (api/routes/dependencies.py
    # has_decision_engine_access), and when that ends if it's only the free trial.
    decision_engine_access: bool | None = None
    decision_engine_access_ends_at: str | None = None


# Paypal payment gateway
class CreateOrderRequest(BaseModel):
    amount: str    # e.g. "29.00"
    currency: str = "USD"

class CaptureRequest(BaseModel):
    order_id: str

# Subcriptions table
class Subscriptions(Base):
    """
    Contains information about subscription payments made by customers
    """

    __tablename__ = "subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    subscription_plan = Column(VARCHAR(50) )
    transaction_id = Column(String(255), nullable=False, unique=True, index=True)
    tx_ref = Column(String, unique=True, index=True, nullable=False)
    amount = Column(DECIMAL(10, 2), nullable=False)
    currency = Column(VARCHAR(10), nullable=False)
    status = Column(VARCHAR(20), nullable=False) # Original payment status
    subscription_status = Column(VARCHAR(20), nullable=True) # Lifecycle status: active, expired, Payment failed
    payment_provider = Column(VARCHAR(20), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    start_date = Column(DateTime(timezone=True), nullable=False)
    end_date = Column(DateTime(timezone=True), nullable=False)

    # True once this payment's plan chops were given. Payments from 8 December
    # 2026 have each award in chops_awards (api/services/chops_ledger.py);
    # older ones got a one-off 1,500 Pro / 3,000 Premium. A refund sets it False.
    chops_awarded = Column(Boolean, default=False, server_default="false")

    # Which plan this payment was for ('pro' or 'premium') and which price
    # set it was charged at ('founding' or 'standard'). NULL on rows saved
    # before these columns existed: for those the plan is worked out from
    # the amount (plan_prices.resolve_tier).
    plan_tier = Column(VARCHAR(20), nullable=True)
    price_type = Column(VARCHAR(20), nullable=True)

    user = relationship("User", back_populates="subscriptions")
    commission = relationship("Commission", back_populates="subscription", uselist=False)

class NotificationType(enum.Enum):
    PAYMENT_SUCCESS = "payment_success"
    PAYMENT_FAILED = "payment_failed"
    COMMISSION_EARNED = "commission_earned"
    REFERRAL_REGISTERED = "referral_registered"
    PAYOUT_COMPLETED = "payout_completed"
    SYSTEM_ALERT = "system_alert"
    LOGIN_STREAK_REWARD = "login_streak_reward"
    MISSION_OVERDUE = "mission_overdue"
    DAILY_SIGNAL = "daily_signal"
    MISSION_NEXT_STEP = "mission_next_step"

class UserNotification(Base):
    """
    Stores individual notifications for users (payments, commissions, etc.)
    """
    __tablename__ = "user_notifications"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    type = Column(String(50), nullable=False) # Maps to NotificationType
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    link = Column(String(255), nullable=True) # Optional link to relevant page
    is_read = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", backref="notifications")


class NotificationHistory(Base):
    """
    Tracks when specific notifications were sent to avoid spam/repetition.
    """
    __tablename__ = "notification_history"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    notification_type = Column(String(50), nullable=False)
    sent_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index('idx_notification_history_user_type_sent', 'user_id', 'notification_type', 'sent_at'),
    )


class CreateSubscriptionRequest(BaseModel):
    payment_method_id: str
    plan_type: str  # 'monthly' or 'yearly'
    plan_tier: str = "pro"  # pro | premium
    currency: Optional[str] = "USD"
    billing_details: Optional[Dict] = None
    # Off unless the customer ticked the box: charge this period only, never auto-renew.
    save_card: bool = False


class ConfirmSubscriptionRequest(BaseModel):
    subscription_id: str
    payment_intent_id: str


class UpdatePaymentMethodRequest(BaseModel):
    payment_method_id: str


# Models for the stripe payment gateway
class PaymentIntentCreate(BaseModel):
    amount: float
    plan_type: str  # monthly or yearly
    email: EmailStr
    name: str
    user_id: int

class PaymentIntentResponse(BaseModel):
    clientSecret: str
    paymentIntentId: str
    amount: float
    currency: str

class PaymentVerify(BaseModel):
    payment_intent_id: str
    user_id: int

class SubscriptionResponse(BaseModel):
    id: int
    user_id: int
    subscription_plan: str
    transaction_id: str
    tx_ref: str
    amount: Decimal
    currency: str
    status: str
    payment_provider: str
    created_at: datetime
    start_date: datetime
    end_date: datetime

    class Config:
        from_attributes = True


'''Customer Service tables and models
    Tickets for users reports are also included
'''
class TicketCreate(BaseModel):
    issue: str
    category: Optional[str] = "general"

class MessageCreate(BaseModel):
    ticket_id: Optional[int] = None
    message: str

class TicketResponse(BaseModel):
    id: int
    user_id: int
    issue: str
    category: str
    status: str
    created_at: datetime
    updated_at: datetime
    unread_count: int = 0
    last_message: Optional[str] = None
    last_message_at: Optional[datetime] = None

    class Config:
        from_attributes = True

class MessageResponse(BaseModel):
    id: int
    ticket_id: int
    sender_id: int
    sender_name: str
    sender_role: str
    message: str
    is_read: bool
    created_at: datetime

    class Config:
        from_attributes = True

class Ticket(Base):
    __tablename__ = "tickets"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    issue = Column(Text, nullable=False)
    category = Column(String(50), default="general")  # general, technical, billing, etc.
    status = Column(String(50), default="open")  # open, in_progress, resolved, closed
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    user = relationship("User", back_populates="tickets")
    messages = relationship("TicketMessage", back_populates="ticket", cascade="all, delete-orphan")

class TicketMessage(Base):
    __tablename__ = "ticket_messages"

    id = Column(Integer, primary_key=True, index=True)
    ticket_id = Column(Integer, ForeignKey("tickets.id"), nullable=False)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    sender_role = Column(String(20), nullable=False)  # "user" or "admin"
    message = Column(Text, nullable=False)
    is_read = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    ticket = relationship("Ticket", back_populates="messages")
    sender = relationship("User")


'''Customer reviews tables and the information
'''
class Review(Base):
    __tablename__ = "reviews"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True)  # Add user authentication later
    business_name = Column(String, index=True)
    review_title = Column(String)
    rating = Column(Integer)
    review_text = Column(Text)
    date_submitted = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    status = Column(String, default="Submitted")  # published, under-review, rejected (Clinton's)
    category = Column(String, default="General")
    helpful = Column(Integer, default=0)
    verified = Column(Boolean, default=False)

    conversations = relationship("Conversation", back_populates="review", cascade="all, delete-orphan")

class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True)
    review_id = Column(Integer, ForeignKey("reviews.id"))
    sender_type = Column(String)  # 'admin' or 'user'
    message = Column(Text)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    is_read = Column(Boolean, default=False)

    # Relationships
    review = relationship("Review", back_populates="conversations")



class DisplayedReview(Base):
    """
    Stores reviews selected by admin to be displayed on the homepage.
    This allows dynamic control of which reviews appear to visitors.
    """
    __tablename__ = "displayed_reviews"

    id = Column(Integer, primary_key=True, index=True)
    review_id = Column(Integer, ForeignKey("reviews.id", ondelete="CASCADE"), unique=True, nullable=False)
    display_order = Column(Integer, default=0, nullable=False)  # Lower number = higher priority
    added_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    added_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))

    # Relationships
    review = relationship("Review", backref="display_info")
    admin = relationship("User", foreign_keys=[added_by])


class ReviewCreate(BaseModel):
    business_name: str
    review_title: str
    rating: int
    review_text: str
    category: Optional[str] = "General"

class ReviewResponse(BaseModel):
    id: int
    business_name: str
    review_title: str
    rating: int
    review_text: str
    date_submitted: datetime
    status: str
    category: str
    helpful: int
    verified: bool
    admin_response: bool
    conversation_count: int
    unread_messages: int
    has_conversation: bool

    class Config:
        from_attributes = True

class ConversationCreate(BaseModel):
    review_id: int
    sender_type: str
    message: str

class ConversationResponse(BaseModel):
    id: int
    review_id: int
    sender_type: str
    message: str
    timestamp: datetime
    is_read: bool

    class Config:
        from_attributes = True

class UnreadCountResponse(BaseModel):
    total_unread: int
    reviews_with_unread: int


'''Opportunity Alert Tables and Schema'''
class Alert(Base):
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    category = Column(String, nullable=False)
    priority = Column(String, nullable=False)
    score = Column(Integer, nullable=False)
    time_remaining = Column(String, nullable=False)
    why_act_now = Column(Text, nullable=False)
    potential_reward = Column(Text, nullable=False)
    action_required = Column(Text, nullable=False)
    source = Column(String, nullable=True)
    url = Column(String(500), nullable=True)
    date = Column(String, nullable=False)
    total_views = Column(Integer, default=0)
    total_shares = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    user_alerts = relationship("UserAlert", back_populates="alert")


class UserAlert(Base):
    __tablename__ = "user_alerts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    alert_id = Column(Integer, ForeignKey("alerts.id"))
    has_viewed = Column(Boolean, default=False)
    has_shared = Column(Boolean, default=False)
    is_attended = Column(Boolean, default=False)
    viewed_at = Column(DateTime, nullable=True)
    shared_at = Column(DateTime, nullable=True)
    chops_earned_from_view = Column(Integer, default=0)
    chops_earned_from_share = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    user = relationship("User", back_populates="user_alerts")
    alert = relationship("Alert", back_populates="user_alerts")


'''Referrals Table'''
class ChopsAward(Base):
    """One award of chops, kept so every award can be checked and undone
    (api/services/chops_ledger.py).

    reason: signup (50, no referral), referred_signup (80, joined with a
    referral code), referrer (80, to the person whose code it was),
    plan (a paid subscription, once whatever its length: Pro 3,000, Premium 5,000),
    referral_subscription (20, to the referrer when their referral pays).
    Awards for a payment carry its subscription_id, so a refund takes back
    exactly those (reversed_at is set; the row stays as history).
    The unique key stops the same payment's award being given twice."""
    __tablename__ = "chops_awards"
    __table_args__ = (
        UniqueConstraint("subscription_id", "reason", "month_number", name="uq_chops_award_payment_month"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    amount = Column(Integer, nullable=False)
    reason = Column(String(40), nullable=False, index=True)
    subscription_id = Column(Integer, ForeignKey("subscriptions.id", ondelete="SET NULL"), nullable=True, index=True)
    month_number = Column(Integer, nullable=True)  # plan only: 1 = the payment's award (0 = an old award taken back)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    reversed_at = Column(DateTime(timezone=True), nullable=True)
    reversed_reason = Column(String(40), nullable=True)  # refund | dispute


class Referral(Base):
    __tablename__ = "referrals"

    id = Column(Integer, primary_key=True, index=True)
    referrer_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    referred_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    chops_awarded = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # True when this referral wasn't a real referral link — the user signed
    # up with no referral code at all and was auto-assigned to a staff
    # member from the pool (see StaffReferralPool) so every signup has
    # someone attributed. commission_service.py reads this to apply the
    # flat 30% staff rate instead of the normal 40/15/50% logic.
    via_staff_pool = Column(Boolean, default=False, server_default="false")

    referrer = relationship("User", foreign_keys=[referrer_id], back_populates="referrals")
    referred_user = relationship("User",foreign_keys=[referred_user_id], back_populates="referred_by")


class StaffReferralPool(Base):
    """
    Staff emails an admin has added to receive referral-less signups. See
    api.services.staff_referral_service.assign_next_staff_referrer for the
    fair-rotation pick, and Referral.via_staff_pool for how a resulting
    commission is rated differently from a real referral.
    """
    __tablename__ = "staff_referral_pool"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    email = Column(String(255), nullable=False)  # kept for admin display even if the user's email later changes
    is_active = Column(Boolean, default=True, server_default="true")
    assigned_count = Column(Integer, default=0, server_default="0")
    last_assigned_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


'''Pending Signups Table — holds a not-yet-real account until its email is
verified via a Resend code (see api/routes/auth/signup.py). Nothing here
becomes a real User row until POST /signup/verify succeeds; this exists
specifically so a fake/typo'd email can never complete registration.'''
class PendingSignup(Base):
    __tablename__ = "pending_signups"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    name = Column(String, nullable=False)
    password_hash = Column(String, nullable=False)
    confirm_password_hash = Column(String, nullable=False)
    company_name = Column(String, nullable=True)
    referrer_code = Column(String, nullable=True)
    utm_source = Column(String(100), nullable=True)
    utm_campaign = Column(String(150), nullable=True)
    # The page the sign-up form was on (register | checkup), copied to the user.
    signup_page = Column(String(16), nullable=True)
    verification_code = Column(String(6), nullable=False)
    code_expires_at = Column(DateTime(timezone=True), nullable=False)
    attempts = Column(Integer, default=0)  # failed verify attempts against this code
    created_at = Column(DateTime(timezone=True), server_default=func.now())


'''Commissions Table'''
class Commission(Base):
    __tablename__ = "commissions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    referred_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    subscription_id = Column(Integer, ForeignKey("subscriptions.id"), nullable=True)
    amount = Column(Numeric(precision=10, scale=2), nullable=False)
    original_amount = Column(Numeric(precision=10, scale=2), nullable=True)
    currency = Column(String(10), nullable=True)
    commission_rate = Column(Numeric(precision=5, scale=2), nullable=True)
    status = Column(String, nullable=False)  # pending, processing, paid, failed
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    approved_at = Column(DateTime(timezone=True), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    payout_id = Column(Integer, nullable=True)

    # Relationships
    user = relationship("User", foreign_keys=[user_id])
    referred_user = relationship("User", foreign_keys=[referred_user_id])
    subscription = relationship("Subscriptions", foreign_keys=[subscription_id])


class AdminRefund(Base):
    """A refund an admin made from the admin Refunds page
    (subscriptions/admin_refunds.py): what was refunded, why, by whom, and
    what was updated in our records."""
    __tablename__ = "admin_refunds"

    id = Column(Integer, primary_key=True, index=True)
    stripe_charge_id = Column(String(255), nullable=False, index=True)
    stripe_payment_intent_id = Column(String(255), nullable=True)
    stripe_refund_id = Column(String(255), nullable=True)
    amount = Column(Numeric(precision=10, scale=2), nullable=False)
    currency = Column(String(10), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Our payment record that was marked refunded (None if none was found).
    subscription_record_id = Column(Integer, ForeignKey("subscriptions.id", ondelete="SET NULL"), nullable=True)
    # The Stripe subscription that was cancelled so it never charges again.
    stripe_subscription_cancelled = Column(String(255), nullable=True)
    reason = Column(String(40), nullable=False)
    note = Column(Text, nullable=True)
    # Plain-words list of what was done, shown on the admin page.
    steps = Column(JSON, nullable=True)
    refunded_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AdminSentEmail(Base):
    """An email an admin sent to a user from the admin "Email a user" page
    (api/routes/admin/user_emails.py)."""
    __tablename__ = "admin_sent_emails"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    to_email = Column(String(255), nullable=False)
    subject = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    # 'sent' (Resend or SMTP) or 'logged' (no email service set up, only logged).
    status = Column(String(20), nullable=False)
    sent_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CommissionPayoutAttempt(Base):
    """What the payout system did when it tried to pay a commission.

    One row per KIND of outcome: if the same thing happens again (for
    example "waiting for money" on every 10-minute retry), the row's
    `tries` and `last_tried_at` go up instead of adding a new row. A new
    row is added only when the outcome changes, so the rows read as a
    short history: waiting for money -> sent.

    Written by subscriptions/payout_tracker.py; shown on the admin
    Payout Tracker page and in the Revenue page's health check.
    """
    __tablename__ = "commission_payout_attempts"

    id = Column(Integer, primary_key=True, index=True)
    commission_id = Column(Integer, ForeignKey("commissions.id", ondelete="CASCADE"), nullable=False, index=True)
    # 'flutterwave' or 'stripe' (the route the money goes out through), or None when there is no route.
    route = Column(String(20), nullable=True)
    # True when the money is converted to another currency to be paid (e.g. GBP earned, NGN sent).
    cross_border = Column(Boolean, nullable=False, default=False, server_default="false")
    from_currency = Column(String(10), nullable=True)
    to_currency = Column(String(10), nullable=True)
    amount = Column(Numeric(precision=12, scale=2), nullable=True)            # the commission, in from_currency
    converted_amount = Column(Numeric(precision=14, scale=2), nullable=True)  # what is sent, in to_currency
    fx_rate = Column(Numeric(precision=18, scale=6), nullable=True)
    # The spendable balance seen on the route's wallet when it checked (in to_currency).
    balance_available = Column(Numeric(precision=14, scale=2), nullable=True)
    # sent | waiting_for_money | no_payout_account | account_not_ready | rate_unavailable
    # | too_small | needs_review | could_not_check | failed
    outcome = Column(String(30), nullable=False)
    reason = Column(Text, nullable=False)  # the plain-words explanation shown to the admin
    payout_id = Column(Integer, ForeignKey("payouts.id", ondelete="SET NULL"), nullable=True)
    tries = Column(Integer, nullable=False, default=1, server_default="1")
    first_tried_at = Column(DateTime(timezone=True), server_default=func.now())
    last_tried_at = Column(DateTime(timezone=True), server_default=func.now())


class AdminRole(Base):
    """A job role in the admin team (api/services/admin_access.py): which
    admin areas its members may VIEW and which they may MANAGE (change).

    `permissions` is a list like ["revenue.view", "users.manage"]; manage
    includes view. The Owner role is a system role: it always has full
    access and can't be edited or deleted."""
    __tablename__ = "admin_roles"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(80), nullable=False, unique=True)
    description = Column(String(300), nullable=True)
    permissions = Column(JSON, nullable=False, default=list)
    is_system = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AdminActivity(Base):
    """A stamp for every change an admin made from the admin end: who, what,
    when, and whether it worked (api/services/admin_activity.py). Request
    bodies are never stored. Shown on the admin Activity page."""
    __tablename__ = "admin_activity"

    id = Column(Integer, primary_key=True, index=True)
    admin_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # Name and email at the time, kept even if the admin account changes later.
    admin_name = Column(String(255), nullable=True)
    admin_email = Column(String(255), nullable=True)
    # Their admin role at the time ("Owner", "Finance"), so the log shows who acted in what capacity.
    admin_role = Column(String(80), nullable=True)
    method = Column(String(10), nullable=False)
    path = Column(String(500), nullable=False)
    query = Column(String(500), nullable=True)
    action = Column(String(300), nullable=False)  # plain words, e.g. "Refunded Stripe payment ch_1"
    status_code = Column(Integer, nullable=False)
    succeeded = Column(Boolean, nullable=False, default=True)
    ip_address = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class CheckupShare(Base):
    """A shared check-up card: what its link (lavoo.io/c/CODE/KEY) shows when
    posted on WhatsApp, X, LinkedIn or Facebook (api/routes/decision_engine/
    checkup_share.py).

    Only what the card shows is kept, already made private on the server: the
    one-line diagnosis with names, numbers, money, links and emails hidden;
    the first move and first name only if the person chose to show them. The
    short `key` is the link's; the text is never taken from the link itself,
    so nobody can make a Lavoo card that says something else."""
    __tablename__ = "checkup_shares"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(16), unique=True, index=True, nullable=False)   # in the link
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    analysis_id = Column(Integer, ForeignKey("business_analyses.id", ondelete="CASCADE"), index=True, nullable=False)
    quote = Column(Text, nullable=False)                                 # the diagnosis, private details hidden
    move = Column(String(300), nullable=True)                            # "My first move", if shown
    first_name = Column(String(60), nullable=True)                       # "NAME, via Lavoo", if shown
    theme = Column(String(8), nullable=False, default="dark")            # dark | light
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class GuestCheckup(Base):
    """A checkup run from the ad landing page (lavoo.io/checkup) before the
    visitor has an account (decision_engine/guest_checkup.py).

    The analysis is saved with no owner. The visitor sees only "What to fix
    first"; signing up claims it with the secret `token`, which makes them
    its owner. Unclaimed ones are deleted after KEEP_UNCLAIMED_DAYS."""
    __tablename__ = "guest_checkups"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String(64), unique=True, index=True, nullable=False)  # the secret claim code
    visitor_id = Column(String(64), index=True, nullable=True)           # random id the browser keeps
    ip_hash = Column(String(64), index=True, nullable=True)              # hashed, never the raw IP
    business_goal = Column(Text, nullable=False)
    # started | completed | failed | claimed
    status = Column(String(20), nullable=False, default="started")
    error = Column(Text, nullable=True)
    analysis_id = Column(Integer, ForeignKey("business_analyses.id", ondelete="SET NULL"), nullable=True)
    utm_source = Column(String(100), nullable=True)                      # e.g. facebook
    utm_campaign = Column(String(150), nullable=True)
    claimed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    # "Email me my check-up": the address it went to, and how often (at most 3).
    contact_email = Column(String(255), nullable=True)
    emailed_count = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    # When it completed or failed (Engine Health shows how long each one took).
    finished_at = Column(DateTime(timezone=True), nullable=True)
    # The early result the visitor was shown (problems, plan titles and first
    # steps), saved the moment it is shown: "Email me my check-up" and the
    # resume link work from it even before the full analysis is saved.
    teaser = Column(JSONB, nullable=True)
    # The referral code the visitor came with (a creator's lavoo.io/c/CODE
    # link). A new account that claims this check-up is credited to that
    # referrer, even on another device (api/services/referral_credit.py).
    referral_code = Column(String(20), nullable=True, index=True)


class AcquisitionEvent(Base):
    """Deduplicated check-up funnel events captured by Lavoo itself."""
    __tablename__ = "acquisition_events"

    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(String(100), nullable=False, unique=True, index=True)
    event_name = Column(String(40), nullable=False, index=True)
    visitor_id = Column(String(64), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    campaign = Column(String(150), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class CheckupFailure(Base):
    """One ad check-up that went wrong, with the reason
    (decision_engine/guest_checkup.py record_failure).

    `source` is "server" (the analysis itself failed) or "browser" (the page
    lost the connection before the server could answer). When more than 3
    happen in an hour the admin gets one email; `alerted` marks the failure
    that triggered it, so the next email waits an hour."""
    __tablename__ = "checkup_failures"

    id = Column(Integer, primary_key=True, index=True)
    source = Column(String(20), nullable=False)                          # server | browser
    reason = Column(Text, nullable=False)
    checkup_id = Column(Integer, ForeignKey("guest_checkups.id", ondelete="SET NULL"), nullable=True)
    visitor_id = Column(String(64), nullable=True)
    alerted = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


'''Payouts Table'''
class Payout(Base):
    __tablename__ = "payouts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    amount = Column(Numeric(precision=10, scale=2), nullable=False)
    currency = Column(String(10), default="USD")
    status = Column(String, nullable=False)  # pending, processing, completed, failed
    provider = Column(String(50), nullable=True)  # stripe, paypal, etc.
    payment_method = Column(String(50), nullable=True)
    provider_payout_id = Column(String(255), nullable=True)
    provider_response = Column(Text, nullable=True)
    recipient_email = Column(String(255), nullable=True)
    recipient_name = Column(String(255), nullable=True)
    account_details = Column(Text, nullable=True)
    failure_reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    requested_at = Column(DateTime(timezone=True), nullable=True)

    # Audit trail for a currency-converted payout (e.g. a USD/GBP commission
    # paid out in NGN since the referrer's only payout method is
    # Flutterwave/NGN) — original_currency/original_amount preserve exactly
    # what was earned, fx_rate records the rate actually used, so `amount`/
    # `currency` above (what was actually sent) is never the only number on
    # file. NULL for a same-currency payout with nothing to convert.
    original_currency = Column(String(10), nullable=True)
    original_amount = Column(Numeric(precision=10, scale=2), nullable=True)
    fx_rate = Column(Numeric(precision=18, scale=6), nullable=True)

    # What Flutterwave's transfer-completion webhook actually reports —
    # `amount` is what was requested (may not be what settles: a referrer
    # reported receiving 119.73 NGN for a 120 NGN payout, and the webhook
    # handler previously read only `status`, discarding whatever `data`
    # said about the real settled amount/fee, so there was no way to see
    # why. NULL until a completion webhook arrives; NULL forever for a
    # provider/version whose webhook doesn't report these fields.
    provider_settled_amount = Column(Numeric(precision=10, scale=2), nullable=True)
    provider_fee = Column(Numeric(precision=10, scale=2), nullable=True)

    # When the money actually reached the referrer's real bank account.
    # Stripe only: completed_at/status='completed' already mean the money
    # left Lavoo's balance and reached the referrer's STRIPE balance (a
    # Transfer) — a separate step, on the referrer's own schedule, then
    # sweeps their Stripe balance to their bank (a Payout). This column
    # records that second step, once Stripe's payout.paid webhook (or the
    # reconciler) confirms it. NULL until then; stays NULL forever for
    # Flutterwave, where a transfer's destination IS the bank account
    # directly, so there is no separate step to record.
    bank_settled_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    user = relationship("User", foreign_keys=[user_id])


'''Payout Account Table'''
class PayoutAccount(Base):
    __tablename__ = "payout_accounts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    payment_method = Column("default_payout_method", String(50), nullable=True)

    # Stripe fields
    stripe_account_id = Column(String(255), nullable=True)
    stripe_account_status = Column(String(50), nullable=True)

    # Flutterwave/Bank fields
    bank_name = Column(String(255), nullable=True)
    account_number = Column(String(100), nullable=True)
    account_name = Column(String(255), nullable=True)
    bank_code = Column(String(50), nullable=True)
    flutterwave_recipient_code = Column(String(255), nullable=True)
    # Distinct from flutterwave_recipient_code above (that one's for the
    # existing manual Transfer API payout flow). This is a Flutterwave
    # Subaccount id — set once, at save time, so a percentage of a future
    # charge can be routed here automatically by Flutterwave itself at
    # settlement (split payments), instead of Lavoo collecting the full
    # amount and transferring a share out later. See
    # subscriptions/flutterwave_split.py.
    flutterwave_subaccount_id = Column(String(255), nullable=True)
    subaccount_status = Column(String(50), nullable=True)  # None | 'active' | 'failed'

    # PayPal fields
    paypal_email = Column(String(255), nullable=True)


    is_verified = Column(Boolean, default=False)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    user = relationship("User", foreign_keys=[user_id])


class CommissionSummary(Base):
    """
    Monthly summary of commissions per user (for reporting and analytics)
    """
    __tablename__ = "commission_summaries"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    # Period
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)

    # Summary metrics
    total_commissions = Column(Numeric(10, 2), default=0.00)
    paid_commissions = Column(Numeric(10, 2), default=0.00)
    pending_commissions = Column(Numeric(10, 2), default=0.00)
    commission_count = Column(Integer, default=0)

    # Currency
    currency = Column(String(10), nullable=False, default='USD')

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationship
    user = relationship("User")

    # Unique constraint and indexes
    __table_args__ = (
        Index('idx_commission_summary_user_period', 'user_id', 'year', 'month', unique=True),
    )


class ReferralResponse(BaseModel):
    id: int
    referred_user_id: int
    referred_user_email: str
    referred_user_name: str
    chops_awarded: int
    created_at: str
    is_active: bool

    class Config:
        from_attributes = True

class ReferralStats(BaseModel):
    total_referrals: int
    total_chops_earned: int
    referrals_this_month: int
    recent_referrals: List[dict]

    class Config:
        from_attributes = True


class ReferralCreate(BaseModel):
    referred_user_id: int
    chops_awarded: int = 0

    class Config:
        from_attributes = True

class UserCreate(BaseModel):
    name: str
    email: str
    subscription_status: str = "free"
    referrer_name: Optional[str] = None

class AlertCreate(BaseModel):
    title: str
    category: str
    priority: str
    score: int
    time_remaining: str
    why_act_now: str
    potential_reward: str
    action_required: str
    source: Optional[str] = None
    date: str
    url: Optional[str] = None

class AlertResponse(BaseModel):
    id: int
    title: str
    category: str
    priority: str
    score: int
    time_remaining: str
    why_act_now: str
    potential_reward: str
    action_required: str
    source: Optional[str]
    url: Optional[str] = None
    date: str
    posted_date: Optional[str] = None  # crawled/posted date derived from created_at
    total_views: int
    total_shares: int
    has_viewed: bool = False
    has_shared: bool = False
    is_attended: bool = False
    is_pinned: bool = False

    class Config:
        from_attributes = True

class ViewAlertRequest(BaseModel):
    alert_id: int

class ShareAlertRequest(BaseModel):
    alert_id: int


'''Insights Tables and Schema'''
class Insight(Base):
    __tablename__ = "insights"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    category = Column(String)
    read_time = Column(String)
    date = Column(String, nullable=False)
    source = Column(String)
    url = Column(String(500), nullable=True)
    what_changed = Column(Text)
    why_it_matters = Column(Text)
    action_to_take = Column(Text)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    is_active = Column(Boolean, default=True)
    total_views = Column(Integer, default=0)
    total_shares = Column(Integer, default=0)

    user_insights = relationship("UserInsight", back_populates="insight")


class UserInsight(Base):
    __tablename__ = "user_insights"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    insight_id = Column(Integer, ForeignKey("insights.id"))
    has_viewed = Column(Boolean, default=False)
    has_shared = Column(Boolean, default=False)
    is_attended = Column(Boolean, default=False)
    viewed_at = Column(DateTime, nullable=True)
    shared_at = Column(DateTime, nullable=True)
    chops_earned_from_view = Column(Integer, default=0)
    chops_earned_from_share = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    user = relationship("User", back_populates="user_insights")
    insight = relationship("Insight", back_populates="user_insights")


class UserPinnedInsight(Base):
    __tablename__ = "user_pinned_insights"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    insight_id = Column(Integer, ForeignKey("insights.id"))
    pinned_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    user = relationship("User", back_populates="pinned_insights")


class UserPinnedAlert(Base):
    __tablename__ = "user_pinned_alerts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    alert_id = Column(Integer, ForeignKey("alerts.id"))
    pinned_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    user = relationship("User", back_populates="pinned_alerts")


class Trend(Base):
    """
    Viral AI Trends model for storing trending topics
    """
    __tablename__ = "trends"

    id = Column(Integer, primary_key=True, index=True)

    # Basic Information
    title = Column(String(255), nullable=False)
    industry = Column(String(100), nullable=False)
    description = Column(Text, nullable=False)

    # Engagement Metrics
    engagement = Column(String(50), nullable=True)  # e.g., "12.5M"
    growth = Column(String(50), nullable=True)  # e.g., "+245%"
    viral_score = Column(Integer, nullable=False)  # 0-100
    search_volume = Column(String(50), nullable=True)  # e.g., "450,000/month"

    # Timing & Competition
    peak_time = Column(String(50), nullable=True)  # e.g., "2:00 PM EST"
    competition = Column(String(20), default="medium")  # low, medium, high
    opportunity = Column(String(50), nullable=True)  # e.g., "94%"
    nature = Column(String(50), nullable=False)  # Explosive, Growing, Emerging, Mainstream

    # Social Data (JSON)
    hashtags = Column(JSON, nullable=True)  # ["#AIAvatars", "#ContentCreation"]
    platforms = Column(JSON, nullable=True)  # ["LinkedIn", "Twitter", "TikTok"]

    # Actionable Content
    action_items = Column(Text, nullable=False)

    # Metadata
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, nullable=True, onupdate=lambda: datetime.now(timezone.utc))
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)


class InsightItems(BaseModel):
    id: int
    title: str
    category: str
    read_time: str
    time_remaining: str
    why_changed: str
    why_it_matters: str
    action_to_take: str
    source: Optional[str]
    url: Optional[str] = None
    date: str
    total_views: int
    total_shares: int
    has_viewed: bool = False
    has_shared: bool = False
    is_attended: bool = False
    is_pinned: bool = False
    class Config:
        from_attributes = True


class InsightResponse(BaseModel):
    insights: List[InsightItems]
    current_page: int
    total_pages: int
    total_insights: int
    is_pro: bool


class InsightCreate(BaseModel):
    title: str
    category: str
    read_time: str
    what_changed: str
    why_it_matters: str
    action_to_take: str
    source: Optional[str] = None
    date: str
    url: Optional[str] = None


class ViewInsightRequest(BaseModel):
    insight_id: int


class ShareInsightRequest(BaseModel):
    insight_id: int

    class Config:
        extra = "ignore"


class PinInsightRequest(BaseModel):
    insight_id: int


class PinAlertRequest(BaseModel):
    alert_id: int


class ChopsBreakdown(BaseModel):
    total_chops: int
    alert_reading_chops: int
    alert_sharing_chops: int
    insight_reading_chops: int
    insight_sharing_chops: int
    referral_chops: int
    referral_count: int


class TrendCreate(BaseModel):
    """Pydantic model for creating a trend"""
    title: str
    industry: str
    description: str
    engagement: Optional[str] = None
    growth: Optional[str] = None
    viral_score: int
    search_volume: Optional[str] = None
    peak_time: Optional[str] = None
    competition: Optional[str] = "medium"
    opportunity: Optional[str] = None
    nature: str
    hashtags: Optional[List[str]] = None
    platforms: Optional[List[str]] = None
    action_items: str


class TrendResponse(BaseModel):
    """Pydantic model for trend response"""
    id: int
    title: str
    industry: str
    description: str
    engagement: Optional[str]
    growth: Optional[str]
    viral_score: int
    search_volume: Optional[str]
    peak_time: Optional[str]
    competition: str
    opportunity: Optional[str]
    nature: str
    hashtags: Optional[List[str]]
    platforms: Optional[List[str]]
    action_items: str
    is_active: bool
    created_at: datetime

    class Config:
        from_attributes = True




'''Commission and Payout Pydantic Models'''
class ApproveCommissionsRequest(BaseModel):
    """Request model for approving commissions"""
    commission_ids: Optional[List[int]] = None
    payment_method: Optional[str] = 'stripe'
    amount: Optional[Decimal] = None

    class Config:
        from_attributes = True






'''Security Architecture Tables'''
# User Session Table
class UserSession(Base):
    __tablename__ = "user_sessions"

    id = Column(String(64), primary_key=True)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    ip_address = Column(INET, nullable=False)
    user_agent = Column(Text)
    is_active = Column(Boolean, default=True)
    last_activity = Column(DateTime(timezone=True), server_default=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    revoked_at = Column(DateTime(timezone=True))

    __table_args__ = (
        Index("idx_user_sessions_user_id", "user_id"),
        Index("idx_user_sessions_active", "is_active"),
    )


# Security Event Table
class SecurityEvent(Base):
    __tablename__ = "security_events"

    id = Column(Integer, primary_key=True, index=True)
    type = Column(String(50), nullable=False)
    severity = Column(String(20), nullable=False)
    user_id = Column(UUID(as_uuid=True))
    ip_address = Column(INET, nullable=False)
    location = Column(String(255))
    description = Column(Text, nullable=False)
    status = Column(String(50), nullable=False)
    details = Column(JSONB)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_security_events_type", "type"),
        Index("idx_security_events_severity", "severity"),
        Index("idx_security_events_ip", "ip_address"),
        Index("idx_security_events_created", created_at.desc()),
    )


# IP Blacklist Table
class IPBlacklist(Base):
    __tablename__ = "ip_blacklist"

    id = Column(Integer, primary_key=True, index=True)
    ip_address = Column(INET, unique=True, nullable=False)
    reason = Column(Text, nullable=False)
    email = Column(String(255), nullable=True)  # Email that attempted login from this IP
    is_active = Column(Boolean, default=True)
    blocked_at = Column(DateTime(timezone=True), server_default=func.now())
    blocked_by = Column(UUID(as_uuid=True))
    expires_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_ip_blacklist_ip", "ip_address"),
        Index("idx_ip_blacklist_active", "is_active"),
    )


# Failed Login Attempt Table
class FailedLoginAttempt(Base):
    __tablename__ = "failed_login_attempts"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), nullable=False)
    ip_address = Column(INET, nullable=False)
    user_agent = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_failed_logins_email", "email"),
        Index("idx_failed_logins_ip", "ip_address"),
        Index("idx_failed_logins_time", created_at.desc()),
    )


# Firewall Rule Table
class FirewallRule(Base):
    __tablename__ = "firewall_rules"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    type = Column(String(50), nullable=False)
    status = Column(String(20), default="active")
    is_active = Column(Boolean, default=True)
    priority = Column(String(20), nullable=False)
    description = Column(Text)
    rule_config = Column(JSONB, nullable=False)
    hits = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_firewall_rules_status", "status"),
        Index("idx_firewall_rules_priority", "priority"),
    )


# Vulnerability Scan Table
class VulnerabilityScan(Base):
    __tablename__ = "vulnerability_scans"

    id = Column(Integer, primary_key=True, index=True)
    scan_type = Column(String(100), nullable=False)
    status = Column(String(50), nullable=False)
    severity = Column(String(20))
    findings = Column(Integer, default=0)
    scan_results = Column(JSONB)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True))
    duration_seconds = Column(Integer)

    __table_args__ = (
        Index("idx_vulnerability_scans_status", "status"),
        Index("idx_vulnerability_scans_started", started_at.desc()),
    )


# Platform Balance Snapshot Table — one row per periodic balance check
# (see run_flutterwave_balance_monitor_job in api/main.py), so the admin
# Revenue page can show the platform's real, current payout-provider
# balance and its recent trend, not just a live-only in-memory number.
class PlatformBalanceSnapshot(Base):
    __tablename__ = "platform_balance_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    provider = Column(String(50), nullable=False)  # "flutterwave", "stripe"
    currency = Column(String(10), nullable=False)  # "NGN", "USD", ...
    available_balance = Column(Numeric(precision=14, scale=2), nullable=True)  # NULL if the provider couldn't be reached
    ledger_balance = Column(Numeric(precision=14, scale=2), nullable=True)
    pending_obligations = Column(Numeric(precision=14, scale=2), nullable=True)  # sum of our own pending/processing payouts in this currency at check time
    threshold = Column(Numeric(precision=14, scale=2), nullable=True)  # the minimum this check compared against
    below_threshold = Column(Boolean, nullable=False, default=False)
    check_failed = Column(Boolean, nullable=False, default=False)  # provider unreachable / API error
    error_message = Column(Text, nullable=True)
    checked_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_platform_balance_provider_currency_time", "provider", "currency", checked_at.desc()),
    )


class FlutterwaveTransferEvent(Base):
    """
    Every transfer-related Flutterwave webhook we receive, recorded as-is
    before any matching/branching logic runs — so a transfer we can't tie to
    one of our own Payout rows (e.g. a brand-new transfer sent directly from
    Flutterwave's dashboard, with no PAYOUT-{id} reference) still leaves a
    row here instead of only a Railway log line that scrolls away.
    """
    __tablename__ = "flutterwave_transfer_events"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(50), nullable=True)
    reference = Column(String(255), nullable=True, index=True)
    transfer_id = Column(String(50), nullable=True, index=True)  # Flutterwave's own id for this attempt
    status = Column(String(30), nullable=True)
    amount = Column(Numeric(precision=14, scale=2), nullable=True)
    currency = Column(String(10), nullable=True)
    matched_payout_id = Column(Integer, ForeignKey("payouts.id"), nullable=True, index=True)
    raw_payload = Column(Text, nullable=True)
    received_at = Column(DateTime(timezone=True), server_default=func.now())


# Audit Log Table
class AuditLog(Base):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    action = Column(String(100), nullable=False)
    resource_type = Column(String(50), nullable=False)
    resource_id = Column(String(255))
    ip_address = Column(INET, nullable=False)
    user_agent = Column(Text)
    changes = Column(JSONB)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_audit_log_user", "user_id"),
        Index("idx_audit_log_action", "action"),
        Index("idx_audit_log_created", created_at.desc()),
    )


# Password Reset Token Table
class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    token = Column(String(255), unique=True, nullable=False)
    ip_address = Column(INET, nullable=False)
    used = Column(Boolean, default=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_password_reset_token", "token"),
        Index("idx_password_reset_user", "user_id"),
    )


# Security Metrics Summary View-Model
class SecurityMetricsSummary(Base):
    """
    ORM Model for the security_metrics_summary view.
    Used for retrieving aggregate security data.
    """
    __tablename__ = "security_metrics_summary"

    # Views don't have PKs, but SQLAlchemy requires one
    # Using total_events_24h as a dummy PK since it's likely unique enough for reading
    total_events_24h = Column(Integer, primary_key=True)
    high_severity_events_24h = Column(Integer)
    blocked_attacks_24h = Column(Integer)
    failed_logins_24h = Column(Integer)
    active_blacklisted_ips = Column(Integer)
    active_firewall_rules = Column(Integer)


class SecurityMetricsResponse(BaseModel):
    threatLevel: str
    blockedAttacks: int
    failedLogins: int
    suspiciousActivity: int
    activeFirewallRules: int
    lastSecurityScan: str

    model_config = ConfigDict(from_attributes=True)


class CommissionResponse(BaseModel):
    """Response model for commission data"""
    id: int
    user_id: int
    referred_user_id: Optional[int]
    subscription_id: Optional[int]
    amount: float
    currency: Optional[str]
    status: str
    created_at: datetime
    approved_at: Optional[datetime]
    paid_at: datetime

    class Config:
        from_attributes = True


class PayoutResponse(BaseModel):
    """Response model for payout data"""
    id: int
    user_id: int
    amount: float
    currency: str
    status: str
    provider: Optional[str]
    provider_payout_id: Optional[str]
    created_at: datetime
    processed_at: Optional[datetime]

    class Config:
        from_attributes = True


class CommissionSummaryResponse(BaseModel):
    """Summary model for commission statistics"""
    total_commissions: float
    paid_commissions: float
    pending_commissions: float
    commission_count: int

    class Config:
        from_attributes = True


class PayoutAccountCreate(BaseModel):
    """Request model for creating/updating payout account"""
    payment_method: str  # stripe, flutterwave, paypal
    stripe_account_id: Optional[str] = None
    bank_name: Optional[str] = None
    account_number: Optional[str] = None
    account_name: Optional[str] = None
    bank_code: Optional[str] = None
    paypal_email: Optional[str] = None

    class Config:
        from_attributes = True


class PayoutRequest(BaseModel):
    """Request model for requesting a payout"""
    amount: float
    payment_method: str  # stripe, flutterwave, paypal

    class Config:
        from_attributes = True


'''System Settings Table'''
class SystemSettings(Base):
    __tablename__ = "system_settings"

    id = Column(Integer, primary_key=True, index=True)

    # General
    site_name = Column(String(255), default="AI Business Analyst")
    support_email = Column(String(255), default="support@aitugo.com")
    default_language = Column(String(10), default="en")
    timezone = Column(String(50), default="UTC")

    # Limits
    max_analyses_basic = Column(Integer, default=5)
    max_analyses_pro = Column(Integer, default=50)
    max_analyses_premium = Column(Integer, default=500)

    # AI Settings
    primary_ai_model = Column(String(100), default="gpt-4")
    analysis_timeout = Column(Integer, default=120)  # seconds
    max_tokens = Column(Integer, default=2000)
    temperature = Column(Float, default=0.7)
    enable_predictive_analytics = Column(Boolean, default=True)
    generate_recommendations = Column(Boolean, default=True)
    include_confidence_scores = Column(Boolean, default=True)
    enable_experimental_features = Column(Boolean, default=False)

    # Security
    require_mfa_admin = Column(Boolean, default=False)
    force_password_reset_90 = Column(Boolean, default=False)
    lock_accounts_after_failed_attempts = Column(Boolean, default=True)
    data_retention_days = Column(Integer, default=90)
    backup_frequency = Column(String(50), default="daily")

    # Billing
    monthly_price = Column(Float, default=29.99)
    quarterly_price = Column(Float, default=79.99)
    yearly_price = Column(Float, default=299.99)

    # Founding prices (see subscriptions/founding.py). Everyone who pays
    # before founding_monthly_ends_at pays the founding price: monthly on
    # every payment until then; quarterly/yearly on the first payment of each.
    # founding_watch_enabled and founding_member_limit are no longer used
    # (there is no cap any more); the columns are kept so nothing breaks.
    founding_watch_enabled = Column(Boolean, default=False, server_default="false")
    founding_member_limit = Column(Integer, default=500, server_default="500")
    founding_monthly_ends_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


# ============================================================================
# MISSIONS SYSTEM MODELS
# ============================================================================

class Mission(Base):
    """
    Missions are structured action plans that guide users through tasks.
    Each mission has multiple steps and rewards chops upon completion.
    """
    __tablename__ = "missions"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    category = Column(String(100), nullable=True)  # sales, marketing, product, etc.
    difficulty = Column(String(50), default="beginner")  # beginner, intermediate, advanced
    total_steps = Column(Integer, nullable=False)
    points_reward = Column(Integer, default=0)
    estimated_days = Column(Integer, nullable=False)
    is_active = Column(Boolean, default=True)
    order_index = Column(Integer, default=0)
    icon = Column(String(100), nullable=True)
    color_theme = Column(String(50), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    steps = relationship("MissionStep", back_populates="mission", cascade="all, delete-orphan", order_by="MissionStep.order_index")
    user_missions = relationship("UserMission", back_populates="mission")


class MissionStep(Base):
    """
    Individual steps within a mission.
    Each step has a specific task and can award points.
    """
    __tablename__ = "mission_steps"

    id = Column(Integer, primary_key=True, index=True)
    mission_id = Column(Integer, ForeignKey("missions.id", ondelete="CASCADE"), nullable=False)
    day = Column(Integer, nullable=False)
    label = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    points = Column(Integer, default=0)
    order_index = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    mission = relationship("Mission", back_populates="steps")
    user_step_completions = relationship("UserMissionStep", back_populates="step")


class UserMission(Base):
    """
    Tracks which missions a user has started/completed.
    """
    __tablename__ = "user_missions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    mission_id = Column(Integer, ForeignKey("missions.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(50), default="active")  # active, completed, abandoned
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
    progress_percentage = Column(Integer, default=0)
    completed_steps = Column(Integer, default=0)

    # Relationships
    mission = relationship("Mission", back_populates="user_missions")
    step_completions = relationship("UserMissionStep", back_populates="user_mission", cascade="all, delete-orphan")

    # Indexes
    __table_args__ = (
        Index('idx_user_mission_user_id', 'user_id'),
        Index('idx_user_mission_status', 'status'),
    )


class UserMissionStep(Base):
    """
    Tracks completion of individual mission steps by users.
    """
    __tablename__ = "user_mission_steps"

    id = Column(Integer, primary_key=True, index=True)
    user_mission_id = Column(Integer, ForeignKey("user_missions.id", ondelete="CASCADE"), nullable=False, index=True)
    step_id = Column(Integer, ForeignKey("mission_steps.id", ondelete="CASCADE"), nullable=False, index=True)
    completed = Column(Boolean, default=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    reflection = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user_mission = relationship("UserMission", back_populates="step_completions")
    step = relationship("MissionStep", back_populates="user_step_completions")


# ============================================================================
# USER SETTINGS MODEL
# ============================================================================

class UserSettings(Base):
    """
    Stores user preferences and settings.
    """
    __tablename__ = "user_settings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)

    # Notification Settings
    email_notifications = Column(Boolean, default=True)
    push_notifications = Column(Boolean, default=True)
    analysis_reminders = Column(Boolean, default=True)
    community_notifications = Column(Boolean, default=True)
    notification_prefs = Column(JSON, nullable=True)

    # Decision Engine Settings
    active_constraint_mode = Column(Boolean, default=True)
    pending_task_reminders = Column(Boolean, default=True)

    # Display Settings
    dark_mode = Column(Boolean, default=False)
    compact_view = Column(Boolean, default=False)

    # Privacy Settings
    profile_visibility = Column(String(50), default="community")  # public, community, private
    show_earnings = Column(Boolean, default=True)

    # Community Settings
    show_mission_comments_in_community = Column(Boolean, default=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class PushSubscription(Base):
    """Web Push endpoint and encryption keys registered by a user's browser/device."""
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint = Column(Text, nullable=False, unique=True)
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    user_agent = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


# ──────────────────────────────────────────────
# Community Models
# ──────────────────────────────────────────────

class CommunityChannel(Base):
    __tablename__ = "community_channels"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    slug = Column(String(100), unique=True, index=True, nullable=False)
    description = Column(Text, nullable=True)
    category = Column(String(50), nullable=False, default="General")
    member_count = Column(Integer, default=0)
    post_count = Column(Integer, default=0)
    icon = Column(String(20), nullable=True)
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    members = relationship("ChannelMember", back_populates="channel", cascade="all, delete-orphan")
    discussions = relationship("CommunityDiscussion", back_populates="channel", cascade="all, delete-orphan")


class ChannelMember(Base):
    __tablename__ = "channel_members"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    channel_id = Column(Integer, ForeignKey("community_channels.id", ondelete="CASCADE"), nullable=False)
    is_moderator = Column(Boolean, default=False)
    joined_at = Column(DateTime(timezone=True), server_default=func.now())
    channel = relationship("CommunityChannel", back_populates="members")
    user = relationship("User")


class CommunityDiscussion(Base):
    __tablename__ = "community_discussions"
    id = Column(Integer, primary_key=True, index=True)
    channel_id = Column(Integer, ForeignKey("community_channels.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    tags = Column(JSON, nullable=True)
    like_count = Column(Integer, default=0)
    reply_count = Column(Integer, default=0)
    view_count = Column(Integer, default=0)
    chops_gifted = Column(Integer, default=0)
    spice_count = Column(Integer, default=0)
    quoted_discussion_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="SET NULL"), nullable=True)
    ai_takeaways = Column(JSON, nullable=True)
    is_pinned = Column(Boolean, default=False, index=True)
    post_type = Column(String(50), default="discussion")  # discussion | reflection | spiced | poll
    analysis_id = Column(Integer, ForeignKey("business_analyses.id", ondelete="SET NULL"), nullable=True)
    analysis_goal = Column(Text, nullable=True)  # Brief business goal/description of analysis
    mission_task = Column(Text, nullable=True)   # Mission task executed
    tagged_user_ids = Column(JSON, nullable=True, default=list)  # array of tagged user IDs
    visibility = Column(String(30), default="public")  # public | tagged_only
    poll_data = Column(JSON, nullable=True)  # poll options and metadata
    voo_status = Column(String(30), server_default="untracked", default="untracked", nullable=False)  # untracked | pending_replies | scheduled | completed | skipped
    voo_scheduled_for = Column(DateTime(timezone=True), nullable=True)
    voo_reply_id = Column(Integer, ForeignKey("discussion_replies.id", ondelete="SET NULL", use_alter=True, name="fk_community_discussions_voo_reply_id"), nullable=True)
    is_resolved = Column(Boolean, default=False, server_default="false")
    cooked_milestone_awarded = Column(Boolean, default=False, server_default="false")
    # Set by an admin: the post is off-topic for Lavoo, so Google never
    # indexes it (api/services/buildroom_seo.py). Members still see it.
    # Deferred and with only a database default: never read or written unless
    # asked for, so the feed and new posts keep working in the moment after a
    # deploy before startup adds the column.
    off_topic = deferred(Column(Boolean, server_default="false", nullable=False))
    decision_note = Column(Text, nullable=True)
    chosen_reply_id = Column(Integer, ForeignKey("discussion_replies.id", ondelete="SET NULL", use_alter=True, name="fk_community_discussions_chosen_reply_id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    __table_args__ = (
        Index("idx_discussions_feed_sort", "is_pinned", "created_at"),
        Index("idx_discussions_channel_sort", "channel_id", "created_at"),
    )
    channel = relationship("CommunityChannel", back_populates="discussions")
    user = relationship("User")
    analysis = relationship("BusinessAnalysis", foreign_keys=[analysis_id])
    quoted_discussion = relationship("CommunityDiscussion", remote_side="[CommunityDiscussion.id]", foreign_keys=[quoted_discussion_id])
    replies = relationship("DiscussionReply", back_populates="discussion", foreign_keys="[DiscussionReply.discussion_id]", cascade="all, delete-orphan")
    likes = relationship("DiscussionLike", back_populates="discussion", cascade="all, delete-orphan")
    bookmarks = relationship("DiscussionBookmark", back_populates="discussion", cascade="all, delete-orphan")
    poll_votes = relationship("DiscussionPollVote", back_populates="discussion", cascade="all, delete-orphan")
    voo_reply = relationship("DiscussionReply", foreign_keys=[voo_reply_id], post_update=True)


class DiscussionPollVote(Base):
    __tablename__ = "discussion_poll_votes"
    __table_args__ = (UniqueConstraint("discussion_id", "user_id", name="uq_discussion_user_vote"),)
    id = Column(Integer, primary_key=True, index=True)
    discussion_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    option_index = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    discussion = relationship("CommunityDiscussion", back_populates="poll_votes")
    user = relationship("User")



class DiscussionReply(Base):
    __tablename__ = "discussion_replies"
    id = Column(Integer, primary_key=True, index=True)
    discussion_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    parent_reply_id = Column(Integer, ForeignKey("discussion_replies.id", ondelete="CASCADE"), nullable=True)
    content = Column(Text, nullable=False)
    tagged_user_ids = Column(JSON, nullable=True, default=list)  # array of tagged user IDs
    like_count = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    discussion = relationship("CommunityDiscussion", back_populates="replies", foreign_keys=[discussion_id])
    user = relationship("User")
    sub_replies = relationship(
        "DiscussionReply",
        foreign_keys="[DiscussionReply.parent_reply_id]",
        back_populates="parent_reply",
        cascade="all, delete-orphan",
    )
    parent_reply = relationship(
        "DiscussionReply",
        foreign_keys="[DiscussionReply.parent_reply_id]",
        back_populates="sub_replies",
        remote_side="[DiscussionReply.id]",
    )


class VooAngleLog(Base):
    __tablename__ = "voo_angle_log"

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    prompt_version = Column(String(50), nullable=True)
    question_type = Column(String(50), nullable=True)
    opening = Column(Text, nullable=False)
    test = Column(Text, nullable=False)
    angle = Column(Text, nullable=True)
    angle_type = Column(String(100), nullable=False)
    reasoning = Column(Text, nullable=True)
    direct_answer = deferred(Column(Text, nullable=True))
    obvious_answer = Column(Text, nullable=True)
    warnings = deferred(Column(JSON, nullable=True))
    model = Column(String(100), nullable=True)

    discussion = relationship("CommunityDiscussion")


class VooFollowupLog(Base):
    __tablename__ = "voo_followup_log"

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="CASCADE"), nullable=False, index=True)
    parent_message_id = Column(Integer, ForeignKey("discussion_replies.id", ondelete="SET NULL"), nullable=True)
    replier_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    prompt_version = Column(String(50), nullable=True)
    reply_type = Column(String(50), nullable=False)
    changes_original = Column(Boolean, default=False)
    reply = Column(Text, nullable=False)
    reasoning = Column(Text, nullable=True)
    model = Column(String(100), nullable=True)

    discussion = relationship("CommunityDiscussion")


class VooCallLog(Base):
    __tablename__ = "voo_call_log"

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, nullable=True, index=True)
    mode = Column(String(20), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    prompt_version = Column(String(50), nullable=True)
    assembled_user_prompt = Column(Text, nullable=True)
    system_prompt_hash = Column(String(64), nullable=True)
    raw_response = Column(Text, nullable=True)
    validation_result = Column(Text, nullable=True)
    retry_count = Column(Integer, default=0)


class VooMissionStudy(Base):
    __tablename__ = "voo_mission_studies"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    analysis_id = Column(Integer, ForeignKey("business_analyses.id", ondelete="CASCADE"), nullable=False, index=True)
    step_day = Column(Integer, nullable=False, default=1)
    evidence_hash = Column(String(64), nullable=False, index=True)
    badge = Column(String(80), nullable=False)
    insight_type = Column(String(40), nullable=False, default="tactical")
    insight_text = Column(Text, nullable=False)
    study_summary = Column(Text, nullable=True)
    observations = Column(JSON, nullable=True)
    next_move = Column(Text, nullable=True)
    dossier_snapshot = Column(JSON, nullable=True)
    model_used = Column(String(100), nullable=True)
    source = Column(String(30), nullable=False, default="ai")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class DiscussionLike(Base):
    __tablename__ = "discussion_likes"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    discussion_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    discussion = relationship("CommunityDiscussion", back_populates="likes")


class DiscussionBookmark(Base):
    __tablename__ = "discussion_bookmarks"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    discussion_id = Column(Integer, ForeignKey("community_discussions.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    discussion = relationship("CommunityDiscussion", back_populates="bookmarks")


class CommunityEvent(Base):
    __tablename__ = "community_events"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    event_type = Column(String(50), nullable=False, default="Webinar")
    scheduled_at = Column(DateTime(timezone=True), nullable=True)
    duration_minutes = Column(Integer, default=60)
    max_attendees = Column(Integer, nullable=True)
    attendee_count = Column(Integer, default=0)
    host_name = Column(String(100), nullable=True)
    meeting_link = Column(String(500), nullable=True)
    is_published = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    registrations = relationship("EventRegistration", back_populates="event", cascade="all, delete-orphan")


class EventRegistration(Base):
    __tablename__ = "event_registrations"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    event_id = Column(Integer, ForeignKey("community_events.id", ondelete="CASCADE"), nullable=False)
    registered_at = Column(DateTime(timezone=True), server_default=func.now())
    event = relationship("CommunityEvent", back_populates="registrations")
    user = relationship("User")


class FounderInsightCard(Base):
    __tablename__ = "founder_insight_cards"
    id = Column(Integer, primary_key=True, index=True)
    highlight_stat = Column(String(50), nullable=True)
    insight_text = Column(Text, nullable=False)
    source = Column(String(255), nullable=False)
    category = Column(String(50), default="african_tech")
    accent_color = Column(String(20), default="#e87a02")
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class BuildRoomWeeklyInsight(Base):
    __tablename__ = "build_room_weekly_insights"

    id = Column(Integer, primary_key=True, index=True)
    week_key = Column(String(16), unique=True, index=True, nullable=False)
    insight_text = Column(Text, nullable=False)
    lesson = deferred(Column(Text, nullable=True))
    highlight_phrase = Column(String(120), nullable=True)
    angle = Column(String(60), nullable=False, default="reflections_momentum")
    cta = deferred(Column(String(60), nullable=True))
    cta_label = Column(String(60), nullable=False, default="Add Reflection")
    cta_topic = Column(String(60), nullable=False, default="reflections")
    based_on = deferred(Column(JSON, nullable=True))
    supporting_stat_note = Column(Text, nullable=True)
    evidence_snapshot = Column(JSON, nullable=True)
    model_used = Column(String(120), nullable=True)
    source = Column(String(30), nullable=False, default="nvidia")
    window_days = Column(Integer, nullable=False, default=7)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CommunityActivity(Base):
    __tablename__ = "community_activities"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    action_type = Column(String(50), nullable=False)
    target_id = Column(Integer, nullable=True)
    target_type = Column(String(50), nullable=True)
    target_name = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    user = relationship("User")


class SavedItem(Base):
    __tablename__ = "saved_items"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    item_id = Column(Integer, nullable=False)
    item_type = Column(String(50), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    user = relationship("User")

# ─── Marketplace Models ──────────────────────────────────────────────────────

class MarketplaceTool(Base):
    __tablename__ = "marketplace_tools"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    author = Column(String(100), nullable=False)
    description = Column(Text, nullable=False)
    full_description = Column(Text, nullable=True)
    category = Column(String(100), nullable=False, default="AI Tools")
    price = Column(Float, default=0.0)
    tags = Column(JSON, nullable=True)
    features = Column(JSON, nullable=True)  # list of strings
    icon_name = Column(String(50), nullable=False, default="Cpu")
    color_theme = Column(String(30), nullable=False, default="orange")
    sales_count = Column(Integer, default=0)
    rating = Column(Float, default=0.0)
    review_count = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)
    purchase_url = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    purchases = relationship("MarketplacePurchase", back_populates="tool", cascade="all, delete-orphan")


class MarketplacePurchase(Base):
    __tablename__ = "marketplace_purchases"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    tool_id = Column(Integer, ForeignKey("marketplace_tools.id", ondelete="CASCADE"), nullable=False)
    status = Column(String(50), nullable=False, default="pending")  # pending, completed, refunded
    amount_paid = Column(Float, default=0.0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    user = relationship("User")
    tool = relationship("MarketplaceTool", back_populates="purchases")


class MarketplaceRequest(Base):
    __tablename__ = "marketplace_requests"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    budget = Column(String(100), nullable=True)
    timeline = Column(String(100), nullable=True)
    status = Column(String(50), nullable=False, default="open")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    user = relationship("User")


class CreatorListing(Base):
    __tablename__ = "creator_listings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    full_description = Column(Text, nullable=True)
    listing_type = Column(String(50), nullable=False)  # Template|Playbook|Service|Tool|Course|Automation|Consulting|Strategy
    category = Column(String(100), nullable=False)
    price = Column(Float, default=0.0)
    tags = Column(JSON, nullable=True)
    features = Column(JSON, nullable=True)
    icon_name = Column(String(50), nullable=False, default="Cpu")
    color_theme = Column(String(30), nullable=False, default="orange")
    purchase_url = Column(String(500), nullable=True)
    sales_count = Column(Integer, default=0)
    rating = Column(Float, default=0.0)
    review_count = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    user = relationship("User")


class MvpFeature(Base):
    """Feature flag controlling which pages/features are visible in the customer app."""
    __tablename__ = "mvp_features"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False, unique=True)
    directory = Column(String(500), nullable=False, unique=True)
    is_in_mvp = Column(Boolean, nullable=False, default=False)
    has_sub_pages = Column(Boolean, nullable=False, default=False)
    launch_date = Column(String(100), nullable=True)
    is_in_next_feature_launch = Column(Boolean, nullable=False, default=False)
    # JSON array of sub-pages: [{name, directory, is_in_mvp, ...}]
    sub_pages = Column(JSON, nullable=True, default=list)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ============================================================================
# SIGNAL (BLOG) SYSTEM MODELS
# ============================================================================

class Signal(Base):
    """
    Signal — a moderator-authored blog post surfacing insights, trends, and
    opportunity intelligence for the Lavoo founder community.

    Only users whose role == UserRole.MODERATOR (or is_admin == True) may
    author Signals. Regular users engage via likes and comments.

    Engagement counters (like_count, comment_count, view_count) are
    denormalised onto this table so that list queries remain cheap without
    joining to junction tables on every request.
    """
    __tablename__ = "signals"

    id = Column(Integer, primary_key=True, index=True)
    author_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)

    # Core content
    title = Column(String(255), nullable=False)
    slug = Column(String(300), unique=True, nullable=False, index=True)
    excerpt = Column(Text, nullable=True)  # Short preview shown in cards
    content = Column(Text, nullable=False)  # Full Markdown / HTML body
    cover_image_url = Column(String(500), nullable=True)
    # Base64-encoded data URI (e.g. "data:image/png;base64,...") for a
    # moderator-uploaded cover image, stored directly in Postgres. Optional —
    # cover_image_url above is kept for backward compatibility / linking an
    # external image instead. Frontend prefers cover_image_data when present.
    cover_image_data = Column(Text, nullable=True)

    # Taxonomy
    category = Column(String(100), nullable=True, index=True)
    tags = Column(JSON, nullable=True)  # e.g. ["AI", "automation", "growth"]
    # Structured v37 editorial metadata: decision, key_line, points (list), move, checkup_prompt, problem_tag
    editorial_meta = Column(JSON, nullable=True)

    # Publishing lifecycle
    # Valid values: "draft" | "published" | "archived"
    status = Column(String(20), nullable=False, server_default="draft")
    published_at = Column(DateTime(timezone=True), nullable=True)

    # Display helpers
    read_time = Column(String(20), nullable=True)  # e.g. "5 min read"
    is_featured = Column(Boolean, default=False)
    is_pinned = Column(Boolean, default=False)

    # Denormalised engagement counters
    view_count = Column(Integer, default=0)
    like_count = Column(Integer, default=0)
    comment_count = Column(Integer, default=0)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    author = relationship("User", foreign_keys=[author_id], backref="signals")
    likes = relationship("SignalLike", back_populates="signal", cascade="all, delete-orphan")
    comments = relationship("SignalComment", back_populates="signal", cascade="all, delete-orphan")
    bookmarks = relationship("SignalBookmark", back_populates="signal", cascade="all, delete-orphan")

    __table_args__ = (
        # Covers the most common list query: published posts ordered by date
        Index("idx_signals_status_published", "status", "published_at"),
        Index("idx_signals_author", "author_id"),
    )


class SignalLike(Base):
    """
    Records a user liking a Signal post.

    Business rules:
    - One record per (user_id, signal_id) pair — enforced by unique index.
    - On creation  -> award LIKE_CHOPS (2) to user.total_chops
                      and user.signal_like_chops; increment signal.like_count.
    - On deletion  -> deduct LIKE_CHOPS from both counters;
                      decrement signal.like_count.
    - chops_awarded is stored for auditability and potential future
      refund logic if values change.
    """
    __tablename__ = "signal_likes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    signal_id = Column(Integer, ForeignKey("signals.id", ondelete="CASCADE"), nullable=False)
    chops_awarded = Column(Integer, default=2)  # Snapshot of the reward at like-time
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User")
    signal = relationship("Signal", back_populates="likes")

    __table_args__ = (
        # Primary uniqueness guarantee — prevents duplicate likes
        Index("idx_signal_likes_user_signal", "user_id", "signal_id", unique=True),
    )


class SignalComment(Base):
    """
    A comment on a Signal post.

    Supports one level of threading: top-level comments and direct replies.
    Replies are identified by a non-null parent_comment_id.

    Business rules:
    - On creation  -> award COMMENT_CHOPS (5) to user.total_chops
                      and user.signal_comment_chops; increment signal.comment_count.
    - On deletion  -> deduct COMMENT_CHOPS; decrement signal.comment_count.
                      Soft-deleted: is_deleted flips to True and content is
                      replaced with "[deleted]" to preserve thread structure.
    - Authors may edit their own comments; is_edited / edited_at are updated.
    - Moderators and admins may hard-delete any comment via the admin panel.
    """
    __tablename__ = "signal_comments"

    id = Column(Integer, primary_key=True, index=True)
    signal_id = Column(Integer, ForeignKey("signals.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    parent_comment_id = Column(Integer, ForeignKey("signal_comments.id", ondelete="CASCADE"), nullable=True)

    content = Column(Text, nullable=False)
    chops_awarded = Column(Integer, default=5)  # Snapshot of the reward at comment-time

    # Edit tracking
    is_edited = Column(Boolean, default=False)
    edited_at = Column(DateTime(timezone=True), nullable=True)

    # Soft delete — preserves thread shape; content is cleared to "[deleted]"
    is_deleted = Column(Boolean, default=False, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    signal = relationship("Signal", back_populates="comments")
    user = relationship("User")
    replies = relationship(
        "SignalComment",
        foreign_keys="[SignalComment.parent_comment_id]",
        back_populates="parent_comment",
        cascade="all, delete-orphan",
    )
    parent_comment = relationship(
        "SignalComment",
        foreign_keys="[SignalComment.parent_comment_id]",
        back_populates="replies",
        remote_side="[SignalComment.id]",
    )

    __table_args__ = (
        Index("idx_signal_comments_signal", "signal_id"),
        Index("idx_signal_comments_user", "user_id"),
    )


class SignalBookmark(Base):
    """Stores a reader's saved/bookmarked Signal posts."""
    __tablename__ = "signal_bookmarks"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    signal_id = Column(Integer, ForeignKey("signals.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User")
    signal = relationship("Signal", back_populates="bookmarks")

    __table_args__ = (
        Index("idx_signal_bookmarks_user_signal", "user_id", "signal_id", unique=True),
    )


class SignalReaderState(Base):
    """Persists a reader's Signal progress, 24h moves, weekly checkin dots, and newsletter preference."""
    __tablename__ = "signal_reader_states"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    progress_map = Column(JSON, nullable=True, default=dict)       # {signal_id_str: 0..100}
    completed_ids = Column(JSON, nullable=True, default=list)      # [signal_id, ...]
    moves = Column(JSON, nullable=True, default=list)              # [{signal_id, title, slug, text, done, saved_at}]
    daily_checkins = Column(JSON, nullable=True, default=list)     # ["YYYY-MM-DD", ...]
    weekly_subscribed = Column(Boolean, default=False, server_default="false")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User")


class SignalNewsletterSubscriber(Base):
    """Monday weekly Signal briefing subscribers (guests or signed-in accounts)."""
    __tablename__ = "signal_newsletter_subscribers"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    source = Column(String(60), default="signal_weekly")
    is_active = Column(Boolean, default=True, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class SignalEvent(Base):
    """Tracks real Signal funnel events: view, finish, checkup_click, checkup_start, share."""
    __tablename__ = "signal_events"

    id = Column(Integer, primary_key=True, index=True)
    signal_id = Column(Integer, ForeignKey("signals.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event_type = Column(String(40), nullable=False, index=True)
    problem_tag = Column(String(40), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


# ─── Signal Pydantic Models ──────────────────────────────────────────────────

class SignalCreate(BaseModel):
    """Request body for creating a new Signal post."""
    title: str
    slug: Optional[str] = None
    content: str
    excerpt: Optional[str] = None
    cover_image_url: Optional[str] = None
    cover_image_data: Optional[str] = None
    category: Optional[str] = None
    tags: Optional[List[str]] = None
    editorial_meta: Optional[dict] = None
    status: Optional[str] = "draft"  # "draft" | "published"
    is_featured: Optional[bool] = False
    is_pinned: Optional[bool] = False


class SignalUpdate(BaseModel):
    """Request body for updating an existing Signal post (all fields optional)."""
    title: Optional[str] = None
    slug: Optional[str] = None
    content: Optional[str] = None
    excerpt: Optional[str] = None
    cover_image_url: Optional[str] = None
    cover_image_data: Optional[str] = None
    category: Optional[str] = None
    tags: Optional[List[str]] = None
    editorial_meta: Optional[dict] = None
    status: Optional[str] = None
    is_featured: Optional[bool] = None
    is_pinned: Optional[bool] = None


class SignalReaderStateUpdate(BaseModel):
    """Partial update to an authenticated reader's Signal state."""
    signal_id: Optional[int] = None
    progress: Optional[int] = None
    completed: Optional[bool] = None
    move_action: Optional[dict] = None   # {action: "add"|"toggle"|"remove", signal_id?, title?, slug?, text?}
    checkin_date: Optional[str] = None  # YYYY-MM-DD
    weekly_subscribed: Optional[bool] = None


class SignalSubscribeRequest(BaseModel):
    """Subscribe an email address to The Signal Monday briefing."""
    email: Optional[str] = None
    source: Optional[str] = "signal_weekly"


class SignalEventRequest(BaseModel):
    """Track a reader or Check-up conversion event on a Signal."""
    event_type: str
    problem_tag: Optional[str] = None


class SignalAuthorResponse(BaseModel):
    """Minimal author profile embedded in Signal responses."""
    id: int
    name: str
    avatar_url: Optional[str] = None
    role: str

    class Config:
        from_attributes = True


class SignalResponse(BaseModel):
    """Full Signal representation returned by the API."""
    id: int
    title: str
    slug: str
    excerpt: Optional[str]
    content: str
    cover_image_url: Optional[str]
    cover_image_data: Optional[str] = None
    category: Optional[str]
    tags: Optional[List[str]]
    editorial_meta: Optional[dict] = None
    status: str
    read_time: Optional[str]
    is_featured: bool
    is_pinned: bool
    view_count: int
    like_count: int
    comment_count: int
    published_at: Optional[datetime]
    created_at: datetime
    updated_at: Optional[datetime]
    author: SignalAuthorResponse
    has_liked: bool = False  # Resolved per-request against the auth user
    has_bookmarked: bool = False

    class Config:
        from_attributes = True


class SignalListResponse(BaseModel):
    """Paginated Signal list returned by the list endpoint."""
    signals: List[dict]
    total: int
    page: int
    limit: int
    total_pages: int


class SignalCommentCreate(BaseModel):
    """Request body for posting a comment."""
    content: str
    parent_comment_id: Optional[int] = None


class SignalCommentUpdate(BaseModel):
    """Request body for editing a comment."""
    content: str


class SignalCommentAuthorResponse(BaseModel):
    """Minimal author profile embedded in comment responses."""
    id: int
    name: str
    avatar_url: Optional[str] = None
    role: str

    class Config:
        from_attributes = True


class SignalCommentResponse(BaseModel):
    """Single comment representation, including first-level replies."""
    id: int
    signal_id: int
    user_id: int
    parent_comment_id: Optional[int]
    content: str
    is_edited: bool
    edited_at: Optional[datetime]
    is_deleted: bool
    created_at: datetime
    author: SignalCommentAuthorResponse
    replies: List["SignalCommentResponse"] = []

    class Config:
        from_attributes = True


class SignalCommentListResponse(BaseModel):
    """Paginated comment list."""
    comments: List[dict]
    total: int
    page: int
    limit: int
    total_pages: int


# =============================================================================
# CONTACT FORM / INQUIRIES MODEL
# =============================================================================

class ContactMessage(Base):
    """
    Stores contact form inquiries submitted through the public website.
    Ensures zero message loss and gives admins an audit trail and reply history.
    """
    __tablename__ = "contact_messages"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False, index=True)
    company = Column(String(255), nullable=True)
    reason = Column(String(100), nullable=False, default="general")
    subject = Column(String(255), nullable=True)
    message = Column(Text, nullable=False)
    status = Column(String(50), default="unread", server_default="unread")  # unread, in_progress, replied, resolved, archived
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    notes = Column(Text, nullable=True)
    admin_replies = Column(JSON, nullable=True, default=list)
    last_replied_at = Column(DateTime(timezone=True), nullable=True)
    last_replied_by = Column(String(255), nullable=True)
