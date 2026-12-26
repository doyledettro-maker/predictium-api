"""Disputes (Doyle, 2026-12-25).

While one is open they keep access and the plan does not renew. Lost, it is a
full refund, by the same rules. Won, the plan still ends when its paid period
does. Stripe is the stateful fake in test_billing.py.
"""

import ast
import time
from pathlib import Path

import pytest
import stripe

from test_billing import (  # noqa: F401  (settings and world are fixtures)
    DAY, checkout_params, live_row, post_event, settings, stripe_sub, world,
)
from test_billing_races import on_postgres, pg, together  # noqa: F401
from test_refunds import OPEN, OVER, monthly_to_annual, start, state, tell

import app
from app.services.stripe_service import DISPUTE_MARK, stripe_service

EVENTS = [f"charge.dispute.{e}" for e in
          ("created", "updated", "closed", "funds_withdrawn", "funds_reinstated")]
STILL_OPEN = ["needs_response", "under_review", "appeal_needs_response", "appeal_under_review", "a_new_status"]
NOT_ONE = ["warning_needs_response", "warning_under_review", "warning_closed", "prevented"]


def send(w, monkeypatch, dispute, kind="charge.dispute.created", **seen):  # noqa: F811
    """The event, with the dispute as it was when Stripe made the event."""
    return post_event(w, monkeypatch, {"id": "evt", "type": kind, "data": {"object": {**dispute, **seen}}}, None)


def updated(w, monkeypatch, sid="sub_1"):  # noqa: F811
    return post_event(w, monkeypatch, {"id": "evt", "type": "customer.subscription.updated",
                                       "data": {"object": {"id": sid, "customer": "cus_1"}}}, None)


def renews(w, sid="sub_1"):  # noqa: F811
    return not w.stripe.subs[sid].get("cancel_at_period_end")


def period_ends(w, monkeypatch, sid="sub_1"):  # noqa: F811
    w.stripe_subs[sid].update(status="canceled", ended_at=int(time.time()))
    return post_event(w, monkeypatch, {"id": "evt", "type": "customer.subscription.deleted",
                                       "data": {"object": {"id": sid, "customer": "cus_1"}}}, None)


def buy(w):  # noqa: F811
    return w.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"})


# --- open, won, lost -----------------------------------------------------------


@pytest.mark.parametrize("kind", EVENTS)
@pytest.mark.parametrize("status", STILL_OPEN + ["won"])
def test_an_open_or_won_dispute_keeps_access_and_stops_the_renewal(world, monkeypatch, caplog, status, kind):  # noqa: F811
    dispute = world.stripe.dispute(start(world), status=status)
    for _ in range(3):
        assert send(world, monkeypatch, dispute, kind).status_code == 200
    assert state(world) == OPEN and not renews(world) and world.stripe.canceled == []
    assert world.stripe.changed == ["sub_1"]  # once, and one ALERT for it
    assert caplog.text.count("ALERT") == caplog.text.count("ALERT dispute dp_1 on sub_1") == 1


def test_won_the_plan_still_ends_with_its_period_and_so_does_founder_pricing(world, monkeypatch):  # noqa: F811
    dispute = world.stripe.dispute(start(world))
    send(world, monkeypatch, dispute)
    dispute["status"] = "won"
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    assert state(world) == OPEN and not renews(world)
    period_ends(world, monkeypatch)
    assert state(world) == OVER
    assert buy(world).status_code == 200 and "discounts" not in checkout_params(world)


@pytest.mark.parametrize("kind", EVENTS)
def test_a_lost_dispute_is_a_full_refund(world, monkeypatch, caplog, kind):  # noqa: F811
    # Whichever event comes first, and also when it opens as lost.
    dispute = world.stripe.dispute(start(world), status="lost")
    for _ in range(2):
        assert send(world, monkeypatch, dispute, kind).status_code == 200
        assert state(world) == OVER and world.stripe.canceled == ["sub_1"]
    assert "ALERT lost dispute" not in caplog.text
    assert buy(world).status_code == 200 and "discounts" not in checkout_params(world)


