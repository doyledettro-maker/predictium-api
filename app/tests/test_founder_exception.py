"""Accounts Doyle honors as founders although they signed up after the close.

The list is a secret setting. Every id here is made up.
"""

import asyncio
import logging
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from test_billing import (  # noqa: F401  (settings is a fixture)
    LATE, SUB, World, checkout_params, settings, stripe_sub,
)
from test_founder_pricing import FOUNDER, THROTTLED, buy, changed, completed, deliver, founder

from app import main
from app.config import Settings

OTHER = "22222222-3333-4444-8555-666666666666"
MALFORMED = [
    SUB[:-1], SUB + "0", f'"{SUB}"', f"[{SUB}]", f"sub={SUB}", SUB.replace("-", ""), "a@example.com", "*", "true",
    f"{SUB};{OTHER}", "Google_100000000000000000001", SUB[:-1] + "g",
]


def listed(monkeypatch, settings, raw):  # noqa: F811
    monkeypatch.setenv("FOUNDER_EXCEPTION_SUBS", raw)
    made = Settings()
    monkeypatch.setattr(settings, "founder_exception_subs", made.founder_exception_subs)
    return made


def latecomer(monkeypatch, settings):  # noqa: F811
    return World(monkeypatch, settings, user_created_at=LATE, cognito_created_at=LATE)


@pytest.mark.parametrize("raw", [SUB, f" {SUB} ", f"{OTHER},{SUB}", f"{OTHER}, {SUB},", f"{OTHER}\n{SUB}\n"])
def test_a_listed_account_is_a_founder_everywhere(monkeypatch, settings, caplog, raw):  # noqa: F811
    assert listed(monkeypatch, settings, raw).founder_exceptions_malformed == 0
    w = latecomer(monkeypatch, settings)
    w.pool.error = THROTTLED  # its creation date does not matter, so nobody is asked
    assert founder(w) is True  # /billing/subscription and /billing/entitlements
    p = buy(w)
    assert p["discounts"] == FOUNDER and "allow_promotion_codes" not in p
    assert w.pool.requests == []
    for answer in ("/billing/subscription", "/billing/entitlements"):
        assert SUB not in w.client.get(answer).text
    assert SUB not in caplog.text.lower()


@pytest.mark.parametrize("raw", ["", "  ", ",", " , ,", OTHER])
def test_everyone_else_is_judged_by_the_date(monkeypatch, settings, raw):  # noqa: F811
    assert listed(monkeypatch, settings, raw).founder_exceptions_malformed == 0
    w = latecomer(monkeypatch, settings)
    assert founder(w) is False and "discounts" not in buy(w)
    assert len(w.pool.requests) == 1


def test_capitals_do_not_matter(monkeypatch, settings):  # noqa: F811
    lettered = "abcdefab-cdef-4abc-8def-abcdefabcdef"
    s = listed(monkeypatch, settings, lettered.upper())
    assert s.founder_exceptions == {lettered} and s.founder_exceptions_malformed == 0


def test_unset_is_nobody(monkeypatch):
    monkeypatch.delenv("FOUNDER_EXCEPTION_SUBS", raising=False)
    s = Settings()
    assert s.founder_exceptions == frozenset() and s.founder_exceptions_malformed == 0


def test_an_unknown_creation_date_is_still_unknown_for_others(monkeypatch, settings):  # noqa: F811
    listed(monkeypatch, settings, OTHER)
    w = latecomer(monkeypatch, settings)
    w.pool.error = THROTTLED
    assert founder(w) is None
    assert w.client.post("/billing/create-checkout-session", json={"plan": "pro_monthly"}).status_code == 503


def test_it_ends_with_the_paid_subscription_like_any_other(monkeypatch, settings):  # noqa: F811
    listed(monkeypatch, settings, SUB)
    w = latecomer(monkeypatch, settings)
    assert buy(w)["discounts"] == FOUNDER
    deliver(w, monkeypatch, completed(w), stripe_sub())
    assert founder(w) is True
    deliver(w, monkeypatch, changed("deleted"), stripe_sub(status="canceled"))
    assert founder(w) is False and "discounts" not in buy(w)
    assert checkout_params(w)["allow_promotion_codes"] is True


