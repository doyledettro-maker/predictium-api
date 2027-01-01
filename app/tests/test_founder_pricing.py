"""Who gets founder pricing, when it ends, and what happens when we cannot tell.

The rule (Doyle, 2026-11-27 and 2027-01-01): accounts created before paid
plans go on sale (FOUNDER_CUTOFF_UTC; everyone while it is unset) get 50% off
any paid plan for as long as that subscription stays active. It ends if the subscription is cancelled or lapses,
and does not come back. It carries over plan switches.

Everything goes through the real routes and webhook handler. Stripe and
Cognito are fakes holding synthetic objects; nothing leaves the process.
"""

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
import stripe
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from test_billing import (  # noqa: F401  (settings and world are fixtures)
    CUTOFF, DAY, LATE, SUB, T0, FakePool, World, checkout_params, post_event, settings, stripe_sub, world,
)

from app.db.database import Base, get_db
from app.models.subscription import Subscription
from app.models.user import User
from app.services import cognito_accounts, founder as founder_module
from app.services.cognito_accounts import AccountNotFound, AccountsUnavailable, account_created_at
from app.services.stripe_service import stripe_service

FOUNDER = [{"coupon": "FOUNDER50"}]


def buy(w, plan="pro_monthly"):
    r = w.client.post("/billing/create-checkout-session", json={"plan": plan})
    assert r.status_code == 200, r.text
    return checkout_params(w)


def completed(w, sid="sub_1"):
    return {"id": "evt_c", "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_1", "mode": "subscription", "subscription": sid,
                                "customer": "cus_1", "client_reference_id": str(w.user.id)}}}


def changed(kind, sid="sub_1", **extra):
    return {"id": "evt_s", "type": f"customer.subscription.{kind}",
            "data": {"object": {"id": sid, "customer": "cus_1", **extra}}}


def deliver(w, monkeypatch, event, current, status=200):
    r = post_event(w, monkeypatch, event, current)
    assert r.status_code == status, r.text


def founder(w):
    a = w.client.get("/billing/entitlements").json()["founder"]
    assert w.client.get("/billing/subscription").json()["founder"] is a
    return a


def subscribed(w, monkeypatch, plan="pro_monthly", price="price_pro_m"):
    first = buy(w, plan)
    deliver(w, monkeypatch, completed(w), stripe_sub(price=price))
    assert w.row().plan == plan and founder(w) is True
    return first


def utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


# --- founder pricing ends when a paid subscription ends -----------------------


def test_founder_loses_50_percent_after_cancel_and_resubscribe(world, monkeypatch):
    # Doyle, 2026-11-27 (replaces "founders keep 50%", 2026-11-14).
    first = subscribed(world, monkeypatch)
    assert first["discounts"] == FOUNDER
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert (world.row().plan, world.row().status) == ("free", "canceled")
    assert founder(world) is False
    assert utc(world.user_row().paid_subscription_ended_at).timestamp() == T0 + 60 * DAY

    second = buy(world)
    assert "discounts" not in second and second["allow_promotion_codes"] is True
    assert second["customer"] == "cus_1"  # the same Stripe customer, not a fresh start
    # Durable: a new subscription does not bring it back, whatever Stripe lists.
    deliver(world, monkeypatch, completed(world, "sub_2"),
            stripe_sub(sid="sub_2", created=T0 + 90 * DAY))
    assert world.row().stripe_subscription_id == "sub_2" and founder(world) is False
    world.stripe_subs.clear()
    world.set_row(status="canceled", plan="free", stripe_subscription_id=None)
    assert "discounts" not in buy(world, "bundle_annual")


