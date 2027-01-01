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
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import stripe
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import delete, func, select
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
from app.services import account_deletion, billing_lock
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


@on_postgres
def test_a_coupon_row_held_by_someone_else_is_a_503_too(pg):
    async def go():
        async with pg.maker() as db:
            db.add(Coupon(code="BETA7", plan="premium", trial_days=7, current_uses=0, is_active=True))
            await db.commit()
        async with pg.maker() as holder:
            await holder.execute(select(Coupon).with_for_update())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pg.app), base_url="http://t") as client:
                r = await client.post("/billing/redeem-coupon", json={"code": "BETA7"}, timeout=20)
            await holder.rollback()
        return r
    r = pg.run(go())
    assert r.status_code == 503 and "try again" in r.json()["detail"]
    assert pg.row().plan == "premium" and pg.row().status == "active"  # nothing half-applied


# --- deleting the account while a checkout is open ----------------------------


@on_postgres
@pytest.mark.parametrize("order", ["checkout first", "delete first", "together"])
def test_deleting_the_account_during_a_first_checkout_leaves_nothing_to_pay(pg, monkeypatch, order):
    async def nothing(*a, **kw):
        pass
    monkeypatch.setattr(account_deletion, "delete_revenuecat_subscriber", nothing)
    monkeypatch.setattr(account_deletion, "delete_cognito_user", nothing)
    pg.stripe.slow = 0.05

    async def go():
        async def checkout():
            async with pg.maker() as db:
                user = (await db.execute(select(User))).scalar_one()  # the request got past sign-in
                await asyncio.sleep(0.3 if order == "delete first" else 0)
                try:
                    return (await billing_router.create_checkout_session(
                        billing_router.CheckoutSessionRequest(plan="pro_monthly"), user, db))["url"]
                except HTTPException as e:
                    return e.status_code

        async def delete():
            await asyncio.sleep(0.15 if order == "checkout first" else 0)
            async with pg.maker() as db:
                return await account_deletion.delete_account(db, {"sub": pg.sub})
        opened, _ = await asyncio.gather(checkout(), delete())
        async with pg.maker() as db:
            users = (await db.execute(select(func.count()).select_from(User))).scalar_one()
            rows = (await db.execute(select(func.count()).select_from(Subscription))).scalar_one()
        return opened, users, rows
    opened, users, rows = pg.run(go())
    assert (users, rows) == (0, 0) and pg.stripe.open() == []
    if order == "delete first":
        assert opened == 401 and pg.stripe.sessions == {}
    if order == "checkout first":
        assert str(opened).startswith("https://")  # it did open, and the deletion closed it


def test_no_page_opens_when_the_row_is_gone_by_the_time_we_save_the_customer(world, monkeypatch):  # noqa: F811
    real = stripe_service.create_customer

    async def then_the_account_goes(**kw):
        async with world.maker() as db:
            await db.execute(delete(Subscription))
            await db.commit()
        return await real(**kw)
    monkeypatch.setattr(stripe_service, "create_customer", then_the_account_goes)
    assert buy(world).status_code == 401 and world.stripe.sessions == {}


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


def test_between_equals_the_row_keeps_the_subscription_it_follows(world, monkeypatch):  # noqa: F811
    live_row(world, sid="sub_1", plan="pro_monthly")
    world.stripe_subs.update(sub_1=stripe_sub(), sub_2=stripe_sub(sid="sub_2", created=T0 + DAY))
    assert post_event(world, monkeypatch, event("customer.subscription.updated", "sub_2"),
                      world.stripe_subs["sub_2"]).status_code == 200
    assert world.row().stripe_subscription_id == "sub_1"


def test_a_price_we_know_wins_over_one_we_do_not(world, monkeypatch):  # noqa: F811
    live_row(world, sid="sub_1", plan="pro_monthly")
    world.stripe_subs.update(sub_1=stripe_sub(), sub_2=stripe_sub(sid="sub_2", price="price_unknown", created=T0 + DAY))
    world.set_row(stripe_subscription_id="sub_2")  # even if the row follows the unknown one
    assert post_event(world, monkeypatch, event("customer.subscription.updated", "sub_2"),
                      world.stripe_subs["sub_2"]).status_code == 200
    assert (world.row().stripe_subscription_id, world.row().plan) == ("sub_1", "pro_monthly")