def test_what_stripe_shows_now_counts_not_what_the_event_says(world, monkeypatch, caplog):  # noqa: F811
    dispute = world.stripe.dispute(start(world), status="under_review")
    send(world, monkeypatch, dispute, "charge.dispute.closed", status="lost")
    assert state(world) == OPEN and not renews(world) and "ALERT lost" not in caplog.text
    dispute["status"] = "lost"
    send(world, monkeypatch, dispute, "charge.dispute.created", status="needs_response")
    assert state(world) == OVER
    # Late events for one that is over change nothing, nor does a late win.
    for status in ("needs_response", "won", "appeal_needs_response"):
        dispute["status"] = status
        for kind in EVENTS:
            assert send(world, monkeypatch, dispute, kind).status_code == 200
        assert state(world) == OVER and world.stripe.canceled == ["sub_1"]


@pytest.mark.parametrize("status", NOT_ONE)
def test_an_inquiry_or_a_prevented_one_is_not_a_dispute(world, monkeypatch, caplog, status):  # noqa: F811
    dispute = world.stripe.dispute(start(world), status=status)
    for kind in EVENTS:
        assert send(world, monkeypatch, dispute, kind).status_code == 200
    assert buy(world).status_code == 409
    assert state(world) == OPEN and renews(world) and world.stripe.changed == [] and "ALERT" not in caplog.text
    dispute["status"] = "needs_response"  # the bank goes ahead after all
    send(world, monkeypatch, dispute, "charge.dispute.updated")
    assert state(world) == OPEN and not renews(world)


def test_an_early_fraud_warning_changes_nothing(world, monkeypatch, caplog):  # noqa: F811
    intent = start(world)
    assert post_event(world, monkeypatch, {"id": "evt", "type": "radar.early_fraud_warning.created", "data": {
        "object": {"id": "issfr_1", "charge": f"ch_{intent}", "payment_intent": intent}}}, None).status_code == 200
    assert state(world) == OPEN and renews(world) and "ALERT" not in caplog.text


# --- how much, and for what ----------------------------------------------------


def test_a_partial_dispute_lost_is_a_partial_refund(world, monkeypatch, caplog):  # noqa: F811
    intent = start(world)
    dispute = world.stripe.dispute(intent, 500, status="lost")
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    assert state(world) == OPEN and not renews(world) and world.stripe.canceled == []
    assert "ALERT lost dispute dp_1 on sub_1" in caplog.text
    tell(world, monkeypatch, world.stripe.refund(intent, 999))  # and we refund the rest
    assert state(world) == OVER


def test_a_dispute_on_a_payment_partly_refunded_before(world, monkeypatch):  # noqa: F811
    intent = start(world)
    tell(world, monkeypatch, world.stripe.refund(intent, 500))
    dispute = world.stripe.dispute(intent, 999)
    send(world, monkeypatch, dispute)
    assert state(world) == OPEN and not renews(world)
    dispute["status"] = "lost"
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    assert state(world) == OVER


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.parametrize("status", ["needs_response", "lost", "won"])
def test_a_dispute_on_a_payment_already_refunded(world, monkeypatch, caplog, status, told):  # noqa: F811
    refund = world.stripe.refund(start(world))
    if told:
        tell(world, monkeypatch, refund)
    dispute = world.stripe.dispute(refund["payment_intent"], status=status)
    send(world, monkeypatch, dispute)
    assert state(world) == OVER and world.stripe.canceled == ["sub_1"] and world.stripe.changed == []
    assert "ALERT dispute dp_1 on sub_1, which has already ended" in caplog.text


def test_a_dispute_on_an_older_payment(world, monkeypatch, caplog):  # noqa: F811
    start(world)
    old = world.stripe.bill("sub_1", int(time.time()) - 35 * DAY)
    dispute = world.stripe.dispute(old)
    send(world, monkeypatch, dispute)
    assert state(world) == OPEN and not renews(world)
    dispute["status"] = "lost"
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    # This period is still paid for: the same as a refund for an earlier one.
    assert state(world) == OPEN and not renews(world) and world.stripe.canceled == []
    assert "ALERT lost dispute dp_1 on sub_1" in caplog.text


@pytest.mark.parametrize("which", [0, 1])
def test_after_a_plan_change_a_person_decides(world, monkeypatch, caplog, which):  # noqa: F811
    dispute = world.stripe.dispute(monthly_to_annual(world)[which], status="lost")
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    assert state(world)[0] == ["tennis"] and not renews(world) and world.stripe.canceled == []
    assert caplog.text.count("ALERT lost dispute") == 1
    # The same at checkout: still theirs, still nothing guessed.
    assert buy(world).status_code == 409 and world.stripe.canceled == []


