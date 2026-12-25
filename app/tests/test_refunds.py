"""A full refund ends access (Doyle, 2026-12-25).

Full means everything paid for the current period came back, in one refund or
several. The subscription is then canceled in Stripe, so nobody is billed
again without having access, and founder pricing ends as with any other end.
Stripe is the stateful fake in test_billing.py.
"""

import time

import pytest
import stripe

from test_billing import (  # noqa: F401  (settings and world are fixtures)
    DAY, World, checkout_params, live_row, missing, post_event, settings, stripe_sub, world,
)

EVENTS = ["charge.refunded", "refund.created", "refund.updated"]


def start(w, sid="sub_1", price="price_pro_m", plan="pro_monthly", days_ago=5, amount=1499, **kw):
    """A payer partway through a period, and the payment for it."""
    now = int(time.time())
    s = stripe_sub(sid=sid, price=price, end=now + (30 - days_ago) * DAY, end_on_item=True,
                   created=now - days_ago * DAY, **kw)
    s["items"]["data"][0]["current_period_start"] = now - days_ago * DAY
    w.stripe_subs[sid] = s
    if plan:
        live_row(w, sid=sid, plan=plan)
    return w.stripe.bill(sid, now - days_ago * DAY, amount)


def tell(w, monkeypatch, refund, kind="charge.refunded"):
    obj = refund if kind.startswith("refund.") else {
        "id": "ch_1", "object": "charge", "payment_intent": refund["payment_intent"], "customer": "cus_1"}
    return post_event(w, monkeypatch, {"id": "evt", "type": kind, "data": {"object": obj}}, None)


def state(w):
    got = w.client.get("/billing/entitlements").json()
    return got["products"], got["status"], got["founder"]


OPEN, OVER = (["pro"], "active", True), ([], "canceled", False)


@pytest.mark.parametrize("kind", EVENTS)
def test_a_full_refund_ends_access_and_billing(world, monkeypatch, kind):  # noqa: F811
    intent = start(world)
    r = tell(world, monkeypatch, world.stripe.refund(intent), kind)
    assert r.status_code == 200, r.text
    assert state(world) == OVER and world.stripe.canceled == ["sub_1"]
    # They can buy again, at full price: the normal rule for an ended one.
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 200
    assert "discounts" not in checkout_params(world)


def test_partial_refunds_count_only_once_they_add_up(world, monkeypatch):  # noqa: F811
    intent = start(world, amount=1499)
    for amount in (500, 998):
        assert tell(world, monkeypatch, world.stripe.refund(intent, amount)).status_code == 200
        assert state(world) == OPEN and world.stripe.canceled == []
    tell(world, monkeypatch, world.stripe.refund(intent, 1))
    assert state(world) == OVER and world.stripe.canceled == ["sub_1"]


def test_a_refund_for_an_earlier_period_changes_nothing(world, monkeypatch):  # noqa: F811
    start(world)
    old = world.stripe.bill("sub_1", int(time.time()) - 35 * DAY)
    tell(world, monkeypatch, world.stripe.refund(old))
    assert state(world) == OPEN and world.stripe.canceled == []


def test_nor_does_one_while_the_new_period_is_still_unpaid(world, monkeypatch):  # noqa: F811
    old = start(world, days_ago=40)
    now = int(time.time())
    s = world.stripe_subs["sub_1"]
    s["status"], s["items"]["data"][0]["current_period_start"] = "past_due", now - DAY
    world.stripe.bill("sub_1", now - DAY, status="open")
    tell(world, monkeypatch, world.stripe.refund(old))
    assert state(world) == (["pro"], "past_due", True) and world.stripe.canceled == []


def test_a_plan_switch_in_the_period_is_part_of_what_was_paid(world, monkeypatch):  # noqa: F811
    first = start(world)
    extra = world.stripe.bill("sub_1", int(time.time()) - DAY, 3000)  # moved up to the bundle
    tell(world, monkeypatch, world.stripe.refund(extra))
    assert state(world)[0] and world.stripe.canceled == []
    tell(world, monkeypatch, world.stripe.refund(first))
    assert state(world) == OVER


def test_nothing_paid_is_nothing_to_refund(world, monkeypatch):  # noqa: F811
    start(world, amount=0)
    world.stripe.bill("sub_1", int(time.time()) - DAY, 700)
    [other] = [i["paid_with"] for i in world.stripe.invoices.values() if i["total"] == 700]
    tell(world, monkeypatch, world.stripe.refund(other, 0))
    assert state(world) == OPEN


@pytest.mark.parametrize("status", ["pending", "requires_action", "failed", "canceled"])
def test_money_that_has_not_gone_back_ends_nothing(world, monkeypatch, status):  # noqa: F811
    refund = world.stripe.refund(start(world), status=status)
    for kind in EVENTS:
        assert tell(world, monkeypatch, refund, kind).status_code == 200
    assert state(world) == OPEN and world.stripe.canceled == []
    refund["status"] = "succeeded"  # a pending one goes through later
    tell(world, monkeypatch, refund, "refund.updated")
    assert state(world) == OVER