def test_pro_and_tennis_bought_separately_open_both(world, monkeypatch, caplog):  # noqa: F811
    soon, later = (int(datetime.now(timezone.utc).timestamp()) + d * DAY for d in (10, 300))
    live_row(world, sid="sub_1", plan="pro_annual")
    subs = {"sub_1": stripe_sub(price="price_pro_y", end=later),
            "sub_2": stripe_sub(sid="sub_2", price="price_ten_m", end=soon, created=T0 + DAY)}
    world.stripe_subs.update(subs)

    def products():
        return world.client.get("/billing/entitlements").json()["products"]
    # Any event for either one, in any order, renewals included.
    for sid in ("sub_2", "sub_1", "sub_1", "sub_2"):
        assert post_event(world, monkeypatch, event("customer.subscription.updated", sid), subs[sid]).status_code == 200
        assert products() == ["pro", "tennis"]
    assert int(world.row().current_period_end.replace(tzinfo=timezone.utc).timestamp()) == soon
    assert "ALERT 2 live Stripe subscriptions" in caplog.text
    # A failing card on one: it stays open while Stripe retries, then closes,
    # and only that one.
    def failing(days_ago, status="past_due"):
        world.stripe.invoices.clear()
        world.stripe.bill("sub_2", int(datetime.now(timezone.utc).timestamp()) - days_ago * DAY, status="open")
        post_event(world, monkeypatch, event("customer.subscription.updated", "sub_2"),
                   {**subs["sub_2"], "status": status})
        return products()
    assert failing(1) == ["pro", "tennis"]
    until = world.row().current_period_end.replace(tzinfo=timezone.utc) + timedelta(hours=72)
    assert abs(until - datetime.now(timezone.utc) - timedelta(days=20)) < timedelta(minutes=1)
    assert failing(22) == ["pro"] and world.row().plan == "pro_annual"
    # The same when it is only seen in the customer's list, on the other's event.
    world.set_row(plan="bundle_annual")
    post_event(world, monkeypatch, event("customer.subscription.updated", "sub_1"), subs["sub_1"])
    assert products() == ["pro"]
    assert failing(1) == ["pro", "tennis"] and failing(1, "unpaid") == ["pro"]
    with monkeypatch.context() as m:
        m.setattr(stripe_service.settings, "past_due_grants_access", False)
        assert failing(1) == ["pro"]
    post_event(world, monkeypatch, event("customer.subscription.updated", "sub_2"), subs["sub_2"])
    assert products() == ["pro", "tennis"]
    # And when one ends, the other stays, and it is not a lapse.
    world.paid |= {"sub_1", "sub_2"}
    post_event(world, monkeypatch, event("customer.subscription.deleted", "sub_1"),
               {**subs["sub_1"], "status": "canceled", "ended_at": T0 + 9 * DAY})
    assert products() == ["tennis"] and world.row().stripe_subscription_id == "sub_2"
    assert world.client.get("/billing/entitlements").json()["founder"] is True


def by_hand(world, sid="sub_9", customer="cus_9", **kw):  # noqa: F811
    """A subscription made in the Dashboard, with our user id in its metadata."""
    uid = str(world.user.id)
    world.paid.add(sid)
    world.stripe_subs[sid] = stripe_sub(sid=sid, customer=customer, user_id=uid, **kw)
    return {"id": "evt", "type": "customer.subscription.updated",
            "data": {"object": {"id": sid, "customer": customer, "metadata": {"user_id": uid}}}}


def ends(world, sid, at):  # noqa: F811
    world.stripe_subs[sid] = {**world.stripe_subs[sid], "status": "canceled", "ended_at": at}
    return world.stripe_subs[sid]