@pytest.mark.parametrize("status", ["needs_response", "lost", "won"])
def test_a_dispute_on_a_subscription_that_ended_leaves_the_new_one_alone(world, monkeypatch, caplog, status):  # noqa: F811
    now = int(time.time())
    old = start(world, sid="sub_old", days_ago=60)
    world.stripe_subs["sub_old"].update(status="canceled", ended_at=now - 30 * DAY)
    start(world, sid="sub_new")
    dispute = world.stripe.dispute(old, status=status)
    for kind in EVENTS:
        assert send(world, monkeypatch, dispute, kind).status_code == 200
    assert buy(world).status_code == 409
    assert state(world)[:2] == OPEN[:2] and renews(world, "sub_new") and world.stripe.canceled == []
    assert caplog.text.count("ALERT") == 1 and "dp_1 on sub_old, which has already ended" in caplog.text


def test_another_currency_is_left_to_a_person(world, monkeypatch, caplog):  # noqa: F811
    dispute = world.stripe.dispute(start(world), status="lost", currency="eur")
    send(world, monkeypatch, dispute)
    assert state(world) == OPEN and not renews(world) and "ALERT lost dispute dp_1" in caplog.text


# --- two at once ----------------------------------------------------------------


def test_two_disputes_on_one_payment_add_up(world, monkeypatch, caplog):  # noqa: F811
    intent = start(world)
    first, second = world.stripe.dispute(intent, 500), world.stripe.dispute(intent, 999)
    send(world, monkeypatch, first)
    send(world, monkeypatch, second)
    assert caplog.text.count("ALERT dispute dp_1, dp_2 on sub_1") == 1
    first["status"] = "lost"
    send(world, monkeypatch, first, "charge.dispute.closed")
    assert state(world) == OPEN and not renews(world)
    second["status"] = "lost"
    send(world, monkeypatch, second, "charge.dispute.closed")
    assert state(world) == OVER and world.stripe.canceled == ["sub_1"]


def test_one_won_and_one_lost_on_two_payments_of_the_period(world, monkeypatch, caplog):  # noqa: F811
    first, extra = start(world), world.stripe.bill("sub_1", int(time.time()) - DAY, 3000)
    a, b = world.stripe.dispute(first), world.stripe.dispute(extra)
    send(world, monkeypatch, a)
    send(world, monkeypatch, b)
    assert "ALERT dispute dp_1 on" in caplog.text and "ALERT dispute dp_2 on" in caplog.text
    a["status"], b["status"] = "won", "lost"
    for d in (a, b):
        send(world, monkeypatch, d, "charge.dispute.closed")
    assert state(world) == OPEN and not renews(world) and world.stripe.canceled == []


def test_an_inquiry_beside_a_real_one_changes_nothing_about_it(world, monkeypatch):  # noqa: F811
    intent = start(world)
    world.stripe.dispute(intent, status="lost")
    inquiry = world.stripe.dispute(intent, status="warning_closed")
    send(world, monkeypatch, inquiry)  # the first event we get is the other one's
    assert state(world) == OVER


def test_disputing_a_duplicate_touches_only_that_one(world, monkeypatch):  # noqa: F811
    start(world, plan=None, days_ago=6)
    dispute = world.stripe.dispute(start(world, sid="sub_2", days_ago=5))
    send(world, monkeypatch, dispute)
    assert renews(world, "sub_1") and not renews(world, "sub_2")
    dispute["status"] = "lost"
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    assert world.stripe.canceled == ["sub_2"] and state(world) == OPEN


# --- past due --------------------------------------------------------------------


def past_due(w, days=1, period=30):  # noqa: F811
    """Their renewal failed `days` ago. Returns the last payment that worked."""
    old, now = start(w, days_ago=days + period), int(time.time())
    s = w.stripe_subs["sub_1"]
    s["status"] = "past_due"
    s["items"]["data"][0].update(current_period_start=now - days * DAY, current_period_end=now + (period - days) * DAY)
    w.stripe.bill("sub_1", now - days * DAY, status="open")
    return old


def test_past_due_we_stop_charging_the_card_and_access_runs_as_before(world, monkeypatch):  # noqa: F811
    dispute = world.stripe.dispute(past_due(world))
    for _ in range(2):
        send(world, monkeypatch, dispute)
    assert state(world) == (["pro"], "past_due", True)
    assert not renews(world) and world.stripe.invoices["in_2"]["auto_advance"] is False
    assert world.stripe.changed == ["sub_1", "in_2"]
    dispute["status"] = "lost"  # nothing was paid for this period, so nothing of it came back
    send(world, monkeypatch, dispute, "charge.dispute.closed")
    assert state(world) == (["pro"], "past_due", True) and world.stripe.canceled == []