def test_non_founder_pays_full_price_before_and_after(monkeypatch, settings):  # noqa: F811
    w = World(monkeypatch, settings, user_created_at=LATE, cognito_created_at=LATE)
    first = buy(w)
    deliver(w, monkeypatch, completed(w), stripe_sub())
    deliver(w, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    second = buy(w)
    assert "discounts" not in first and "discounts" not in second
    assert founder(w) is False


def test_cancel_scheduled_then_undone_keeps_it(world, monkeypatch):
    subscribed(world, monkeypatch)
    for scheduled in (True, False):
        current = dict(stripe_sub(), cancel_at_period_end=scheduled)
        deliver(world, monkeypatch, changed("updated", cancel_at_period_end=scheduled), current)
        assert founder(world) is True and world.row().plan == "pro_monthly"
    assert world.user_row().paid_subscription_ended_at is None


def test_switching_plan_or_interval_keeps_it(world, monkeypatch):
    subscribed(world, monkeypatch)
    for price, plan in (("price_pro_y", "pro_annual"), ("price_bun_m", "bundle_monthly"),
                        ("price_ten_y", "tennis_annual")):
        deliver(world, monkeypatch, changed("updated"), stripe_sub(price=price))
        assert world.row().plan == plan and founder(world) is True


def test_failed_card_that_recovers_keeps_it_and_one_that_ends_loses_it(world, monkeypatch):
    subscribed(world, monkeypatch)
    failed = {"id": "evt_f", "type": "invoice.payment_failed",
              "data": {"object": {"id": "in_1", "customer": "cus_1", "parent": {
                  "subscription_details": {"subscription": "sub_1"}}}}}
    deliver(world, monkeypatch, failed, stripe_sub(status="past_due"))
    assert world.row().status == "past_due" and founder(world) is True
    deliver(world, monkeypatch, {**failed, "type": "invoice.paid"}, stripe_sub(status="active"))
    assert world.row().status == "active" and founder(world) is True
    # Retries run out and Stripe cancels it.
    deliver(world, monkeypatch, failed, stripe_sub(status="past_due"))
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(world) is False


@pytest.mark.parametrize("status", ["incomplete", "incomplete_expired", "canceled"])
def test_checkout_that_never_got_paid_keeps_it(world, monkeypatch, status):
    buy(world)
    deliver(world, monkeypatch, changed("deleted" if status == "canceled" else "updated"),
            stripe_sub(status=status))  # no paid invoice exists for it
    # The row is exactly as it was: nothing ever started.
    row = world.row()
    assert (row.plan, row.status, row.stripe_subscription_id) == ("premium", "active", None)
    assert founder(world) is True and buy(world)["discounts"] == FOUNDER


def test_a_trial_that_never_paid_keeps_it(world, monkeypatch):
    zero = stripe.ListObject.construct_from({"object": "list", "data": [{"id": "in_0", "total": 0}]}, "k")
    monkeypatch.setattr(stripe.Invoice, "list", staticmethod(lambda **kw: zero))
    buy(world)
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(world) is True


# --- order, replays and overlaps ----------------------------------------------


def test_events_out_of_order_and_replayed(world, monkeypatch):
    buy(world)
    world.paid.add("sub_1")
    gone = stripe_sub(status="canceled")
    # `deleted` is the first thing we ever hear about sub_1.
    deliver(world, monkeypatch, changed("deleted"), gone)
    assert founder(world) is False
    when = world.user_row().paid_subscription_ended_at
    # Then everything older, and the same event again.
    for event in (completed(world), changed("created"), changed("updated"), changed("deleted")):
        deliver(world, monkeypatch, event, gone)
        assert founder(world) is False and world.row().entitlements == frozenset()
    assert world.user_row().paid_subscription_ended_at == when


def test_a_stale_active_read_never_revives_a_canceled_subscription(world, monkeypatch):
    subscribed(world, monkeypatch)
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    deliver(world, monkeypatch, changed("updated"), stripe_sub(status="active"))
    row = world.row()
    assert (row.plan, row.status) == ("free", "canceled") and founder(world) is False


def test_late_deleted_for_an_old_subscription_while_a_new_one_is_live(world, monkeypatch):
    # sub_1 ended, sub_2 started a month later, and only now does sub_1's
    # `deleted` arrive: access stays with sub_2, and the lapse still counts.
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id="sub_2", plan="pro_monthly",
                  status="active", current_period_end=datetime.now(timezone.utc) + timedelta(days=20))
    world.stripe_subs["sub_2"] = stripe_sub(sid="sub_2", created=T0 + 90 * DAY)
    world.paid |= {"sub_1", "sub_2"}
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    row = world.row()
    assert (row.stripe_subscription_id, row.plan, row.status) == ("sub_2", "pro_monthly", "active")
    assert founder(world) is False