@pytest.mark.parametrize("renewals", [0, 2])
def test_tennis_on_another_customer_keeps_founder_pricing_when_pro_ends(
        world, monkeypatch, caplog, renewals):  # noqa: F811
    """Pro on cus_1, and Tennis added by hand on cus_9. Pro ends: they are
    still paying, so it is no lapse, and Tennis stays open."""
    live_row(world, sid="sub_1", plan="pro_monthly")
    world.stripe_subs["sub_1"] = stripe_sub()
    world.paid.add("sub_1")
    tennis = by_hand(world, price="price_ten_m", created=T0 + DAY)
    pro = event("customer.subscription.updated", "sub_1")
    assert post_event(world, monkeypatch, tennis, world.stripe_subs["sub_9"]).status_code == 200
    assert "ALERT live subscription sub_9 is on Stripe customer cus_9" in caplog.text
    for _ in range(renewals):
        for e, sid in ((pro, "sub_1"), (tennis, "sub_9")):
            assert post_event(world, monkeypatch, e, world.stripe_subs[sid]).status_code == 200
    assert world.row().entitlements == {"pro", "tennis"} and world.row().stripe_customer_id == "cus_1"

    assert post_event(world, monkeypatch, pro, ends(world, "sub_1", T0 + 9 * DAY)).status_code == 200
    got = world.client.get("/billing/entitlements").json()
    assert (got["products"], got["founder"]) == (["tennis"], True)
    assert buy(world).status_code == 409
    # Once Tennis ends as well, they have stopped paying altogether.
    assert post_event(world, monkeypatch, tennis, ends(world, "sub_9", T0 + 40 * DAY)).status_code == 200
    got = world.client.get("/billing/entitlements").json()
    assert (got["products"], got["founder"]) == ([], False)


def test_nothing_final_is_written_while_one_is_live_on_another_customer(world, monkeypatch):  # noqa: F811
    # Even with a gap between the two: a person looks at it first.
    live_row(world, sid="sub_9", plan="tennis_monthly")
    by_hand(world, price="price_ten_m", created=T0 + 20 * DAY)
    world.stripe_subs["sub_1"] = stripe_sub()
    world.paid.add("sub_1")
    late = event("customer.subscription.deleted", "sub_1")
    assert post_event(world, monkeypatch, late, ends(world, "sub_1", T0 + 9 * DAY)).status_code == 200
    got = world.client.get("/billing/entitlements").json()
    assert (got["products"], got["founder"]) == (["tennis"], True)


def test_when_the_other_subscription_cannot_be_found_nothing_final_is_written(world, monkeypatch, caplog):  # noqa: F811
    """The row says bundle but follows a Pro subscription, so there was a
    second one, and Stripe does not show it on this customer."""
    live_row(world, sid="sub_1", plan="bundle_monthly")
    world.stripe_subs["sub_1"] = stripe_sub()
    world.paid.add("sub_1")
    pro = event("customer.subscription.deleted", "sub_1")
    for _ in range(2):  # and the same when Stripe sends it again: a 200, no loop
        assert post_event(world, monkeypatch, pro, ends(world, "sub_1", T0 + 9 * DAY)).status_code == 200
        got = world.client.get("/billing/entitlements").json()
        assert (got["products"], got["status"], got["founder"]) == ([], "canceled", True)
    assert "they were paying for something else as well" in caplog.text
    # Checkout reads the same history and does not write it off either.
    assert buy(world).status_code == 200
    assert checkout_params(world)["discounts"] == [{"coupon": "FOUNDER50"}]


def test_a_followed_subscription_stripe_does_not_know_is_no_lapse_and_no_loop(world, monkeypatch, caplog):  # noqa: F811
    live_row(world, sid="sub_9", plan="tennis_monthly")  # followed, but Stripe has no trace of it
    world.stripe_subs["sub_1"] = stripe_sub()
    world.paid.add("sub_1")
    e = event("customer.subscription.deleted", "sub_1")
    assert post_event(world, monkeypatch, e, ends(world, "sub_1", T0 + DAY)).status_code == 200
    assert world.client.get("/billing/entitlements").json()["founder"] is True
    assert world.row().stripe_subscription_id == "sub_9" and "ALERT Stripe has no sub_9" in caplog.text


