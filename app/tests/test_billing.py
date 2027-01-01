"""Paid launch billing (2026-11-13): the catalog, access windows, checkout,
portal, entitlements and webhooks.

Everything runs against an in-memory SQLite database and stubbed Stripe calls:
nothing here reaches Stripe, Cognito or a real database. The contract pinned
here is the one the frontend's /billing page and claims routes will call.
"""

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import billing_catalog as catalog
from app.config import get_settings
from app.db.database import Base, get_db
from app.dependencies import get_current_user, get_current_user_with_db
from app.models.coupon import Coupon, CouponRedemption  # noqa: F401  (tables)
from app.models.subscription import Subscription
from app.models.user import User
from app.routers import billing as billing_router
from app.routers import webhooks as webhooks_router
from app.services import cognito_accounts, founder as founder_module
from app.services.stripe_fields import period_end
from app.services.stripe_service import STATUS_MAP, stripe_service

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
PRICES = {
    "stripe_pro_monthly_price_id": "price_pro_m",
    "stripe_pro_annual_price_id": "price_pro_y",
    "stripe_tennis_monthly_price_id": "price_ten_m",
    "stripe_tennis_annual_price_id": "price_ten_y",
    "stripe_bundle_monthly_price_id": "price_bun_m",
    "stripe_bundle_annual_price_id": "price_bun_y",
}


@pytest.fixture
def settings(monkeypatch):
    s = get_settings()
    for k, v in PRICES.items():
        monkeypatch.setattr(s, k, v)
    monkeypatch.setattr(s, "stripe_founder_coupon_id", "FOUNDER50")
    monkeypatch.setattr(s, "founder_cutoff_utc", CUTOFF)
    monkeypatch.setattr(s, "stripe_managed_payments", False)
    monkeypatch.setattr(s, "beta_auto_premium", True)
    monkeypatch.setattr(s, "frontend_url", "https://www.predictium.ai")
    monkeypatch.setattr(s, "past_due_grants_access", True)
    monkeypatch.setattr(s, "past_due_access_days", 21)
    for k in ("stripe_weekly_price_id", "stripe_monthly_price_id", "stripe_season_price_id",
              "stripe_premium_price_id", "stripe_data_api_price_id"):
        monkeypatch.setattr(s, k, "")
    return s


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

def test_catalog_products(settings):
    assert catalog.plan_products("pro_monthly") == {"pro"}
    assert catalog.plan_products("tennis_annual") == {"tennis"}
    assert catalog.plan_products("bundle_monthly") == {"pro", "tennis"}
    # The beta auto-grant is not a purchase and unlocks nothing paid.
    assert catalog.plan_products("premium") == frozenset()
    assert catalog.plan_products("free") == frozenset()
    assert catalog.plan_products("data_api") == frozenset()
    assert catalog.plan_products("nonsense") == frozenset()
    assert catalog.plan_products(None) == frozenset()


def test_no_day_or_season_pass_is_sold(settings):
    assert set(catalog.PLANS) == {
        "pro_monthly", "pro_annual", "tennis_monthly", "tennis_annual", "bundle_monthly", "bundle_annual",
    }
    assert {p.interval for p in catalog.PLANS.values()} == {"month", "year"}


def test_price_mapping_round_trips_and_empty_never_matches(settings):
    for plan in catalog.PLANS:
        assert catalog.plan_for_price(catalog.price_id_for(plan, settings), settings) == plan
    assert catalog.plan_for_price("", settings) is None
    assert catalog.plan_for_price(None, settings) is None
    assert catalog.plan_for_price("price_unknown", settings) is None


CUTOFF = datetime(2027, 1, 5, 15, 30, tzinfo=timezone.utc)  # an example, not a launch date


def decide(created=None, signed_up=None, ended=None, cutoff=CUTOFF):
    return catalog.founder_decision(
        cutoff=cutoff, user_created_at=created, signed_up_at=signed_up, paid_subscription_ended_at=ended)


def cutoff_from(monkeypatch, value):
    from app.config import Settings

    monkeypatch.setenv("FOUNDER_CUTOFF_UTC", value)
    return Settings().founder_cutoff_utc