def test_a_retry_we_could_not_stop_is_asked_for_again(world, monkeypatch, caplog):  # noqa: F811
    dispute, real = world.stripe.dispute(past_due(world)), stripe.Invoice.modify

    def down(iid, **kw):
        raise stripe.APIConnectionError("down")
    monkeypatch.setattr(stripe.Invoice, "modify", staticmethod(down))
    assert send(world, monkeypatch, dispute).status_code == 500
    monkeypatch.setattr(stripe.Invoice, "modify", real)
    assert send(world, monkeypatch, dispute).status_code == 200
    assert world.stripe.invoices["in_2"]["auto_advance"] is False
    assert caplog.text.count("ALERT dispute dp_1") == 1  # said once, although the first try failed


def test_a_card_that_fails_without_a_dispute_is_still_retried(world, monkeypatch):  # noqa: F811
    past_due(world)
    updated(world, monkeypatch)
    assert buy(world).status_code == 409
    assert world.stripe.changed == [] and world.stripe.invoices["in_2"]["auto_advance"] is True


def test_only_open_invoices_are_touched(world, monkeypatch):  # noqa: F811
    dispute = world.stripe.dispute(past_due(world))
    for status in ("draft", "uncollectible", "void", "paid"):
        world.stripe.bill("sub_1", int(time.time()) - 3600, status=status)
        world.stripe.invoices[f"in_{len(world.stripe.invoices)}"]["auto_advance"] = True
    assert send(world, monkeypatch, dispute).status_code == 200
    assert world.stripe.changed == ["sub_1", "in_2"]


def test_keep_leaves_the_retries_running(world, monkeypatch):  # noqa: F811
    dispute = world.stripe.dispute(past_due(world, days=25, period=365))
    world.stripe_subs["sub_1"]["metadata"] = {DISPUTE_MARK: "keep"}
    send(world, monkeypatch, dispute)
    assert buy(world).status_code == 409  # and nothing is ended behind their back
    assert world.stripe.invoices["in_2"]["auto_advance"] is True and world.stripe.invoices["in_2"]["status"] == "open"
    assert renews(world) and world.stripe.canceled == []


def stranded(w, monkeypatch, told=True, days=25):  # noqa: F811
    """An annual renewal unpaid for 25 days, and then a dispute."""
    dispute = w.stripe.dispute(past_due(w, days=days, period=365))
    if told:
        assert send(w, monkeypatch, dispute).status_code == 200
        assert w.stripe.invoices["in_2"]["status"] == "open" and w.stripe.canceled == []  # still theirs to pay


@pytest.mark.parametrize("told", [True, False])
def test_an_unpaid_annual_renewal_does_not_strand_anyone(world, monkeypatch, told):  # noqa: F811
    stranded(world, monkeypatch, told)
    assert world.client.get("/billing/entitlements").json()["products"] == ([] if told else ["pro"])
    assert buy(world).status_code == 200
    # The old invoice can never be paid beside the new plan.
    assert world.stripe.invoices["in_2"]["status"] == "void" and world.stripe.canceled == ["sub_1"]
    assert "discounts" not in checkout_params(world) and state(world) == OVER


def test_every_unpaid_invoice_is_voided_the_current_one_last(world, monkeypatch):  # noqa: F811
    stranded(world, monkeypatch)
    world.stripe.bill("sub_1", int(time.time()) - 24 * DAY, status="uncollectible")
    world.stripe.changed.clear()
    assert buy(world).status_code == 200
    assert world.stripe.changed == ["in_2", "in_3"]


def test_within_the_allowance_the_plan_is_left_to_be_paid(world, monkeypatch):  # noqa: F811
    stranded(world, monkeypatch, days=20)
    assert buy(world).status_code == 409
    assert world.stripe.invoices["in_2"]["status"] == "open" and world.stripe.canceled == []


def test_where_past_due_opens_nothing_there_is_no_allowance_to_wait_for(world, settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "past_due_grants_access", False)
    stranded(world, monkeypatch, days=2)
    assert buy(world).status_code == 200 and world.stripe.invoices["in_2"]["status"] == "void"


def test_without_a_dispute_an_unpaid_renewal_stays_stripes_to_end(world):  # noqa: F811
    past_due(world, days=25, period=365)
    assert buy(world).status_code == 409 and world.stripe.changed == world.stripe.canceled == []