@pytest.mark.parametrize("order", [("sub_1", "sub_2"), ("sub_2", "sub_1")])
def test_two_that_end_together_are_both_found_and_it_is_a_lapse(world, monkeypatch, order):  # noqa: F811
    # Pro and Tennis on one customer, both canceled before either event lands.
    live_row(world, sid="sub_1", plan="bundle_monthly")
    world.stripe_subs.update(sub_1=stripe_sub(), sub_2=stripe_sub(sid="sub_2", price="price_ten_m"))
    world.paid |= {"sub_1", "sub_2"}
    for sid in ("sub_1", "sub_2"):
        ends(world, sid, T0 + 9 * DAY)
    for sid in order:
        e = event("customer.subscription.deleted", sid)
        assert post_event(world, monkeypatch, e, world.stripe_subs[sid]).status_code == 200
    got = world.client.get("/billing/entitlements").json()
    assert (got["products"], got["plan"], got["founder"]) == ([], "free", False)


def test_one_that_ended_long_before_is_not_the_missing_one(world, monkeypatch):  # noqa: F811
    live_row(world, sid="sub_1", plan="bundle_monthly")
    world.stripe_subs.update(
        sub_0=stripe_sub(sid="sub_0", status="canceled", price="price_ten_m", created=T0 - 90 * DAY, ended_at=T0 - DAY),
        sub_1=stripe_sub())
    world.paid.add("sub_1")
    e = event("customer.subscription.deleted", "sub_1")
    assert post_event(world, monkeypatch, e, ends(world, "sub_1", T0 + 9 * DAY)).status_code == 200
    assert world.client.get("/billing/entitlements").json()["founder"] is True


def test_a_real_bundle_that_ends_is_still_a_lapse(world, monkeypatch):  # noqa: F811
    live_row(world, sid="sub_1", plan="bundle_monthly")
    world.stripe_subs["sub_1"] = stripe_sub(price="price_bun_m")
    world.paid.add("sub_1")
    # Downgraded in the portal first, which is one subscription all along.
    changed = event("customer.subscription.updated", "sub_1")
    assert post_event(world, monkeypatch, changed, stripe_sub()).status_code == 200
    assert world.row().plan == "pro_monthly" and world.row().entitlements == {"pro"}
    assert post_event(world, monkeypatch, changed, ends(world, "sub_1", T0 + 9 * DAY)).status_code == 200
    assert (world.row().plan, world.client.get("/billing/entitlements").json()["founder"]) == ("free", False)


@pytest.mark.parametrize("how", ["renewal", "upgrade", "cancel at the end"])
def test_what_an_ordinary_event_asks_of_stripe(world, monkeypatch, how):  # noqa: F811
    """A new payer, a renewal and an upgrade need one read, of the
    subscription itself. Stripe's listings may be down."""
    asked = []
    for target, name in ((stripe.Subscription, "retrieve"), (stripe.Subscription, "list"), (stripe.Invoice, "list")):
        def spy(*a, _real=getattr(target, name), _name=f"{target.__name__}.{name}", **kw):
            asked.append(_name)
            return _real(*a, **kw)
        monkeypatch.setattr(target, name, staticmethod(spy))
    buy(world)
    sid = world.stripe.pay("cs_1")
    asked.clear()
    done = {"id": "evt", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_1", "mode": "subscription", "subscription": sid, "customer": "cus_1",
        "client_reference_id": str(world.user.id)}}}
    assert post_event(world, monkeypatch, done, world.stripe_subs[sid]).status_code == 200
    assert world.row().entitlements == {"pro"} and asked == ["Subscription.retrieve"]
    asked.clear()
    e = event("customer.subscription.updated", sid)
    if how == "cancel at the end":  # only an end looks further: is it a lapse?
        assert post_event(world, monkeypatch, e, ends(world, sid, T0 + DAY)).status_code == 200
        assert world.row().entitlements == frozenset()
        assert asked == ["Subscription.retrieve", "Subscription.list", "Invoice.list"]
        return
    price = "price_bun_m" if how == "upgrade" else "price_pro_m"
    now = {**world.stripe_subs[sid], "items": {"data": [{"price": {"id": price}}]}}
    assert post_event(world, monkeypatch, e, now).status_code == 200
    assert world.row().plan == ("bundle_monthly" if how == "upgrade" else "pro_monthly")
    assert asked == ["Subscription.retrieve"]


def _someone_else(world, customer):  # noqa: F811
    async def add():
        async with world.maker() as db:
            other = User(cognito_id="other", email="other@example.com", role="subscriber", created_at=NOW)
            db.add(other)
            await db.flush()
            db.add(Subscription(user_id=other.id, plan="free", status="active", stripe_customer_id=customer))
            await db.commit()
            return other.id
    return world.run(add())