def test_the_cutoff_is_one_setting_and_starts_unset(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("FOUNDER_CUTOFF_UTC", raising=False)
    assert Settings().founder_cutoff_utc is None
    for empty in ("", "  "):
        assert cutoff_from(monkeypatch, empty) is None
    for text in ("2027-01-05T15:30:00Z", "2027-01-05T15:30:00+00:00", " 2027-01-05T15:30:00Z "):
        assert cutoff_from(monkeypatch, text) == CUTOFF


@pytest.mark.parametrize("bad", [
    "2027-01-05", "2027-01-05T15:30:00", "2027-01-05 15:30:00Z", "2027-01-05T15:30Z",
    "2027-01-05T15:30:00-06:00", "2027-01-05T15:30:00 CT", "2027-02-30T00:00:00Z", "2027-01-05T25:00:00Z",
    "1799163000", "0", "01/05/2027", "soon", "none", "null", "false",
])
def test_a_malformed_cutoff_stops_startup(monkeypatch, bad):
    with pytest.raises(ValueError):
        cutoff_from(monkeypatch, bad)


def test_a_cutoff_without_utc_is_refused_in_code_too():
    from app.config import Settings

    for bad in (datetime(2027, 1, 5), datetime(2027, 1, 5, tzinfo=timezone(timedelta(hours=-6))), 1799163000):
        with pytest.raises(ValueError):
            Settings(founder_cutoff_utc=bad)
    assert Settings(founder_cutoff_utc=CUTOFF).founder_cutoff_utc == CUTOFF


def test_while_the_cutoff_is_unset_every_account_is_a_founder():
    later = datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert decide(created=later, cutoff=None) is True
    assert decide(created=later, signed_up=later, cutoff=None) is True
    # Except one whose paid subscription has ended.
    assert decide(created=later, ended=later, cutoff=None) is False


def test_founder_rule():
    before, after = CUTOFF - timedelta(microseconds=1), CUTOFF
    # The account's own creation time decides; strictly before counts.
    assert decide(signed_up=before) is True
    assert decide(signed_up=after) is False
    # Signed up in time, first seen by the API later.
    assert decide(created=after + timedelta(days=9), signed_up=before) is True
    # Our own row proves an account existed by then, and nothing more.
    assert decide(created=before) is True
    assert decide(created=after) is None
    assert decide() is None
    assert decide(created=after, signed_up=after) is False
    assert decide(created=datetime(2026, 12, 1)) is True  # naive reads as UTC
    # A paid subscription that ended beats everything.
    assert decide(created=before, signed_up=before, ended=before) is False


# ---------------------------------------------------------------------------
# Access windows
# ---------------------------------------------------------------------------

def sub(**kw):
    base = dict(plan="pro_monthly", status="active", trial_ends_at=None, current_period_end=None,
                stripe_subscription_id="sub_1")
    base.update(kw)
    return Subscription(**base)


def test_trial_ends_at_its_time(settings):
    s = sub(status="trialing", trial_ends_at=NOW + timedelta(hours=1))
    assert s.is_active_at(NOW) is True
    assert s.is_active_at(NOW + timedelta(hours=2)) is False
    # A coupon trial used to run forever; now it ends.
    assert sub(status="trialing", trial_ends_at=NOW - timedelta(days=1)).is_active_at(NOW) is False


def test_paid_period_has_a_grace_window(settings):
    s = sub(current_period_end=NOW)
    assert s.is_active_at(NOW + timedelta(hours=71)) is True
    assert s.is_active_at(NOW + timedelta(hours=73)) is False


def test_beta_grant_without_a_period_keeps_its_status(settings):
    s = sub(plan="premium", stripe_subscription_id=None)
    assert s.is_active_at(NOW) is True
    assert s.entitlements == frozenset()  # active, but nothing paid
    assert sub(status="past_due").is_active_at(NOW) is False
    assert sub(status="canceled").is_active_at(NOW) is False


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

SUB = "11111111-2222-4333-8444-555555555555"  # synthetic


def _obj(d):
    # stripe-python 15+ objects are not dicts: .get() raises on them.
    return stripe.Subscription.construct_from(dict(d), "sk_test_dummy")


class FakePool:
    """Cognito ListUsers over synthetic accounts, honouring the sub filter."""

    def __init__(self, accounts, error=None):
        self.accounts, self.error, self.requests = accounts, error, []

    def list_users(self, **kw):
        self.requests.append(kw)
        if self.error:
            raise self.error
        assert kw["Filter"].startswith('sub = "') and kw["Filter"].endswith('"')
        wanted = kw["Filter"][len('sub = "'):-1]
        return {"Users": [
            {"Username": "x", "UserCreateDate": at, "Attributes": [{"Name": "sub", "Value": sub}]}
            for sub, at in self.accounts.items() if sub == wanted]}


def missing(what):
    return stripe.InvalidRequestError(f"No such {what}", "id", code="resource_missing")


class FakeStripe:
    """Stripe's own record, answering through the real SDK's objects.

    A checkout stays payable until it is paid or expired, a paid one makes a
    live subscription, and a repeated idempotency key returns the first
    customer, as Stripe does. `slow` seconds pass inside every call.
    """

    def __init__(self, monkeypatch, calls):
        self.calls, self.slow, self.lock = calls, 0.0, threading.Lock()
        self.subs, self.paid = {}, set()  # subscriptions by id; ids with a paid invoice
        self.sessions, self.keys, self.customers = {}, {}, 0
        self.invoices, self.refunds, self.canceled = {}, [], []
        self.disputes, self.changed = [], []
        self.deleted = set()  # customers that read back as deleted
        self.unknown = set()  # ids this key has never heard of: wrong mode or account
        for target, name in (
            (stripe.Subscription, "list"), (stripe.Subscription, "retrieve"), (stripe.Invoice, "list"),
            (stripe.Subscription, "cancel"), (stripe.InvoicePayment, "list"), (stripe.Refund, "list"),
            (stripe.Subscription, "modify"), (stripe.Invoice, "modify"), (stripe.Invoice, "void_invoice"),
            (stripe.Dispute, "list"),
            (stripe.Charge, "list"), (stripe.Charge, "retrieve"),
            (stripe.Customer, "create"), (stripe.Customer, "retrieve"),
            (stripe.checkout.Session, "create"), (stripe.checkout.Session, "list"),
            (stripe.checkout.Session, "expire"), (stripe.checkout.Session, "retrieve"),
            (stripe.billing_portal.Session, "create"),
        ):
            kind = "portal" if target is stripe.billing_portal.Session else target.__name__.lower()
            monkeypatch.setattr(target, name, staticmethod(self._timed(getattr(self, f"{kind}_{name}"))))

    def _timed(self, call):
        def answer(*args, **kw):
            time.sleep(self.slow)
            with self.lock:
                return call(*args, **kw)
        return answer

    @staticmethod
    def _page(items):
        return SimpleNamespace(auto_paging_iter=lambda: iter(items))

    def open(self):
        return [sid for sid, s in self.sessions.items() if s["status"] == "open"]

    def pay(self, session_id):
        """The buyer finishes this checkout on Stripe's page."""
        session = self.sessions[session_id]
        assert session["status"] == "open"
        session["status"] = "complete"
        sid = f"sub_{session_id}"
        self.subs[sid] = stripe_sub(sid=sid, price=session["price"], customer=session["customer"])
        self.paid.add(sid)
        return sid

    def subscription_list(self, customer, status, limit):
        assert status == "all"
        if customer in self.deleted | self.unknown:
            raise missing("customer")
        return self._page([_obj(d)
                           for d in self.subs.values() if d["customer"] == customer])

    def subscription_retrieve(self, sid):
        if sid not in self.subs or self.subs[sid]["customer"] in self.unknown:
            raise missing("subscription")
        return _obj(self.subs[sid])

    @staticmethod
    def _list(data, limit=100):
        return stripe.ListObject.construct_from(
            {"object": "list", "data": data[:limit], "has_more": len(data) > limit}, "sk_test_dummy")

    def bill(self, sid, created, amount=1499, status="paid", total=None, balance=0, lines=None, intent=None):
        """An invoice of this subscription, and its card payment when paid:
        `amount` by card, `total` what it cost, the rest from credit."""
        n = len(self.invoices) + 1
        intent = intent or f"pi_{n}"
        total = amount if total is None else total
        sub = self.subs.get(sid, {})
        self.invoices[f"in_{n}"] = {
            "id": f"in_{n}", "customer": sub.get("customer", "cus_1"), "status": status, "created": created,
            "total": total, "amount": amount, "amount_paid": amount if status == "paid" else 0, "starting_balance": balance, "ending_balance": 0,
            "auto_advance": status in ("open", "draft"), "paid_with": intent if status == "paid" and amount else None,
            "lines": {"object": "list", "has_more": False, "data": [{"amount": a} for a in (lines or [total])]},
            "parent": {"subscription_details": {"subscription": sid, "metadata": sub.get("metadata", {})}}}
        return intent

    def refund(self, intent, amount=None, status="succeeded"):
        whole = sum(i["amount"] for i in self.invoices.values() if i["paid_with"] == intent)
        r = {"id": f"re_{len(self.refunds) + 1}", "object": "refund", "payment_intent": intent, "currency": "usd",
             "amount": whole if amount is None else amount, "status": status}
        self.refunds.append(r)
        return r

    def invoice_list(self, subscription, limit, status=None, created=None):
        data = [i for i in self.invoices.values()
                if i["parent"]["subscription_details"]["subscription"] == subscription]
        if subscription in self.paid and not any(i["status"] == "paid" for i in data):
            data.append({"id": "in_0", "total": 749, "status": "paid", "created": 1})  # paid once, long ago
        newest = sorted(data, key=lambda i: i["created"], reverse=True)
        return self._list([i for i in newest if (status is None or i["status"] == status)
                           and (created is None or i["created"] >= created["gte"])], limit)

    def invoicepayment_list(self, limit, invoice=None, payment=None, status=None, expand=()):
        if "data.payment.payment_intent" in expand:  # an unpaid invoice and the payment it waits for
            i = self.invoices[invoice]
            return self._list([{"id": "inpay", "status": "open", "amount_paid": None, "payment": {
                "type": "payment_intent", "payment_intent": {
                    "id": "pi_open", "status": i.get("intent_status", "requires_payment_method")}}}])
        found = [i for i in self.invoices.values() if i["paid_with"]
                 and (i["id"] == invoice if invoice else i["paid_with"] == payment["payment_intent"])]
        return self._list([{"id": "inpay", "status": "paid", "amount_paid": i["amount"], "currency": "usd",
                            "payment": {"type": "payment_intent", "payment_intent": i["paid_with"]},
                            "invoice": i if "data.invoice" in expand else i["id"]} for i in found])

    def refund_list(self, payment_intent, limit):
        return self._list([r for r in self.refunds if r["payment_intent"] == payment_intent])

    def dispute(self, intent, amount=None, status="needs_response", **kw):
        whole = sum(i["amount"] for i in self.invoices.values() if i["paid_with"] == intent)
        d = {"id": f"dp_{len(self.disputes) + 1}", "object": "dispute", "charge": f"ch_{intent}",
             "payment_intent": intent, "currency": "usd", "amount": whole if amount is None else amount,
             "status": status, **kw}
        self.disputes.append(d)
        return d

    def dispute_list(self, payment_intent, limit):
        return self._list([d for d in self.disputes if d["charge"] == f"ch_{payment_intent}"])

    def charge_list(self, customer, limit):
        paid = {i["paid_with"] for i in self.invoices.values() if i["paid_with"] and i["customer"] == customer}
        # Stripe sets `disputed` for an inquiry too, as far as its docs tell.
        return self._list([self.charge_retrieve(f"ch_{intent}") for intent in sorted(paid)])

    def charge_retrieve(self, cid):
        return stripe.Charge.construct_from({
            "id": cid, "payment_intent": cid[3:] if cid[3:] in {i["paid_with"] for i in self.invoices.values()} else None,
            "disputed": any(d["charge"] == cid for d in self.disputes)}, "sk_test_dummy")

    def subscription_modify(self, sid, cancel_at_period_end=None, metadata=None):
        s = self.subs[sid]
        if s["status"] == "canceled":
            raise stripe.InvalidRequestError("A canceled subscription can only update its metadata", "id")
        assert cancel_at_period_end in (None, True)
        self.changed.append(sid)
        self.subs[sid] = {**s, "metadata": {**(s.get("metadata") or {}), **(metadata or {})},
                          "cancel_at_period_end": cancel_at_period_end or s.get("cancel_at_period_end", False)}
        return _obj(self.subs[sid])

    def invoice_modify(self, iid, auto_advance):
        assert self.invoices[iid]["status"] == "open"
        self.changed.append(iid)
        self.invoices[iid]["auto_advance"] = auto_advance

    def invoice_void_invoice(self, iid):
        invoice = self.invoices[iid]
        if invoice["status"] not in ("open", "uncollectible"):
            raise stripe.InvalidRequestError("You can only void an open or uncollectible invoice", "id")
        invoice["status"] = "void"
        self.changed.append(iid)
        sid = invoice["parent"]["subscription_details"]["subscription"]
        if self.subs[sid]["status"] == "past_due":  # Stripe looks at the last invoice that is not void
            self.subs[sid]["status"] = "active"

    def subscription_cancel(self, sid, prorate, invoice_now):
        assert (prorate, invoice_now) == (False, False)
        if self.subs[sid]["status"] == "canceled":
            raise missing("subscription")
        self.canceled.append(sid)
        self.subs[sid] = {**self.subs[sid], "status": "canceled", "ended_at": int(time.time())}
        return _obj(self.subs[sid])

    def customer_create(self, email, metadata, idempotency_key):
        if idempotency_key not in self.keys:
            self.customers += 1
            self.keys[idempotency_key] = f"cus_{self.customers}"
            self.calls.append(("customer", email, metadata["user_id"]))
        return stripe.Customer.construct_from({"id": self.keys[idempotency_key]}, "sk_test_dummy")

    def customer_retrieve(self, cid):
        if cid in self.unknown:
            raise missing("customer")
        return stripe.Customer.construct_from({"id": cid, "deleted": cid in self.deleted or None}, "sk_test_dummy")

    def session_create(self, **params):
        if params["customer"] in self.deleted:
            raise missing("customer")
        self.calls.append(("checkout", params))
        sid = f"cs_{len(self.sessions) + 1}"
        self.sessions[sid] = {"id": sid, "status": "open", "customer": params["customer"],
                              "price": params["line_items"][0]["price"]}
        return SimpleNamespace(id=sid, url=f"https://checkout.stripe.com/c/pay/{sid}")

    def session_list(self, customer, status, limit):
        if customer in self.unknown:
            raise missing("customer")
        return self._page([stripe.checkout.Session.construct_from(dict(s), "sk_test_dummy")
                           for s in self.sessions.values() if s["customer"] == customer and s["status"] == status])

    def session_expire(self, sid):
        if self.sessions[sid]["status"] != "open":
            raise stripe.InvalidRequestError("Only Checkout Sessions with a status of open can be expired", "id")
        self.sessions[sid]["status"] = "expired"

    def session_retrieve(self, sid):
        return stripe.checkout.Session.construct_from(dict(self.sessions[sid]), "sk_test_dummy")

    def portal_create(self, **params):
        if params["customer"] in self.deleted | self.unknown:
            raise missing("customer")
        self.calls.append(("portal", params))
        return SimpleNamespace(url="https://billing.stripe.com/p/session/1")


class World:
    """An app with the billing and webhook routers over in-memory SQLite."""

    sub = SUB

    def __init__(self, monkeypatch, settings, user_created_at=NOW, cognito_created_at=None, url=None):
        self.engine = create_async_engine(url, poolclass=NullPool) if url else create_async_engine("sqlite+aiosqlite://")
        self.maker = async_sessionmaker(self.engine, expire_on_commit=False)
        self.run(self._create())
        self.user = self.run(self._user(user_created_at))
        self.calls = []

        app = FastAPI()
        app.include_router(billing_router.router)
        app.include_router(webhooks_router.router)

        async def _db():
            async with self.maker() as session:
                yield session

        async def _me():
            async with self.maker() as session:
                return (await session.execute(select(User).where(User.id == self.user.id))).scalar_one()

        app.dependency_overrides[get_db] = _db
        self.app = app
        app.dependency_overrides[get_current_user_with_db] = _me
        self.client = TestClient(app)

        monkeypatch.setattr(stripe_service, "settings", settings)
        self.stripe = FakeStripe(monkeypatch, self.calls)
        self.stripe_subs, self.paid = self.stripe.subs, self.stripe.paid

        # Cognito: a synthetic pool holding this one account.
        self.pool = FakePool({self.sub: cognito_created_at} if cognito_created_at else {})
        monkeypatch.setattr(cognito_accounts, "_lookup_client", lambda: self.pool)
        monkeypatch.setattr(founder_module, "_reads_wait_until", 0.0)

    def run(self, coro):
        return asyncio.run(coro)

    async def _create(self):
        async with self.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

    async def _user(self, created_at):
        async with self.maker() as session:
            user = User(cognito_id=SUB, email="a@example.com", role="subscriber", created_at=created_at)
            session.add(user)
            await session.flush()
            session.add(Subscription(user_id=user.id, plan="premium", status="active"))
            await session.commit()
            return user

    def row(self):
        async def _row():
            async with self.maker() as session:
                return (await session.execute(select(Subscription))).scalar_one()
        return self.run(_row())

    def user_row(self):
        async def _u():
            async with self.maker() as session:
                return (await session.execute(select(User).where(User.id == self.user.id))).scalar_one()
        return self.run(_u())

    def set_row(self, **kw):
        async def _set():
            async with self.maker() as session:
                r = (await session.execute(select(Subscription))).scalar_one()
                for k, v in kw.items():
                    setattr(r, k, v)
                await session.commit()
        self.run(_set())


@pytest.fixture
def world(monkeypatch, settings):
    return World(monkeypatch, settings)


LATE = datetime(2027, 1, 8, tzinfo=timezone.utc)  # signed up after the close


def checkout_params(world):
    return [c[1] for c in world.calls if c[0] == "checkout"][-1]


def test_checkout_contract(world):
    r = world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})
    assert r.status_code == 200, r.text
    assert r.json() == {"url": "https://checkout.stripe.com/c/pay/cs_1",
                        "checkout_url": "https://checkout.stripe.com/c/pay/cs_1"}
    p = checkout_params(world)
    assert p["mode"] == "subscription"
    assert p["line_items"] == [{"price": "price_pro_m", "quantity": 1}]
    assert p["success_url"] == "https://www.predictium.ai/billing?success=true&session_id={CHECKOUT_SESSION_ID}"
    assert p["cancel_url"] == "https://www.predictium.ai/billing?canceled=true"
    assert p["client_reference_id"] == str(world.user.id)
    assert p["subscription_data"]["metadata"] == {"user_id": str(world.user.id), "plan": "pro_monthly"}
    assert world.row().stripe_customer_id == "cus_1"