@pytest.mark.parametrize("paid_now", [True, False])
def test_an_invoice_stripe_will_not_void(world, monkeypatch, paid_now):  # noqa: F811
    stranded(world, monkeypatch)

    def refuse(iid):
        if paid_now:  # they paid it in the portal a second ago
            world.stripe.invoices[iid].update(status="paid", paid_with="pi_late")
            world.stripe_subs["sub_1"]["status"] = "active"
        raise stripe.InvalidRequestError("not open", "id")
    monkeypatch.setattr(stripe.Invoice, "void_invoice", staticmethod(refuse))
    assert buy(world).status_code == (409 if paid_now else 503)
    assert world.stripe.sessions == {} and world.stripe.canceled == []  # nothing sold beside it
    assert state(world)[:2] == ((["pro"], "active") if paid_now else ([], "past_due"))


@pytest.mark.parametrize("seen,alert", [
    ({"amount_paid": 500}, True), ({"intent_status": "processing"}, False), ({"intent_status": "succeeded"}, False)])
def test_an_invoice_money_has_come_for_is_never_voided(world, monkeypatch, caplog, seen, alert):  # noqa: F811
    stranded(world, monkeypatch)
    # A second one, newer and untouched: neither may go while the other cannot.
    world.stripe.bill("sub_1", int(time.time()) - 24 * DAY, status="open")
    world.stripe.invoices["in_3" if alert else "in_2"].update(seen)
    world.stripe.changed.clear()
    caplog.clear()
    for _ in range(2):
        assert buy(world).status_code == 503
    assert [world.stripe.invoices[i]["status"] for i in ("in_2", "in_3")] == ["open", "open"]
    assert world.stripe.sessions == {} and world.stripe.canceled == [] and state(world)[:2] == ([], "past_due")
    assert ("mark the invoice uncollectible" in caplog.text and "ALERT invoice in_3 on sub_1" in caplog.text) is alert
    assert alert or "ALERT" not in caplog.text
    if not alert:  # the payment then fails: they can buy again
        world.stripe.invoices["in_2"]["intent_status"] = "requires_payment_method"
        assert buy(world).status_code == 200 and world.stripe.canceled == ["sub_1"]


def test_a_payment_that_was_processing_and_goes_through_is_theirs(world, monkeypatch):  # noqa: F811
    stranded(world, monkeypatch)
    world.stripe.invoices["in_2"]["intent_status"] = "processing"
    assert buy(world).status_code == 503
    world.stripe.invoices["in_2"].update(status="paid", amount_paid=1499, paid_with="pi_late")
    world.stripe_subs["sub_1"]["status"] = "active"
    assert buy(world).status_code == 409 and state(world)[:2] == (["pro"], "active")


def test_an_invoice_with_a_paid_part_is_not_voided(world, monkeypatch):  # noqa: F811
    stranded(world, monkeypatch)
    page = stripe.ListObject.construct_from({"object": "list", "data": [
        {"id": "inpay", "status": "paid", "payment": {"type": "payment_record", "payment_record": "pr_1"}}]}, "x")
    monkeypatch.setattr(stripe.InvoicePayment, "list", staticmethod(lambda **kw: page))
    assert buy(world).status_code == 503 and world.stripe.invoices["in_2"]["status"] == "open"


@pytest.mark.parametrize("payment", [
    {"type": "payment_intent", "payment_intent": "pi_1"},  # only the id
    {"type": "payment_intent", "payment_intent": {"id": "pi_1"}},
    {"type": "payment_intent", "payment_intent": {"id": "pi_1", "status": "a_new_status"}},
    {"type": "payment_intent", "payment_intent": {"id": "pi_1", "status": "requires_capture"}},
    {"type": "charge", "charge": "ch_1"}])
def test_a_payment_we_cannot_read_may_be_money_on_its_way(world, monkeypatch, payment):  # noqa: F811
    stranded(world, monkeypatch)
    world.stripe.changed.clear()
    page = stripe.ListObject.construct_from(
        {"object": "list", "data": [{"id": "inpay", "status": "open", "payment": payment}]}, "x")
    monkeypatch.setattr(stripe.InvoicePayment, "list", staticmethod(lambda **kw: page))
    assert buy(world).status_code == 503
    assert world.stripe.changed == world.stripe.canceled == [] and world.stripe.sessions == {}