@pytest.mark.parametrize("bad", MALFORMED)
def test_a_malformed_entry_makes_nobody_a_founder(monkeypatch, settings, bad):  # noqa: F811
    assert listed(monkeypatch, settings, bad).founder_exceptions == frozenset()
    w = latecomer(monkeypatch, settings)
    assert founder(w) is False and "discounts" not in buy(w)
    # And it does not spoil a good one beside it.
    s = listed(monkeypatch, settings, f"{bad},{SUB}")
    assert s.founder_exceptions == {SUB} and s.founder_exceptions_malformed == 1
    assert founder(w) is True


def start_the_api(monkeypatch, s):
    """The real startup, without its database and its daily loops."""
    async def idle():
        await asyncio.sleep(3600)

    async def go():
        async with main.lifespan(main.app):
            pass
    monkeypatch.setattr(main, "get_settings", lambda: s)
    monkeypatch.setattr(main, "stale_device_loop", idle)
    monkeypatch.setattr(s, "analytics_ingest_key", "")
    asyncio.run(go())


def test_the_api_starts_and_raises_one_alert_that_names_nobody(monkeypatch, settings, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    start_the_api(monkeypatch, listed(monkeypatch, settings, ",".join([*MALFORMED, SUB])))
    alerts = [r for r in caplog.records if "ALERT" in r.getMessage()]
    assert len(alerts) == 1 and alerts[0].levelno == logging.ERROR
    assert alerts[0].getMessage().startswith(f"ALERT FOUNDER_EXCEPTION_SUBS has {len(MALFORMED)} malformed")
    for entry in (*MALFORMED[:-1], SUB, SUB[:8], "example.com"):
        assert entry in ("*", "true") or entry not in caplog.text


@pytest.mark.parametrize("raw", ["", SUB])
def test_a_good_or_empty_list_starts_quietly(monkeypatch, settings, caplog, raw):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    start_the_api(monkeypatch, listed(monkeypatch, settings, raw))
    assert "ALERT" not in caplog.text and SUB not in caplog.text


def test_the_ids_never_print_with_the_settings(monkeypatch, settings):  # noqa: F811
    s = listed(monkeypatch, settings, SUB)
    assert SUB not in repr(s) and SUB not in str(s) and SUB not in s.model_dump_json()
    # Nor when another setting stops startup: pydantic would print its input.
    for name, value in (("PAID_LAUNCH", "true"), ("SUBSCRIPTION_GRACE_HOURS", "soon"),
                        ("STRIPE_RETIRED_PRICE_IDS", "nonsense")):
        with monkeypatch.context() as m, pytest.raises(ValidationError) as e:
            m.setenv(name, value)
            Settings()
        assert SUB not in str(e.value) and "input_value" not in str(e.value)


def test_launch_check_counts_them_and_names_nobody(monkeypatch, settings):  # noqa: F811
    from app import launch_check

    for name in ("stripe_pro_monthly_price_id", "stripe_pro_annual_price_id", "stripe_tennis_monthly_price_id",
                 "stripe_tennis_annual_price_id", "stripe_bundle_monthly_price_id", "stripe_bundle_annual_price_id",
                 "stripe_founder_coupon_id"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(launch_check, "get_settings", lambda: settings)
    monkeypatch.setattr(launch_check, "cognito_lookup_works", lambda: True)
    for raw, good, said in ((f"{SUB},{OTHER}", True, "2 account(s) honored after the close, 0 malformed"),
                            (f"{SUB},oops", False, "1 account(s) honored after the close, 1 malformed")):
        listed(monkeypatch, settings, raw)
        lines = list(launch_check.checks())
        assert [ok for ok, line in lines if said in line] == [good]
        assert SUB not in repr(lines) and "oops" not in repr(lines)


def test_the_close_itself_has_not_moved():
    from app.billing_catalog import FOUNDER_CUTOFF

    assert FOUNDER_CUTOFF == datetime(2027, 1, 1, 6, tzinfo=timezone.utc)
