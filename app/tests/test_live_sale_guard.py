"""Real money needs PAID_LAUNCH, and only a plain TEST key counts as TEST.

Stripe is the stateful fake in test_billing.py; every key here is made up.
"""

import ast
import re
from pathlib import Path

import pytest

import app
from test_billing import (  # noqa: F401  (settings and world are fixtures)
    checkout_params, live_row, post_event, settings, stripe_sub, world,
)

from app.billing_catalog import PLANS
from app.config import Settings

TEST_KEYS = ["sk_test_x", "rk_test_x"]
LIVE_KEYS = ["sk_live_x", "rk_live_x"]
UNUSUAL = [" sk_live_x", "\tsk_live_x", '"sk_live_x"', "'sk_live_x'", "SK_LIVE_x", "sk_org_live_x", "sk_org_test_x",
           " sk_test_x", '"sk_test_x"', "SK_TEST_x", "sk_test", "pk_test_x", "x", ""]


def buy(w, plan="tennis_monthly"):  # noqa: F811
    return w.client.post("/billing/create-checkout-session", json={"plan": plan})


@pytest.mark.parametrize("key", TEST_KEYS + LIVE_KEYS + UNUSUAL)
def test_only_a_plain_test_key_is_test(key):
    s = Settings(stripe_secret_key=key)  # and the API starts with any of them, as before
    assert s.stripe_live_key is (key not in TEST_KEYS)
    assert s.stripe_key_is_known_live is (key in LIVE_KEYS)
    assert s.sales_open is (key in TEST_KEYS)


@pytest.mark.parametrize("key", LIVE_KEYS + UNUSUAL)
def test_nothing_is_sold_for_real_money_before_paid_launch(world, settings, monkeypatch, caplog, key):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    monkeypatch.setattr(settings, "paid_launch", False)
    for plan in PLANS:
        r = buy(world, plan)
        assert r.status_code == 503 and r.json()["detail"] == "This plan is not on sale yet"
    assert world.calls == [] and world.stripe.sessions == {}  # no customer, no session
    assert "ALERT checkout refused" in caplog.text and (not key.strip() or key not in caplog.text or key == "x")
    monkeypatch.setattr(settings, "paid_launch", True)
    assert buy(world).status_code == 200


@pytest.mark.parametrize("key", TEST_KEYS)
@pytest.mark.parametrize("launched", [True, False])
def test_a_test_key_can_always_check_out(world, settings, monkeypatch, key, launched):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    monkeypatch.setattr(settings, "paid_launch", launched)
    assert buy(world).status_code == 200 and checkout_params(world)["mode"] == "subscription"


@pytest.mark.parametrize("key", TEST_KEYS + LIVE_KEYS + UNUSUAL)
def test_with_nothing_on_sale_the_answer_is_the_same_as_before(world, settings, monkeypatch, caplog, key):  # noqa: F811
    for plan in PLANS.values():
        monkeypatch.setattr(settings, plan.price_setting, "")
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    r = buy(world)
    assert r.status_code == 503 and r.json()["detail"] == "This plan is not on sale yet" and "ALERT" not in caplog.text


def changed(live):
    return {"id": "evt", "type": "customer.subscription.updated", "livemode": live,
            "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}


@pytest.mark.parametrize("launched", [True, False])
@pytest.mark.parametrize("key", LIVE_KEYS + UNUSUAL)
def test_a_live_event_is_applied_whatever_the_key_looks_like(world, settings, monkeypatch, caplog, key, launched):  # noqa: F811
    # Also with sales closed: somebody who has paid keeps what they bought.
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    monkeypatch.setattr(settings, "paid_launch", launched)
    world.set_row(stripe_customer_id="cus_1")
    assert post_event(world, monkeypatch, changed(True), stripe_sub(price="price_ten_m")).status_code == 200
    assert world.row().plan == "tennis_monthly" and "ALERT" not in caplog.text
    # A TEST event still does not touch real customers, and is not acknowledged.
    assert post_event(world, monkeypatch, changed(False), stripe_sub(price="price_bun_m")).status_code == 500
    assert world.row().plan == "tennis_monthly" and "mode mix-up" in caplog.text


@pytest.mark.parametrize("key", TEST_KEYS)
def test_a_test_key_takes_test_events_and_refuses_live_ones(world, settings, monkeypatch, key):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    world.set_row(stripe_customer_id="cus_1")
    assert post_event(world, monkeypatch, changed(True), stripe_sub(price="price_ten_m")).status_code == 500
    assert world.row().plan == "premium"
    assert post_event(world, monkeypatch, changed(False), stripe_sub(price="price_ten_m")).status_code == 200
    assert world.row().plan == "tennis_monthly"


def test_people_who_pay_keep_the_portal_while_sales_are_closed(world, settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_live_x")
    monkeypatch.setattr(settings, "paid_launch", False)
    live_row(world)
    assert world.client.post("/billing/create-portal-session").status_code == 200
    [(kind, params)] = world.calls
    assert kind == "portal" and set(params) == {"customer", "return_url"}  # no flow that starts or switches a plan


def test_launch_check_names_an_unusual_key_as_the_problem(settings, monkeypatch):  # noqa: F811
    from app import launch_check

    for plan in PLANS.values():
        monkeypatch.setattr(settings, plan.price_setting, "")
    monkeypatch.setattr(launch_check, "get_settings", lambda: settings)
    for key in TEST_KEYS + LIVE_KEYS + UNUSUAL:
        monkeypatch.setattr(settings, "stripe_secret_key", key)
        ok, line = next(iter(launch_check.checks()))
        assert ok is (key in TEST_KEYS + LIVE_KEYS)
        assert line.startswith(f"Stripe key mode: {'test' if key in TEST_KEYS else 'live'}")


def test_one_place_in_the_api_can_start_a_sale():
    """The guard sits on the checkout route. Anything new that can charge
    somebody has to be added here on purpose, with a guard of its own."""
    sells = re.compile(r"(Session|Subscription|SubscriptionSchedule|PaymentIntent|PaymentLink|Invoice|InvoiceItem|Charge|"
                       r"Quote|Order|SetupIntent)\.(create|pay|resume|accept|confirm|migrate|send_invoice|finalize_invoice)")
    found, callers, raw = [], [], []
    for path in sorted(Path(app.__file__).parent.rglob("*.py")):
        if "tests" in path.parts:
            continue
        text = path.read_text()
        found += [f"{path.name}:{m.group(0)}" for m in sells.finditer(text)]
        raw += [path.name for _ in re.finditer(r"api\.stripe\.com|raw_request|StripeClient|line_items=|items=\[", text)]
        for fn in ast.walk(ast.parse(text)):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                callers += [fn.name for n in ast.walk(fn) if isinstance(n, ast.Call)
                            and ast.unparse(n.func).endswith(("stripe_service.create_checkout_session", "_open_checkout"))]
    assert sorted(found) == ["stripe_service.py:Session.create", "stripe_service.py:Session.create"]  # checkout, portal
    assert sorted(callers) == ["_open_checkout", "create_checkout_session"] and raw == []