@pytest.mark.parametrize("status,kind", [("failed", "refund.failed"), ("canceled", "refund.updated")])
def test_a_refund_that_bounces_after_ending_access_calls_a_person(
        world, monkeypatch, caplog, status, kind):  # noqa: F811
    refund = world.stripe.refund(start(world))
    tell(world, monkeypatch, refund)
    assert "did not reach" not in caplog.text
    refund["status"] = status
    assert tell(world, monkeypatch, refund, kind).status_code == 200
    # A canceled subscription cannot be brought back, so nothing is guessed.
    assert state(world) == OVER
    assert "ALERT refund re_1 did not reach user" in caplog.text


def test_replays_and_any_order_end_in_the_same_place(world, monkeypatch):  # noqa: F811
    refund = world.stripe.refund(start(world, plan=None))
    world.set_row(stripe_customer_id="cus_1")  # the refund is the first we hear of it
    done = {"id": "evt", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_1", "mode": "subscription", "subscription": "sub_1", "customer": "cus_1"}}}
    deleted = {"id": "evt", "type": "customer.subscription.deleted",
               "data": {"object": {"id": "sub_1", "customer": "cus_1"}}}
    for _ in range(2):
        for send in (lambda: tell(world, monkeypatch, refund), lambda: post_event(world, monkeypatch, done, None),
                     lambda: post_event(world, monkeypatch, deleted, None),
                     lambda: tell(world, monkeypatch, refund, "refund.updated")):
            assert send().status_code == 200
            got = world.client.get("/billing/entitlements").json()
            assert (got["products"], got["founder"]) == ([], False)
    assert world.stripe.canceled == ["sub_1"]  # once


def test_a_cancel_that_fails_is_retried_and_a_lost_reply_is_fine(world, monkeypatch):  # noqa: F811
    refund = world.stripe.refund(start(world))
    real = stripe.Subscription.cancel

    def down(sid, **kw):
        raise stripe.APIConnectionError("down")
    monkeypatch.setattr(stripe.Subscription, "cancel", staticmethod(down))
    assert tell(world, monkeypatch, refund).status_code == 500
    assert state(world) == OPEN  # nothing half-applied; Stripe sends it again

    def lost_reply(sid, **kw):
        real(sid, **kw)
        raise missing("subscription")
    monkeypatch.setattr(stripe.Subscription, "cancel", staticmethod(lost_reply))
    assert tell(world, monkeypatch, refund).status_code == 200
    assert state(world) == OVER


def test_a_cancel_stripe_refuses_is_not_taken_for_done(world, monkeypatch):  # noqa: F811
    refund = world.stripe.refund(start(world))

    def refuse(sid, **kw):
        raise stripe.InvalidRequestError("locked", "id")
    monkeypatch.setattr(stripe.Subscription, "cancel", staticmethod(refuse))
    assert tell(world, monkeypatch, refund).status_code == 500 and state(world) == OPEN


def test_a_lost_refund_event_heals_at_checkout(world):  # noqa: F811
    intent = start(world)

    def buy():
        return world.client.post("/billing/create-checkout-session", json={"plan": "tennis_monthly"})
    world.stripe.refund(intent, 100)
    assert buy().status_code == 409 and world.stripe.canceled == []  # partial: still theirs
    world.stripe.refund(intent, 1399)
    assert buy().status_code == 200
    assert world.stripe.canceled == ["sub_1"] and state(world) == OVER
    assert "discounts" not in checkout_params(world)


def test_refunding_a_duplicate_keeps_the_other_and_founder_pricing(world, monkeypatch):  # noqa: F811
    start(world, plan=None, days_ago=6)
    twice = start(world, sid="sub_2", days_ago=5)
    tell(world, monkeypatch, world.stripe.refund(twice))
    assert world.stripe.canceled == ["sub_2"] and state(world) == OPEN
    assert world.row().stripe_subscription_id == "sub_1"


def test_a_refund_in_another_currency_is_left_to_a_person(world, monkeypatch, caplog):  # noqa: F811
    refund = world.stripe.refund(start(world))
    refund["currency"] = "eur"
    tell(world, monkeypatch, refund)
    assert state(world) == OPEN and "ALERT refund re_1 is in another currency" in caplog.text


def test_refunds_that_are_not_ours_are_left_alone(world, monkeypatch, caplog):  # noqa: F811
    start(world)
    # Another business on the same Stripe account, and a payment for no subscription.
    theirs = world.stripe.bill("sub_theirs", int(time.time()))
    world.stripe.invoices["in_2"]["customer"] = "cus_theirs"
    world.stripe_subs["sub_theirs"] = stripe_sub(sid="sub_theirs", customer="cus_theirs")
    assert tell(world, monkeypatch, world.stripe.refund(theirs)).status_code == 200
    assert tell(world, monkeypatch, {"payment_intent": "pi_nobody"}).status_code == 200
    assert tell(world, monkeypatch, {"payment_intent": None}).status_code == 200
    assert world.stripe.canceled == [] and state(world) == OPEN and "ALERT" not in caplog.text
