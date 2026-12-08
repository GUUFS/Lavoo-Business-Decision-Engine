
"""
Payout service for handling commission payouts via Stripe and Flutterwave
"""
import os
import stripe
import requests
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional
import logging
import json

from sqlalchemy import func
from sqlalchemy.orm import Session
from database.pg_models import (
    User, Commission, Payout, PayoutAccount, 
    CommissionSummary, NotificationType
)
from api.services.notification_service import NotificationService
from fastapi import BackgroundTasks
from emailing import email_service

from dotenv import load_dotenv
load_dotenv()

logger = logging.getLogger(__name__)

# Configure Stripe
stripe.api_key = os.getenv("STRIPE_SECRET_KEY")

# Flutterwave config (using NEXT_PUBLIC_ prefix to match .env)
FLUTTERWAVE_SECRET_KEY = os.getenv("NEXT_PUBLIC_FLUTTERWAVE_SECRET_KEY")
FLUTTERWAVE_BASE_URL = "https://api.flutterwave.com/v3"


class PayoutService:
    """
    Handles payouts to users via Stripe Connect or Flutterwave Transfers
    """
    
    MIN_PAYOUT_AMOUNT = Decimal("5.00")  # Minimum $10 for payout

    @staticmethod
    def _send_payout_success_email(user_id: int, amount, currency: str, payout_id: int, processed_at) -> None:
        """
        Adapter for the payout-completed notification. Every payout path used
        to queue `email_service.send_payout_success_email`, a function that
        was never defined anywhere — evaluating that attribute raised
        AttributeError inside the completion functions *before* their
        db.commit(), so a payout that genuinely succeeded (money already
        moved) could never be recorded as completed. Opens its own session
        because it runs as a background task, after the request's session
        has closed.

        Also creates the in-app bell/push notification. This is the one
        place every real completion path (the Flutterwave webhook, the
        Flutterwave/Stripe reconcile jobs, and the synchronous Stripe path)
        converges on — previously only commission_service.py's separate
        immediate Stripe auto-settle path created a bell notification, so a
        payout completed any other way (the common case) only ever emailed
        the user with nothing showing on their notification bell.
        """
        try:
            from database.pg_connections import SessionLocal
            with SessionLocal() as s:
                user = s.query(User).filter(User.id == user_id).first()
                payout = s.query(Payout).filter(Payout.id == payout_id).first()
                if not user or not user.email:
                    return
                email_service.email_service.send_payout_processed(
                    user_email=user.email,
                    name=user.name or "there",
                    amount=float(amount),
                    currency=currency,
                    payment_method=(payout.payment_method if payout else None) or "bank transfer",
                    transaction_id=str(payout.provider_payout_id if payout and payout.provider_payout_id else payout_id),
                    processing_date=(processed_at or datetime.now(timezone.utc)).strftime("%B %d, %Y"),
                )
                NotificationService.create_notification(
                    db=s, user_id=user_id,
                    type=NotificationType.PAYOUT_COMPLETED.value,
                    title="💸 Builder Bonus paid",
                    message=f"{amount} {currency} was sent to your {(payout.payment_method if payout else None) or 'payout'} account.",
                    link="/l/earnings",
                )
        except Exception as e:
            logger.error(f"Could not send payout success email for payout {payout_id}: {e}")
    
    @staticmethod
    def get_platform_stripe_available(currency: str) -> Optional[int]:
        """
        How much Stripe money Lavoo can spend right now, in pence/cents.
        Returns None if Stripe can't be reached.

        A Stripe transfer can only use "available" money. Money that is still
        "pending" (not yet settled) can't be sent, so we check first instead
        of trying a payout that is bound to fail.
        """
        try:
            balance = stripe.Balance.retrieve(api_key=os.getenv("STRIPE_SECRET_KEY"))
            for entry in balance.available:
                if str(entry.currency).lower() == currency.lower():
                    return int(entry.amount)
            return 0
        except Exception as e:
            logger.warning(f"[Stripe payout] could not read platform balance: {e}")
            return None

    @staticmethod
    def get_platform_flutterwave_available(currency: str = "NGN") -> Optional[Dict[str, Decimal]]:
        """
        How much Flutterwave money Lavoo can actually spend right now.

        Unlike get_platform_stripe_available above (pence/cents integers),
        Flutterwave's /balances endpoint reports amounts as plain floats in
        whole currency units (e.g. 12345.67 NGN) — returned here as
        Decimal to avoid float rounding on a real-money comparison.
        Returns None if Flutterwave can't be reached or the response is
        unusable; never raises.
        """
        try:
            response = requests.get(
                f"{FLUTTERWAVE_BASE_URL}/balances/{currency}",
                headers={"Authorization": f"Bearer {FLUTTERWAVE_SECRET_KEY}"},
                timeout=15,
            )
            if response.status_code != 200:
                logger.warning(
                    f"[FLW balance] non-200 reading {currency} balance: "
                    f"{response.status_code} {response.text}"
                )
                return None
            data = response.json().get("data") or {}
            return {
                "available": Decimal(str(data.get("available_balance", 0))),
                "ledger": Decimal(str(data.get("ledger_balance", 0))),
            }
        except Exception as e:
            logger.warning(f"[FLW balance] could not read platform balance: {e}")
            return None

    @staticmethod
    def check_flutterwave_balance(db: Session, background_tasks: BackgroundTasks, currency: str = "NGN") -> Dict[str, Any]:
        """
        Reads Lavoo's live Flutterwave balance, compares it against both a
        configurable safety floor (FLUTTERWAVE_MIN_BALANCE_NGN, default
        1,000) and whatever Lavoo currently owes (pending/processing
        Flutterwave payouts already queued in this currency), and records a
        PlatformBalanceSnapshot either way so the admin Revenue page has a
        real number and trend to show instead of nothing.

        Alerts the admin only on the transition INTO "low" or "unreachable"
        (comparing against the immediately-previous snapshot), not on every
        poll — a balance that stays low for a day shouldn't re-send the same
        email every couple of minutes.
        """
        from database.pg_models import PlatformBalanceSnapshot

        pending_obligations = db.query(
            func.coalesce(func.sum(Payout.amount), 0)
        ).filter(
            Payout.payment_method == 'flutterwave',
            Payout.currency == currency,
            Payout.status.in_(['pending', 'processing']),
        ).scalar() or Decimal("0.00")

        min_floor = Decimal(os.getenv("FLUTTERWAVE_MIN_BALANCE_NGN", "1000"))
        threshold = max(min_floor, pending_obligations)

        # Money that was EARNED in this currency but actually SENT through a
        # different rail — e.g. a GBP commission with no Flutterwave bank
        # account on file gets converted and paid out as NGN instead
        # (_attempt_immediate_payout in commission_service.py). The NGN left
        # this balance; the GBP it was converted from never did — it's still
        # sitting in the Flutterwave NGN account's own currency origin, which
        # is why the live balance alone doesn't tally with "what we've paid
        # out": a chunk of what's "paid" never actually left here.
        # original_currency is only ever set on a real cross-rail conversion
        # (see Payout.original_currency's own comment), so filtering on it
        # already excludes every same-currency, same-rail payout.
        held_via_other_rail = PayoutService.get_cross_rail_settled_total(db, currency)

        balance = PayoutService.get_platform_flutterwave_available(currency)

        previous = db.query(PlatformBalanceSnapshot).filter(
            PlatformBalanceSnapshot.provider == "flutterwave",
            PlatformBalanceSnapshot.currency == currency,
        ).order_by(PlatformBalanceSnapshot.checked_at.desc()).first()
        was_already_low = bool(previous and previous.below_threshold)
        was_already_failing = bool(previous and previous.check_failed)

        snapshot = PlatformBalanceSnapshot(
            provider="flutterwave",
            currency=currency,
            pending_obligations=pending_obligations,
            threshold=threshold,
        )
        if balance is None:
            snapshot.check_failed = True
            snapshot.below_threshold = False  # unknown, never asserted as a known-low reading
            snapshot.error_message = "Could not reach Flutterwave's balance endpoint"
        else:
            snapshot.available_balance = balance["available"]
            snapshot.ledger_balance = balance["ledger"]
            snapshot.below_threshold = balance["available"] < threshold

        db.add(snapshot)
        db.commit()

        if snapshot.below_threshold and not was_already_low:
            PayoutService._queue_admin_alert(
                background_tasks,
                f"⚠️ Flutterwave {currency} balance is low",
                (
                    f"Available: {snapshot.available_balance} {currency}. "
                    f"Pending/processing payouts already owed: {pending_obligations} {currency}. "
                    f"Safety floor: {min_floor} {currency}. "
                    "Builder Bonus payouts via Flutterwave will start failing or stalling "
                    "until the wallet is topped up in the Flutterwave dashboard."
                ),
            )
        elif snapshot.check_failed and not was_already_failing:
            PayoutService._queue_admin_alert(
                background_tasks,
                "⚠️ Could not check Flutterwave balance",
                f"The periodic Flutterwave {currency} balance check failed to reach "
                "Flutterwave's API. See server logs for detail.",
            )

        return {
            "available": float(snapshot.available_balance) if snapshot.available_balance is not None else None,
            "pending_obligations": float(pending_obligations),
            "threshold": float(threshold),
            "below_threshold": snapshot.below_threshold,
            "check_failed": snapshot.check_failed,
            "held_via_other_rail": float(held_via_other_rail),
        }

    @staticmethod
    def get_cross_rail_settled_total(db: Session, currency: str) -> Decimal:
        """Total of this currency's commissions that were actually settled
        by converting and sending them through a DIFFERENT provider's rail —
        money earned in `currency` that never physically left this
        provider's balance. See the call site's comment for why this
        matters for reconciliation."""
        return db.query(
            func.coalesce(func.sum(Payout.original_amount), 0)
        ).filter(
            Payout.original_currency == currency,
            Payout.status == 'completed',
        ).scalar() or Decimal("0.00")

    @staticmethod
    def check_stripe_balance(db: Session, background_tasks: BackgroundTasks, currency: str = "USD") -> Dict[str, Any]:
        """
        The Stripe-side counterpart to check_flutterwave_balance above — same
        shape, same PlatformBalanceSnapshot table (provider="stripe"), same
        edge-triggered admin alert, just reading get_platform_stripe_available
        (pence/cents) instead of Flutterwave's balances endpoint.
        """
        from database.pg_models import PlatformBalanceSnapshot

        pending_obligations = db.query(
            func.coalesce(func.sum(Payout.amount), 0)
        ).filter(
            Payout.payment_method == 'stripe',
            Payout.currency == currency,
            Payout.status.in_(['pending', 'processing']),
        ).scalar() or Decimal("0.00")

        min_floor = Decimal(os.getenv(f"STRIPE_MIN_BALANCE_{currency.upper()}", "0"))
        threshold = max(min_floor, pending_obligations)

        # See check_flutterwave_balance's held_via_other_rail comment — same
        # reasoning, mirrored direction: a NGN commission with no verified
        # Stripe Connect referrer gets converted and paid out via Flutterwave
        # instead, so the NGN never left Flutterwave and the equivalent in
        # this currency never left Stripe.
        held_via_other_rail = PayoutService.get_cross_rail_settled_total(db, currency)

        available_minor = PayoutService.get_platform_stripe_available(currency)
        available = (Decimal(available_minor) / 100) if available_minor is not None else None

        previous = db.query(PlatformBalanceSnapshot).filter(
            PlatformBalanceSnapshot.provider == "stripe",
            PlatformBalanceSnapshot.currency == currency,
        ).order_by(PlatformBalanceSnapshot.checked_at.desc()).first()
        was_already_low = bool(previous and previous.below_threshold)
        was_already_failing = bool(previous and previous.check_failed)

        snapshot = PlatformBalanceSnapshot(
            provider="stripe",
            currency=currency,
            pending_obligations=pending_obligations,
            threshold=threshold,
        )
        if available is None:
            snapshot.check_failed = True
            snapshot.below_threshold = False
            snapshot.error_message = "Could not reach Stripe's balance endpoint"
        else:
            snapshot.available_balance = available
            snapshot.below_threshold = available < threshold

        db.add(snapshot)
        db.commit()

        if snapshot.below_threshold and not was_already_low:
            PayoutService._queue_admin_alert(
                background_tasks,
                f"⚠️ Stripe {currency} balance is low",
                (
                    f"Available: {snapshot.available_balance} {currency}. "
                    f"Pending/processing payouts already owed: {pending_obligations} {currency}. "
                    "Add funds to the Stripe balance (Dashboard > Balances > Add to balance) — "
                    "Builder Bonus payouts via Stripe will start failing or stalling until then."
                ),
            )
        elif snapshot.check_failed and not was_already_failing:
            PayoutService._queue_admin_alert(
                background_tasks,
                "⚠️ Could not check Stripe balance",
                f"The periodic Stripe {currency} balance check failed to reach Stripe's API. See server logs.",
            )

        return {
            "available": float(snapshot.available_balance) if snapshot.available_balance is not None else None,
            "pending_obligations": float(pending_obligations),
            "threshold": float(threshold),
            "below_threshold": snapshot.below_threshold,
            "check_failed": snapshot.check_failed,
            "held_via_other_rail": float(held_via_other_rail),
        }

    # Tracks whether the system was already unhealthy last time this ran,
    # so the periodic job's admin alert fires on the transition into
    # trouble (and a once-per-6-hours reminder while it stays broken),
    # not on every single cycle.
    _last_integrity_status: str = "healthy"
    _last_integrity_alert: "datetime | None" = None
    # The latest full result, shown on the admin Engine Health page.
    _last_integrity_result: "dict | None" = None

    @staticmethod
    def stripe_invoice_is_recorded(db: Session, invoice) -> bool:
        """True if a paid Stripe invoice has a matching Subscriptions row.

        Our rows store whichever Stripe id the webhook had: the payment
        intent, the charge, the invoice, or (for a first payment) the Stripe
        subscription id. Steps:
          1. Try the invoice id.
          2. Ask Stripe for the payment intent that paid the invoice
             (InvoicePayment) and try that, and its charge.
          3. A FIRST invoice (billing_reason subscription_create) may be stored
             under the subscription id. A renewal is NOT matched that way,
             because the subscription id belongs to the first payment's row
             and would hide a missing renewal.
        """
        from database.pg_models import Subscriptions
        from subscriptions.admin_refunds import subscription_id_of_invoice

        # 1. The invoice as a plain dict, and its id.
        inv = invoice.to_dict() if hasattr(invoice, "to_dict") else dict(invoice)
        ids = [inv.get("id")]
        # 2. The payment intent (and charge) that paid it.
        try:
            payments = stripe.InvoicePayment.list(invoice=inv.get("id"), limit=5,
                                                  api_key=os.getenv("STRIPE_SECRET_KEY"))
            for row in (payments.to_dict() if hasattr(payments, "to_dict") else payments).get("data") or []:
                payment = row.get("payment") or {}
                ids += [payment.get("payment_intent"), payment.get("charge")]
        except Exception as e:
            logger.warning(f"[integrity-check] couldn't read payments of invoice {inv.get('id')}: {e}")
        # 3. First invoice only: the subscription id.
        if inv.get("billing_reason") == "subscription_create":
            ids.append(subscription_id_of_invoice(inv))
        ids = [i if isinstance(i, str) else (i or {}).get("id") for i in ids]
        ids = [i for i in ids if i]
        return bool(ids) and db.query(Subscriptions).filter(Subscriptions.transaction_id.in_(ids)).first() is not None

    @staticmethod
    def check_payout_system_integrity(db: Session) -> Dict[str, Any]:
        """
        A single live answer to "is the payout system actually working right
        now" — not a guess, a direct read of the same tables everything else
        in this file writes to. Every check here catches a DIFFERENT failure
        mode a silently-dead background job would otherwise hide:

        - balance jobs stop writing snapshots -> nobody notices the wallet
          emptied out until a real payout fails
        - the reconcile jobs stop running -> a payout sent to Flutterwave/
          Stripe sits at 'processing' forever, neither confirmed nor retried
        - the settle jobs stop running -> a commission with a real, usable
          payout account and enough balance just never gets paid
        - a failed payout's commission silently fell out of 'pending'
          without ever actually being paid (payout_id/commission status
          disagreeing about what happened)

        Returns {"status": "healthy"|"degraded"|"broken", "checked_at":...,
        "checks": [{"name", "status", "detail", "count"}, ...]}. "degraded"
        means something is stale/slow; "broken" means money is stuck.
        """
        from database.pg_models import PlatformBalanceSnapshot, Commission, PayoutAccount, Subscriptions

        now = datetime.now(timezone.utc)
        checks = []

        def add(name, status, detail, count=None):
            checks.append({"name": name, "status": status, "detail": detail, "count": count})

        # 1. Balance-monitor jobs: each runs every 10 minutes: a snapshot
        # older than 25 minutes means the job itself has stopped running,
        # not just that the balance hasn't changed.
        for provider, currencies in (("flutterwave", ["NGN"]), ("stripe", ["USD", "GBP"])):
            for ccy in currencies:
                latest = db.query(PlatformBalanceSnapshot).filter(
                    PlatformBalanceSnapshot.provider == provider,
                    PlatformBalanceSnapshot.currency == ccy,
                ).order_by(PlatformBalanceSnapshot.checked_at.desc()).first()
                label = f"{provider} {ccy} balance monitor"
                if not latest:
                    add(label, "warning", "Has never run yet", None)
                else:
                    age_min = (now - latest.checked_at).total_seconds() / 60
                    if age_min > 25:
                        add(label, "critical", f"Last ran {age_min:.0f} minutes ago — should run every 10", None)
                    elif latest.check_failed:
                        add(label, "warning", f"Running, but the last check couldn't reach {provider}: {latest.error_message}", None)
                    else:
                        add(label, "ok", f"Last ran {age_min:.0f} minutes ago", None)

        # 2. Payouts stuck 'processing' for a long time — the reconcile jobs
        # should have confirmed or failed these within minutes, not days.
        stuck_cutoff = now - timedelta(hours=6)
        stuck = db.query(Payout).filter(
            Payout.status == "processing",
            Payout.requested_at.isnot(None),
            Payout.requested_at < stuck_cutoff,
        ).count()
        add(
            "Stuck processing payouts", "critical" if stuck else "ok",
            f"{stuck} payout(s) stuck 'processing' for over 6 hours — the reconcile jobs aren't resolving them" if stuck
            else "No payouts stuck in limbo",
            stuck,
        )

        # 3. Failed payouts whose commission is still 'pending' with a
        # real, usable payout account on file — the settle jobs should
        # have retried these already (every 10 minutes).
        retry_cutoff = now - timedelta(minutes=30)
        stuck_failed = (
            db.query(Commission)
            .join(Payout, Payout.id == Commission.payout_id)
            .join(PayoutAccount, PayoutAccount.user_id == Commission.user_id)
            .filter(
                Commission.status == "pending",
                Payout.status == "failed",
                Payout.requested_at < retry_cutoff,
            )
            .count()
        )
        add(
            "Unretried failed payouts", "critical" if stuck_failed else "ok",
            f"{stuck_failed} commission(s) with a failed payout and a usable payout account haven't been retried in 30+ minutes — the settle jobs may be down" if stuck_failed
            else "Every failed payout with a usable account is being retried",
            stuck_failed,
        )

        # 4. Commissions that should have been paid by now, each with its
        # REAL reason (subscriptions/payout_tracker.py), split three ways:
        #   - waiting for money (warning: retried every 10 minutes, sends itself)
        #   - needs action (critical: nothing happens until a person acts)
        #   - never tried (critical: the payout jobs may be down)
        # Before this, all three showed as "never attempted" and the page said
        # "broken" even when the system was only waiting for the wallet to be
        # topped up. The 30-day window matches the retry jobs' own lookback.
        from subscriptions.payout_tracker import unpaid_commission_checks
        for name, status, detail, count in unpaid_commission_checks(db, now, lookback_days=30):
            add(name, status, detail, count)

        # 5 & 6. Cross-check against the providers THEMSELVES, not just our
        # own tables. Every check above this point only ever looks at data
        # already inside our database — none of them can notice a payment
        # that genuinely succeeded on Stripe or Flutterwave's side but
        # never made it into our records at all (a webhook that silently
        # no-ops looks IDENTICAL to "nothing happened" from inside our own
        # tables). This happened in production: a real Stripe renewal
        # succeeded, confirmed via Stripe's own dashboard, with zero trace
        # in Subscriptions — see the subscription_id idempotency fix in
        # subscriptions/stripe.py. Comparing live balances (which the
        # checks above this comment effectively already do, indirectly,
        # via PlatformBalanceSnapshot) would NOT have caught that bug
        # either — the money was still sitting in Stripe's balance either
        # way; what was missing was the transaction RECORD, not the
        # balance total. So this instead lists each provider's recent
        # successful transactions directly and checks each one has a
        # matching Subscriptions row.
        reconciliation_lookback_hours = 48
        # A transaction younger than this is given time to actually be
        # processed before being flagged — a webhook can take a few
        # minutes, not seconds, especially under retry/backoff.
        reconciliation_min_age_minutes = 15
        age_cutoff = now - timedelta(minutes=reconciliation_min_age_minutes)

        try:
            lookback_ts = int((now - timedelta(hours=reconciliation_lookback_hours)).timestamp())
            missing_stripe = []
            checked_stripe = 0
            invoices = stripe.Invoice.list(status='paid', created={'gte': lookback_ts}, limit=100)
            for inv in invoices.auto_paging_iter():
                paid_at = getattr(getattr(inv, 'status_transitions', None), 'paid_at', None) or getattr(inv, 'created', None)
                if paid_at and datetime.fromtimestamp(paid_at, tz=timezone.utc) > age_cutoff:
                    continue
                checked_stripe += 1
                # Since Stripe API 2025+ an invoice no longer has payment_intent or
                # charge fields, so the old lookup could only try the invoice id and
                # flagged real, recorded payments as missing. stripe_invoice_is_recorded
                # asks Stripe for the invoice's payment and tries every id we store.
                if not PayoutService.stripe_invoice_is_recorded(db, inv):
                    missing_stripe.append(inv.id)
            add(
                "Stripe transactions recorded in our database",
                "critical" if missing_stripe else "ok",
                (
                    f"{len(missing_stripe)} of {checked_stripe} Stripe invoice(s) paid in the last "
                    f"{reconciliation_lookback_hours}h have no matching Subscriptions row: "
                    f"{', '.join(missing_stripe[:5])}" + (" …" if len(missing_stripe) > 5 else "")
                ) if missing_stripe else
                f"All {checked_stripe} Stripe invoice(s) paid in the last {reconciliation_lookback_hours}h are recorded",
                len(missing_stripe),
            )
        except Exception as e:
            logger.warning(f"[integrity-check] Stripe reconciliation failed: {e}")
            add("Stripe transactions recorded in our database", "warning", f"Could not reach Stripe to reconcile: {e}", None)

        try:
            flw_key = os.getenv("NEXT_PUBLIC_FLUTTERWAVE_SECRET_KEY")
            if not flw_key:
                add("Flutterwave transactions recorded in our database", "warning", "Flutterwave secret key not configured — cannot reconcile", None)
            else:
                from_date = (now - timedelta(hours=reconciliation_lookback_hours)).strftime("%Y-%m-%d")
                to_date = now.strftime("%Y-%m-%d")
                resp = requests.get(
                    "https://api.flutterwave.com/v3/transactions",
                    headers={"Authorization": f"Bearer {flw_key}"},
                    params={"from": from_date, "to": to_date, "status": "successful"},
                    timeout=15,
                )
                resp.raise_for_status()
                txns = resp.json().get("data", []) or []
                missing_flw = []
                checked_flw = 0
                for txn in txns:
                    created_at_str = txn.get("created_at")
                    if created_at_str:
                        try:
                            txn_time = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                            if txn_time > age_cutoff:
                                continue
                        except ValueError:
                            pass
                    checked_flw += 1
                    txn_id = str(txn.get("id")) if txn.get("id") is not None else None
                    if not txn_id:
                        continue
                    found = db.query(Subscriptions).filter(Subscriptions.transaction_id == txn_id).first()
                    if not found:
                        missing_flw.append(txn_id)
                add(
                    "Flutterwave transactions recorded in our database",
                    "critical" if missing_flw else "ok",
                    (
                        f"{len(missing_flw)} of {checked_flw} Flutterwave transaction(s) succeeded in the last "
                        f"{reconciliation_lookback_hours}h with no matching Subscriptions row: "
                        f"{', '.join(missing_flw[:5])}" + (" …" if len(missing_flw) > 5 else "")
                    ) if missing_flw else
                    f"All {checked_flw} Flutterwave transaction(s) succeeded in the last {reconciliation_lookback_hours}h are recorded",
                    len(missing_flw),
                )
        except Exception as e:
            logger.warning(f"[integrity-check] Flutterwave reconciliation failed: {e}")
            add("Flutterwave transactions recorded in our database", "warning", f"Could not reach Flutterwave to reconcile: {e}", None)

        worst = "healthy"
        if any(c["status"] == "critical" for c in checks):
            worst = "broken"
        elif any(c["status"] == "warning" for c in checks):
            worst = "degraded"

        return {"status": worst, "checked_at": now.isoformat(), "checks": checks}

    @staticmethod
    def process_stripe_transfer_payout(
        payout: Payout, db: Session, manage_transaction: bool = True,
        transfer_group: Optional[str] = None, idempotency_key: Optional[str] = None,
        existing_transfer: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Send a referrer their money with one Stripe transfer into their
        Stripe Connect account. Stripe then pays it on to their bank on the
        account's normal payout schedule.

        We do this in one step on purpose. The older process_stripe_payout()
        makes a transfer and then a second "payout". If that second step
        failed, the money had already moved but we recorded "failed", and a
        retry would pay the person twice.

        The idempotency key means: if this exact request is sent again,
        Stripe returns the first result instead of sending money again.

        manage_transaction: same meaning as in process_flutterwave_payout.
        """
        try:
            payout_account = db.query(PayoutAccount).filter(
                PayoutAccount.user_id == payout.user_id
            ).first()
            if not payout_account or not payout_account.stripe_account_id or not payout_account.is_verified:
                raise ValueError("Verified Stripe account not configured")

            amount_minor = int((Decimal(str(payout.amount)) * 100).to_integral_value())
            if amount_minor < 1:
                raise ValueError("Amount is below the smallest transferable unit")

            logger.info(
                f"[Stripe payout] START | payout={payout.id} user={payout.user_id} "
                f"{payout.amount} {payout.currency} -> {payout_account.stripe_account_id}"
                + (f" (converted from {payout.original_amount} {payout.original_currency} @ {payout.fx_rate})"
                   if payout.original_currency else "")
            )

            if existing_transfer:
                # Stripe already holds a transfer for this commission (an earlier
                # attempt sent it but our records never caught up) — adopt it
                # rather than send the money a second time.
                transfer_dict = existing_transfer
                logger.warning(f"[Stripe payout] ADOPTING existing transfer {transfer_dict.get('id')} | payout={payout.id}")
            else:
                transfer = stripe.Transfer.create(
                    amount=amount_minor,
                    currency=payout.currency.lower(),
                    destination=payout_account.stripe_account_id,
                    description=f"Lavoo Builder Bonus payout #{payout.id}",
                    metadata={"lavoo_payout_id": str(payout.id), "user_id": str(payout.user_id)},
                    **({"transfer_group": transfer_group} if transfer_group else {}),
                    idempotency_key=idempotency_key or f"lavoo-payout-{payout.id}",
                    api_key=os.getenv("STRIPE_SECRET_KEY"),
                )
                transfer_dict = transfer.to_dict() if hasattr(transfer, "to_dict") else dict(transfer)

            now = datetime.now(timezone.utc)
            payout.status = 'completed'
            payout.provider_payout_id = transfer_dict.get("id")
            payout.provider_response = json.dumps({"status": "success", "data": transfer_dict}, default=str)
            payout.failure_reason = None
            payout.processed_at = now
            payout.completed_at = now
            if manage_transaction:
                db.commit()
                db.refresh(payout)
            else:
                db.flush()

            logger.info(f"[Stripe payout] SUCCESS | payout={payout.id} transfer={transfer_dict.get('id')} {payout.amount} {payout.currency}")
            return {"status": "completed", "payout_id": payout.id, "transfer_id": transfer_dict.get("id")}

        except Exception as e:
            reason = (getattr(e, "user_message", None) or str(e))
            payout.status = 'failed'
            payout.failure_reason = reason
            if manage_transaction:
                db.commit()
                db.refresh(payout)
            else:
                db.flush()
            logger.error(f"[Stripe payout] FAILED | payout={payout.id} error={reason}", exc_info=True)
            raise ValueError(f"Stripe payout failed: {reason}")

    @staticmethod
    def create_payout_request(user_id: int, amount: Decimal, payment_method: str,  # 'stripe' or 'flutterwave'
        db: Session) -> Payout:
        """
        Create a payout request
        
        Args:
            user_id: User requesting payout
            amount: Amount to payout
            payment_method: 'stripe' or 'flutterwave'
            db: Database session
        
        Returns:
            Payout object
        """
        # Validate user
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError(f"User {user_id} not found")
        
        # Check available balance — grouped by currency, not blended. This
        # function has no currency parameter of its own (see PayoutRequest
        # in pg_models.py), so rather than guess which currency `amount`
        # is meant to be (a Stripe account's own currency isn't knowable
        # here without an extra API call, and assuming NGN for Flutterwave
        # would be wrong the moment a referrer has commissions in more
        # than one currency), this fails closed: refuses to proceed if the
        # user's approved-and-unpaid commissions span more than one
        # currency, rather than silently summing incompatible currencies
        # into one number the way this used to.
        available_rows = db.query(
            Commission.currency, func.sum(Commission.amount)
        ).filter(
            Commission.user_id == user_id,
            Commission.status == 'approved',
            Commission.payout_id.is_(None)
        ).group_by(Commission.currency).all()
        available_by_currency = {(row[0] or 'USD'): (row[1] or Decimal("0.00")) for row in available_rows}

        if len(available_by_currency) > 1:
            raise ValueError(
                f"Approved balance spans multiple currencies ({', '.join(available_by_currency)}) — "
                f"cannot determine which one this payout request is for."
            )
        available = next(iter(available_by_currency.values()), Decimal("0.00"))

        if available < amount:
            raise ValueError(
                f"Insufficient balance. Available: ${available}, Requested: ${amount}"
            )
        
        if amount < PayoutService.MIN_PAYOUT_AMOUNT:
            raise ValueError(
                f"Minimum payout amount is ${PayoutService.MIN_PAYOUT_AMOUNT}"
            )
        
        # Check payout account exists
        payout_account = db.query(PayoutAccount).filter(
            PayoutAccount.user_id == user_id
        ).first()
        
        if not payout_account:
            raise ValueError("No payout account configured. Please set up your payout method.")
        
        # Validate payment method
        if payment_method == 'stripe':
            if not payout_account.stripe_account_id:
                raise ValueError("Stripe account not connected")
        elif payment_method == 'flutterwave':
            if not payout_account.bank_name or not payout_account.account_number:
                raise ValueError("Bank details not configured")
        else:
            raise ValueError(f"Invalid payment method: {payment_method}")
        
        # Create payout record
        payout = Payout(
            user_id=user_id,
            amount=amount,
            currency='USD',  # Default to USD
            payment_method=payment_method,
            status='pending',
            recipient_email=user.email,
            recipient_name=user.name,
            requested_at=datetime.now(timezone.utc)
        )
        
        db.add(payout)
        db.flush()
        
        # Link commissions to this payout
        commissions = db.query(Commission).filter(
            Commission.user_id == user_id,
            Commission.status == 'approved',
            Commission.payout_id.is_(None)
        ).order_by(Commission.created_at).all()
        
        total_linked = Decimal("0.00")
        for commission in commissions:
            if total_linked + commission.amount <= amount:
                commission.payout_id = payout.id
                total_linked += commission.amount
            if total_linked >= amount:
                break
        
        db.commit()
        db.refresh(payout)
        
        logger.info(f"Payout request created: {payout.id} for user {user_id}")
        return payout
    

    @staticmethod
    def process_stripe_payout(payout: Payout, background_tasks: BackgroundTasks, db: Session) -> Dict[str, Any]:
        """
        Process payout via Stripe Connect
        
        NOTE: This requires Stripe Connect to be set up.
        For testing, you can use Stripe's test mode.
        """
        try:
            payout_account = db.query(PayoutAccount).filter(
                PayoutAccount.user_id == payout.user_id
            ).first()
            
            if not payout_account or not payout_account.stripe_account_id:
                raise ValueError("Stripe account not configured")
            
            # Convert amount to cents
            amount_cents = int(payout.amount * 100)
            
            # Create Stripe transfer
            # Note: This requires the connected account to be set up
            transfer = stripe.Transfer.create(
                amount=amount_cents,
                currency=payout.currency.lower(),
                destination=payout_account.stripe_account_id,
                description=f"Commission payout for {payout.recipient_name}",
                metadata={
                    "stripe_connect_payout_id": str(payout.id),
                    "user_id": str(payout.user_id)
                }
            )
            # Create Stripe payout
            payment = stripe.Payout.create(
                        amount=amount_cents,
                        currency=payout.currency.lower(),
                        stripe_account=payout_account.stripe_account_id,
                        metadata={
                            "stripe_connect_payout_id": str(payout.id),
                            "user_id": str(payout.user_id)
                        }
            )

            # Update payout record to completed immediately (synchronous flow)
            payout.status = 'completed'
            payout.provider_transfer_id = transfer.id
            payout.provider_payout_id = payment.id
            payout.provider_response = json.dumps({
                                        "transfer": transfer.to_dict(),
                                        "payout": payment.to_dict(),
            })
            payout.processed_at = datetime.now(timezone.utc)
            payout.completed_at = datetime.now(timezone.utc)

            # Update commissions linked to this payout
            commissions = db.query(Commission).filter(
                Commission.payout_id == payout.id
            ).all()
            
            for commission in commissions:
                commission.status = 'paid'
                commission.paid_at = datetime.now(timezone.utc)
            
            # Update user's commission summary
            PayoutService._update_summary_on_payout(payout, db)

            db.flush()

            logger.info(
                f"Stripe payout completed synchronously | payout={payout.id} "
                f"transfer={transfer.id} payment={payment.id}"
            )
            
            background_tasks.add_task(
                PayoutService._send_payout_success_email,
                payout.user_id,
                payout.amount,
                payout.currency,
                payout.id,
                payout.processed_at
            )
            
            return {
                "status": "success",
                "payout_id": payout.id,
                "stripe_transfer_id": transfer.id,
                "stripe_payout_id": payment.id,
            }
        except stripe.error.StripeError as e:
            logger.error(f"Stripe payout initiation failed: {str(e)}")
            payout.status = "failed"
            payout.failure_reason = str(e)
            db.flush()
            raise

        
    

    @staticmethod
    def process_flutterwave_payout(payout: Payout, db: Session, manage_transaction: bool = True) -> Dict[str, Any]:
        """
        Process payout via Flutterwave Transfer API.

        manage_transaction=True (the default, used by every standalone
        admin/manual payout call site) means this function owns its own
        commit/rollback boundary — the caller queried `payout` and nothing
        else of value is pending on `db`.

        manage_transaction=False is for a caller (commission_service.py's
        immediate-payout path) that already has OTHER uncommitted work of
        its own on this same shared session — a freshly-created Subscriptions
        and Commission row, in that case — which a failed *optional* payout
        attempt must never destroy. In that mode this function only
        db.flush()es its own changes into the caller's still-open
        transaction instead of committing or rolling back, so the caller
        decides the fate of everything together, atomically.
        """
        logger.info(
            f"[FLW payout] START | payout={payout.id} user={payout.user_id} "
            f"amount={payout.amount} {payout.currency}"
            + (f" (converted from {payout.original_amount} {payout.original_currency} @ rate {payout.fx_rate})"
               if payout.original_currency else "")
        )
        try:
            payout_account = db.query(PayoutAccount).filter(
                PayoutAccount.user_id == payout.user_id
            ).first()

            if not payout_account:
                raise ValueError("Payout account not configured")

            if not payout_account.bank_name or not payout_account.account_number:
                raise ValueError("Bank details not configured")

            logger.info(
                f"[FLW payout] destination | payout={payout.id} bank={payout_account.bank_name} "
                f"bank_code={payout_account.bank_code} account=***{payout_account.account_number[-4:]} "
                f"name={payout_account.account_name}"
            )

            # Fail fast with a clear reason instead of letting Flutterwave
            # reject the transfer after the fact (or worse, accept it and
            # leave it stuck 'processing' until the reconcile job notices).
            # A None reading means the balance endpoint itself couldn't be
            # reached — that's a "we don't know," not a "we have money," so
            # it blocks too rather than optimistically sending anyway.
            available = PayoutService.get_platform_flutterwave_available(payout.currency)
            if available is None or available["available"] < Decimal(str(payout.amount)):
                reason = (
                    f"Insufficient Flutterwave balance. Available: "
                    f"{available['available'] if available else 'unknown'} {payout.currency}, "
                    f"requested: {payout.amount} {payout.currency}."
                    if available is not None else
                    f"Could not verify Flutterwave balance before sending {payout.amount} {payout.currency}."
                )
                logger.warning(f"[FLW payout] blocked | payout={payout.id} {reason}")
                try:
                    admin_email = os.getenv("ADMIN_ALERT_EMAIL", os.getenv("SUPPORT_EMAIL", "support@lavoo.io"))
                    email_service.email_service._send_email(
                        to_email=admin_email, to_name="Lavoo Admin",
                        subject="⚠️ Flutterwave payout blocked — insufficient/unknown balance",
                        html_content=f"<p>Payout #{payout.id} for user {payout.user_id}: {reason}</p>",
                        text_content=f"Payout #{payout.id} for user {payout.user_id}: {reason}",
                    )
                except Exception as alert_exc:
                    logger.warning(f"[FLW payout] admin alert failed: {alert_exc}")
                raise ValueError(reason)

            # Prepare transfer payload. No debit_currency override: Flutterwave
            # debits the balance matching the transfer `currency` by default,
            # which is correct here since payout.currency is always set to
            # NGN for a Flutterwave bank transfer (commission_service.py
            # converts any non-NGN commission to NGN before creating this
            # Payout row). A hardcoded "debit_currency": "USD" here
            # previously tried to debit a USD balance Lavoo doesn't actually
            # hold in Flutterwave (dollar/pound revenue arrives via Stripe,
            # not Flutterwave) for what should just be a plain NGN transfer
            # from Lavoo's existing, well-funded NGN balance — the direct
            # cause of a reported payout never arriving.
            payload = {
                "account_bank": payout_account.bank_code or payout_account.bank_name,
                "account_number": payout_account.account_number,
                "amount": float(payout.amount),
                "currency": payout.currency,
                "narration": f"Lavoo Builder Bonus payout #{payout.id}",
                "reference": f"PAYOUT-{payout.id}-{int(datetime.now(timezone.utc).timestamp())}",
                "callback_url": f"{os.getenv('BASE_URL')}/api/payments/flutterwave/callback",
                "beneficiary_name": payout_account.account_name or payout.recipient_name
            }
            
            headers = {
                "Authorization": f"Bearer {FLUTTERWAVE_SECRET_KEY}",
                "Content-Type": "application/json"
            }

            logger.info(
                f"[FLW payout] request | payout={payout.id} POST {FLUTTERWAVE_BASE_URL}/transfers "
                f"account_bank={payload['account_bank']} amount={payload['amount']} currency={payload['currency']} "
                f"reference={payload['reference']}"
            )

            # Make transfer request
            response = requests.post(
                f"{FLUTTERWAVE_BASE_URL}/transfers",
                json=payload,
                headers=headers
            )

            logger.info(
                f"[FLW payout] response | payout={payout.id} status={response.status_code} "
                f"body={response.text[:500]}"
            )

            if response.status_code != 200:
                raise ValueError(f"Flutterwave API error: {response.text}")

            data = response.json()

            if data.get("status") != "success":
                raise ValueError(f"Transfer failed: {data.get('message')}")

            transfer_data = data.get("data", {})

            # Update payout record
            payout.status = 'processing'  # Flutterwave transfers are async
            payout.provider_payout_id = str(transfer_data.get("id"))
            payout.provider_response = json.dumps(data)
            payout.processed_at = datetime.now(timezone.utc)

            if manage_transaction:
                db.commit()
                db.refresh(payout)
            else:
                db.flush()

            logger.info(
                f"[FLW payout] SUCCESS | payout={payout.id} transfer_id={transfer_data.get('id')} "
                f"amount={payout.amount} {payout.currency} status={payout.status} — "
                f"Flutterwave transfers are async, watch for the /flutterwave/callback webhook "
                f"to confirm final completion vs. failure"
            )

            return {
                "status": "processing",
                "payout_id": payout.id,
                "transfer_id": transfer_data.get("id"),
                "amount": float(payout.amount),
                "message": "Payout is being processed"
            }

        except Exception as e:
            # Broadened from requests.RequestException only: a non-200 or a
            # non-"success" Flutterwave response (by far the most likely
            # real-world failure — bad account details, insufficient
            # balance, unsupported bank, or the server's outbound IP not
            # being whitelisted in the Flutterwave dashboard) raises plain
            # ValueError above, which this previously did NOT catch at all —
            # the payout row was left stuck at status='pending' forever with
            # no failure_reason recorded, indistinguishable from "still in
            # progress."
            #
            # The db.rollback() an earlier fix added here was itself broken
            # two ways: (1) rolling back BEFORE mutating payout.status/
            # failure_reason detaches the object from the session, so the
            # mutation that follows doesn't actually get saved by the
            # db.commit() after it — SQLAlchemy raises "Instance ... is not
            # persistent within this Session" the moment it tries, which is
            # exactly the 400 confirm-subscription surfaced to the frontend.
            # (2) when called with manage_transaction=False (from
            # commission_service.py's immediate-payout attempt, sharing a
            # session with an already-pending Subscriptions + Commission
            # row from the SAME request), that rollback silently destroyed
            # both of those too — an optional, best-effort payout attempt
            # failing should never take an already-successful subscription
            # payment down with it.
            payout.status = 'failed'
            payout.failure_reason = str(e)
            if manage_transaction:
                db.commit()
                db.refresh(payout)
            else:
                db.flush()

            logger.error(f"[FLW payout] FAILED | payout={payout.id} error={e}", exc_info=True)
            raise ValueError(f"Payout failed: {str(e)}")


    @staticmethod
    def complete_flutterwave_payout(
        payout_id: int, background_tasks: BackgroundTasks, transfer_status: str, db: Session,
        settled_amount: float | None = None, fee: float | None = None,
        failure_reason: str | None = None, provider_transfer_id: str | None = None,
    ) -> None:
        """
        Complete Flutterwave payout after webhook confirmation.

        settled_amount/fee come straight from Flutterwave's webhook payload
        (see flutterwave.py's flutterwave_payout_callback) — recorded as-is
        so a gap between what was requested (payout.amount) and what
        actually arrived is visible after the fact, instead of silently
        lost the way it previously was (a referrer reported receiving
        119.73 NGN for a requested 120 NGN payout with nothing on file to
        explain it).

        provider_transfer_id is the id of the transfer attempt that ACTUALLY
        settled — not necessarily payout.provider_payout_id. A dashboard
        retry of a failed transfer gets its own, new Flutterwave transfer id;
        the original stays FAILED forever. Both callers (the webhook and the
        polling reconciler) pass the id of whichever attempt they saw
        succeed, so provider_payout_id — and the "Transaction ID" the
        success email shows the user — always points at the transfer that
        actually moved the money, not a dead earlier attempt.
        """
        payout = db.query(Payout).filter(Payout.id == payout_id).first()

        if not payout:
            logger.error(f"Payout {payout_id} not found")
            return

        # The same outcome can now arrive twice (Flutterwave's webhook AND the
        # polling reconciler below) — counting a success twice would add the
        # amount to commission_summaries.paid_commissions twice.
        if transfer_status == "successful" and payout.status == "completed":
            logger.info(f"Flutterwave payout {payout_id} already completed — ignoring duplicate success")
            return

        if transfer_status == "successful":
            if provider_transfer_id and str(provider_transfer_id) != str(payout.provider_payout_id):
                payout.provider_payout_id = str(provider_transfer_id)
            payout.status = 'completed'
            payout.completed_at = datetime.now(timezone.utc)
            if settled_amount is not None:
                payout.provider_settled_amount = Decimal(str(settled_amount))
            if fee is not None:
                payout.provider_fee = Decimal(str(fee))
            if settled_amount is not None and Decimal(str(settled_amount)) != payout.amount:
                logger.warning(
                    f"[FLW payout] requested={payout.amount} {payout.currency} but Flutterwave "
                    f"settled={settled_amount} (fee={fee}) for payout {payout_id} — dashboard/email "
                    f"still show the requested amount; provider_settled_amount now has the real figure"
                )

            payout.failure_reason = None

            # A payout that failed and was later retried successfully has no
            # commissions linked anymore (failure detached them). Re-link the
            # ones it was covering — otherwise the referrer would be paid by
            # this transfer AND their still-'pending' commission paid again.
            commissions = db.query(Commission).filter(
                Commission.payout_id == payout.id
            ).all()
            if not commissions:
                commissions = PayoutService._relink_commissions_from_history(payout, db)
                if not commissions:
                    PayoutService._queue_admin_alert(
                        background_tasks,
                        subject=f"⚠️ Flutterwave payout #{payout_id} succeeded but has no commission to settle",
                        body=(
                            f"Flutterwave reports payout #{payout_id} ({payout.amount} {payout.currency}, "
                            f"user {payout.user_id}) as SUCCESSFUL, but no pending commission is linked to it "
                            f"(already settled another way, or this was a duplicate transfer). "
                            f"Money has left the Flutterwave wallet — please check this one manually."
                        ),
                    )

            for commission in commissions:
                commission.status = 'paid'
                commission.paid_at = datetime.now(timezone.utc)
            db.flush()  # session has autoflush off; the summary query below reads the DB

            # Update summary
            PayoutService._update_summary_on_payout(payout, db)
            background_tasks.add_task(
                PayoutService._send_payout_success_email,
                payout.user_id,
                payout.amount,
                payout.currency,
                payout.id,
                payout.processed_at
            )
        elif transfer_status == "failed":
            # Delegate to reverse_payout rather than duplicating its revert
            # logic here: this branch used to set status/failure_reason and
            # revert commissions to 'pending' inline, but never touched
            # commission_summaries — the pre-aggregated table the Earnings
            # page's monthly totals actually read from. That left a paid
            # commission's amount stuck counted as "paid" in the summary
            # forever after the payout that was supposed to fund it failed,
            # with no code path that ever corrected it back to "pending".
            PayoutService.reverse_payout(payout_id, failure_reason, db)
            logger.info(f"Flutterwave payout {payout_id} marked as {transfer_status}")
            return

        db.commit()
        logger.info(f"Flutterwave payout {payout_id} marked as {transfer_status}")
    

    @staticmethod
    def _queue_admin_alert(background_tasks: BackgroundTasks, subject: str, body: str) -> None:
        admin_email = os.getenv("ADMIN_ALERT_EMAIL", os.getenv("SUPPORT_EMAIL", "support@lavoo.io"))
        background_tasks.add_task(
            email_service.email_service._send_email,
            to_email=admin_email,
            to_name="Lavoo Admin",
            subject=subject,
            html_content=f"<p>{body}</p>",
            text_content=body,
        )

    # The linkage is kept inside the payout's existing provider_response JSON
    # (under a "lavoo" key) rather than a new column: a new column on this hot
    # table would make every Payout query fail on a deploy where the migration
    # hadn't landed yet. provider_response is diagnostic-only and its one
    # external reader (admin/revenue.py) just parses and returns the JSON.
    @staticmethod
    def _response_blob(payout: Payout) -> Dict[str, Any]:
        try:
            blob = json.loads(payout.provider_response or "{}")
        except (TypeError, ValueError):
            blob = {"raw": payout.provider_response}
        return blob if isinstance(blob, dict) else {"raw": blob}

    @staticmethod
    def _remember_commissions(payout: Payout, commission_ids: list) -> None:
        blob = PayoutService._response_blob(payout)
        blob.setdefault("lavoo", {})["commission_ids"] = [int(i) for i in commission_ids]
        payout.provider_response = json.dumps(blob)

    @staticmethod
    def _remembered_commission_ids(payout: Payout) -> list:
        ids = (PayoutService._response_blob(payout).get("lavoo") or {}).get("commission_ids") or []
        return [int(i) for i in ids]

    @staticmethod
    def _record_provider_attempt(payout: Payout, attempt: Dict[str, Any]) -> None:
        """Store the transfer attempt that decided this payout, keeping our linkage."""
        keep = PayoutService._response_blob(payout).get("lavoo")
        blob: Dict[str, Any] = {"status": "success", "data": attempt}
        if keep:
            blob["lavoo"] = keep
        payout.provider_response = json.dumps(blob)

    @staticmethod
    def _relink_commissions_from_history(payout: Payout, db: Session) -> list:
        """
        Re-attach the commissions a failed payout remembered (see
        reverse_payout), but only those still waiting: pending and unlinked. A
        commission that was paid some other way in the meantime is left alone
        so it can't be settled twice.
        """
        ids = PayoutService._remembered_commission_ids(payout)
        if not ids:
            return []
        commissions = db.query(Commission).filter(
            Commission.id.in_(ids),
            Commission.payout_id.is_(None),
            Commission.status == 'pending',
        ).all()
        for commission in commissions:
            commission.payout_id = payout.id
        db.flush()
        return commissions

    @staticmethod
    def _flw_get(path: str) -> Optional[Dict[str, Any]]:
        resp = requests.get(
            f"{FLUTTERWAVE_BASE_URL}{path}",
            headers={"Authorization": f"Bearer {FLUTTERWAVE_SECRET_KEY}"},
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning(f"[FLW reconcile] GET {path} -> {resp.status_code}: {resp.text[:200]}")
            return None
        return resp.json()

    @staticmethod
    def _latest_flutterwave_attempt(transfer_id: str) -> Optional[Dict[str, Any]]:
        """
        The freshest view of a transfer. Retrying a failed transfer from
        Flutterwave's dashboard doesn't change the original transfer (it stays
        FAILED forever) — it creates a new attempt listed under
        GET /transfers/:id/retries. So the truth is the latest retry if there
        is one, otherwise the original itself.
        """
        retries = (PayoutService._flw_get(f"/transfers/{transfer_id}/retries") or {}).get("data") or []
        attempts = [r for r in retries if isinstance(r, dict) and (r.get("id") or r.get("status"))]
        if attempts:
            latest = sorted(
                attempts, key=lambda r: (str(r.get("created_at") or ""), int(r.get("id") or 0))
            )[-1]
            if not latest.get("status") and latest.get("id"):
                latest = (PayoutService._flw_get(f"/transfers/{latest['id']}") or {}).get("data") or latest
            return latest
        return (PayoutService._flw_get(f"/transfers/{transfer_id}") or {}).get("data")

    @staticmethod
    def reconcile_flutterwave_payouts(
        db: Session, background_tasks: BackgroundTasks, min_age_seconds: int = 90,
        retry_lookback_days: int = 14, processing_lookback_days: int = 30,
        payout_ids: Optional[list] = None,
    ) -> Dict[str, int]:
        """
        Ask Flutterwave directly for the real outcome of our transfers, instead
        of relying on its webhook alone. Covers two cases:

        1. Payouts still 'processing': a transfer being *accepted* says nothing
           about whether it later succeeds (e.g. it can still fail with
           "Insufficient funds"). When the webhook doesn't reach us, the payout
           and its 'auto_settled' commission sat there forever (payouts
           #29/#30/#31) while Flutterwave's dashboard showed FAILED.
        2. Payouts we already marked 'failed': when someone clicks "Retry
           transfer" in Flutterwave's dashboard after funding the wallet, the
           retry succeeds there but nothing tells us. This follows retries so
           the payout completes and its commission is settled, or shows as
           'processing' again while the retry is in flight.

        Emails/alerts are queued onto `background_tasks`; the caller runs them.
        """
        now = datetime.now(timezone.utc)
        counts = {"checked": 0, "completed": 0, "failed": 0, "retrying": 0, "still_pending": 0, "errors": 0}

        processing = db.query(Payout).filter(
            Payout.payment_method == 'flutterwave',
            Payout.status == 'processing',
            Payout.provider_payout_id.isnot(None),
            Payout.processed_at <= now - timedelta(seconds=min_age_seconds),
            # Old sandbox-era payouts (e.g. December test transfers) sit at
            # 'processing' forever and can't be looked up on the live API —
            # polling them every cycle would only ever error.
            Payout.processed_at >= now - timedelta(days=processing_lookback_days),
        )
        failed_recent = db.query(Payout).filter(
            Payout.payment_method == 'flutterwave',
            Payout.status == 'failed',
            Payout.provider_payout_id.isnot(None),
            Payout.created_at >= now - timedelta(days=retry_lookback_days),
        )
        if payout_ids is not None:
            processing = processing.filter(Payout.id.in_(payout_ids))
            failed_recent = failed_recent.filter(Payout.id.in_(payout_ids))
        processing = processing.all()
        failed_recent = failed_recent.limit(50).all()

        for payout in [*processing, *failed_recent]:
            counts["checked"] += 1
            payout_id = payout.id
            was_failed = payout.status == 'failed'
            try:
                attempt = PayoutService._latest_flutterwave_attempt(payout.provider_payout_id)
                if not attempt:
                    counts["errors"] += 1
                    continue
                status = str(attempt.get("status") or "").upper()

                if status == "SUCCESSFUL":
                    PayoutService._record_provider_attempt(payout, attempt)
                    PayoutService.complete_flutterwave_payout(
                        payout_id, background_tasks, "successful", db,
                        settled_amount=attempt.get("amount"), fee=attempt.get("fee"),
                        provider_transfer_id=attempt.get("id"),
                    )
                    counts["completed"] += 1
                    logger.info(
                        f"[FLW reconcile] payout={payout_id} -> completed"
                        + (f" (via retry transfer {attempt.get('id')})" if was_failed else "")
                    )
                elif status == "FAILED":
                    if was_failed:
                        continue  # nothing new — still the failure we already recorded
                    reason = attempt.get("complete_message") or "Transfer failed at Flutterwave"
                    PayoutService.complete_flutterwave_payout(
                        payout_id, background_tasks, "failed", db, failure_reason=reason,
                    )
                    counts["failed"] += 1
                    logger.warning(f"[FLW reconcile] payout={payout_id} -> failed: {reason}")
                    PayoutService._queue_admin_alert(
                        background_tasks,
                        subject=f"⚠️ Flutterwave payout #{payout_id} failed — {reason}",
                        body=(
                            f"Flutterwave reports transfer {payout.provider_payout_id} (payout #{payout_id}, "
                            f"{payout.amount} {payout.currency}, user {payout.user_id}) as FAILED: {reason}. "
                            f"The commission is back to pending. Once the cause is fixed (e.g. the Flutterwave "
                            f"NGN wallet is funded) use 'Retry transfer' on Flutterwave's dashboard — Lavoo will "
                            f"pick the retry up automatically."
                        ),
                    )
                else:
                    # NEW / PENDING / QUEUED — the transfer (or its retry) is still in flight.
                    if was_failed:
                        payout.status = 'processing'
                        payout.failure_reason = "Retry in progress at Flutterwave"
                        db.commit()
                        counts["retrying"] += 1
                        logger.info(f"[FLW reconcile] payout={payout_id} retry in flight -> processing")
                    else:
                        counts["still_pending"] += 1
            except Exception as e:
                counts["errors"] += 1
                db.rollback()
                logger.error(f"[FLW reconcile] payout={payout_id} error: {e}", exc_info=True)

        return counts

    @staticmethod
    def reconcile_stripe_payouts(
        db: Session, background_tasks: BackgroundTasks,
        lookback_days: int = 30, payout_ids: Optional[list] = None,
    ) -> Dict[str, int]:
        """
        Check our recent Stripe payouts against Stripe and fix any that
        Stripe has taken back.

        Why: a Stripe transfer succeeds straight away, so we mark the payout
        "completed". But Stripe (or someone in the Stripe dashboard) can
        still REVERSE a transfer later, which returns the money to us. Nothing
        told us when that happened, so we would keep showing the referrer as
        paid. Now we ask Stripe. If a transfer was reversed, the payout is
        marked failed and the commission goes back to pending.

        We do not re-send a reversed transfer automatically. A person decides.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        query = db.query(Payout).filter(
            Payout.payment_method == 'stripe',
            Payout.status == 'completed',
            Payout.provider_payout_id.like('tr_%'),   # only transfers made by process_stripe_transfer_payout
            Payout.completed_at >= cutoff,
        )
        if payout_ids is not None:
            query = query.filter(Payout.id.in_(payout_ids))

        counts = {"checked": 0, "reversed": 0, "partly_reversed": 0, "errors": 0}
        for payout in query.limit(100).all():
            counts["checked"] += 1
            payout_id = payout.id
            try:
                transfer = stripe.Transfer.retrieve(payout.provider_payout_id, api_key=os.getenv("STRIPE_SECRET_KEY"))
                transfer = transfer.to_dict() if hasattr(transfer, "to_dict") else dict(transfer)
                amount = int(transfer.get("amount") or 0)
                amount_reversed = int(transfer.get("amount_reversed") or 0)

                if amount and amount_reversed >= amount:
                    reason = "Stripe reversed this transfer (the money was returned to Lavoo)"
                    PayoutService.reverse_payout(payout_id, reason, db)
                    counts["reversed"] += 1
                    logger.warning(f"[Stripe reconcile] payout={payout_id} transfer={payout.provider_payout_id} REVERSED")
                    PayoutService._queue_admin_alert(
                        background_tasks,
                        subject=f"⚠️ Stripe reversed the transfer for payout #{payout_id}",
                        body=(
                            f"Stripe transfer {payout.provider_payout_id} ({payout.amount} {payout.currency}, "
                            f"user {payout.user_id}) was reversed. The payout is now marked failed and the "
                            f"commission is back to pending. It will NOT be re-sent automatically. If the "
                            f"referrer is still owed this money, pay it manually."
                        ),
                    )
                elif amount_reversed > 0:
                    # Only part of it was taken back. Log it; a person should look.
                    counts["partly_reversed"] += 1
                    logger.warning(
                        f"[Stripe reconcile] payout={payout_id} transfer={payout.provider_payout_id} "
                        f"PARTLY reversed ({amount_reversed} of {amount}) — needs a manual look"
                    )
            except Exception as e:
                counts["errors"] += 1
                db.rollback()
                logger.error(f"[Stripe reconcile] payout={payout_id} error: {e}", exc_info=True)

        return counts

    @staticmethod
    def mark_stripe_bank_settlement(
        connected_account_id: str, bank_payout_created: int, bank_payout_status: str, db: Session,
    ) -> int:
        """
        Record that Stripe swept a referrer's Stripe balance to their real
        bank account (a Stripe "Payout" object on their connected account —
        not to be confused with our own Payout table).

        Stripe bundles ALL of a connected account's available balance into
        one bank payout, not one per commission, so this isn't a 1:1 match.
        Instead: any of our Payout rows for that referrer which (a) already
        completed as a Transfer and (b) completed BEFORE this bank payout was
        created, must have been part of the money it just swept — mark them
        settled together. Rows that completed after stay untouched; Stripe's
        next bank payout will cover those.

        Returns how many of our rows were marked. Only acts on
        bank_payout_status == 'paid'; 'failed' is left to the caller to just
        log/alert (the money is still safe in the referrer's Stripe balance,
        nothing to undo on our side).
        """
        if bank_payout_status != "paid":
            return 0
        payout_account = db.query(PayoutAccount).filter(
            PayoutAccount.stripe_account_id == connected_account_id
        ).first()
        if not payout_account:
            logger.warning(f"[Stripe bank-settle] no PayoutAccount on file for connected account {connected_account_id}")
            return 0

        cutoff = datetime.fromtimestamp(bank_payout_created, tz=timezone.utc)
        rows = db.query(Payout).filter(
            Payout.user_id == payout_account.user_id,
            Payout.payment_method == 'stripe',
            Payout.status == 'completed',
            Payout.bank_settled_at.is_(None),
            Payout.completed_at.isnot(None),
            Payout.completed_at <= cutoff,
        ).all()
        for row in rows:
            row.bank_settled_at = datetime.now(timezone.utc)
        db.commit()
        if rows:
            logger.info(f"[Stripe bank-settle] user={payout_account.user_id} marked {len(rows)} payout(s) bank-settled: {[r.id for r in rows]}")
        return len(rows)

    @staticmethod
    def reconcile_stripe_bank_settlements(db: Session, background_tasks: BackgroundTasks, lookback_days: int = 60) -> Dict[str, int]:
        """
        Fallback for mark_stripe_bank_settlement in case the payout.paid
        webhook is ever missed: for every referrer with an unsettled
        completed Stripe payout, ask Stripe directly whether a bank payout
        has since gone out on their connected account, and a failed one too.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        accounts = db.query(PayoutAccount.stripe_account_id, PayoutAccount.user_id).join(
            Payout, Payout.user_id == PayoutAccount.user_id
        ).filter(
            PayoutAccount.stripe_account_id.isnot(None),
            Payout.payment_method == 'stripe',
            Payout.status == 'completed',
            Payout.bank_settled_at.is_(None),
            Payout.completed_at >= cutoff,
        ).distinct().all()

        counts = {"accounts_checked": 0, "payouts_settled": 0, "bank_payout_failed": 0, "errors": 0}
        for stripe_account_id, user_id in accounts:
            counts["accounts_checked"] += 1
            try:
                bank_payouts = stripe.Payout.list(stripe_account=stripe_account_id, limit=10, api_key=os.getenv("STRIPE_SECRET_KEY"))
                for bp in bank_payouts.data:
                    if bp.status == "paid":
                        counts["payouts_settled"] += PayoutService.mark_stripe_bank_settlement(
                            stripe_account_id, bp.created, "paid", db
                        )
                    elif bp.status == "failed":
                        counts["bank_payout_failed"] += 1
                        PayoutService._queue_admin_alert(
                            background_tasks,
                            subject=f"⚠️ A referrer's bank payout failed on Stripe (user {user_id})",
                            body=(
                                f"Stripe could not pay out {bp.amount / 100:.2f} {bp.currency.upper()} from "
                                f"connected account {stripe_account_id}'s balance to their bank: "
                                f"{getattr(bp, 'failure_message', None) or 'no reason given'}. The money is still "
                                f"safe in their Stripe balance — they likely need to fix their bank details."
                            ),
                        )
            except Exception as e:
                counts["errors"] += 1
                logger.error(f"[Stripe bank-settle reconcile] account={stripe_account_id} error: {e}", exc_info=True)

        return counts

    @staticmethod
    def complete_stripe_payout(payout_id: int, background_tasks: BackgroundTasks, status: str, db: Session) -> None:
        """
        Complete Stripe payout (simulated or via potential webhook)
        """
        payout = db.query(Payout).filter(Payout.id == payout_id).first()

        if not payout:
            logger.error(f"Payout {payout_id} not found")
            return

        # Same reasoning as complete_flutterwave_payout's own guard: the
        # same outcome can arrive twice. Without this, a second "paid" call
        # re-runs _update_summary_on_payout, which does
        # summary.paid_commissions += amount with no idempotency of its
        # own — doubling that total — and queues a second "payout
        # succeeded" email.
        if status == "paid" and payout.status == "completed":
            logger.info(f"Stripe payout {payout_id} already completed — ignoring duplicate success")
            return

        if status == "paid":
            payout.status = 'completed'
            payout.completed_at = datetime.now(timezone.utc)
            
            # Update commissions
            commissions = db.query(Commission).filter(
                Commission.payout_id == payout.id
            ).all()
            
            for commission in commissions:
                commission.status = 'paid'
                commission.paid_at = datetime.now(timezone.utc)
            
            # Update summary
            PayoutService._update_summary_on_payout(payout, db)
            
            background_tasks.add_task(
                PayoutService._send_payout_success_email,
                payout.user_id,
                payout.amount,
                payout.currency,
                payout.id,
                payout.processed_at
            )
        elif status == "failed":
            payout.status = 'failed'
            payout.failed_at = datetime.now(timezone.utc)
            
            # Revert commissions
            commissions = db.query(Commission).filter(
                Commission.payout_id == payout.id
            ).all()
            
            for commission in commissions:
                commission.payout_id = None
                commission.status = 'approved' # Keep as approved so they can be re-payout
        
        db.commit()
        logger.info(f"Stripe payout {payout_id} marked as {status}")
    

    @staticmethod
    def _update_summary_on_payout(payout: Payout, db: Session) -> None:
        """
        Update commission summary when payout is completed
        """
        now = datetime.now(timezone.utc)
        
        # Get all months affected by the commissions in this payout
        commissions = db.query(Commission).filter(
            Commission.payout_id == payout.id
        ).all()
        
        # Group by month
        monthly_amounts = {}
        for commission in commissions:
            year = commission.created_at.year
            month = commission.created_at.month
            key = (year, month)
            
            if key not in monthly_amounts:
                monthly_amounts[key] = Decimal("0.00")
            monthly_amounts[key] += commission.amount
        
        # Update each affected month
        for (year, month), amount in monthly_amounts.items():
            summary = db.query(CommissionSummary).filter(
                CommissionSummary.user_id == payout.user_id,
                CommissionSummary.year == year,
                CommissionSummary.month == month
            ).first()
            
            if summary:
                summary.paid_commissions += amount
                summary.pending_commissions -= amount
                summary.updated_at = now

    @staticmethod
    def reverse_payout(payout_id: int, failure_reason: str, db: Session) -> None:
        """
        Handle a payout that was previously marked as completed but has now failed.
        """
        payout = db.query(Payout).filter(Payout.id == payout_id).first()
        if not payout:
            return

        if payout.status == "failed":
            return

        payout.status = "failed"
        payout.failure_reason = failure_reason or "Funds returned/Reversed"

        commissions = db.query(Commission).filter(
            Commission.payout_id == payout.id
        ).all()

        # Remember which commissions this payout was covering before they're
        # detached, so a later successful RETRY of this same transfer (from
        # Flutterwave's dashboard) can settle exactly these instead of being
        # paid out again. Only overwrite when there is something to record: a
        # payout revived for a retry and failing again has nothing linked
        # anymore, and must not erase what it remembered the first time.
        if commissions:
            PayoutService._remember_commissions(payout, [c.id for c in commissions])

        for commission in commissions:
            commission.payout_id = None
            commission.status = 'pending'
            commission.paid_at = None

        PayoutService._reverse_summary_on_payout(payout, db)
        db.commit()

    @staticmethod
    def _reverse_summary_on_payout(payout: Payout, db: Session) -> None:
        now = datetime.now(timezone.utc)
        commissions = db.query(Commission).filter(
            Commission.payout_id == payout.id
        ).all()

        monthly_amounts = {}
        for commission in commissions:
            year = commission.created_at.year
            month = commission.created_at.month
            key = (year, month)
            if key not in monthly_amounts:
                monthly_amounts[key] = Decimal("0.00")
            monthly_amounts[key] += commission.amount

        for (year, month), amount in monthly_amounts.items():
            summary = db.query(CommissionSummary).filter(
                CommissionSummary.user_id == payout.user_id,
                CommissionSummary.year == year,
                CommissionSummary.month == month
            ).first()
            if summary:
                summary.paid_commissions -= amount
                summary.pending_commissions += amount
                summary.updated_at = now