"""Billing when things overlap, get lost or go missing: two tabs, lost
webhooks, a coupon racing a payment, two live subscriptions, a replaced price
and a customer deleted in Stripe.

The races run on a real Postgres (TEST_PG_URL), because the locks they test
are Postgres locks. Stripe is the stateful fake in test_billing.py.
"""

import asyncio
import os
import time
import uuid

import httpx
import pytest
import stripe
from fastapi import Depends, FastAPI, Header
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from test_billing import (  # noqa: F401  (settings and world are fixtures)
    DAY, NOW, T0, World, checkout_params, live_row, post_event, settings, stripe_sub, world,
)

from app import billing_catalog as catalog
from app.config import Settings
from app.db.database import Base, get_db
from app.dependencies import get_current_user_with_db
from app.models.coupon import Coupon
from app.models.subscription import Subscription
from app.models.user import User
from app.routers import billing as billing_router
from app.services import billing_lock
from app.services.stripe_service import stripe_service

PG_URL = os.environ.get("TEST_PG_URL")
on_postgres = pytest.mark.skipif(not PG_URL, reason="TEST_PG_URL not set")
CHECKOUT = "/billing/create-checkout-session"


@pytest.fixture
def pg(monkeypatch, settings):  # noqa: F811
    w = World(monkeypatch, settings, url=PG_URL)
    yield w

    async def drop():
        async with w.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    w.run(drop())


def together(w, *requests):
    """Send requests at the same moment. Each is (path, json) or a callable."""
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="http://t") as client:
            return await asyncio.gather(*(client.post(path, **kw) for path, kw in requests))
    return w.run(go())


def tab(plan="pro_monthly"):
    return CHECKOUT, {"json": {"plan": plan}}


def buy(w, plan="pro_monthly"):
    return w.client.post(CHECKOUT, json={"plan": plan})


def event(kind, sid, **obj):
    return {"id": "evt", "type": kind, "data": {"object": {"id": sid, "customer": "cus_1", **obj}}}


# --- two tabs -----------------------------------------------------------------


@on_postgres
@pytest.mark.parametrize("returning", [False, True])
def test_two_tabs_leave_one_open_checkout_and_one_customer(pg, returning):
    if returning:
        assert buy(pg).status_code == 200
    pg.stripe.slow = 0.05
    answers = together(pg, tab(), tab("bundle_annual"), tab("tennis_monthly"))
    assert [r.status_code for r in answers] == [200, 200, 200]
    assert len(pg.stripe.open()) == 1  # the other tabs' pages can no longer be paid
    assert pg.stripe.customers == 1 and pg.row().stripe_customer_id == "cus_1"


@on_postgres
def test_one_tab_pays_while_another_checks_out(pg, monkeypatch):
    buy(pg)
    pg.stripe.slow = 0.05

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pg.app), base_url="http://t") as client:
            second = asyncio.create_task(client.post(CHECKOUT, json={"plan": "bundle_annual"}))
            await asyncio.sleep(0.02)
            pg.stripe.pay("cs_1")
            return await second
    assert pg.run(go()).status_code == 409
    assert pg.stripe.open() == [] and len(pg.stripe.subs) == 1


@pytest.mark.parametrize("when", ["before the list", "between list and expire"])
def test_a_checkout_paid_at_the_last_moment_is_a_409_and_is_on_the_row(world, monkeypatch, when):  # noqa: F811
    buy(world)
    target = "list" if when == "before the list" else "expire"
    real = getattr(stripe.checkout.Session, target)

    def pay_first(*a, **kw):
        if world.stripe.open():
            world.stripe.pay("cs_1")
        return real(*a, **kw)
    monkeypatch.setattr(stripe.checkout.Session, target, staticmethod(pay_first))
    r = buy(world, "bundle_annual")
    assert r.status_code == 409, r.text
    assert world.stripe.open() == [] and len(world.stripe.sessions) == 1
    assert (world.row().plan, world.row().status) == ("pro_monthly", "active")  # and they have what they paid for


def test_a_session_stripe_will_not_close_stops_the_checkout(world, monkeypatch):  # noqa: F811
    buy(world)

    def refuse(sid):
        raise stripe.InvalidRequestError("busy", "id")
    monkeypatch.setattr(stripe.checkout.Session, "expire", staticmethod(refuse))
    assert buy(world).status_code == 503
    assert len(world.stripe.sessions) == 1  # it could still be paid, so no second one


@on_postgres
def test_a_checkout_stuck_behind_another_gives_up_with_a_503(pg, monkeypatch):
    pg.stripe.slow = 0.4
    real = billing_lock.checkout_lock
    monkeypatch.setattr(billing_router, "checkout_lock", lambda db, uid: real(db, uid, wait=0.5))
    codes = sorted(r.status_code for r in together(pg, tab(), tab()))
    assert codes == [200, 503] and len(pg.stripe.open()) == 1


