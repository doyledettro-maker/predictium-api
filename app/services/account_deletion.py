"""Account deletion for DELETE /me (Apple 5.1.1(v)).

Contract: predictium-app docs/API_PROPOSAL.md section 5. The steps run in an
order chosen so that any failure stops the run with nothing lost that a
retry would need, and every step is safe to repeat:

1. billing: close any open Checkout Session, then cancel the Stripe
   subscriptions at period end. This runs first because it needs the Stripe
   ids held on the subscription row.
2. store_entitlements: delete the RevenueCat subscriber keyed on the sub.
3. data: in one transaction, delete the push devices, analytics rows keyed
   by the sub, coupon redemptions, the subscription and user rows, and write
   the audit row (sub hash and timestamp only).
4. identity: Cognito AdminDeleteUser. This runs last, so until every other
   step has worked the person can still sign in and try again.

Steps 1 to 3 hold the user's checkout lock, so a checkout in another tab is
either finished (and closed here) or finds the account gone.

A step that fails raises DeletionStepFailed and the later steps do not run.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import boto3
import httpx
import stripe
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import delete, inspect, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.account_deletion import AccountDeletion, hash_sub
from app.models.coupon import Coupon, CouponRedemption
from app.models.page_view import PageView
from app.models.plans import BETA_DEFAULT, FREE
from app.models.push_device import PushDevice
from app.models.subscription import Subscription
from app.models.user import User
from app.services.billing_lock import BillingBusy, checkout_lock
from app.services.stripe_fields import field
from app.services.stripe_sessions import expire_open_checkouts, is_missing

logger = logging.getLogger(__name__)

REVENUECAT_API = "https://api.revenuecat.com/v1"

# Stripe statuses that can still bill. "incomplete" lapses by itself and
# "canceled" / "incomplete_expired" are already over.
BILLABLE = {"active", "trialing", "past_due", "unpaid", "paused"}


class LateCancelFailed(Exception):
    """Stripe refused to cancel a deleted account's subscription. The webhook
    answers 5xx so Stripe retries the event instead of the plan billing on."""


class DeletionStepFailed(Exception):
    def __init__(self, step: str, detail: str = "Account deletion did not finish. It is safe to try again."):
        super().__init__(step)
        self.step = step
        self.detail = detail  # shown to the person


STILL_BILLED = (
    "We couldn't confirm that your subscription will stop, so nothing was deleted. "
    "Please try again later, or contact us and we'll do it for you."
)


class _NotInStripe(Exception):
    """Stripe does not know an id we hold, and does not say it was deleted."""


def _cancel_stripe_sync(customer_id: Optional[str], subscription_id: Optional[str], paying: bool) -> int:
    """Closes open checkouts, then sets cancel_at_period_end on every billable
    subscription. Returns how many changed.

    An id Stripe does not know may only mean our key is for the wrong mode or
    account. With `paying` that raises _NotInStripe, because the subscription
    could go on charging someone whose account is gone. Without it nobody is
    kept from deleting their account over an id that means nothing.
    """
    subs: Dict[str, Any] = {}
    deleted = False

    def unknown(what: str) -> None:
        if paying and not deleted:
            raise _NotInStripe(what)
        if not deleted:
            logger.error("ALERT account deletion goes ahead although Stripe has no %s; our row shows nothing live", what)

    if customer_id:
        try:
            deleted = bool(field(stripe.Customer.retrieve(customer_id), "deleted"))
        except stripe.InvalidRequestError as e:
            if not is_missing(e):
                raise
            unknown(f"customer {customer_id}")
        # First, so one paid at the last moment is in the list below.
        expire_open_checkouts(customer_id)
        try:
            page = stripe.Subscription.list(customer=customer_id, status="all", limit=100)
            for item in page.auto_paging_iter():
                subs[item["id"]] = item
        except stripe.InvalidRequestError as e:
            # Decided above: deleted in Stripe, or nothing live on our side.
            if not is_missing(e):
                raise
    if subscription_id and subscription_id not in subs:
        try:
            subs[subscription_id] = stripe.Subscription.retrieve(subscription_id)
        except stripe.InvalidRequestError as e:
            if not is_missing(e):
                raise
            unknown(f"subscription {subscription_id}")
    changed = 0
    for sid, sub in subs.items():
        if field(sub, "status") in BILLABLE and not field(sub, "cancel_at_period_end"):
            stripe.Subscription.modify(sid, cancel_at_period_end=True)
            changed += 1
    return changed


def _may_still_be_billed(row: Subscription) -> bool:
    """What our row says: a live Stripe subscription, or a paid plan whose
    period is not over (an unpaid one keeps its plan and can be paid again)."""
    if row.has_live_stripe_subscription:
        return True
    end = row.current_period_end
    if end is None or row.plan in (FREE, BETA_DEFAULT):
        return False
    return (end if end.tzinfo else end.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc)


async def cancel_stripe(subscription: Optional[Subscription]) -> None:
    if subscription is None:
        return
    customer_id = subscription.stripe_customer_id
    subscription_id = subscription.stripe_subscription_id
    if not customer_id and not subscription_id:
        return
    try:
        changed = await asyncio.to_thread(
            _cancel_stripe_sync, customer_id, subscription_id, _may_still_be_billed(subscription)
        )
    except _NotInStripe as e:
        logger.error(
            "ALERT account deletion refused for user %s: our row shows a subscription that may still bill, "
            "and Stripe has no %s. Is this the right key and mode? Nothing was deleted.",
            subscription.user_id, e,
        )
        raise DeletionStepFailed("billing", STILL_BILLED)
    except stripe.StripeError as e:
        logger.warning("Account deletion: Stripe cancel failed (%s)", type(e).__name__)
        raise DeletionStepFailed("billing")
    logger.info("Account deletion: set %d Stripe subscription(s) to cancel at period end", changed)


async def delete_revenuecat_subscriber(sub: str, client: Optional[httpx.AsyncClient] = None) -> None:
    key = get_settings().revenuecat_secret_key
    if not key:
        logger.warning("Account deletion: REVENUECAT_SECRET_KEY not set, RevenueCat step skipped")
        return
    url = f"{REVENUECAT_API}/subscribers/{quote(sub, safe='')}"
    own = client is None
    client = client or httpx.AsyncClient(timeout=10.0)
    try:
        r = await client.delete(url, headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as e:
        logger.warning("Account deletion: RevenueCat request failed (%s)", type(e).__name__)
        raise DeletionStepFailed("store_entitlements")
    finally:
        if own:
            await client.aclose()
    # 404: no subscriber for this sub, which is the end state we want.
    if r.status_code not in (200, 201, 204, 404):
        logger.warning("Account deletion: RevenueCat returned HTTP %d", r.status_code)
        raise DeletionStepFailed("store_entitlements")


async def _has_table(db: AsyncSession, name: str) -> bool:
    conn = await db.connection()
    return await conn.run_sync(lambda c: inspect(c).has_table(name))


async def delete_rows(
    db: AsyncSession, sub: str, user: Optional[User], stripe_customer_id: Optional[str] = None
) -> None:
    try:
        if user is not None:
            uid = user.id
            await db.execute(delete(PushDevice).where(PushDevice.user_id == uid))
            await db.execute(delete(CouponRedemption).where(CouponRedemption.user_id == uid))
            # coupons.created_by has no ON DELETE rule; keep the coupon, drop the link.
            await db.execute(update(Coupon).where(Coupon.created_by == uid).values(created_by=None))
            await db.execute(delete(Subscription).where(Subscription.user_id == uid))
            await db.execute(delete(User).where(User.id == uid))
        # page_views is created by the analytics startup only when analytics
        # is configured. No table means no rows to delete, not a failure.
        if await _has_table(db, PageView.__tablename__):
            await db.execute(delete(PageView).where(PageView.user_id == sub))
        h = hash_sub(sub)
        row = (
            await db.execute(select(AccountDeletion).where(AccountDeletion.sub_hash == h))
        ).scalar_one_or_none()
        if row is None:
            row = AccountDeletion(sub_hash=h)
            db.add(row)
        if stripe_customer_id and not row.stripe_customer_hash:
            row.stripe_customer_hash = hash_sub(stripe_customer_id)
        await db.commit()
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("Account deletion: database step failed (%s)", type(e).__name__)
        raise DeletionStepFailed("data")


async def is_deleted_customer(db: AsyncSession, customer_id: Optional[str]) -> bool:
    """True when this Stripe customer belonged to an account DELETE /me removed.

    Stripe events carry the customer id, not the Cognito sub, so the audit
    row keeps a hash of the customer id as well.
    """
    if not customer_id:
        return False
    found = await db.execute(
        select(AccountDeletion.id).where(AccountDeletion.stripe_customer_hash == hash_sub(customer_id))
    )
    return found.first() is not None


# Statuses after which a subscription can never bill again.
ENDED = {"canceled", "incomplete_expired"}


def cancel_subscription_now(subscription_id: str) -> None:
    """Cancels at once a subscription that started or restarted after its
    account was deleted. Already gone, or already ended, counts as done.

    It reads the subscription first: if an earlier attempt's cancel reached
    Stripe but the reply was lost, the retry sees "canceled" and stops,
    instead of answering 503 until Stripe's retry window closes.
    """
    try:
        current = stripe.Subscription.retrieve(subscription_id)
        if field(current, "status") in ENDED:
            return
        stripe.Subscription.cancel(subscription_id)
        logger.info("Cancelled a subscription of a deleted account")
    except stripe.InvalidRequestError as e:
        if getattr(e, "code", None) == "resource_missing":
            return
        logger.warning("Cancel for a deleted account failed (%s)", type(e).__name__)
        raise LateCancelFailed() from e
    except stripe.StripeError as e:
        logger.warning("Cancel for a deleted account failed (%s)", type(e).__name__)
        raise LateCancelFailed() from e


def _cognito_client():
    return boto3.client("cognito-idp", region_name=get_settings().cognito_region)


def _admin_delete_sync(username: str) -> None:
    try:
        _cognito_client().admin_delete_user(
            UserPoolId=get_settings().cognito_user_pool_id, Username=username
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "UserNotFoundException":
            return  # already gone
        raise


async def delete_cognito_user(username: str) -> None:
    try:
        await asyncio.to_thread(_admin_delete_sync, username)
    except (ClientError, BotoCoreError) as e:
        logger.warning("Account deletion: Cognito AdminDeleteUser failed (%s)", type(e).__name__)
        raise DeletionStepFailed("identity")


def cognito_username(claims: Dict[str, Any]) -> str:
    # ID tokens carry cognito:username, access tokens carry username. For a
    # local user the sub is also accepted; a federated user needs the username.
    return claims.get("cognito:username") or claims.get("username") or claims["sub"]


async def delete_account(db: AsyncSession, claims: Dict[str, Any]) -> List[str]:
    """Runs every step. Returns the step names that ran. Raises DeletionStepFailed."""
    sub = claims["sub"]
    result = await db.execute(select(User).where(User.cognito_id == sub))
    user = result.scalar_one_or_none()
    if user is None:
        await delete_revenuecat_subscriber(sub)
        await delete_rows(db, sub, None)
    else:
        await db.close()  # only read so far: give the connection back while we wait
        try:
            async with checkout_lock(db, user.id):
                # Read under the lock: a checkout may just have saved the customer.
                r = await db.execute(
                    select(Subscription)
                    .where(Subscription.user_id == user.id)
                    .execution_options(populate_existing=True)
                )
                subscription = r.scalar_one_or_none()
                await db.close()
                await cancel_stripe(subscription)
                await delete_revenuecat_subscriber(sub)
                await delete_rows(db, sub, user, subscription.stripe_customer_id if subscription else None)
        except BillingBusy as e:
            logger.warning("Account deletion: billing is busy (%s)", e)
            raise DeletionStepFailed("billing")
    await delete_cognito_user(cognito_username(claims))
    logger.info("Account deletion finished for sub hash %s", hash_sub(sub)[:12])
    return ["billing", "store_entitlements", "data", "identity"]