@pytest.mark.parametrize("row_follows", ["sub_1", "sub_2"])
def test_canceling_a_duplicate_is_not_a_lapse(world, monkeypatch, row_follows):
    # Two tabs both paid. One is canceled by hand; the other never stopped.
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id=row_follows, plan="pro_monthly",
                  status="active")
    world.stripe_subs["sub_2"] = stripe_sub(sid="sub_2", price="price_bun_m", created=T0 + 60)
    world.paid |= {"sub_1", "sub_2"}
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    row = world.row()
    assert (row.stripe_subscription_id, row.status) == ("sub_2", "active") and row.entitlements
    assert founder(world) is True
    # When the survivor ends too, that is the lapse.
    deliver(world, monkeypatch, changed("deleted", "sub_2"),
            stripe_sub(sid="sub_2", status="canceled", price="price_bun_m", created=T0 + 60,
                       ended_at=T0 + 200 * DAY))
    assert founder(world) is False
    assert utc(world.user_row().paid_subscription_ended_at).timestamp() == T0 + 200 * DAY


def test_the_first_end_is_the_one_on_record(world, monkeypatch):
    subscribed(world, monkeypatch)
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    world.stripe_subs.clear()  # so only sub_2's end can be read from Stripe
    deliver(world, monkeypatch, completed(world, "sub_2"), stripe_sub(sid="sub_2", created=T0 + 90 * DAY))
    deliver(world, monkeypatch, changed("deleted", "sub_2"),
            stripe_sub(sid="sub_2", status="canceled", created=T0 + 90 * DAY, ended_at=T0 + 120 * DAY))
    assert utc(world.user_row().paid_subscription_ended_at).timestamp() == T0 + 60 * DAY


@pytest.mark.parametrize("status", ["active", "trialing", "past_due", "unpaid"])
def test_nothing_stripe_can_still_bill_is_ever_doubled(world, status):
    world.set_row(stripe_customer_id="cus_1")  # our row knows of no subscription
    world.stripe_subs["sub_7"] = stripe_sub(sid="sub_7", status=status)
    r = world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})
    assert r.status_code == 409 and world.calls == []


def test_an_unpaid_attempt_does_not_bridge_a_lapse(world, monkeypatch):
    subscribed(world, monkeypatch)
    world.stripe_subs["sub_x"] = stripe_sub(sid="sub_x", status="canceled", ended_at=T0 + 80 * DAY)
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(world) is False


def test_checkout_sees_the_end_even_when_the_webhook_is_missing(world, monkeypatch):
    # Our row never heard about sub_1 at all; Stripe says it was paid and ended.
    world.set_row(stripe_customer_id="cus_1")
    world.stripe_subs["sub_1"] = stripe_sub(status="canceled")
    world.paid.add("sub_1")
    assert founder(world) is True  # nothing has told us yet
    assert "discounts" not in buy(world)
    assert founder(world) is False  # and now it is on record


def test_the_end_is_retried_when_stripe_cannot_be_read(world, monkeypatch):
    subscribed(world, monkeypatch)
    real = stripe.Invoice.list

    def down(**kw):
        raise stripe.APIConnectionError("network down")
    monkeypatch.setattr(stripe.Invoice, "list", staticmethod(down))
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"), status=500)
    assert world.row().status == "active"  # nothing half-applied
    monkeypatch.setattr(stripe.Invoice, "list", staticmethod(real))
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(world) is False