@pytest.mark.parametrize("status", ["requires_payment_method", "requires_confirmation", "requires_action", "canceled"])
def test_a_payment_that_moved_no_money_does_not_stop_them(world, monkeypatch, status):  # noqa: F811
    stranded(world, monkeypatch)
    world.stripe.invoices["in_2"]["intent_status"] = status
    assert buy(world).status_code == 200 and world.stripe.invoices["in_2"]["status"] == "void"


def test_drafts_are_never_voided_and_never_counted(world, monkeypatch):  # noqa: F811
    stranded(world, monkeypatch)
    now = int(time.time())
    world.stripe.bill("sub_1", now - DAY, status="draft")
    asked, real = [], stripe.Invoice.void_invoice
    monkeypatch.setattr(stripe.Invoice, "void_invoice", staticmethod(lambda iid: asked.append(iid) or real(iid)))
    # Beside a voided one a draft does not keep the old plan alive.
    assert buy(world).status_code == 200 and world.stripe.canceled == ["sub_1"]
    assert [i["status"] for i in world.stripe.invoices.values()] == ["paid", "void", "draft"]
    assert asked == ["in_2"]  # Stripe is not even asked about the draft


def test_a_draft_alone_ends_nothing(world, monkeypatch):  # noqa: F811
    # The hour after a renewal: only the draft is there for the new period.
    dispute, now = world.stripe.dispute(start(world, days_ago=30)), int(time.time())
    world.stripe_subs["sub_1"]["items"]["data"][0].update(current_period_start=now - 600, current_period_end=now + 30 * DAY)
    world.stripe.bill("sub_1", now - 600, status="draft")
    send(world, monkeypatch, dispute)
    assert buy(world).status_code == 409
    assert state(world) == OPEN and world.stripe.canceled == [] and world.stripe.invoices["in_2"]["status"] == "draft"


@pytest.mark.parametrize("by", ["an event", "a checkout"])
def test_a_run_cut_short_between_void_and_cancel_is_finished(world, monkeypatch, by):  # noqa: F811
    stranded(world, monkeypatch)
    real = stripe.Subscription.cancel

    def down(sid, **kw):
        raise stripe.APIConnectionError("down")
    monkeypatch.setattr(stripe.Subscription, "cancel", staticmethod(down))
    assert buy(world).status_code == 503 and world.stripe.sessions == {}
    assert world.stripe_subs["sub_1"]["status"] == "active"  # as Stripe would show it
    monkeypatch.setattr(stripe.Subscription, "cancel", real)
    assert (updated(world, monkeypatch) if by == "an event" else buy(world)).status_code == 200
    assert world.stripe.canceled == ["sub_1"] and state(world) == OVER


def test_a_voided_invoice_beside_a_paid_one_ends_nothing(world, monkeypatch):  # noqa: F811
    dispute = world.stripe.dispute(start(world))
    world.stripe.bill("sub_1", int(time.time()) - DAY, status="void")  # a plan change that was never paid
    send(world, monkeypatch, dispute)
    updated(world, monkeypatch)
    assert buy(world).status_code == 409 and state(world) == OPEN and world.stripe.canceled == []


# --- events lost, choices made elsewhere ------------------------------------------


@pytest.mark.parametrize("status", ["needs_response", "won"])
def test_a_dispute_nobody_told_us_about_is_found_at_checkout(world, caplog, status):  # noqa: F811
    world.stripe.dispute(start(world), status=status)
    for _ in range(2):
        assert buy(world).status_code == 409
    assert state(world) == OPEN and not renews(world) and world.stripe.changed == ["sub_1"]
    assert caplog.text.count("ALERT dispute dp_1 on sub_1") == 1


def test_a_lost_one_nobody_told_us_about_ends_it_at_checkout(world):  # noqa: F811
    world.stripe.dispute(start(world), status="lost")
    assert buy(world).status_code == 200
    assert world.stripe.canceled == ["sub_1"] and "discounts" not in checkout_params(world)


def test_an_unclear_lost_one_found_at_checkout_is_named_as_such(world, caplog):  # noqa: F811
    world.stripe.dispute(monthly_to_annual(world)[1], status="lost")
    assert buy(world).status_code == 409 and "ALERT lost dispute on sub_1" in caplog.text


def test_pressing_renew_in_the_portal_does_not_bring_the_renewal_back(world, monkeypatch, caplog):  # noqa: F811
    dispute = world.stripe.dispute(start(world))
    send(world, monkeypatch, dispute)
    dispute["status"] = "won"
    monkeypatch.setattr(stripe.Dispute, "list", None)  # the note on the subscription is enough
    world.stripe_subs["sub_1"]["cancel_at_period_end"] = False
    assert updated(world, monkeypatch).status_code == 200
    assert not renews(world) and state(world) == OPEN
    assert caplog.text.count("ALERT") == 1