def test_client_urls_and_prices_are_ignored(world):
    r = world.client.post("/billing/create-checkout-session", json={
        "plan": "tennis_annual", "success_url": "https://evil.example/x", "priceId": "price_evil",
    })
    assert r.status_code == 200
    p = checkout_params(world)
    assert p["line_items"][0]["price"] == "price_ten_y"
    assert "evil" not in p["success_url"] and "evil" not in p["cancel_url"]


def test_founder_gets_the_coupon_server_side_and_no_promo_codes(world):
    world.client.post("/billing/create-checkout-session", json={"plan": "bundle_annual"})
    p = checkout_params(world)
    assert p["discounts"] == [{"coupon": "FOUNDER50"}]
    assert "allow_promotion_codes" not in p


def test_non_founder_pays_full_price_and_may_use_promo_codes(monkeypatch, settings):
    w = World(monkeypatch, settings, user_created_at=LATE, cognito_created_at=LATE)
    w.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})
    p = checkout_params(w)
    assert "discounts" not in p
    assert p["allow_promotion_codes"] is True


def test_checkout_refusals(world, settings, monkeypatch):
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_season"}).status_code == 400
    assert world.client.post("/billing/create-checkout-session", json={"plan": "day"}).status_code == 400
    assert world.client.post("/billing/create-checkout-session", json={"priceId": "x", "mode": "payment"}).status_code == 422
    monkeypatch.setattr(settings, "stripe_tennis_monthly_price_id", "")
    assert world.client.post("/billing/create-checkout-session", json={"plan": "tennis_monthly"}).status_code == 503
    world.stripe_subs["sub_9"] = stripe_sub(sid="sub_9")
    world.set_row(plan="pro_monthly", status="active", stripe_subscription_id="sub_9",
                  current_period_end=datetime.now(timezone.utc) + timedelta(days=10))
    r = world.client.post("/billing/create-checkout-session", json={"plan": "bundle_monthly"})
    assert r.status_code == 409