def test_a_customer_deleted_in_stripe_still_applies(world, monkeypatch):
    subscribed(world, monkeypatch)

    def missing(**kw):
        raise stripe.InvalidRequestError("No such customer", "customer", code="resource_missing")
    monkeypatch.setattr(stripe.Subscription, "list", staticmethod(missing))
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(world) is False


# --- when the account was created ---------------------------------------------


def january(monkeypatch, settings, signed_up):  # noqa: F811
    return World(monkeypatch, settings, user_created_at=datetime(2027, 1, 10, tzinfo=timezone.utc),
                 cognito_created_at=signed_up)


@pytest.mark.parametrize("signed_up,expected", [
    (datetime(2026, 12, 14, 15, tzinfo=timezone.utc), True),
    (datetime(2027, 1, 2, tzinfo=timezone.utc), True),  # after the old, fixed close
    (CUTOFF - timedelta(microseconds=1), True),
    (CUTOFF, False),
    (datetime(2027, 1, 9, tzinfo=timezone.utc), False),
])
def test_signup_time_comes_from_the_account_and_is_kept(monkeypatch, settings, signed_up, expected):  # noqa: F811
    w = january(monkeypatch, settings, signed_up)
    assert founder(w) is expected
    assert ("discounts" in buy(w)) is expected
    assert utc(w.user_row().signed_up_at) == signed_up
    assert len(w.pool.requests) == 1  # asked once, then stored


def test_a_user_we_saw_before_the_close_needs_no_lookup(world):
    assert founder(world) is True and buy(world)["discounts"] == FOUNDER
    assert world.pool.requests == []


def test_while_unset_everyone_is_a_founder_and_nobody_is_looked_up(monkeypatch, settings):  # noqa: F811
    monkeypatch.setattr(settings, "founder_cutoff_utc", None)
    w = january(monkeypatch, settings, LATE)
    w.pool.error = THROTTLED  # not even a failing Cognito matters yet
    assert founder(w) is True and buy(w)["discounts"] == FOUNDER
    assert w.pool.requests == [] and w.user_row().signed_up_at is None


def test_while_unset_an_ended_paid_subscription_still_ends_it(world, settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "founder_cutoff_utc", None)
    subscribed(world, monkeypatch)
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(world) is False and "discounts" not in buy(world)


def test_someone_turned_down_by_the_old_cutoff_is_a_founder_with_no_migration(monkeypatch, settings):  # noqa: F811
    # Signed up January 2, looked up and answered "no" under the fixed close:
    # only the creation time was stored, never the answer.
    signed_up = datetime(2027, 1, 2, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "founder_cutoff_utc", datetime(2027, 1, 1, 6, tzinfo=timezone.utc))
    w = january(monkeypatch, settings, signed_up)
    assert founder(w) is False and utc(w.user_row().signed_up_at) == signed_up
    for cutoff in (None, CUTOFF):
        monkeypatch.setattr(settings, "founder_cutoff_utc", cutoff)
        assert founder(w) is True and buy(w)["discounts"] == FOUNDER
    assert len(w.pool.requests) == 1


def test_setting_the_cutoff_makes_an_unknown_creation_time_matter_again(monkeypatch, settings):  # noqa: F811
    w = january(monkeypatch, settings, LATE)
    w.pool.error = THROTTLED
    monkeypatch.setattr(settings, "founder_cutoff_utc", None)
    assert founder(w) is True
    monkeypatch.setattr(settings, "founder_cutoff_utc", CUTOFF)
    assert founder(w) is None  # cannot be told, so neither price
    r = w.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})
    assert r.status_code == 503 and w.calls == []


THROTTLED = ClientError({"Error": {"Code": "TooManyRequestsException"}}, "ListUsers")