def test_a_checkout_that_ran_too_long_opens_nothing(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(billing_router, "CHECKOUT_SECONDS", -1)
    assert buy(world).status_code == 503 and world.stripe.sessions == {}


@on_postgres
def test_a_slow_stripe_does_not_take_the_whole_pool(monkeypatch, settings):  # noqa: F811
    """20 people check out and 20 webhooks land while Stripe crawls, on a pool
    the size of production's. Everyone else's requests still get a connection."""
    w = World(monkeypatch, settings, url=PG_URL)
    w.stripe.slow = 0.25
    from app.routers import webhooks

    monkeypatch.setattr(stripe_service, "verify_webhook_signature",
                        lambda payload, signature: event("customer.subscription.updated", payload.decode()))

    async def go():
        engine = create_async_engine(PG_URL, pool_size=5, max_overflow=10, pool_timeout=30)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as db:
            for i in range(20):
                user = User(cognito_id=f"u{i}", email=f"u{i}@example.com", created_at=NOW)
                db.add(user)
                await db.flush()
                db.add(Subscription(user_id=user.id, plan="free", status="active", stripe_subscription_id=f"sub_{i}"))
                w.stripe_subs[f"sub_{i}"] = stripe_sub(sid=f"sub_{i}", status="canceled", customer=f"cus_x{i}")
            await db.commit()

        async def _db():
            async with maker() as db:
                yield db

        async def me(x_user: str = Header(), db: AsyncSession = Depends(get_db)):
            return (await db.execute(select(User).where(User.cognito_id == x_user))).scalar_one()

        app = FastAPI()
        app.include_router(billing_router.router)
        app.include_router(webhooks.router)
        app.dependency_overrides.update({get_db: _db, get_current_user_with_db: me})
        busiest = 0
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            jobs = [asyncio.create_task(client.post(CHECKOUT, json={"plan": "pro_monthly"}, headers={"x-user": f"u{i}"}))
                    for i in range(20)]
            jobs += [asyncio.create_task(client.post("/webhooks/stripe", content=f"sub_{i}".encode(),
                                                     headers={"Stripe-Signature": "x"})) for i in range(20)]
            slowest = 0.0
            while not all(j.done() for j in jobs):
                await asyncio.sleep(0.1)
                started = time.monotonic()
                r = await client.get("/billing/entitlements", headers={"x-user": "u0"})
                slowest = max(slowest, time.monotonic() - started)
                busiest = max(busiest, engine.pool.checkedout())
                assert r.status_code == 200
        codes = {r.status_code for r in await asyncio.gather(*jobs)}
        await engine.dispose()
        return codes, busiest, slowest

    codes, busiest, slowest = asyncio.run(go())
    assert codes <= {200, 500, 503}  # served, or told to try again
    assert busiest <= 2 * billing_lock.STRIPE_SLOTS + 1 and slowest < 1.0


# --- webhooks that never came -------------------------------------------------


def test_a_lost_deleted_heals_at_checkout(world):  # noqa: F811
    live_row(world, sid="sub_1", plan="pro_monthly")
    world.stripe_subs["sub_1"] = stripe_sub(status="canceled")
    world.paid.add("sub_1")
    assert buy(world).status_code == 200  # not "already subscribed" for good
    assert (world.row().plan, world.row().status) == ("free", "canceled")
    assert "discounts" not in checkout_params(world)  # and the end still counts


def test_a_lost_completed_heals_at_checkout(world):  # noqa: F811
    buy(world)
    world.stripe.pay("cs_1")  # no event ever reaches us
    assert world.client.get("/billing/entitlements").json()["paid"] is False
    assert buy(world).status_code == 409
    got = world.client.get("/billing/entitlements").json()
    assert (got["products"], got["plan"], got["status"]) == (["pro"], "pro_monthly", "active")


def test_a_live_subscription_we_cannot_name_is_still_a_409(world, caplog):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")
    world.stripe_subs["sub_1"] = stripe_sub(price="price_unknown")
    assert buy(world).status_code == 409 and "ALERT" in caplog.text


# --- a replaced price ---------------------------------------------------------


def test_a_retired_price_keeps_its_subscribers_and_is_never_sold(world, settings, monkeypatch):  # noqa: F811
    live_row(world, sid="sub_1", plan="pro_monthly")
    monkeypatch.setattr(settings, "stripe_retired_price_ids", "pro_monthly:price_old, pro_monthly:price_older")
    for old in ("price_old", "price_older"):
        renewal = {"id": "evt", "type": "invoice.paid",
                   "data": {"object": {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"}}}
        assert post_event(world, monkeypatch, renewal, stripe_sub(price=old)).status_code == 200
        assert world.client.get("/billing/entitlements").json()["products"] == ["pro"]
    world.stripe_subs.clear()
    world.set_row(plan="free", status="canceled", stripe_subscription_id=None)
    buy(world)
    assert checkout_params(world)["line_items"][0]["price"] == "price_pro_m"
    # Unlisted, it is still the 500 that makes Stripe retry.
    monkeypatch.setattr(settings, "stripe_retired_price_ids", "")
    assert post_event(world, monkeypatch, renewal, stripe_sub(price="price_old")).status_code == 500


@pytest.mark.parametrize("bad", ["price_old", "pro_weekly:price_old", "pro_monthly:",
                                 "pro_monthly:price_a,pro_annual:price_a"])
def test_a_mistyped_retired_price_stops_startup(bad):
    with pytest.raises(ValueError):
        Settings(stripe_retired_price_ids=bad)


def test_a_price_cannot_be_on_sale_as_one_plan_and_retired_as_another():
    with pytest.raises(ValueError):
        Settings(stripe_pro_annual_price_id="price_a", stripe_retired_price_ids="pro_monthly:price_a")
    ok = Settings(stripe_pro_monthly_price_id="price_b", stripe_retired_price_ids=" pro_monthly : price_a ,")
    assert catalog.plan_for_price("price_a", ok) == catalog.plan_for_price("price_b", ok) == "pro_monthly"


# --- a coupon and a payment at the same moment --------------------------------


@on_postgres
@pytest.mark.parametrize("coupon_first", [True, False])
def test_a_coupon_racing_a_payment_never_touches_the_paid_plan(pg, monkeypatch, coupon_first):
    buy(pg)
    pg.stripe.pay("cs_1")

    async def add():
        async with pg.maker() as db:
            db.add(Coupon(code="BETA7", plan="premium", trial_days=7, current_uses=0, is_active=True))
            await db.commit()
    pg.run(add())
    done = stripe.Event.construct_from({"id": "evt", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_1", "mode": "subscription", "subscription": "sub_cs_1", "customer": "cus_1"}}}, "k")
    monkeypatch.setattr(stripe_service, "verify_webhook_signature", lambda payload, signature: done)
    pg.stripe.slow = 0.3  # the webhook holds the row while Stripe answers

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pg.app), base_url="http://t") as client:
            def webhook():
                return client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "x"})

            def coupon():
                return client.post("/billing/redeem-coupon", json={"code": "BETA7"})
            if coupon_first:
                return [await coupon(), await webhook()]
            hook = asyncio.create_task(webhook())
            await asyncio.sleep(0.1)
            return [await coupon(), await hook]
    coupon, hook = pg.run(go())
    assert hook.status_code == 200 and coupon.status_code == (200 if coupon_first else 409)
    row = pg.row()
    assert (row.plan, row.status, row.stripe_subscription_id, row.trial_ends_at) == (
        "pro_monthly", "active", "sub_cs_1", None)


@on_postgres
def test_a_coupon_does_not_wait_forever_for_the_row(pg):
    async def go():
        async with pg.maker() as db:
            db.add(Coupon(code="BETA7", plan="premium", trial_days=7, current_uses=0, is_active=True))
            await db.commit()
        async with pg.maker() as holder:
            await holder.execute(select(Subscription).with_for_update())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pg.app), base_url="http://t") as client:
                r = await client.post("/billing/redeem-coupon", json={"code": "BETA7"}, timeout=20)
            await holder.rollback()
        async with pg.maker() as db:
            uses = (await db.execute(select(func.sum(Coupon.current_uses)))).scalar_one()
        return r, uses
    r, uses = pg.run(go())
    assert r.status_code == 503 and "try again" in r.json()["detail"] and uses == 0