def test_a_person_can_let_it_renew_and_hears_of_the_next_dispute(world, monkeypatch, caplog):  # noqa: F811
    intent = start(world)
    send(world, monkeypatch, world.stripe.dispute(intent, 500))
    s = world.stripe_subs["sub_1"]
    s["metadata"][DISPUTE_MARK], s["cancel_at_period_end"] = "keep", False
    updated(world, monkeypatch)
    assert buy(world).status_code == 409 and renews(world)
    second = world.stripe.dispute(intent, 999)
    for _ in range(2):
        send(world, monkeypatch, second)
    assert renews(world) and caplog.text.count("somebody chose to keep this plan") == 2  # dp_1 noted again, then dp_2
    second["status"] = world.stripe.disputes[0]["status"] = "lost"
    send(world, monkeypatch, second, "charge.dispute.closed")
    assert state(world) == OVER  # keeping it is about renewing, not about money that went back


def test_a_plan_already_set_to_end_is_only_noted(world, monkeypatch):  # noqa: F811
    intent = start(world)
    s = world.stripe_subs["sub_1"]
    s["cancel_at"] = s["items"]["data"][0]["current_period_end"]  # how newer portals write it
    asked, real = [], stripe.Subscription.modify
    monkeypatch.setattr(stripe.Subscription, "modify", staticmethod(lambda sid, **kw: asked.append(kw) or real(sid, **kw)))
    send(world, monkeypatch, world.stripe.dispute(intent))
    assert asked == [{"metadata": {"stopped_by_dispute": "dp_1"}}]
    # A date after the next renewal would still renew.
    s = world.stripe_subs["sub_1"]
    s["cancel_at"] += 400 * DAY
    updated(world, monkeypatch)
    assert asked[1:] == [{"cancel_at_period_end": True}]


def test_many_disputes_fit_the_note(world, monkeypatch):  # noqa: F811
    intent = start(world)
    for n in range(30):
        world.stripe.dispute(intent, 1, id=f"dp_{n:024d}")
    send(world, monkeypatch, world.stripe.disputes[-1])
    assert len(world.stripe_subs["sub_1"]["metadata"][DISPUTE_MARK]) <= 500


def test_stripe_down_is_retried_and_ended_in_between_is_fine(world, monkeypatch):  # noqa: F811
    dispute, real = world.stripe.dispute(start(world)), stripe.Subscription.modify

    def down(sid, **kw):
        raise stripe.APIConnectionError("down")

    def refuse(sid, **kw):
        raise stripe.InvalidRequestError("locked", "id")

    def ended(sid, **kw):
        world.stripe_subs[sid].update(status="canceled", ended_at=int(time.time()))
        return real(sid, **kw)
    for call in (down, refuse):
        monkeypatch.setattr(stripe.Subscription, "modify", staticmethod(call))
        assert send(world, monkeypatch, dispute).status_code == 500 and state(world) == OPEN
    monkeypatch.setattr(stripe.Subscription, "modify", staticmethod(ended))
    assert send(world, monkeypatch, dispute).status_code == 200 and state(world) == OVER


def test_a_lost_reply_never_loses_the_alert(world, monkeypatch, caplog):  # noqa: F811
    dispute, real = world.stripe.dispute(start(world)), stripe.Subscription.modify

    def lost_reply(sid, **kw):
        real(sid, **kw)
        raise stripe.APIConnectionError("reply lost")
    monkeypatch.setattr(stripe.Subscription, "modify", staticmethod(lost_reply))
    assert send(world, monkeypatch, dispute).status_code == 500
    monkeypatch.setattr(stripe.Subscription, "modify", real)
    assert send(world, monkeypatch, dispute).status_code == 200
    assert not renews(world) and world.stripe.changed == ["sub_1"]
    assert "ALERT dispute dp_1 on sub_1" in caplog.text


def test_a_dispute_without_a_payment_id_is_found_by_its_charge(world, monkeypatch):  # noqa: F811
    dispute = world.stripe.dispute(start(world), payment_intent=None)
    assert send(world, monkeypatch, dispute).status_code == 200 and not renews(world)