def test_unreadable_signup_time_refuses_checkout_and_reads_unknown(monkeypatch, settings):  # noqa: F811
    w = january(monkeypatch, settings, datetime(2026, 12, 14, tzinfo=timezone.utc))
    w.pool.error = THROTTLED
    r = w.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})
    assert r.status_code == 503 and "try again" in r.json()["detail"] and r.headers["retry-after"] == "30"
    assert w.calls == []  # no customer, no session, nothing at Stripe
    assert founder(w) is None  # unknown, never false
    asked = len(w.pool.requests)
    assert founder(w) is None and len(w.pool.requests) == asked  # reads do not queue up on an outage
    # Checkout always asks, so a retry works the moment Cognito does.
    w.pool.error = None
    assert buy(w)["discounts"] == FOUNDER
    assert founder(w) is True


def test_an_account_not_listed_yet_does_not_silence_other_reads(monkeypatch, settings):  # noqa: F811
    w = january(monkeypatch, settings, None)
    assert w.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 503
    assert founder(w) is None
    w.pool.accounts[SUB] = LATE  # ListUsers catches up
    assert founder(w) is False


def test_a_lapse_is_known_without_the_signup_time(monkeypatch, settings):  # noqa: F811
    w = january(monkeypatch, settings, None)

    async def end():
        async with w.maker() as db:
            (await db.execute(select(User))).scalar_one().paid_subscription_ended_at = LATE
            await db.commit()
    w.run(end())
    assert founder(w) is False and "discounts" not in buy(w)


def test_founder_checkout_is_refused_when_the_coupon_is_not_configured(world, settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_founder_coupon_id", "")
    r = world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})
    assert r.status_code == 503 and world.calls == []  # never full price by accident


class Pages:
    def __init__(self, *pages):
        self.pages, self.requests = list(pages), []

    def list_users(self, **kw):
        self.requests.append(kw)
        page = self.pages[min(len(self.requests), len(self.pages)) - 1]
        return page


def entry(sub, at):
    return {"UserCreateDate": at, "Attributes": [{"Name": "sub", "Value": sub}]}


def lookup(monkeypatch, pool, sub=SUB):
    monkeypatch.setattr(cognito_accounts, "_lookup_client", lambda: pool)
    return account_created_at(sub)


def test_lookup_follows_pages_and_only_accepts_the_exact_sub(monkeypatch):
    other = "11111111-2222-4333-8444-555555555556"
    at = datetime(2026, 12, 14, 9, tzinfo=timezone(timedelta(hours=-6)))
    pool = Pages({"Users": [], "PaginationToken": "a"},
                 {"Users": [entry(other, LATE)], "PaginationToken": "b"},
                 {"Users": [entry(SUB, at)]})
    assert lookup(monkeypatch, pool) == datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
    assert [r.get("PaginationToken") for r in pool.requests] == [None, "a", "b"]
    assert all(r["Filter"] == f'sub = "{SUB}"' for r in pool.requests)
    with pytest.raises(AccountNotFound):  # someone else's row is no answer
        lookup(monkeypatch, Pages({"Users": [entry(other, LATE)]}))
    with pytest.raises(AccountNotFound):  # nor is a row with no date
        lookup(monkeypatch, Pages({"Users": [entry(SUB, None)]}))


def test_lookup_gives_up_on_a_listing_that_never_ends(monkeypatch):
    pool = Pages({"Users": [], "PaginationToken": "again"})
    with pytest.raises(AccountsUnavailable):
        lookup(monkeypatch, pool)
    assert len(pool.requests) == cognito_accounts.LOOKUP_MAX_PAGES


@pytest.mark.parametrize("bad", [
    "", None, 'x" or sub ^= "', SUB + '"', SUB + "\n", SUB[:-1], "Google_123456789012345678901",
])
def test_nothing_but_a_cognito_sub_reaches_the_filter(monkeypatch, bad):
    pool = Pages({"Users": []})
    with pytest.raises(AccountsUnavailable):
        lookup(monkeypatch, pool, bad)
    assert pool.requests == []