# --- two live subscriptions ---------------------------------------------------


@pytest.mark.parametrize("failing", ["past_due", "unpaid"])
@pytest.mark.parametrize("row_follows", ["sub_1", "sub_2"])
@pytest.mark.parametrize("told_about", ["sub_1", "sub_2"])
def test_a_failing_duplicate_never_drops_a_paying_customer(
        world, monkeypatch, failing, row_follows, told_about):  # noqa: F811
    live_row(world, sid=row_follows, plan="pro_monthly")
    good, bad = stripe_sub(sid="sub_1", price="price_bun_m"), stripe_sub(sid="sub_2", status=failing, created=T0 + 60)
    world.stripe_subs.update(sub_1=good, sub_2=bad)
    current = good if told_about == "sub_1" else bad
    assert post_event(world, monkeypatch, event("customer.subscription.updated", told_about), current).status_code == 200
    row = world.row()
    assert (row.stripe_subscription_id, row.status) == ("sub_1", "active")
    assert row.entitlements == {"pro", "tennis"}


def test_two_good_subscriptions_open_the_wider_one_whichever_event_is_last(world, monkeypatch, caplog):  # noqa: F811
    live_row(world, sid="sub_1", plan="pro_monthly")
    world.stripe_subs.update(sub_1=stripe_sub(), sub_2=stripe_sub(sid="sub_2", price="price_bun_y"))
    for sid in ("sub_2", "sub_1", "sub_2"):
        post_event(world, monkeypatch, event("customer.subscription.updated", sid), world.stripe_subs[sid])
        assert world.row().stripe_subscription_id == "sub_2" and world.row().entitlements == {"pro", "tennis"}
    assert "ALERT 2 live Stripe subscriptions" in caplog.text