PRO_PLANS = ("pro_monthly", "pro_annual", "bundle_monthly", "bundle_annual")


def test_a_tennis_only_launch(world, settings, monkeypatch):
    """Doyle, 2026-12-25: Tennis opens first. A plan without a price id is not
    on sale, and the launch settings accept that."""
    from app.config import Settings

    for plan in PRO_PLANS:
        monkeypatch.setattr(settings, catalog.PLANS[plan].price_setting, "")
        r = world.client.post("/billing/create-checkout-session", json={"plan": plan})
        assert r.status_code == 503 and r.json()["detail"] == "This plan is not on sale yet"
    assert world.calls == []
    for plan in ("tennis_monthly", "tennis_annual"):
        assert world.client.post("/billing/create-checkout-session", json={"plan": plan}).status_code == 200

    launch = dict(paid_launch=True, app_env="production", stripe_secret_key="sk_live_x",
                  stripe_founder_coupon_id="FOUNDER50", founder_cutoff_utc=CUTOFF,
                  stripe_tennis_monthly_price_id="price_t")
    # Everything but tennis is still free, so new users still get the beta grant...
    assert Settings(**launch).beta_auto_premium is True
    # ...until any plan that opens Pro has a price.
    for plan in PRO_PLANS:
        with pytest.raises(ValueError, match="BETA_AUTO_PREMIUM=false"):
            Settings(**launch, **{catalog.PLANS[plan].price_setting: "price_p"})