def test_lookup_failure_logs_the_error_type_only(monkeypatch, caplog):
    pool = FakePool({}, error=ClientError(
        {"Error": {"Code": "X", "Message": f"user {SUB} secret"}}, "ListUsers"))
    with pytest.raises(AccountsUnavailable):
        lookup(monkeypatch, pool)
    assert SUB not in caplog.text and "ClientError" in caplog.text


# --- the whole way in: a Google sign-in, through the real app -----------------


def test_google_founder_whose_first_visit_is_in_january(monkeypatch, settings):  # noqa: F811
    """Account created December 14, 2026 with Google. Its ID token carries
    at_hash, which the API refused until December 18 (9ff0127), so the first
    request that ever worked, and our `users` row, are from January 2027."""
    from test_cognito_clients import ISSUER, POOL, REGION, WEB, _public_jwk, token

    from app.main import app
    from app.services.cognito import cognito_service

    for key, value in {"cognito_user_pool_id": POOL, "cognito_region": REGION,
                       "cognito_client_id": WEB, "cognito_client_ids": ""}.items():
        monkeypatch.setattr(settings, key, value)

    async def jwks():
        return {"keys": [_public_jwk]}
    monkeypatch.setattr(cognito_service, "_fetch_jwks", jwks)

    w = World(monkeypatch, settings)  # its Stripe fakes and database
    google = "99999999-aaaa-4bbb-8ccc-dddddddddddd"
    w.pool.accounts = {google: datetime(2026, 12, 14, 18, 30, tzinfo=timezone.utc)}

    async def _db():
        async with w.maker() as session:
            yield session
    app.dependency_overrides[get_db] = _db

    def in_january(mapper, connection, target):
        target.created_at = datetime(2027, 1, 12, 20, tzinfo=timezone.utc)
    sa_event.listen(User, "before_insert", in_january)
    try:
        client = TestClient(app)
        id_token = token(sub=google, email="synthetic.google@example.com", token_use="id", aud=WEB,
                         at_hash="abc123", exp=int(time.time()) + 600, iss=ISSUER,
                         **{"cognito:username": "Google_100000000000000000001"})
        headers = {"Authorization": f"Bearer {id_token}"}
        r = client.get("/billing/entitlements", headers=headers)
        assert r.status_code == 200 and r.json()["founder"] is True
        r = client.post("/billing/create-checkout-session", json={"plan": "bundle_annual"}, headers=headers)
        assert r.status_code == 200, r.text
        assert checkout_params(w)["discounts"] == FOUNDER
        assert client.get("/billing/subscription", headers=headers).json()["founder"] is True

        async def me():
            async with w.maker() as db:
                return (await db.execute(select(User).where(User.cognito_id == google))).scalar_one()
        row = w.run(me())
        assert utc(row.created_at) > utc(row.signed_up_at)
        assert utc(row.signed_up_at) == datetime(2026, 12, 14, 18, 30, tzinfo=timezone.utc)
    finally:
        sa_event.remove(User, "before_insert", in_january)
        app.dependency_overrides.pop(get_db, None)


# --- other checkout rules -----------------------------------------------------


def test_client_trial_days_are_ignored(world):  # carried from #40
    r = world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly", "trial_days": 730})
    assert r.status_code == 200
    p = checkout_params(world)
    assert set(p["subscription_data"]) == {"metadata"} and "trial" not in repr(p)


def test_managed_payments_is_one_switch_and_off(world, settings, monkeypatch):  # noqa: F811
    from app.config import Settings

    assert Settings.model_fields["stripe_managed_payments"].default is False
    off = buy(world)
    assert "managed_payments" not in off
    monkeypatch.setattr(settings, "stripe_managed_payments", True)
    on = buy(world)
    assert on.pop("managed_payments") == {"enabled": True} and on == off