def _rows(world):  # noqa: F811
    async def go():
        async with world.maker() as db:
            return {r.user_id: r for r in (await db.execute(select(Subscription))).scalars()}
    return world.run(go())


def test_a_mistyped_user_id_does_not_cross_accounts(world, monkeypatch, caplog):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")
    other = _someone_else(world, "cus_9")
    # Tennis for the other user, on their customer, but naming this one.
    e = by_hand(world, price="price_ten_m")
    assert post_event(world, monkeypatch, e, world.stripe_subs["sub_9"]).status_code == 200
    mine, theirs = _rows(world)[world.user.id], _rows(world)[other]
    assert mine.plan == "premium" and mine.stripe_customer_id == "cus_1" and mine.stripe_subscription_id is None
    assert theirs.entitlements == {"tennis"}  # the customer decides, not the typed id

    # Even a row that already points at it never takes over their customer.
    async def point():
        async with world.maker() as db:
            rows = {r.user_id: r for r in (await db.execute(select(Subscription))).scalars()}
            rows[other].stripe_subscription_id = None
            rows[world.user.id].stripe_subscription_id = "sub_9"
            rows[world.user.id].status = "expired"
            await db.commit()
    world.run(point())
    assert post_event(world, monkeypatch, e, world.stripe_subs["sub_9"]).status_code == 200
    mine = _rows(world)[world.user.id]
    assert mine.stripe_customer_id == "cus_1" and mine.entitlements == frozenset()
    assert "That customer is another user's: ignored." in caplog.text


def test_someone_elses_ended_subscription_does_not_end_my_founder_pricing(world, monkeypatch):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")
    world.stripe_subs["sub_0"] = stripe_sub(sid="sub_0", status="canceled")  # my own, never paid
    e = by_hand(world, price="price_ten_m")  # on a customer no row holds, naming this user by mistake
    assert post_event(world, monkeypatch, e, ends(world, "sub_9", T0 + DAY)).status_code == 200
    assert world.client.get("/billing/entitlements").json()["founder"] is True


# --- Stripe has lost something, or is down ------------------------------------


def test_a_customer_deleted_in_stripe_can_buy_again_but_not_as_a_founder(world, monkeypatch):  # noqa: F811
    buy(world)
    sid = world.stripe.pay("cs_1")
    post_event(world, monkeypatch, event("customer.subscription.updated", sid), world.stripe_subs[sid])
    # Deleting the customer ended the subscription, and no event reached us.
    world.stripe_subs[sid] = {**world.stripe_subs[sid], "status": "canceled", "ended_at": T0 + DAY}
    world.stripe.deleted.add("cus_1")
    r = buy(world)
    assert r.status_code == 200, r.text
    assert world.row().stripe_customer_id == "cus_2" and checkout_params(world)["customer"] == "cus_2"
    assert "discounts" not in checkout_params(world)
    assert world.client.get("/billing/entitlements").json()["founder"] is False
    # And again, and again: always the new customer, always one page to pay.
    for plan in ("pro_annual", "tennis_monthly", "bundle_monthly", "bundle_annual", "pro_monthly"):
        assert buy(world, plan).status_code == 200
        assert checkout_params(world)["customer"] == world.row().stripe_customer_id == "cus_2"
        assert len(world.stripe.open()) == 1
    assert world.stripe.customers == 2


def snapshot(w):
    row, user = w.row(), w.user_row()
    return (row.plan, row.status, row.stripe_customer_id, row.stripe_subscription_id, row.current_period_end,
            user.paid_subscription_ended_at)