def test_buying_tennis_does_not_take_the_beta_away(world, settings, monkeypatch):
    # has_premium_access opens the NBA game detail, free for all in the beta.
    def premium():
        return world.client.get("/billing/subscription").json()["has_premium_access"]
    for plan in PRO_PLANS:
        monkeypatch.setattr(settings, catalog.PLANS[plan].price_setting, "")
    assert premium() is True
    live_row(world, sid="sub_1", plan="tennis_monthly")
    assert premium() is True
    world.set_row(plan="free", status="canceled")
    assert premium() is True
    monkeypatch.setattr(settings, "stripe_pro_monthly_price_id", "price_pro_m")  # Pro goes on sale
    assert premium() is False


@pytest.mark.parametrize("on_sale", PRO_PLANS)
def test_nba_detail_needs_the_pro_product_once_pro_is_on_sale(world, settings, monkeypatch, on_sale):
    """Everyone who signed up in the beta holds "premium". It must not open
    what others pay for, however and whenever they got it."""
    from app.routers import predictions as predictions_router

    async def detail(game_id):
        return {"game_id": game_id, "model_version": "v2"}  # model_version is premium only

    async def latest():
        return {"today": {"games": [{"game_id": "BOS@CLE_2027-01-08", "predictions": {"spread": -3.5}}]}}
    monkeypatch.setattr(predictions_router.prediction_service, "get_game_detail", detail)
    monkeypatch.setattr(predictions_router.prediction_service, "get_latest_predictions", latest)
    world.app.dependency_overrides[get_current_user] = lambda: {"sub": SUB, "email": "a@example.com"}
    world.app.include_router(predictions_router.router)

    def opens(**row):
        live_row(world, sid="sub_1")
        world.set_row(trial_ends_at=None, **row)
        r = world.client.get("/predictions/games/BOS@CLE_2027-01-08")
        assert r.status_code == 200
        full = "model_version" in r.json()
        # The whole prediction file goes with it, always.
        whole = world.client.get("/predictions/latest")
        assert whole.status_code == (200 if full else 403)
        assert ("spread" in whole.text) is full
        return full
    beta = dict(plan="premium", status="active", stripe_subscription_id=None, current_period_end=None)
    for plan in PRO_PLANS:
        monkeypatch.setattr(settings, catalog.PLANS[plan].price_setting, "")
    assert opens(**beta) is True and opens(plan="tennis_monthly") is True  # Tennis alone on sale: still free
    monkeypatch.setattr(settings, catalog.PLANS[on_sale].price_setting, "price_now")
    assert opens(**beta) is False
    assert opens(**{**beta, "status": "trialing"}) is False  # a "premium" coupon
    assert opens(plan="tennis_monthly") is False
    for plan in PRO_PLANS:
        assert opens(plan=plan) is True
    assert opens(plan="pro_monthly", status="canceled") is False


def test_portal_needs_no_body_and_returns_to_billing(world):
    world.set_row(stripe_customer_id="cus_1")
    r = world.client.post("/billing/create-portal-session")
    assert r.status_code == 200, r.text
    assert r.json()["url"] == r.json()["portal_url"] == "https://billing.stripe.com/p/session/1"
    portal = [c[1] for c in world.calls if c[0] == "portal"][-1]
    assert portal == {"customer": "cus_1", "return_url": "https://www.predictium.ai/billing"}


def test_portal_without_a_customer_is_400(world):
    assert world.client.post("/billing/create-portal-session").status_code == 400


def test_entitlements(world):
    r = world.client.get("/billing/entitlements").json()
    assert r["products"] == [] and r["paid"] is False and r["plan"] == "premium" and r["founder"] is True
    world.set_row(plan="bundle_annual", status="active", stripe_subscription_id="sub_1",
                  current_period_end=datetime.now(timezone.utc) + timedelta(days=300))
    r = world.client.get("/billing/entitlements").json()
    assert r["products"] == ["pro", "tennis"] and r["paid"] is True
    world.set_row(plan="tennis_monthly", current_period_end=datetime.now(timezone.utc) - timedelta(days=10))
    assert world.client.get("/billing/entitlements").json()["products"] == []


def test_subscription_read_carries_entitlements(world):
    world.set_row(plan="pro_annual", status="active", stripe_subscription_id="sub_1",
                  current_period_end=datetime.now(timezone.utc) + timedelta(days=30))
    r = world.client.get("/billing/subscription").json()
    assert r["entitlements"] == ["pro"] and r["interval"] == "year" and r["founder"] is True
    assert r["plan"] == "pro_annual" and r["is_active"] is True


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------

DAY = 86400
T0 = int(datetime(2027, 2, 1, tzinfo=timezone.utc).timestamp())


def stripe_sub(status="active", price="price_pro_m", sid="sub_1", customer="cus_1", end=None,
               end_on_item=False, trial_end=None, user_id=None, created=None, ended_at=None):
    end = end or int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp())
    item = {"price": {"id": price}}
    obj = {"id": sid, "customer": customer, "status": status, "trial_end": trial_end,
           "created": created or T0, "ended_at": ended_at or (T0 + 60 * DAY if status == "canceled" else None),
           "metadata": {"user_id": user_id} if user_id else {}, "items": {"data": [item]}}
    if end_on_item:
        item["current_period_end"] = end  # API 2025-03-31 and later
    else:
        obj["current_period_end"] = end
    return obj