def test_a_coupon_after_a_canceled_subscription_does_not_block_checkout(world, monkeypatch):
    from app.models.coupon import Coupon

    subscribed(world, monkeypatch)
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))

    async def add():
        async with world.maker() as db:
            db.add(Coupon(code="BETA7", plan="premium", trial_days=7, current_uses=0, is_active=True))
            await db.commit()
    world.run(add())
    assert world.client.post("/billing/redeem-coupon", json={"code": "BETA7"}).status_code == 200
    # A replay for the old subscription leaves the coupon alone,
    deliver(world, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert (world.row().plan, world.row().status) == ("premium", "trialing")
    # checkout still opens, and the coupon has not bought founder pricing back.
    assert "discounts" not in buy(world)


def test_launch_check_reads_real_stripe_objects(settings, monkeypatch):  # noqa: F811
    from app import launch_check
    from app.billing_catalog import PLANS, price_id_for

    by_price = {price_id_for(p, settings): plan for p, plan in PLANS.items()}
    coupon = {"id": "FOUNDER50", "percent_off": 50.0, "duration": "forever", "valid": True,
              "redeem_by": None, "max_redemptions": None}

    def price(pid):
        plan = by_price[pid]
        return stripe.Price.construct_from({
            "id": pid, "active": True, "livemode": False, "unit_amount": plan.amount_cents, "currency": "usd",
            "recurring": {"interval": plan.interval, "interval_count": 1}}, "k")
    monkeypatch.setattr(stripe.Price, "retrieve", staticmethod(price))
    monkeypatch.setattr(stripe.Coupon, "retrieve",
                        staticmethod(lambda cid, expand: stripe.Coupon.construct_from(coupon, "k")))
    monkeypatch.setattr(stripe.PromotionCode, "list", staticmethod(
        lambda **kw: stripe.ListObject.construct_from({"object": "list", "data": []}, "k")))
    pool = Pages({"Users": [entry(SUB, LATE)]})
    monkeypatch.setattr(cognito_accounts, "_lookup_client", lambda: pool)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_dummy")
    monkeypatch.setattr(launch_check, "get_settings", lambda: settings)
    monkeypatch.setattr(settings, "beta_auto_premium", False)
    monkeypatch.setattr(settings, "paid_launch", True)
    assert [line for ok, line in launch_check.checks() if not ok] == []
    # Tax goes on top, and once something collects it every price must say so.
    said = {}
    real_price = stripe.Price.retrieve
    monkeypatch.setattr(stripe.Price, "retrieve", staticmethod(
        lambda pid: stripe.Price.construct_from({**real_price(pid).to_dict(), "tax_behavior": said.get(pid, "exclusive")}, "k")))
    with monkeypatch.context() as m:
        m.setattr(settings, "stripe_managed_payments", True)
        assert [line for ok, line in launch_check.checks() if not ok] == []
        said.update(price_ten_m="unspecified", price_ten_y="inclusive")
        assert [line.split(" (")[0] for ok, line in launch_check.checks() if not ok] == [
            "tennis_monthly: tax_behavior=unspecified", "tennis_annual: tax_behavior=inclusive"]
        m.setattr(settings, "stripe_managed_payments", False)
        assert [line for ok, line in launch_check.checks() if not ok] == []
    # Tennis alone is a valid launch, with the beta grant still on.
    pro = ("stripe_pro_monthly_price_id", "stripe_pro_annual_price_id",
           "stripe_bundle_monthly_price_id", "stripe_bundle_annual_price_id")
    with monkeypatch.context() as m:
        for name in pro:
            m.setattr(settings, name, "")
        m.setattr(settings, "beta_auto_premium", True)
        lines = list(launch_check.checks())
        assert [line for ok, line in lines if not ok] == []
        assert sum("NOT ON SALE" in line for _, line in lines) == 4
        assert (True, "On sale: tennis_monthly, tennis_annual") in lines
        # Half a pair is a forgotten price id, and nothing at all is no launch.
        m.setattr(settings, "stripe_tennis_annual_price_id", "")
        assert [line for ok, line in launch_check.checks() if not ok] == [
            "tennis_annual and tennis_monthly: both on sale or neither"]
        m.setattr(settings, "stripe_tennis_monthly_price_id", "")
        assert "On sale: nothing" in [line for ok, line in launch_check.checks() if not ok]
    monkeypatch.setattr(settings, "beta_auto_premium", True)
    assert any("BETA_AUTO_PREMIUM" in line for ok, line in launch_check.checks() if not ok)
    monkeypatch.setattr(settings, "beta_auto_premium", False)
    with monkeypatch.context() as m:
        m.setattr(settings, "founder_cutoff_utc", None)
        assert ["FOUNDER_CUTOFF_UTC is not set" in line for ok, line in launch_check.checks() if not ok] == [True]
        for at, said_as in ((datetime(2099, 1, 1, tzinfo=timezone.utc), "a live checkout opens"),
                            (datetime(2020, 1, 1, tzinfo=timezone.utc), "sign-ups closed at")):
            m.setattr(settings, "founder_cutoff_utc", at)
            assert [ok for ok, line in launch_check.checks() if said_as in line] == [True]
    coupon["redeem_by"] = 1798783200  # founders who buy later would be refused
    assert [line for ok, line in launch_check.checks() if not ok] == [
        "FOUNDER50: percent_off=50.0 duration=forever valid=True limits=redeem_by (want none)"]
    # The Cognito permission is checked too, without naming anyone.
    pool.pages = [{"Users": []}]
    lines = list(launch_check.checks())
    assert [line for ok, line in lines if not ok and "Cognito" in line] and SUB not in repr(lines)
    assert len(pool.requests) >= 3


# --- the row lock, on a real Postgres -----------------------------------------


@pytest.mark.skipif(not os.environ.get("TEST_PG_URL"), reason="TEST_PG_URL not set")
def test_a_slow_active_event_cannot_land_after_a_canceled_one(monkeypatch, settings):  # noqa: F811
    monkeypatch.setattr(stripe_service, "settings", settings)
    engine = create_async_engine(os.environ["TEST_PG_URL"], poolclass=NullPool)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    tables = [User.__table__, Subscription.__table__]
    truth = {"status": "active"}
    reading = []

    def retrieve(sid):
        status = truth["status"]  # what Stripe said when this read began
        reading.append(status)
        if status == "active":
            time.sleep(0.6)
        return stripe.Subscription.construct_from(stripe_sub(status=status), "k")
    monkeypatch.setattr(stripe_service, "retrieve_subscription", retrieve)
    monkeypatch.setattr(stripe_service, "customer_subscriptions", lambda cid: [])
    monkeypatch.setattr(stripe_service, "was_paid_for", lambda sid: True)

    async def sync():
        async with maker() as db:
            await stripe_service.sync_subscription(db, "sub_1", customer_id="cus_1")

    async def go():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all, tables=tables)
        async with maker() as db:
            user = User(cognito_id=SUB, email="a@example.com")
            db.add(user)
            await db.flush()
            db.add(Subscription(user_id=user.id, plan="pro_monthly", status="past_due",
                                stripe_customer_id="cus_1", stripe_subscription_id="sub_1"))
            await db.commit()
        slow = asyncio.create_task(sync())
        while not reading:
            await asyncio.sleep(0.01)
        truth["status"] = "canceled"
        await asyncio.gather(slow, sync())
        async with maker() as db:
            row = (await db.execute(select(Subscription))).scalar_one()
            ended = (await db.execute(select(User.paid_subscription_ended_at))).scalar_one()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all, tables=tables)
        await engine.dispose()
        return row.plan, row.status, ended

    plan, status, ended = asyncio.run(go())
    assert (plan, status) == ("free", "canceled") and ended is not None
