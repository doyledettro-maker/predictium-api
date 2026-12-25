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


def test_a_second_charge_in_the_period_is_part_of_what_was_paid(world, monkeypatch):  # noqa: F811
    first = start(world)
    extra = world.stripe.bill("sub_1", int(time.time()) - DAY, 3000)
    tell(world, monkeypatch, world.stripe.refund(extra))
    assert state(world) == OPEN and world.stripe.canceled == []
    tell(world, monkeypatch, world.stripe.refund(first))
    assert state(world) == OVER


def monthly_to_annual(w):  # noqa: F811
    """$39.99 for a month, then a switch to annual on day 2: $349.99, less
    the $37.99 left of the month, so $312.00 by card."""
    now = int(time.time())
    month = start(w, price="price_ten_y", plan="tennis_annual", days_ago=1)
    w.stripe.invoices.clear()
    month = w.stripe.bill("sub_1", now - 3 * DAY, 3999)
    return month, w.stripe.bill("sub_1", now - DAY, 31200, lines=[-3799, 34999], intent="pi_switch")


CREDIT = {
    "the $312.00 of a switch to annual": lambda w: monthly_to_annual(w)[1],
    "the month whose rest paid for the switch": lambda w: monthly_to_annual(w)[0],
    "a card part beside $35 of credit": lambda w: start_with(w, 499, total=3999, balance=-3500),
    "a $5 extra when credit paid the rest": lambda w: extra_beside_credit(w),
    "a proration line alone": lambda w: start_with(w, 1499, proration=True),
    "an invoice with more lines than we see": lambda w: start_with(w, 1499, more=True),
    "a part paid outside Stripe": lambda w: start_with(w, 1000, total=1499),
    "credit left over": lambda w: start_with(w, 1499, left=-500),
}


def start_with(w, amount, total=None, balance=0, proration=False, more=False, left=0):
    start(w)
    w.stripe.invoices.clear()
    intent = w.stripe.bill("sub_1", int(time.time()) - 5 * DAY, amount, total=total, balance=balance)
    [invoice] = w.stripe.invoices.values()
    invoice["lines"]["has_more"], invoice["ending_balance"] = more, left
    if proration:
        invoice["lines"]["data"][0]["parent"] = {"subscription_item_details": {"proration": True}}
    return intent


def extra_beside_credit(w):
    start_with(w, 0, total=3999, balance=-3999)
    return w.stripe.bill("sub_1", int(time.time()) - DAY, 500)


@pytest.mark.parametrize("case", CREDIT)
def test_where_credit_was_used_a_refund_cancels_nobody(world, monkeypatch, caplog, case):  # noqa: F811
    """Refunding all the card paid is not refunding all they paid. A person
    who may still be owed their plan keeps it until somebody has looked."""
    intent = CREDIT[case](world)
    before = state(world)
    assert before[0]
    for kind in EVENTS:
        assert tell(world, monkeypatch, world.stripe.refund(intent) if kind == EVENTS[0] else world.stripe.refunds[0],
                    kind).status_code == 200
    assert state(world) == before and world.stripe.canceled == []
    assert "ALERT refund on sub_1" in caplog.text and "Nothing was changed" in caplog.text
    # The same at checkout: still theirs, so no second subscription.
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 409
    assert world.stripe.canceled == []


def test_credit_without_a_refund_is_nobodys_business(world, caplog):  # noqa: F811
    monthly_to_annual(world)
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 409
    assert "ALERT" not in caplog.text


def test_an_unclear_refund_no_event_reported_is_found_at_checkout(world, caplog):  # noqa: F811
    world.stripe.refund(monthly_to_annual(world)[1])
    assert world.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 409
    assert world.stripe.canceled == [] and "ALERT refund on sub_1" in caplog.text


def test_one_payment_for_two_invoices_counts_once(world, monkeypatch, caplog):  # noqa: F811
    # Both in this period: $14.99 and $30.00 in one payment of $44.99.
    intent = start(world)
    world.stripe.bill("sub_1", int(time.time()) - 4 * DAY, 3000, intent=intent)
    tell(world, monkeypatch, world.stripe.refund(intent, 3000))  # counted twice it would look like all of it
    assert state(world) == OPEN and world.stripe.canceled == []
    tell(world, monkeypatch, world.stripe.refund(intent, 1499))
    assert state(world) == OVER and "ALERT" not in caplog.text


def test_a_payment_shared_with_an_earlier_period_needs_a_person(world, monkeypatch, caplog):  # noqa: F811
    intent = start(world)
    world.stripe.bill("sub_1", int(time.time()) - 35 * DAY, 1499, intent=intent)
    tell(world, monkeypatch, world.stripe.refund(intent, 1499))  # which of the two was it for?
    assert state(world) == OPEN and "ALERT refund on sub_1" in caplog.text
    tell(world, monkeypatch, world.stripe.refund(intent, 1499))  # now it is both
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
    assert state(world) == OPEN and "ALERT refund on sub_1" in caplog.text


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