@pytest.mark.parametrize("gone", ["customer", "subscription"])
def test_an_id_stripe_does_not_know_proves_nothing(world, monkeypatch, caplog, gone):  # noqa: F811
    """A valid key for the wrong mode or account answers "no such ..." for
    every id we hold. That must not end anyone's founder pricing, free their
    row, or sell them a second subscription."""
    buy(world)
    sid = world.stripe.pay("cs_1")
    paid = event("customer.subscription.updated", sid)
    post_event(world, monkeypatch, paid, world.stripe_subs[sid])
    before, kept = snapshot(world), dict(world.stripe_subs)
    if gone == "customer":
        world.stripe.unknown.add("cus_1")
    else:
        world.stripe_subs.clear()
    r = buy(world)
    assert r.status_code == 503 and r.json()["detail"].endswith("try again in a minute.")
    assert "ALERT Stripe has no" in caplog.text
    assert snapshot(world) == before and len(world.stripe.sessions) == 1 and world.stripe.customers == 1
    assert world.client.get("/billing/entitlements").json()["founder"] is True
    # With the right key back, real events apply as if nothing had happened.
    world.stripe.unknown.clear()
    world.stripe_subs.update(kept)
    switched = {**kept[sid], "items": {"data": [{"price": {"id": "price_bun_y"}}]}}
    assert post_event(world, monkeypatch, paid, switched).status_code == 200
    assert (world.row().plan, world.row().status) == ("bundle_annual", "active")
    assert buy(world).status_code == 409


def test_an_unknown_customer_without_a_subscription_is_not_replaced(world):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")  # opened a checkout once, never paid
    world.stripe.unknown.add("cus_1")
    before = snapshot(world)
    assert buy(world).status_code == 503
    assert snapshot(world) == before and world.stripe.customers == 0 and world.stripe.sessions == {}


def test_the_row_takes_its_customer_from_a_live_subscription(world, monkeypatch):  # noqa: F811
    # Found by the user id alone: the row does not know this customer yet.
    e = {"id": "evt", "type": "customer.subscription.created", "data": {"object": {
        "id": "sub_1", "customer": "cus_9", "metadata": {"user_id": str(world.user.id)}}}}
    assert post_event(world, monkeypatch, e, stripe_sub(customer="cus_9")).status_code == 200
    assert world.row().stripe_customer_id == "cus_9" and world.row().entitlements == {"pro"}


def test_combined_plan():
    both = catalog.combined_plan
    assert both("pro_annual", ["tennis_monthly"]) == "bundle_annual"
    assert both("tennis_monthly", ["pro_annual"]) == "bundle_monthly"
    assert both("pro_monthly", ["pro_annual", None]) == "pro_monthly"
    assert both("bundle_annual", ["pro_monthly"]) == "bundle_annual"
    assert both("pro_weekly", ["tennis_annual"]) == "bundle_monthly"  # a legacy plan has no interval


def test_an_unknown_id_of_a_subscription_long_over_does_not_block(world):  # noqa: F811
    # The row already says it ended, so there is nothing left to conclude.
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id="sub_old", plan="free", status="canceled")
    assert buy(world).status_code == 200


def test_an_event_from_the_other_mode_is_not_applied(world, monkeypatch, caplog):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")
    e = {**event("customer.subscription.updated", "sub_1"), "livemode": True}  # our key is sk_test_
    assert post_event(world, monkeypatch, e, stripe_sub()).status_code == 500
    assert world.row().plan == "premium" and "mode mix-up" in caplog.text
    assert post_event(world, monkeypatch, {**e, "livemode": False}, stripe_sub()).status_code == 200


@pytest.mark.parametrize("key,live", [("sk_live_x", True), ("rk_live_x", True), ("sk_test_x", False), ("", False),
                                      (" sk_live_x", False), ("SK_LIVE_x", False), ("sk_org_live_x", False)])
def test_paid_launch_in_production_needs_a_live_key(key, live):
    def load():
        return Settings(paid_launch=True, app_env="production", stripe_secret_key=key,
                        stripe_founder_coupon_id="FOUNDER50", beta_auto_premium=False)
    if live:
        assert load().stripe_live_key is True
    else:
        with pytest.raises(ValueError, match="live Stripe key"):
            load()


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


def test_portal_for_a_customer_stripe_does_not_know_is_a_503(world, caplog):  # noqa: F811
    world.set_row(stripe_customer_id="cus_1")
    world.stripe.unknown.add("cus_1")
    r = world.client.post("/billing/create-portal-session")
    assert r.status_code == 503 and "couldn't open your billing page" in r.json()["detail"]
    assert "ALERT Stripe has no customer cus_1" in caplog.text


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