def post_event(world, monkeypatch, event, current):
    """Deliver `event` while Stripe itself says `current`."""
    event = stripe.Event.construct_from(event, "sk_test_dummy")  # what the SDK really returns
    monkeypatch.setattr(stripe_service, "verify_webhook_signature", lambda payload, signature: event)
    if current is not None:
        world.stripe_subs[current["id"]] = current
        if current["status"] in ("active", "past_due"):
            world.paid.add(current["id"])
    return world.client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "t=1,v1=x"})


def test_checkout_completed_activates_the_plan(world, monkeypatch):
    world.set_row(stripe_customer_id="cus_1")
    event = {"id": "evt_1", "type": "checkout.session.completed",
             "data": {"object": {"id": "cs_1", "mode": "subscription", "subscription": "sub_1",
                                 "customer": "cus_1", "client_reference_id": str(world.user.id)}}}
    r = post_event(world, monkeypatch, event, stripe_sub(price="price_bun_y"))
    assert r.status_code == 200, r.text
    row = world.row()
    assert (row.plan, row.status, row.stripe_subscription_id) == ("bundle_annual", "active", "sub_1")
    assert row.entitlements == {"pro", "tennis"}


def test_replay_is_idempotent_and_period_end_reads_from_items(world, monkeypatch):
    world.set_row(stripe_customer_id="cus_1")
    event = {"id": "evt_2", "type": "customer.subscription.updated",
             "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    current = stripe_sub(price="price_ten_m", end_on_item=True)
    assert post_event(world, monkeypatch, event, current).status_code == 200
    first = world.row()
    assert post_event(world, monkeypatch, event, current).status_code == 200
    second = world.row()
    utc = lambda d: d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d  # SQLite drops the zone
    assert (first.plan, utc(first.current_period_end)) == (second.plan, utc(second.current_period_end)) == (
        "tennis_monthly", period_end(current))


def test_cancellation_returns_the_user_to_free(world, monkeypatch):
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", plan="pro_monthly")
    event = {"id": "evt_3", "type": "customer.subscription.deleted",
             "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    assert post_event(world, monkeypatch, event, stripe_sub(status="canceled")).status_code == 200
    row = world.row()
    assert (row.plan, row.status) == ("free", "canceled") and row.entitlements == frozenset()


def failed_renewal(interval_days=30, days_ago=0, sid="sub_1", price="price_pro_m"):
    """What Stripe shows once a renewal has failed: past_due, and the period
    has ALREADY moved to the new one that nobody paid for."""
    renewed = int(datetime.now(timezone.utc).timestamp()) - days_ago * DAY
    s = stripe_sub(status="past_due", sid=sid, price=price, end=renewed + interval_days * DAY, end_on_item=True)
    s["items"]["data"][0]["current_period_start"] = renewed
    return s


PAYMENT_FAILED = {"id": "evt_4", "type": "invoice.payment_failed",
                  "data": {"object": {"id": "in_new", "customer": "cus_1", "subscription": "sub_1"}}}


@pytest.mark.parametrize("price,plan,interval", [
    ("price_ten_m", "tennis_monthly", 30), ("price_ten_y", "tennis_annual", 365)])
def test_access_lasts_while_stripe_retries_a_failed_renewal_and_is_capped(
        world, monkeypatch, price, plan, interval):
    # Doyle, 2026-12-25: people keep access while Stripe retries a failed card.
    live_row(world, sid="sub_1", plan=plan)

    def products(days_ago):
        s = failed_renewal(interval, days_ago, price=price)
        # A little after the renewal, so the two can be told apart.
        due = s["items"]["data"][0]["current_period_start"] + 7200
        world.stripe.invoices.clear()
        world.stripe.bill("sub_1", due, status="open")
        assert post_event(world, monkeypatch, PAYMENT_FAILED, s).status_code == 200
        got = world.client.get("/billing/entitlements").json()
        assert got["status"] == "past_due" and got["plan"] == plan
        until = world.row().current_period_end.replace(tzinfo=timezone.utc)
        assert until.timestamp() == due  # the unpaid invoice, not the new period
        return got["products"]
    assert products(0) == products(14) == products(20) == ["tennis"]
    # The last event never came. A new period of a month, or a YEAR, was never
    # paid for, and must not be given away.
    assert products(22) == []
    # The card works after all: back to normal.
    assert post_event(world, monkeypatch, {**PAYMENT_FAILED, "type": "invoice.paid"},
                      stripe_sub(price=price)).status_code == 200
    got = world.client.get("/billing/entitlements").json()
    assert (got["status"], got["products"]) == ("active", ["tennis"])


@pytest.mark.parametrize("final", ["canceled", "unpaid"])
def test_access_ends_when_stripe_gives_up(world, monkeypatch, final):
    live_row(world, sid="sub_1", plan="pro_monthly")
    post_event(world, monkeypatch, PAYMENT_FAILED, failed_renewal(days_ago=2))
    assert world.row().entitlements == {"pro"}
    over = {**failed_renewal(days_ago=2), "status": final, "ended_at": T0 + DAY if final == "canceled" else None}
    kind = "customer.subscription.deleted" if final == "canceled" else "customer.subscription.updated"
    e = {"id": "evt_5", "type": kind, "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    assert post_event(world, monkeypatch, e, over).status_code == 200
    assert world.row().entitlements == frozenset()
    # Canceled is the end, for founder pricing too. Unpaid can still be paid.
    assert world.client.get("/billing/entitlements").json()["founder"] is (final == "unpaid")


def test_a_first_payment_that_never_succeeds_opens_nothing(world, monkeypatch):
    # A bank debit: Stripe says active at once, then the money never arrives.
    world.set_row(stripe_customer_id="cus_1")
    e = {"id": "evt", "type": "customer.subscription.updated",
         "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    for status in ("incomplete", "past_due", "unpaid", "incomplete_expired"):
        s = {**failed_renewal(), "status": status}
        world.stripe_subs["sub_1"] = s
        event = stripe.Event.construct_from(e, "k")
        monkeypatch.setattr(stripe_service, "verify_webhook_signature", lambda payload, signature: event)
        r = world.client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "x"})
        assert r.status_code == 200
        got = world.client.get("/billing/entitlements").json()
        assert (got["products"], got["paid"], got["founder"]) == ([], False, True), status
        assert got["status"] != "past_due"


def test_the_cap_counts_from_the_first_unpaid_invoice_not_the_latest(world, monkeypatch):
    # Stripe left it past due and made a second monthly invoice. The three
    # weeks must not start again with it.
    live_row(world, sid="sub_1", plan="pro_monthly")
    now = int(datetime.now(timezone.utc).timestamp())
    world.stripe.bill("sub_1", now - 62 * DAY)
    world.stripe.bill("sub_1", now - 31 * DAY, status="open")
    world.stripe.bill("sub_1", now - DAY, status="open")
    post_event(world, monkeypatch, PAYMENT_FAILED, failed_renewal(days_ago=1))
    assert world.row().status == "past_due" and world.row().entitlements == frozenset()
    # An old one left open does not count against someone who has paid since.
    world.stripe.bill("sub_1", now - 5 * DAY)
    post_event(world, monkeypatch, PAYMENT_FAILED, failed_renewal(days_ago=1))
    assert world.row().entitlements == {"pro"}
    # One Stripe has given up on is still an unpaid one.
    world.stripe.bill("sub_1", now - 4 * DAY, status="uncollectible")
    post_event(world, monkeypatch, PAYMENT_FAILED, failed_renewal(days_ago=1))
    until = world.row().current_period_end.replace(tzinfo=timezone.utc)
    assert until.timestamp() == now - 4 * DAY


def test_without_an_invoice_to_read_the_new_period_start_is_used(world, monkeypatch):
    live_row(world, sid="sub_1", plan="pro_annual")
    post_event(world, monkeypatch, PAYMENT_FAILED, failed_renewal(365, days_ago=22))
    assert world.row().status == "past_due" and world.row().entitlements == frozenset()


def test_payment_failure_locks_when_the_setting_is_off(world, settings, monkeypatch):
    monkeypatch.setattr(settings, "past_due_grants_access", False)
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", plan="pro_monthly")
    assert post_event(world, monkeypatch, PAYMENT_FAILED, failed_renewal()).status_code == 200
    assert world.row().status == "past_due" and world.row().entitlements == frozenset()


def test_failure_is_not_acknowledged(world, monkeypatch):
    # An unknown price is a configuration error: 500 so Stripe retries, and
    # the row is left as it was (never silently downgraded to free).
    world.set_row(stripe_customer_id="cus_1")
    event = {"id": "evt_5", "type": "customer.subscription.updated",
             "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    r = post_event(world, monkeypatch, event, stripe_sub(price="price_unknown"))
    assert r.status_code == 500
    assert world.row().plan == "premium"
    # No row at all for this customer: a retry can never fix it, so it is
    # acknowledged (an ALERT in the log), not a three-day 500 loop.
    event["data"]["object"]["customer"] = "cus_other"
    r = post_event(world, monkeypatch, event, stripe_sub(customer="cus_other", sid="sub_x"))
    assert r.status_code == 200
    assert world.row().plan == "premium"


def test_unhandled_events_are_acknowledged(world, monkeypatch):
    event = {"id": "evt_6", "type": "charge.refunded", "data": {"object": {}}}
    assert post_event(world, monkeypatch, event, None).status_code == 200


def test_bad_signature_is_400(world, monkeypatch):
    def bad(payload, signature):
        raise ValueError("bad")
    monkeypatch.setattr(stripe_service, "verify_webhook_signature", bad)
    r = world.client.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "x"})
    assert r.status_code == 400


def test_every_stripe_status_maps_to_an_internal_one():
    allowed = {"trialing", "active", "past_due", "canceled", "expired"}
    assert set(STATUS_MAP.values()) <= allowed
    # incomplete means the first payment has not succeeded: never access.
    assert STATUS_MAP["incomplete"] == "expired"


def test_unpaid_opens_nothing_even_when_past_due_does(world, settings, monkeypatch):
    # Stripe has given up retrying. The subscription still exists, so no
    # second checkout, but it opens nothing until it is paid.
    assert settings.past_due_grants_access is True
    live_row(world, sid="sub_1", plan="pro_monthly")
    event = {"id": "evt_u", "type": "customer.subscription.updated",
             "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    assert post_event(world, monkeypatch, event, stripe_sub(status="past_due")).status_code == 200
    assert world.client.get("/billing/entitlements").json()["products"] == ["pro"]
    assert post_event(world, monkeypatch, event, stripe_sub(status="unpaid")).status_code == 200
    got = world.client.get("/billing/entitlements").json()
    assert (got["products"], got["paid"], got["status"]) == ([], False, "expired")
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 409
    assert post_event(world, monkeypatch, event, stripe_sub(status="active")).status_code == 200
    assert world.client.get("/billing/entitlements").json()["products"] == ["pro"]


def test_signup_auto_premium_flag(monkeypatch, settings):
    from app.config import Settings
    from app.dependencies import get_current_user_with_db as first_login

    assert Settings.model_fields["beta_auto_premium"].default is True  # until paid launch
    w = World(monkeypatch, settings)

    async def plan_for(sub):
        async with w.maker() as db:
            user = await first_login({"sub": sub, "email": f"{sub}@example.com"}, db)
            return (await db.execute(select(Subscription).where(Subscription.user_id == user.id))).scalar_one().plan
    assert w.run(plan_for("s-beta")) == "premium"
    monkeypatch.setattr(settings, "beta_auto_premium", False)
    assert w.run(plan_for("s-launch")) == "free"


# ---------------------------------------------------------------------------
# Portfolio review of #20 (85879a0): the three blockers
# ---------------------------------------------------------------------------

def live_row(world, sid="sub_2", plan="bundle_annual", status="active"):
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id=sid, plan=plan, status=status,
                  current_period_end=datetime.now(timezone.utc) + timedelta(days=300))


def test_stale_event_for_an_old_subscription_never_overwrites_the_live_one(world, monkeypatch):
    # The user canceled sub_1, then bought a bundle as sub_2. A late
    # `deleted` (and an `updated`) for sub_1 must leave sub_2's row alone.
    live_row(world)
    for kind in ("customer.subscription.deleted", "customer.subscription.updated"):
        event = {"id": "evt_s", "type": kind, "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
        r = post_event(world, monkeypatch, event, stripe_sub(status="canceled", sid="sub_1"))
        assert r.status_code == 200
        row = world.row()
        assert (row.stripe_subscription_id, row.plan, row.status) == ("sub_2", "bundle_annual", "active")
        assert row.entitlements == {"pro", "tennis"}


def test_a_new_live_subscription_takes_over_a_dead_row(world, monkeypatch):
    world.set_row(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", plan="free", status="canceled")
    event = {"id": "evt_n", "type": "customer.subscription.created",
             "data": {"object": {"id": "sub_2", "customer": "cus_1"}}}
    assert post_event(world, monkeypatch, event, stripe_sub(sid="sub_2", price="price_pro_y")).status_code == 200
    row = world.row()
    assert (row.stripe_subscription_id, row.plan, row.status) == ("sub_2", "pro_annual", "active")


def test_the_409_holds_for_past_due_and_for_what_stripe_says(world):
    live_row(world, plan="pro_monthly", status="past_due")
    world.stripe_subs["sub_2"] = stripe_sub(sid="sub_2", status="past_due")
    r = world.client.post("/billing/create-checkout-session", json={"plan": "bundle_monthly"})
    assert r.status_code == 409
    # The row says nothing is live (lagged or overwritten); Stripe says sub_7 is.
    world.stripe_subs.clear()
    world.set_row(stripe_subscription_id=None, plan="premium", status="active")
    world.stripe_subs["sub_7"] = stripe_sub(sid="sub_7")
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 409
    assert not [c for c in world.calls if c[0] == "checkout"]


def test_a_new_checkout_expires_the_older_open_one(world):
    world.set_row(stripe_customer_id="cus_1")
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 200
    assert world.client.post("/billing/create-checkout-session", json={"plan": "bundle_annual"}).status_code == 200
    assert world.stripe.sessions["cs_1"]["status"] == "expired" and world.stripe.open() == ["cs_2"]


def test_coupon_cannot_overwrite_a_paying_row(world):
    async def add_coupon():
        async with world.maker() as session:
            session.add(Coupon(code="BETA7", plan="premium", trial_days=7, current_uses=0, is_active=True))
            await session.commit()
    world.run(add_coupon())
    live_row(world)
    r = world.client.post("/billing/redeem-coupon", json={"code": "BETA7"})
    assert r.status_code == 409
    row = world.row()
    assert (row.plan, row.status) == ("bundle_annual", "active")


def test_paid_launch_refuses_a_fail_open_configuration():
    from app.config import Settings
    with pytest.raises(Exception) as e:
        Settings(paid_launch=True, stripe_pro_monthly_price_id="price_x")
    for name in ("STRIPE_FOUNDER_COUPON_ID", "FOUNDER_CUTOFF_UTC", "BETA_AUTO_PREMIUM=false"):
        assert name in str(e.value)
    ok = Settings(paid_launch=True, stripe_founder_coupon_id="FOUNDER50", beta_auto_premium=False,
                  founder_cutoff_utc=CUTOFF)
    assert ok.paid_launch is True


@pytest.mark.parametrize("key", ["sk_live_x", "rk_live_x"])
def test_nothing_is_sold_live_until_the_cutoff_is_set_and_reached(world, settings, monkeypatch, caplog, key):
    """Whatever PAID_LAUNCH says: the price ids and a live key are enough to sell."""
    def buy():
        return world.client.post("/billing/create-checkout-session", json={"plan": "tennis_monthly"})
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    monkeypatch.setattr(settings, "founder_cutoff_utc", None)
    r = buy()
    assert r.status_code == 503 and r.json()["detail"] == "This plan is not on sale yet"
    assert "ALERT checkout refused: FOUNDER_CUTOFF_UTC is not set" in caplog.text
    caplog.clear()
    monkeypatch.setattr(settings, "founder_cutoff_utc", now + timedelta(hours=1))
    assert buy().status_code == 503 and "ALERT" not in caplog.text  # set up ahead of time
    assert world.calls == [] and world.stripe.sessions == {}
    monkeypatch.setattr(settings, "founder_cutoff_utc", now - timedelta(seconds=1))
    assert buy().status_code == 200
    assert settings.sales_open_at(settings.founder_cutoff_utc) is True  # from that instant on
    assert settings.sales_open_at(settings.founder_cutoff_utc - timedelta(microseconds=1)) is False


def test_test_mode_sells_without_a_cutoff(world, settings, monkeypatch):
    monkeypatch.setattr(settings, "founder_cutoff_utc", None)
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 200
    assert checkout_params(world)["discounts"] == [{"coupon": "FOUNDER50"}]


def test_past_due_access_is_a_deliberate_setting(settings, monkeypatch):
    from app.config import Settings

    assert Settings.model_fields["past_due_grants_access"].default is True  # Doyle, 2026-12-25
    assert Settings.model_fields["past_due_access_days"].default == 21
    s = sub(status="past_due", current_period_end=NOW)  # when the unpaid invoice was due
    assert s.is_active_at(NOW + timedelta(days=20, hours=23)) is True
    assert s.is_active_at(NOW + timedelta(days=21)) is False
    assert sub(status="past_due").is_active_at(NOW) is False  # no date, no access
    monkeypatch.setattr(settings, "past_due_grants_access", False)
    assert s.is_active_at(NOW) is False
    assert s.has_live_stripe_subscription is True


def test_duplicate_customer_rows_do_not_raise(world, monkeypatch):
    async def dup():
        async with world.maker() as session:
            other = User(cognito_id="c2", email="b@example.com", role="subscriber", created_at=NOW)
            session.add(other)
            await session.flush()
            session.add(Subscription(user_id=other.id, plan="free", status="active", stripe_customer_id="cus_1"))
            await session.commit()
    world.set_row(stripe_customer_id="cus_1")
    world.run(dup())
    event = {"id": "evt_d", "type": "customer.subscription.updated",
             "data": {"object": {"id": "sub_9", "customer": "cus_1"}}}
    assert post_event(world, monkeypatch, event, stripe_sub(sid="sub_9")).status_code == 200



def test_catalog_amounts_are_doyles_prices():
    # Doyle, 2026-11-13: Pro $14.99/$119.99, Tennis $39.99/$349.99,
    # Bundle $44.99/$399.99 (monthly/annual), in cents.
    assert {p.id: p.amount_cents for p in catalog.PLANS.values()} == {
        "pro_monthly": 1499, "pro_annual": 11999,
        "tennis_monthly": 3999, "tennis_annual": 34999,
        "bundle_monthly": 4499, "bundle_annual": 39999,
    }
    for p in catalog.PLANS.values():
        assert p.interval == ("year" if p.id.endswith("_annual") else "month")