def test_disputes_that_are_not_ours_are_left_alone(world, monkeypatch, caplog):  # noqa: F811
    start(world)
    theirs = world.stripe.bill("sub_theirs", int(time.time()))
    world.stripe.invoices["in_2"]["customer"] = "cus_theirs"
    world.stripe_subs["sub_theirs"] = stripe_sub(sid="sub_theirs", customer="cus_theirs")
    for d in (world.stripe.dispute(theirs), world.stripe.dispute("pi_nobody", 100),
              world.stripe.dispute("nobody", 100, payment_intent=None), {"id": "dp_x", "status": "lost"}):
        assert send(world, monkeypatch, d).status_code == 200
    assert world.stripe.changed == world.stripe.canceled == [] and state(world) == OPEN and "ALERT" not in caplog.text


@on_postgres
def test_events_that_land_together_act_once(pg, monkeypatch, caplog):  # noqa: F811
    dispute = pg.stripe.dispute(start(pg))
    assert send(pg, monkeypatch, {"id": "dp_x"}).status_code == 200  # sets up the signature stub
    event = stripe.Event.construct_from(
        {"id": "evt", "type": "charge.dispute.created", "data": {"object": dispute}}, "sk_test_dummy")
    monkeypatch.setattr(stripe_service, "verify_webhook_signature", lambda payload, signature: event)
    pg.stripe.slow = 0.02
    hook = ("/webhooks/stripe", {"content": b"{}", "headers": {"Stripe-Signature": "x"}})
    assert [r.status_code for r in together(pg, hook, hook, hook)] == [200] * 3
    assert pg.stripe.changed == ["sub_1"] and caplog.text.count("ALERT") == 1


# --- small gaps in the refund tests -------------------------------------------------


def test_a_starting_balance_alone_makes_a_refund_unclear(world, monkeypatch, caplog):  # noqa: F811
    intent = start(world)
    world.stripe.invoices["in_1"]["starting_balance"] = -500  # everything else about it looks plain
    tell(world, monkeypatch, world.stripe.refund(intent))
    assert state(world) == OPEN and "ALERT refund on sub_1" in caplog.text


@pytest.mark.parametrize("extra,ended", [(99, True), (100, False)])
def test_more_than_100_invoices_in_a_period_is_unclear(world, monkeypatch, caplog, extra, ended):  # noqa: F811
    intent = start(world)
    for _ in range(extra):
        world.stripe.bill("sub_1", int(time.time()) - 6 * DAY + 86400 + 60, 0)
    tell(world, monkeypatch, world.stripe.refund(intent))
    assert (state(world) == OVER) is ended and ("ALERT refund on sub_1" in caplog.text) is not ended


def test_a_payment_with_no_payment_id_is_unclear(world, monkeypatch, caplog):  # noqa: F811
    intent, real = start(world), stripe.InvoicePayment.list
    second = world.stripe.bill("sub_1", int(time.time()) - DAY, 300)

    def by_charge(**kw):
        page = real(**kw)
        for part in page["data"]:
            if part["payment"]["payment_intent"] == second:
                part["payment"] = {"type": "charge", "charge": "ch_old"}
        return page
    monkeypatch.setattr(stripe.InvoicePayment, "list", staticmethod(by_charge))
    tell(world, monkeypatch, world.stripe.refund(intent))
    assert state(world) == OPEN and world.stripe.canceled == [] and "ALERT refund on sub_1" in caplog.text


# --- the ALERT convention ------------------------------------------------------------


def _text(node):
    if isinstance(node, ast.JoinedStr):
        return _text(node.values[0]) if node.values else ""
    if isinstance(node, ast.BinOp):
        return _text(node.left)
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def test_alert_starts_an_error_line_and_is_used_for_nothing_else():
    """The Slack alarm matches `ERROR` and `ALERT` in the log (see the contract)."""
    seen = 0
    for path in Path(app.__file__).parent.rglob("*.py"):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text())
        lines = {id(n.args[0]): n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args
                 and isinstance(n.func, ast.Attribute) and getattr(n.func.value, "id", "") == "logger"}
        for call in lines.values():
            if "ALERT" in ast.unparse(call):
                assert call.func.attr == "error" and _text(call.args[0]).startswith("ALERT "), (path, call.lineno)
                seen += 1
    assert seen >= 15


def test_no_alert_names_an_email():
    for path in (p for p in Path(app.__file__).parent.rglob("*.py") if "tests" not in p.parts):
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.Call) and "ALERT" in ast.unparse(n) and getattr(n.func, "attr", "") == "error":
                assert "email" not in ast.unparse(n), (path, n.lineno)
