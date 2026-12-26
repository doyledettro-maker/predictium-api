"""
Stripe service for customer and subscription management.

Handles:
- Creating Stripe customers
- Creating checkout sessions (catalog plans only, URLs built server-side,
  the founder coupon applied server-side)
- Creating customer portal sessions
- Processing webhooks

Webhook handling is idempotent by construction: every handler re-reads the
subscription from Stripe and writes its current state, so a replayed or
out-of-order event converges on the same row. A handler that cannot apply an
event RAISES, and the webhook route answers non-200 so Stripe retries; a
failed upgrade is never acknowledged and dropped.

Founder pricing ends when a paid subscription really ends (Doyle,
2026-11-27). That is worked out from Stripe's own record, never from the
order events arrive in, and written once to users.paid_subscription_ended_at.
"""

import asyncio
import hashlib
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

import stripe
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing_catalog import combined_plan, plan_for_price, plan_products
from app.config import get_settings
from app.models.subscription import Subscription
from app.models.user import User
from app.services import account_deletion
from app.services.billing_lock import BillingBusy
from app.services.stripe_fields import field, period_end
from app.services.stripe_sessions import expire_open_checkouts, is_missing

logger = logging.getLogger(__name__)


class WebhookNotApplied(Exception):
    """An event could not be applied; Stripe must retry it."""


class WebhookUnmatched(Exception):
    """An event names a customer or subscription we have no row for.

    Retrying cannot fix it (no row will appear), and three days of 500s can
    get the endpoint disabled, so the route acknowledges it and raises an
    ALERT in the log for a human.
    """


# Stripe may still charge these, so they forbid a second checkout.
LIVE_STRIPE_STATUSES = ("trialing", "active", "past_due", "unpaid")
# Of those, the ones in good standing.
GOOD_STRIPE_STATUSES = ("trialing", "active")

DISPUTE_EVENTS = (
    "charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed",
    "charge.dispute.funds_withdrawn", "charge.dispute.funds_reinstated",
)

# Metadata on a disputed subscription: the disputes we have acted on, so a
# plan that was set to end stays that way. A person writes "keep" in it to
# let the plan renew after all.
DISPUTE_MARK = "stopped_by_dispute"
KEEP = "keep"

# A payment in one of these has moved no money and cannot without its owner.
NO_MONEY_YET = ("requires_payment_method", "requires_confirmation", "requires_action", "canceled")

# Stripe's client waits 80 seconds by default. Someone is waiting on ours.
STRIPE_TIMEOUT_SECONDS = 10


class StripeRecordMissing(Exception):
    """Stripe does not know an id we stored. Most likely our key belongs to
    the other mode or another account, so nothing may be concluded from it:
    not that a subscription ended, and not that a customer may buy again."""


class RefundState(NamedTuple):
    """How much of the current period's money has gone back."""

    full: bool  # all of it, beyond doubt
    given_back: bool  # some of it
    plain: bool  # paid with money alone, so the refunds can be weighed
    disputed: bool = False  # a lost dispute is part of it


class DisputeNews(NamedTuple):
    """What a dispute event is about, read from Stripe and not from the event."""

    ids: List[str]  # every real dispute on the payment
    opened: Optional[str]  # the one a `created` event just told us about
    lost: Optional[str]  # the event's own one, once it is lost


class CustomerState(NamedTuple):
    """What Stripe says about one of our users."""

    live: bool  # Stripe is billing or retrying a subscription of theirs
    customer_id: Optional[str]  # None: they need a (new) Stripe customer


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """field(), with an explicit null read as the default too."""
    value = field(obj, key)
    return default if value is None else value


def _ts(value: Any) -> Optional[datetime]:
    return datetime.fromtimestamp(int(value), tz=timezone.utc) if value else None


def subscription_price_id(stripe_sub: Any) -> Optional[str]:
    items = _get(_get(stripe_sub, "items", {}), "data", [])
    if not items:
        return None
    return _get(_get(items[0], "price", {}), "id")


def _period_start(stripe_sub: Any) -> Optional[int]:
    items = _get(_get(stripe_sub, "items", {}), "data", []) or [{}]
    return _get(items[0], "current_period_start") or _get(stripe_sub, "current_period_start")


def _invoice_subscription(invoice: Any) -> Optional[str]:
    """The subscription an invoice is for, in the current API's place for it
    or the one before 2025-03-31."""
    details = _get(_get(invoice, "parent", {}), "subscription_details", {})
    return _get(invoice, "subscription") or _get(details, "subscription")


def _paid_in_money(invoice: Any, parts: List[Any]) -> bool:
    """Whether an invoice was paid by its payments alone, with no credit: no
    account balance in play, no credit or proration line, and nothing left
    over between what it cost and what was paid."""
    lines = _get(invoice, "lines", {})
    for line in _get(lines, "data", []):
        details = _get(_get(line, "parent", {}), "subscription_item_details", {})
        if _get(line, "amount", 0) < 0 or _get(line, "proration", False) or _get(details, "proration", False):
            return False
    return (
        not _get(lines, "has_more", False)
        and not _get(invoice, "starting_balance", 0)
        and not _get(invoice, "ending_balance", 0)
        and sum(_get(p, "amount_paid", 0) for p in parts) == _get(invoice, "total", 0)
    )


def _is_dispute(dispute: Any) -> bool:
    """A real one: the bank has taken the money back. An inquiry (`warning_`)
    only asks a question, and one that was `prevented` never became a dispute:
    Stripe refunded it, which counts as a refund, or the bank dropped it."""
    status = _get(dispute, "status", "")
    return not status.startswith("warning_") and status != "prevented"


def _will_not_renew(stripe_sub: Any) -> bool:
    end, at = period_end(stripe_sub), _get(stripe_sub, "cancel_at")
    return bool(_get(stripe_sub, "cancel_at_period_end", False) or (at and end and at <= end.timestamp()))