# --- Stripe has lost something, or is down ------------------------------------


@pytest.mark.parametrize("listed", [True, False])
def test_a_customer_deleted_in_stripe_can_buy_again_but_not_as_a_founder(world, monkeypatch, listed):  # noqa: F811
    buy(world)
    sid = world.stripe.pay("cs_1")
    post_event(world, monkeypatch, event("customer.subscription.updated", sid), world.stripe_subs[sid])
    # Deleting the customer ended the subscription, and no event reached us.
    world.stripe_subs[sid] = {**world.stripe_subs[sid], "status": "canceled", "ended_at": T0 + DAY}
    world.stripe.deleted.add("cus_1")
    if not listed:
        del world.stripe_subs[sid]  # Stripe has no trace of it at all
    r = buy(world)
    assert r.status_code == 200, r.text
    assert world.row().stripe_customer_id == "cus_2" and checkout_params(world)["customer"] == "cus_2"
    assert "discounts" not in checkout_params(world)
    assert world.client.get("/billing/entitlements").json()["founder"] is False


def test_a_deleted_customer_who_never_paid_is_still_a_founder(world):  # noqa: F811
    buy(world)
    world.stripe.deleted.add("cus_1")
    assert buy(world).status_code == 200
    assert checkout_params(world)["customer"] == "cus_2"
    assert checkout_params(world)["discounts"] == [{"coupon": "FOUNDER50"}]


def test_portal_for_a_deleted_customer_is_a_400(world):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")
    world.stripe.deleted.add("cus_1")
    r = world.client.post("/billing/create-portal-session")
    assert r.status_code == 400 and "subscribe first" in r.json()["detail"]


@pytest.mark.parametrize("error", [
    stripe.APIConnectionError("sk_test_secret in the message"),
    stripe.RateLimitError("slow down"),
    stripe.InvalidRequestError("No such coupon: 'FOUNDER50'", "discounts", code="resource_missing"),
])
@pytest.mark.parametrize("target,name", [
    (stripe.Customer, "retrieve"), (stripe.Customer, "create"), (stripe.Subscription, "list"),
    (stripe.checkout.Session, "list"), (stripe.checkout.Session, "create"),
    (stripe.billing_portal.Session, "create"),
])
def test_stripe_errors_are_a_503_with_a_sentence(world, monkeypatch, caplog, target, name, error):  # noqa: F811
    portal = target is stripe.billing_portal.Session
    missing_is_an_answer = isinstance(error, stripe.InvalidRequestError) and (
        portal or (target, name) in {
            (stripe.Customer, "retrieve"), (stripe.Subscription, "list"), (stripe.checkout.Session, "list")})
    if missing_is_an_answer:
        pytest.skip("there it means the customer is gone, tested above")
    if name != "create" or portal or target is stripe.checkout.Session:
        world.set_row(stripe_customer_id="cus_1")

    def down(*a, **kw):
        raise error
    monkeypatch.setattr(target, name, staticmethod(down))
    r = world.client.post("/billing/create-portal-session") if portal else buy(world)
    assert r.status_code == 503, r.text
    assert r.json()["detail"].endswith("Please try again in a minute.") and r.headers["retry-after"] == "30"
    assert "sk_test_secret" not in r.text + caplog.text and world.stripe.sessions == {}


def test_the_same_customer_request_twice_makes_one_customer(world):  # noqa: F811
    async def go():
        first = await stripe_service.create_customer("a@example.com", "u1")
        again = await stripe_service.create_customer("a@example.com", "u1")
        instead = await stripe_service.create_customer("a@example.com", "u1", replaces=first)
        other = await stripe_service.create_customer("a@example.com", "u2")
        return first, again, instead, other
    assert world.run(go()) == ("cus_1", "cus_1", "cus_2", "cus_3")


def test_our_stripe_client_does_not_wait_80_seconds():
    assert stripe.default_http_client._timeout == 10 and stripe.max_network_retries == 1


def test_lock_keys_fit_postgres_and_differ_by_user():
    keys = {billing_lock._key(uuid.uuid4()) for _ in range(200)}
    assert len(keys) == 200 and all(-(2**63) <= k < 2**63 for k in keys)