def _is_live(stripe_sub: Any) -> bool:
    return _get(stripe_sub, "status") in LIVE_STRIPE_STATUSES


def _unseen(more: List[Any], subs: List[Any]) -> List[Any]:
    known = {s["id"] for s in subs}
    return [s for s in more if s["id"] not in known]


def _ended_at(stripe_sub: Any) -> int:
    """When a canceled subscription ended (epoch seconds)."""
    return int(
        _get(stripe_sub, "ended_at")
        or _get(stripe_sub, "canceled_at")
        or datetime.now(timezone.utc).timestamp()
    )


STATUS_MAP = {
    "trialing": "trialing",
    "active": "active",
    "past_due": "past_due",
    # Every retry failed. It can still be paid, so its plan stays on the row,
    # but it opens nothing, whatever PAST_DUE_GRANTS_ACCESS says.
    "unpaid": "expired",
    "canceled": "canceled",
    "incomplete": "expired",
    "incomplete_expired": "expired",
    "paused": "expired",
}


class StripeService:
    """
    Service for Stripe payment integration.

    Manages customer creation, checkout sessions, portal sessions,
    and webhook processing for subscription lifecycle events.
    """

    def __init__(self):
        self.settings = get_settings()
        stripe.api_key = self.settings.stripe_secret_key
        stripe.max_network_retries = 1
        stripe.default_http_client = stripe.new_default_http_client(timeout=STRIPE_TIMEOUT_SECONDS)

    async def create_customer(self, email: str, user_id: str, replaces: Optional[str] = None) -> str:
        """Create a Stripe customer and return its id.

        The idempotency key makes a repeat of the same request return the same
        customer. It names the one being replaced, because Stripe would
        otherwise answer a replacement with the deleted original.
        """
        same = hashlib.sha256(f"{user_id}|{replaces or 'first'}|{email}".encode()).hexdigest()
        customer = await asyncio.to_thread(
            stripe.Customer.create,
            email=email,
            metadata={"user_id": user_id},
            idempotency_key=f"customer-{same[:40]}",
        )
        logger.info(f"Created Stripe customer: {customer.id}")
        return customer.id

    def checkout_urls(self) -> Dict[str, str]:
        """Success and cancel URLs, built from configuration, never from the
        client, so checkout can only return to our own billing page."""
        base = self.settings.frontend_url.rstrip("/")
        return {
            "success_url": f"{base}/billing?success=true&session_id={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{base}/billing?canceled=true",
        }

    def checkout_session_params(
        self,
        *,
        customer_id: str,
        price_id: str,
        plan_id: str,
        user_id: str,
        founder: bool,
    ) -> Dict[str, Any]:
        """The Checkout Session parameters (pure, so tests pin them)."""
        params: Dict[str, Any] = {
            "customer": customer_id,
            "mode": "subscription",
            "line_items": [{"price": price_id, "quantity": 1}],
            "client_reference_id": user_id,
            "metadata": {"user_id": user_id, "plan": plan_id},
            "subscription_data": {"metadata": {"user_id": user_id, "plan": plan_id}},
            **self.checkout_urls(),
        }
        if founder:
            # The route refuses a founder when no coupon is configured, so an
            # empty id here fails at Stripe instead of charging full price.
            # Stripe refuses `discounts` together with allow_promotion_codes,
            # which is also the rule: a founder's 50% never stacks.
            params["discounts"] = [{"coupon": self.settings.stripe_founder_coupon_id}]
        else:
            params["allow_promotion_codes"] = True
        if self.settings.stripe_managed_payments:
            params["managed_payments"] = {"enabled": True}
        return params

    def customer_subscriptions(self, customer_id: str) -> List[Any]:
        """Every subscription the customer has had, from Stripe itself."""
        try:
            page = stripe.Subscription.list(customer=customer_id, status="all", limit=100)
            return list(page.auto_paging_iter())
        except stripe.InvalidRequestError as e:
            # A customer deleted in Stripe: their subscriptions ended with it.
            if is_missing(e):
                return []
            raise

    def customer_exists(self, customer_id: str) -> bool:
        """False only when Stripe says the customer was deleted."""
        try:
            return not _get(stripe.Customer.retrieve(customer_id), "deleted", False)
        except stripe.InvalidRequestError as e:
            if is_missing(e):
                raise StripeRecordMissing(f"customer {customer_id}") from e
            raise

    def was_paid_for(self, subscription_id: str) -> bool:
        """Whether the subscription ever really started: at least one invoice
        with something to pay was paid. An abandoned checkout, a first payment
        that never went through and a trial that never converted have none."""
        invoices = stripe.Invoice.list(subscription=subscription_id, status="paid", limit=100)
        return any(_get(i, "total", 0) > 0 for i in _get(invoices, "data", []))

    def retrying_since(self, subs: List[Any]) -> Dict[str, datetime]:
        """For each subscription whose renewal Stripe is retrying, when the
        first invoice still unpaid was made. The first, because Stripe makes a
        new one each period, and the cap must not start again with each.

        By then Stripe has already moved the period to the new one, so the
        period end says nothing about what was paid. One that was never paid
        for at all is left out: its FIRST payment is failing (a bank debit can
        read "active" for days before that), and that opens nothing.
        """
        since = {}
        for sub in subs:
            if _get(sub, "status") != "past_due":
                continue
            invoices = _get(stripe.Invoice.list(subscription=sub["id"], limit=100), "data", [])
            paid = [_get(i, "created", 0) for i in invoices if _get(i, "status") == "paid" and _get(i, "total", 0) > 0]
            if not paid:
                continue
            # Only since the last one paid: an old invoice left open does not
            # count against somebody who has paid since.
            unpaid = [
                _get(i, "created", 0) for i in invoices
                if _get(i, "status") in ("open", "uncollectible") and _get(i, "created", 0) > max(paid)
            ]
            when = min(unpaid) if unpaid else _period_start(sub)
            since[sub["id"]] = _ts(when) or datetime.now(timezone.utc)
        return since

    def period_refund(self, sub: Any) -> RefundState:
        """What has been given back of the money paid for the current period.

        A lost dispute counts like a refund of its amount. One that is open,
        appealed or won does not.

        Several partial refunds are full once they add up to all of it. A
        refund for an earlier period does not count, and one that is pending,
        failed or canceled is not money given back.

        It only says "full" when that is beyond doubt. As soon as account
        credit had a part in the period (a plan switch, a balance), refunding
        everything the card paid is not refunding everything they paid.
        """
        start = _period_start(sub)
        if not start:
            return RefundState(full=False, given_back=False, plain=True)
        # An hour of slack: the renewal's invoice is made at the very second
        # the period starts.
        invoices = stripe.Invoice.list(
            subscription=sub["id"], status="paid", created={"gte": start - 3600}, limit=100
        )
        plain = not _get(invoices, "has_more", False)
        paid: Dict[str, int] = {}  # by payment: one may cover two invoices
        for invoice in _get(invoices, "data", []):
            parts = _get(stripe.InvoicePayment.list(invoice=invoice["id"], status="paid", limit=100), "data", [])
            plain = plain and _paid_in_money(invoice, parts)
            for part in parts:
                intent = _get(_get(part, "payment", {}), "payment_intent")
                if intent:
                    paid[intent] = paid.get(intent, 0) + _get(part, "amount_paid", 0)
                else:
                    plain = False
        back = {}
        disputed = False
        for intent in paid:
            refunds = [
                r for r in _get(stripe.Refund.list(payment_intent=intent, limit=100), "data", [])
                if _get(r, "status") == "succeeded"
            ]
            lost = [d for d in self.disputes_on(intent) if _get(d, "status") == "lost"]
            disputed = disputed or bool(lost)
            refunds += lost
            back[intent] = sum(_get(r, "amount", 0) for r in refunds)
            if {_get(r, "currency") for r in refunds} - {_get(sub, "currency", "usd")}:
                plain = False
        given_back = any(back.values())
        full = given_back and all(back[intent] >= amount for intent, amount in paid.items())
        if full and plain:
            for intent, amount in paid.items():
                whole = sum(_get(p, "amount_paid", 0) for p in self._parts_of(intent))
                # Part of this payment was for something else, and we cannot
                # tell which part the refund was for.
                plain = plain and (whole <= amount or back[intent] >= whole)
        return RefundState(full=full and plain, given_back=given_back, plain=plain, disputed=disputed)

    async def _end_if_refunded(self, sub: Any, told: Optional[bool] = False) -> Any:
        """Cancel a live subscription whose current period was fully refunded
        (Doyle, 2026-12-25: a full refund ends access, and so does a lost
        dispute), so nobody is billed again without having access. Returns it
        as it now stands.

        Where credit makes it unclear, nothing changes and a person decides.
        `told` is that a refund for this subscription was just reported. None:
        a dispute was, and the caller says what a person has to know.
        """
        if not _is_live(sub):
            return sub
        state = await asyncio.to_thread(self.period_refund, sub)
        if not state.full:
            if told is not None and not state.plain and (told or state.given_back):
                logger.error(
                    f"ALERT {'lost dispute' if state.disputed else 'refund'} on {sub['id']}: its current period was not simply paid by card (account credit, "
                    "a plan switch, a shared payment or another currency), so we cannot tell whether all of it was "
                    "given back. Nothing was changed. If it was, cancel the subscription in Stripe by hand."
                )
            return sub
        ended = await self._cancel_now(sub["id"])
        logger.info(f"Canceled {sub['id']}: its current period was fully refunded")
        return ended

    async def _cancel_now(self, sid: str) -> Any:
        try:
            return await asyncio.to_thread(stripe.Subscription.cancel, sid, prorate=False, invoice_now=False)
        except stripe.InvalidRequestError:
            # Someone else canceled it in between, or a lost reply to our own.
            ended = await asyncio.to_thread(self.retrieve_subscription, sid)
            if _is_live(ended):
                raise
            return ended

    def disputes_on(self, payment_intent: str) -> List[Any]:
        """The real disputes on one payment. There can be several."""
        found = _get(stripe.Dispute.list(payment_intent=payment_intent, limit=100), "data", [])
        return [d for d in found if _is_dispute(d)]

    def disputed_payment(self, dispute: Any) -> Optional[str]:
        intent = _get(dispute, "payment_intent")
        if not intent and _get(dispute, "charge"):
            intent = _get(stripe.Charge.retrieve(_get(dispute, "charge")), "payment_intent")
        return intent

    def disputed_subscriptions(self, customer_id: str) -> Dict[str, List[str]]:
        """The real disputes on a customer's last 100 payments, by the
        subscription they were for: what we would know had every event come."""
        found: Dict[str, List[str]] = {}
        for charge in _get(stripe.Charge.list(customer=customer_id, limit=100), "data", []):
            intent = _get(charge, "payment_intent")
            if not intent or not _get(charge, "disputed", False):
                continue
            ids = [d["id"] for d in self.disputes_on(intent)]
            for invoice in self.subscriptions_paid_by(intent) if ids else []:
                known = found.setdefault(_invoice_subscription(invoice), [])
                known += [i for i in ids if i not in known]
        return found

    async def _stop_renewal(self, sub: Any, disputes: List[str]) -> Any:
        """A disputed plan does not renew, and still ends when its paid period
        does if we win (Doyle, 2026-12-25). Returns it as it now stands.

        The disputes are noted on the subscription in Stripe. That makes this
        safe to repeat, and lets any later event undo a "renew" pressed in the
        portal without asking Stripe about disputes again.
        """
        noted = _get(_get(sub, "metadata", {}), DISPUTE_MARK, "").split()
        if not _is_live(sub) or not (noted or disputes):
            return sub
        sid = sub["id"]
        new = [d for d in disputes if d not in noted]
        keep = KEEP in noted
        change: Dict[str, Any] = {}
        if new:
            # Stripe keeps 500 characters. The latest matter, and "keep" must stay.
            ids = [d for d in noted if d != KEEP] + new
            change["metadata"] = {DISPUTE_MARK: " ".join([KEEP] * keep + ids[-10:])}
        if not keep and not _will_not_renew(sub):
            change["cancel_at_period_end"] = True
        if new:
            # Before the change: if Stripe saves it and its reply is lost, the
            # retry finds the dispute noted. Better said twice than never.
            logger.error(
                f"ALERT dispute {', '.join(new)} on {sid}: "
                + ("somebody chose to keep this plan, so it still renews. " if keep
                   else "it will not renew, and they keep access until it ends. ")
                + "Answer it in Stripe before the deadline."
            )
        if change:
            try:
                sub = await asyncio.to_thread(stripe.Subscription.modify, sid, **change)
            except stripe.InvalidRequestError:
                # It ended in between.
                sub = await asyncio.to_thread(self.retrieve_subscription, sid)
                if _is_live(sub):
                    raise
                return sub
        if change and not new:
            logger.info(f"{sid} was set to renew again after a dispute; it still ends with its paid period")
        if not keep and _get(sub, "status") == "past_due":
            await asyncio.to_thread(self._stop_retries, sid)
        return sub

    async def _end_if_never_paid(self, sub: Any, unpaid_since: Optional[datetime] = None) -> Any:
        """End a disputed plan whose renewal was never paid, so its owner can
        buy again. We stopped the retries, so Stripe will not end it before
        the period does, which can be a year away.

        `unpaid_since` is given at checkout: once the past-due allowance is
        over, the unpaid invoices are voided. That comes FIRST. A voided
        invoice can no longer be paid, so nobody pays for the old plan and
        the new one. If they paid it a moment ago Stripe refuses, and the
        plan is theirs. If money is on its way, or part of it has arrived,
        BillingBusy stops the checkout with nothing changed. Voiding can make the subscription read active, so a
        run cut short here is finished by the next event or checkout.
        """
        noted = _get(_get(sub, "metadata", {}), DISPUTE_MARK, "").split()
        if not _is_live(sub) or not noted or KEEP in noted:
            return sub
        sid, settings = sub["id"], self.settings
        allowed = timedelta(days=settings.past_due_access_days if settings.past_due_grants_access else 0)
        if unpaid_since and unpaid_since + allowed <= datetime.now(timezone.utc):
            try:
                await asyncio.to_thread(self._void_unpaid, sid)
            except stripe.InvalidRequestError:
                sub = await asyncio.to_thread(self.retrieve_subscription, sid)
                if _get(sub, "status") not in GOOD_STRIPE_STATUSES:
                    raise
        if not await asyncio.to_thread(self._only_voided, sub):
            return sub
        logger.info(f"Ending {sid}: disputed, and its renewal was never paid")
        return await self._cancel_now(sid)

    def _void_unpaid(self, subscription_id: str) -> None:
        # Oldest first: the current one decides, so it is the last to go.
        newest_first = _get(stripe.Invoice.list(subscription=subscription_id, limit=100), "data", [])
        unpaid = [i for i in reversed(newest_first) if _get(i, "status") in ("open", "uncollectible")]
        for invoice in unpaid:  # all of them, before the first is voided
            self._refuse_if_money_came(subscription_id, invoice)
        for invoice in unpaid:
            stripe.Invoice.void_invoice(invoice["id"])

    def _refuse_if_money_came(self, subscription_id: str, invoice: Any) -> None:
        iid = invoice["id"]
        if _get(invoice, "amount_paid", 0) > 0:
            # This does not pass by itself, so somebody has to look.
            logger.error(
                f"ALERT invoice {iid} on {subscription_id} is partly paid, so it was not voided and its owner cannot "
                "buy again. Collect the rest, or refund it, cancel the subscription in Stripe and mark the invoice uncollectible."
            )
            raise BillingBusy(f"invoice {iid} is partly paid")
        parts = stripe.InvoicePayment.list(invoice=iid, expand=["data.payment.payment_intent"], limit=100)
        for part in _get(parts, "data", []):
            intent = _get(_get(part, "payment", {}), "payment_intent", {})
            # Anything else may be money on its way: processing, succeeded but
            # not yet on the invoice, a status we do not know or cannot read.
            if _get(part, "status") == "paid" or _get(intent, "status") not in NO_MONEY_YET:
                raise BillingBusy(f"a payment for invoice {iid} is, or may be, on its way")

    def _only_voided(self, sub: Any) -> bool:
        """The current period was billed, never paid, and no longer can be."""
        start = _period_start(sub)
        if not start:
            return False
        page = stripe.Invoice.list(subscription=sub["id"], created={"gte": start - 3600}, limit=100)
        return {_get(i, "status") for i in _get(page, "data", [])} - {"draft"} == {"void"}

    def _stop_retries(self, subscription_id: str) -> None:
        """Their renewal is unpaid: stop charging the card for it. It can
        still be paid by hand in the portal."""
        for invoice in _get(stripe.Invoice.list(subscription=subscription_id, status="open", limit=100), "data", []):
            if _get(invoice, "auto_advance", False):
                stripe.Invoice.modify(invoice["id"], auto_advance=False)

    def _parts_of(self, payment_intent: str) -> List[Any]:
        """What one payment was used for: usually one invoice, sometimes more."""
        return _get(stripe.InvoicePayment.list(
            payment={"type": "payment_intent", "payment_intent": payment_intent},
            status="paid", expand=["data.invoice"], limit=100,
        ), "data", [])

    def subscriptions_paid_by(self, payment_intent: str) -> List[Any]:
        """One invoice for each subscription this payment went to."""
        invoices = [_get(part, "invoice", {}) for part in self._parts_of(payment_intent)]
        return list({_invoice_subscription(i): i for i in invoices if _invoice_subscription(i)}.values())

    async def _handle_refund(self, db: AsyncSession, obj: Any) -> None:
        """A refund, ours or one Stripe issued, in whatever state it is now.
        What counts is what Stripe shows, not which event this was."""
        intent = _get(obj, "payment_intent")
        if not intent:
            return
        undone = _get(obj, "object") == "refund" and _get(obj, "status") in ("failed", "canceled")
        for subscription_id, row in await self._sync_payers(db, intent):
            if undone:
                logger.error(
                    f"ALERT refund {_get(obj, 'id')} did not reach user {row.user_id} (status {_get(obj, 'status')}, "
                    f"subscription {subscription_id}). If it had already ended their access, they now have neither "
                    "the money nor the access. Put it right by hand."
                )

    async def _handle_dispute(self, db: AsyncSession, event_type: str, obj: Any) -> None:
        """Any dispute event. What counts is what Stripe shows now: the event
        may be old, repeated, or the first of them to arrive."""
        intent = await asyncio.to_thread(self.disputed_payment, obj)
        if not intent:
            return
        found = {d["id"]: d for d in await asyncio.to_thread(self.disputes_on, intent)}
        if not found:
            logger.info(f"{_get(obj, 'id')} is an inquiry or was prevented; nothing changes")
            return
        this = _get(obj, "id")
        await self._sync_payers(db, intent, DisputeNews(
            ids=list(found),
            opened=this if this in found and event_type == "charge.dispute.created" else None,
            lost=this if _get(found.get(this), "status") == "lost" else None,
        ))

    async def _sync_payers(
        self, db: AsyncSession, payment_intent: str, dispute: Optional[DisputeNews] = None
    ) -> List[Tuple[str, Subscription]]:
        """Bring every subscription this payment went to up to date, ending
        those whose money has all gone back."""
        done = []
        for invoice in await asyncio.to_thread(self.subscriptions_paid_by, payment_intent):
            subscription_id = _invoice_subscription(invoice)
            details = _get(_get(invoice, "parent", {}), "subscription_details", {})
            try:
                row = await self.sync_subscription(
                    db, subscription_id,
                    customer_id=_get(invoice, "customer"),
                    user_id=_get(_get(details, "metadata", {}), "user_id"),
                    refund=True, dispute=dispute,
                )
            except WebhookUnmatched:
                logger.info(f"Refund or dispute for {subscription_id}, which is not one of our users' subscriptions")
                continue
            done.append((subscription_id, row))
        return done

    def lapsed_at(self, subs: List[Any], theirs: Set[str]) -> Optional[datetime]:
        """When one of the user's own paid subscriptions (`theirs`) first ended
        with nothing live to carry it on, or None if none has.

        Decided from the whole list, so it does not matter which event
        arrived, or in what order. A subscription that ended while another
        was already running (a duplicate canceled by hand) is not a lapse.
        """

        def covers(other: Any, sub: Any) -> bool:
            created = _get(other, "created")
            if other["id"] == sub["id"] or created is None or created > _ended_at(sub):
                return False
            if _is_live(other):
                return True
            return (
                _get(other, "status") == "canceled"
                and _ended_at(other) > _ended_at(sub)
                and self.was_paid_for(other["id"])
            )

        ended = sorted((s for s in subs if s["id"] in theirs and _get(s, "status") == "canceled"), key=_ended_at)
        for sub in ended:
            if self.was_paid_for(sub["id"]) and not any(covers(other, sub) for other in subs):
                return _ts(_ended_at(sub))
        return None

    def _one_is_missing(self, row: Subscription, subs: List[Any]) -> bool:
        """The row opens more than the subscription it follows, that one has
        ended, and nothing live is in sight: there was a second one. Not
        missing if we can see it too, ended: both may stop together."""
        followed = [s for s in subs if s["id"] == row.stripe_subscription_id]
        if not followed or any(_is_live(s) for s in subs):
            return False
        beside = [
            s for s in subs
            if _get(s, "status") == "canceled" and _get(s, "created", 0) <= _ended_at(followed[0])
            and _ended_at(s) >= _get(followed[0], "created", 0)
        ]
        seen = set()
        for s in [*followed, *beside]:
            plan = plan_for_price(subscription_price_id(s), self.settings)
            if plan is None:
                return False
            seen |= plan_products(plan)
        return not plan_products(row.plan) <= seen

    async def record_lapse(self, db: AsyncSession, row: Subscription, subs: List[Any]) -> None:
        """Persist the end of a paid subscription on the user: once, for good.
        The caller commits.

        Not while they have a live subscription on another Stripe customer:
        that is a mistake somebody made by hand, they are still paying, and
        this cannot be undone. A person looks at it first. For the same
        reason, only a subscription on the row's own customer, or the one the
        row follows, can end it: one that names this user by mistake cannot.
        """
        elsewhere = [
            s["id"] for s in subs
            if _is_live(s) and row.stripe_customer_id and _get(s, "customer") != row.stripe_customer_id
        ]
        if elsewhere:
            logger.error(
                f"ALERT live subscription(s) {', '.join(elsewhere)} on another Stripe customer than the row's "
                f"{row.stripe_customer_id} (user {row.user_id}). No end of founder pricing is recorded."
            )
            return
        if self._one_is_missing(row, subs):
            logger.error(
                f"ALERT user {row.user_id}: {row.stripe_subscription_id} ended, but the row says {row.plan}, so "
                "they were paying for something else as well and Stripe does not show it on this customer. "
                "Access follows what Stripe shows. No end of founder pricing is recorded; look at it by hand."
            )
            return
        theirs = {
            s["id"] for s in subs
            if s["id"] == row.stripe_subscription_id
            or _get(s, "customer") == (row.stripe_customer_id or _get(s, "customer"))
        }
        if not any(s["id"] in theirs and _get(s, "status") == "canceled" for s in subs):
            return
        lapsed = await asyncio.to_thread(self.lapsed_at, subs, theirs)
        if lapsed is None:
            return
        done = await db.execute(
            update(User)
            .where(User.id == row.user_id, User.paid_subscription_ended_at.is_(None))
            .values(paid_subscription_ended_at=lapsed)
            .execution_options(synchronize_session=False)
        )
        if done.rowcount:
            logger.info(f"Paid subscription ended for user {row.user_id}: founder pricing no longer applies")

    async def sync_customer(self, db: AsyncSession, user_id: uuid.UUID) -> CustomerState:
        """Bring the user's row in line with Stripe, whatever webhooks we got.

        Checkout runs this first. It heals a lost `deleted` (which would refuse
        them a checkout for good) and a lost `completed` (which would leave a
        payer with nothing), and records the end of a paid subscription that
        no event told us about.

        Everything it writes comes from an object Stripe showed us. When
        Stripe does not know an id we hold, it raises StripeRecordMissing and
        changes nothing.
        """
        row = await self._locked_row(db, Subscription.user_id, user_id)
        if row is None or not (row.stripe_customer_id or row.stripe_subscription_id):
            await db.commit()
            return CustomerState(False, None)

        customer_id, followed = row.stripe_customer_id, row.stripe_subscription_id
        subs: List[Any] = []
        if customer_id:
            exists = await asyncio.to_thread(self.customer_exists, customer_id)
            subs = await asyncio.to_thread(self.customer_subscriptions, customer_id)
            if not exists:
                logger.warning(f"Stripe customer {customer_id} is gone; the user gets a new one")
                customer_id = None
        if followed and followed not in [s["id"] for s in subs]:
            # Not listed when its customer was deleted, but still readable.
            try:
                subs.append(await asyncio.to_thread(self.retrieve_subscription, followed))
            except stripe.InvalidRequestError as e:
                if not is_missing(e):
                    raise
                if row.has_live_stripe_subscription:
                    raise StripeRecordMissing(f"subscription {followed}") from e

        # A full refund we never heard about ends here instead.
        subs = [await self._end_if_refunded(s) for s in subs]
        # And a dispute we never heard about stops the next renewal.
        disputed: Dict[str, List[str]] = {}
        for cid in {_get(s, "customer") for s in subs if _is_live(s) and _get(s, "customer")}:
            disputed.update(await asyncio.to_thread(self.disputed_subscriptions, cid))
        subs = [await self._stop_renewal(s, disputed.get(s["id"], [])) for s in subs]
        unpaid = await asyncio.to_thread(self.retrying_since, subs)
        subs = [await self._end_if_never_paid(s, unpaid.get(s["id"])) for s in subs]
        await self.record_lapse(db, row, subs)
        try:
            self._settle(row, subs, await asyncio.to_thread(self.retrying_since, subs))
        except WebhookNotApplied as e:
            # Still billed, so still no second checkout.
            logger.error(f"ALERT live subscription not applied: {e}")
        await db.commit()
        return CustomerState(any(_is_live(s) for s in subs), customer_id)

    def expire_open_checkouts(self, customer_id: str) -> int:
        return expire_open_checkouts(customer_id)

    async def create_checkout_session(self, **kwargs: Any) -> str:
        """Create a Checkout Session and return its URL."""
        session = await asyncio.to_thread(
            stripe.checkout.Session.create, **self.checkout_session_params(**kwargs)
        )
        logger.info(f"Created checkout session: {session.id} (plan={kwargs.get('plan_id')})")
        return session.url

    async def create_portal_session(self, customer_id: str) -> str:
        """Create a Customer Portal session returning to /billing."""
        try:
            session = await asyncio.to_thread(
                stripe.billing_portal.Session.create,
                customer=customer_id,
                return_url=f"{self.settings.frontend_url.rstrip('/')}/billing",
            )
        except stripe.InvalidRequestError as e:
            if is_missing(e):
                # Raises StripeRecordMissing unless Stripe says it was deleted.
                await asyncio.to_thread(self.customer_exists, customer_id)
            raise
        logger.info(f"Created portal session for customer: {customer_id}")
        return session.url

    def verify_webhook_signature(self, payload: bytes, signature: str) -> Dict[str, Any]:
        """Verify the Stripe signature and return the event, or raise ValueError."""
        try:
            return stripe.Webhook.construct_event(payload, signature, self.settings.stripe_webhook_secret)
        except stripe.SignatureVerificationError as e:
            logger.warning(f"Webhook signature verification failed: {e}")
            raise ValueError("Invalid webhook signature")

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    def retrieve_subscription(self, subscription_id: str) -> Any:
        """Read the subscription's current state from Stripe (the source of
        truth; isolated so tests can stub it)."""
        return stripe.Subscription.retrieve(subscription_id)

    async def _locked_row(self, db: AsyncSession, column: Any, value: Any) -> Optional[Subscription]:
        # stripe_customer_id is not unique in the schema; never raise on a
        # duplicate, take the most recently updated row.
        return (
            await db.execute(
                select(Subscription)
                .where(column == value)
                .order_by(Subscription.updated_at.desc())
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().first()

    async def _row_for(
        self,
        db: AsyncSession,
        *,
        subscription_id: Optional[str],
        customer_id: Optional[str],
        user_id: Optional[str],
    ) -> Optional[Subscription]:
        """The user's row, LOCKED until this transaction ends.

        Stripe sends several events at once for one change. The lock is taken
        before the subscription is read from Stripe, so the last writer always
        holds the newest state and a slow "active" cannot land after a
        "canceled".
        """
        try:
            uid = uuid.UUID(str(user_id)) if user_id else None
        except ValueError:
            uid = None
        for column, value in (
            (Subscription.stripe_subscription_id, subscription_id),
            (Subscription.stripe_customer_id, customer_id),
            (Subscription.user_id, uid),
        ):
            row = await self._locked_row(db, column, value) if value else None
            if row:
                return row
        return None

    async def sync_subscription(
        self,
        db: AsyncSession,
        subscription_id: str,
        *,
        customer_id: Optional[str] = None,
        user_id: Optional[str] = None,
        refund: bool = False,
        dispute: Optional[DisputeNews] = None,
    ) -> Subscription:
        """Write a Stripe subscription's current state onto the user's row.
        With `refund`, first end it if its current period was fully refunded.
        With `dispute`, one of its payments is or was disputed."""
        row = await self._row_for(db, subscription_id=subscription_id, customer_id=customer_id, user_id=user_id)
        if row is None:
            raise WebhookUnmatched(f"no subscription row for Stripe subscription {subscription_id}")

        stripe_sub = await asyncio.to_thread(self.retrieve_subscription, subscription_id)
        customer_id = _get(stripe_sub, "customer") or customer_id
        stripe_status = _get(stripe_sub, "status", "")
        if _is_live(stripe_sub) and row.stripe_customer_id and customer_id != row.stripe_customer_id:
            owner = await db.execute(
                select(Subscription.user_id).where(
                    Subscription.stripe_customer_id == customer_id, Subscription.id != row.id
                )
            )
            taken = owner.first() is not None
            logger.error(
                f"ALERT live subscription {subscription_id} is on Stripe customer {customer_id}, but user "
                f"{row.user_id} is {row.stripe_customer_id}. "
                + ("That customer is another user's: ignored." if taken else "Move it by hand.")
            )
            if taken:
                await db.commit()
                return row
        own = row.stripe_subscription_id == subscription_id

        if own and row.status == "canceled" and stripe_status != "canceled":
            # Canceled is final in Stripe, so this read is older than ours.
            logger.warning(f"Ignored stale {stripe_status} for canceled subscription {subscription_id}")
            return row

        if refund:
            stripe_sub = await self._end_if_refunded(stripe_sub, told=None if dispute else True)
        if dispute and dispute.lost and _is_live(stripe_sub):
            logger.error(
                f"ALERT lost dispute {dispute.lost} on {subscription_id}: we cannot say that everything paid for the "
                "current period went back (it was for less, for an earlier period, or account credit, a plan switch or "
                "another currency was involved). Access goes on until the period ends, and the plan does not renew "
                "unless somebody chose to keep it. If access should end now, cancel the subscription in Stripe by hand."
            )
        if dispute and dispute.opened and not _is_live(stripe_sub):
            logger.error(
                f"ALERT dispute {dispute.opened} on {subscription_id}, which has already ended. Nothing to stop here. "
                "If it is still open, answer it in Stripe before the deadline."
            )
        stripe_sub = await self._stop_renewal(stripe_sub, dispute.ids if dispute else [])
        stripe_sub = await self._end_if_never_paid(stripe_sub)
        stripe_status = _get(stripe_sub, "status", "")
        subs = [stripe_sub]
        plan = plan_for_price(subscription_price_id(stripe_sub), self.settings)
        settled = (
            stripe_status in GOOD_STRIPE_STATUSES
            and (own or not row.has_live_stripe_subscription)
            and plan is not None
            and plan_products(plan) >= plan_products(row.plan)
        )
        if not settled:
            # This event alone does not say what the user is entitled to: they
            # may have another subscription that is fine. Look at all of them.
            # (A new payer, a renewal and an upgrade never get here.)
            for cid in {c for c in (customer_id, row.stripe_customer_id) if c}:
                listed = await asyncio.to_thread(self.customer_subscriptions, cid)
                subs += _unseen(listed, subs)
            followed = row.stripe_subscription_id
            if row.has_live_stripe_subscription and followed not in [s["id"] for s in subs]:
                # The row follows one on another customer; see that one too.
                try:
                    subs.append(await asyncio.to_thread(self.retrieve_subscription, followed))
                except stripe.InvalidRequestError as e:
                    if not is_missing(e):
                        raise
                    logger.error(
                        f"ALERT Stripe has no {followed}, which user {row.user_id}'s row says is live. "
                        "No end of founder pricing is recorded."
                    )
                    followed = None
            if followed or not row.has_live_stripe_subscription:
                await self.record_lapse(db, row, subs)
        self._settle(row, subs, await asyncio.to_thread(self.retrying_since, subs))
        await db.commit()
        logger.info(
            f"Synced {stripe_status} {subscription_id}: row follows {row.stripe_subscription_id} "
            f"plan={row.plan} status={row.status}"
        )
        return row

    def _settle(self, row: Subscription, subs: List[Any], retrying: Dict[str, datetime]) -> None:
        """Write the subscription this user's access comes from onto the row.

        One row per user, many subscriptions over a lifetime. One that is live
        and in good standing always wins, so neither a late `deleted` for an
        old one nor a duplicate whose card fails can lock out a payer. With
        nothing live, only the subscription the row already follows may change
        it: one that never started (an abandoned or declined first payment)
        changes nothing.

        Someone paying for Pro and for Tennis separately holds both: the row
        then names the bundle, which opens the same products. If one of them
        is on another Stripe customer by mistake, the row follows that one and
        keeps its own customer id, so between the two we still see both.

        `retrying` is retrying_since(subs): the ones past due but paid before.
        """
        settings = self.settings
        longest = timedelta(days=settings.past_due_access_days)

        def good(sub: Any) -> bool:
            return _get(sub, "status") in GOOD_STRIPE_STATUSES

        def opens(sub: Any) -> bool:
            if good(sub):
                return True
            since = retrying.get(sub["id"])
            return bool(since and settings.past_due_grants_access and since + longest > datetime.now(timezone.utc))

        def standing(sub: Any) -> tuple:
            plan = plan_for_price(subscription_price_id(sub), self.settings)
            return (
                good(sub),
                plan is not None,
                sub["id"] in retrying,
                bool(row.stripe_customer_id) and _get(sub, "customer") != row.stripe_customer_id,
                len(plan_products(plan)),
                sub["id"] == row.stripe_subscription_id,
                _get(sub, "created", 0),
            )

        live = sorted((s for s in subs if _is_live(s)), key=standing, reverse=True)
        if len(live) > 1:
            logger.error(
                f"ALERT {len(live)} live Stripe subscriptions for one user: {', '.join(s['id'] for s in live)}; "
                "the row follows the first. Refund or cancel the others by hand."
            )
        followed = [s for s in subs if s["id"] == row.stripe_subscription_id]
        if not live and not followed:
            return
        sub = live[0] if live else followed[0]
        if live:
            price_id = subscription_price_id(sub)
            plan = plan_for_price(price_id, self.settings)
            if plan is None:
                # A price we do not know is a configuration error, never a
                # silent downgrade: raise so Stripe retries while it is fixed.
                raise WebhookNotApplied(f"unknown price id {price_id} on {sub['id']}")
            paying = [s for s in live if opens(s) and standing(s)[1]] or [sub]
            row.plan = combined_plan(plan, [plan_for_price(subscription_price_id(s), self.settings) for s in paying])

            def ends_at(s: Any) -> Optional[datetime]:
                if s["id"] not in retrying:
                    return period_end(s)
                if not good(sub):
                    return retrying[s["id"]]  # the model adds PAST_DUE_ACCESS_DAYS
                # Beside a good one the row is active, so say it in its terms.
                return retrying[s["id"]] + longest - timedelta(hours=settings.subscription_grace_hours)

            ends = [end for end in map(ends_at, paying if row.plan != plan else [sub]) if end]
            row.current_period_end = min(ends, default=None)
            # Never replaced here: another customer is a mistake or someone
            # else's, and a new one after a deletion is saved by checkout.
            row.stripe_customer_id = row.stripe_customer_id or _get(sub, "customer")
        else:
            # Kept when one is missing: it opens nothing once canceled, and it
            # is how a repeat of this event, or a checkout, knows it too.
            row.plan = row.plan if self._one_is_missing(row, subs) else "free"
            row.current_period_end = period_end(sub)
        status = STATUS_MAP.get(_get(sub, "status", ""), "expired")
        if status == "past_due" and sub["id"] not in retrying:
            status = "expired"  # never paid for: like unpaid, it opens nothing
        row.status = status
        row.stripe_subscription_id = sub["id"]
        row.trial_ends_at = _ts(_get(sub, "trial_end"))

    async def handle_event(self, event: Dict[str, Any], db: AsyncSession) -> bool:
        """Apply one webhook event. Returns False for an event type we do not
        handle; raises WebhookNotApplied (or a Stripe error) on failure."""
        event_type = _get(event, "type")
        live_event, live_key = _get(event, "livemode"), self.settings.stripe_live_key
        if live_event is not None and live_event != live_key:
            logger.error(f"ALERT Stripe mode mix-up: event live={live_event}, API key live={live_key}")
            raise WebhookNotApplied("the event and the API key are from different Stripe modes")
        obj = _get(_get(event, "data", {}), "object", {})
        customer_id = _get(obj, "customer")
        user_id = _get(_get(obj, "metadata", {}), "user_id")

        if event_type == "checkout.session.completed":
            if _get(obj, "mode") != "subscription":
                if await account_deletion.is_deleted_customer(db, customer_id):
                    logger.warning("One-time checkout completed for a deleted account; refund by hand")
                logger.warning(f"Ignoring non-subscription checkout {_get(obj, 'id')}")
                return True
            subscription_id = _get(obj, "subscription")
            if not subscription_id:
                raise WebhookNotApplied(f"checkout {_get(obj, 'id')} completed without a subscription")
            user_id = _get(obj, "client_reference_id") or user_id
        elif event_type in (
            "customer.subscription.created",
            "customer.subscription.updated",
            "customer.subscription.deleted",
        ):
            subscription_id = _get(obj, "id")
        elif event_type in ("invoice.payment_failed", "invoice.paid"):
            subscription_id = _invoice_subscription(obj)
            if not subscription_id:
                return True
        elif event_type in ("charge.refunded", "refund.created", "refund.updated", "refund.failed"):
            await self._handle_refund(db, obj)
            return True
        elif event_type in DISPUTE_EVENTS:
            await self._handle_dispute(db, event_type, obj)
            return True
        else:
            logger.debug(f"Unhandled webhook event type: {event_type}")
            return False

        try:
            await self.sync_subscription(db, subscription_id, customer_id=customer_id, user_id=user_id)
        except WebhookUnmatched:
            if not await account_deletion.is_deleted_customer(db, customer_id):
                raise
            await self._stop_billing_deleted_account(event_type, obj, subscription_id)
        return True

    async def _stop_billing_deleted_account(self, event_type: str, obj: Any, subscription_id: str) -> None:
        """An event for an account DELETE /me removed. Raises LateCancelFailed
        when Stripe would not cancel, so the route asks for a retry."""
        if event_type == "checkout.session.completed":
            # Checkout finished after the account was deleted (a session
            # opened before DELETE /me). Stop it billing at once.
            cancel = True
        else:
            # A subscription that can still bill and is not already set to end
            # (DELETE /me sets cancel_at_period_end, which itself fires an
            # update): cancel it now. An invoice carries neither field; the
            # subscription events beside it do.
            cancel = (
                event_type.startswith("customer.subscription.")
                and _get(obj, "status") in account_deletion.BILLABLE
                and not _get(obj, "cancel_at_period_end")
            )
        if cancel:
            await asyncio.to_thread(account_deletion.cancel_subscription_now, subscription_id)


# Global service instance
stripe_service = StripeService()
