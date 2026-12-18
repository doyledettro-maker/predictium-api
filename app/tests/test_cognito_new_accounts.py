"""New Cognito accounts in the daily report (Doyle, 2026-12-18): the report
read 0 sign-ups Dec 15 to 17 while 4 accounts were confirmed, because it
counted only `users` rows, written on a first signed-in API call."""
import logging
from datetime import UTC, date, datetime

import pytest

from app.config import get_settings
from app.services import analytics_service as S
from app.services import cognito_accounts as C


def _user(created, status="CONFIRMED", email="someone@example.com"):
    attrs = [{"Name": "email", "Value": email}] if email is not None else []
    return {"Username": "u", "UserStatus": status, "UserCreateDate": created, "Attributes": attrs}


def _utc(*args):
    return datetime(*args, tzinfo=UTC)


class FakeCognito:
    """Pages through `users` like ListUsers, Limit per page."""

    def __init__(self, users, fail_on_page=None):
        self.users = users
        self.fail_on_page = fail_on_page
        self.calls = []

    def list_users(self, **kwargs):
        self.calls.append(kwargs)
        page_no = len(self.calls) - 1
        if self.fail_on_page == page_no:
            raise RuntimeError("AccessDeniedException")
        start = int(kwargs.get("PaginationToken") or 0)
        limit = kwargs["Limit"]
        page = {"Users": self.users[start:start + limit]}
        if start + limit < len(self.users):
            page["PaginationToken"] = str(start + limit)
        return page


def test_eastern_day_boundary():
    # 03:30Z on Dec 16 is 22:30 on Dec 15 in New York.
    days = C.new_account_days([_user(_utc(2026, 12, 16, 3, 30))])
    assert days == [date(2026, 12, 15)]
    # 05:30Z is past midnight Eastern (EST is UTC-5).
    assert C.new_account_days([_user(_utc(2026, 12, 16, 5, 30))]) == [date(2026, 12, 16)]
    # Summer: EDT is UTC-4, so 03:59Z is still the previous day, 04:01Z is not.
    assert C.new_account_days([_user(_utc(2026, 7, 2, 3, 59))]) == [date(2026, 7, 1)]
    assert C.new_account_days([_user(_utc(2026, 7, 2, 4, 1))]) == [date(2026, 7, 2)]


def test_only_confirmed_and_google_count():
    users = [
        _user(_utc(2026, 12, 16, 15), "CONFIRMED"),
        _user(_utc(2026, 12, 16, 15), "EXTERNAL_PROVIDER"),  # Google
        _user(_utc(2026, 12, 16, 15), "UNCONFIRMED"),
        _user(_utc(2026, 12, 16, 15), "FORCE_CHANGE_PASSWORD"),
        _user(_utc(2026, 12, 16, 15), "RESET_REQUIRED"),
        _user(None, "CONFIRMED"),  # no creation date: cannot be placed
    ]
    assert C.new_account_days(users) == [date(2026, 12, 16)] * 2


def test_exclusions_by_email_and_domain():
    users = [
        _user(_utc(2026, 12, 16, 15), email="Doyle@Predictium.ai"),
        _user(_utc(2026, 12, 16, 15), email="tester@example.com"),
        _user(_utc(2026, 12, 16, 15), email="fan@gmail.com"),
        _user(_utc(2026, 12, 16, 15), email=None),
    ]
    raw = " @predictium.ai , TESTER@example.com,,@"
    assert len(C.new_account_days(users, raw)) == 2
    assert C.parse_exclusions(raw) == (
        frozenset({"tester@example.com"}), frozenset({"predictium.ai"})
    )
    assert len(C.new_account_days(users, "")) == 4


def test_pagination_reads_every_page():
    users = [_user(_utc(2026, 12, 15, 15)) for _ in range(130)]
    fake = FakeCognito(users)
    assert len(C.list_pool_users(fake, "pool")) == 130
    assert len(fake.calls) == 3
    assert "PaginationToken" not in fake.calls[0]
    assert fake.calls[1]["PaginationToken"] == "60"
    assert all(c["Limit"] == 60 and c["UserPoolId"] == "pool" for c in fake.calls)


def test_load_counts_and_never_logs_emails(monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "signup_exclude_emails", "@predictium.ai")
    users = [
        _user(_utc(2026, 12, 15, 18)),
        _user(_utc(2026, 12, 16, 3, 30), "EXTERNAL_PROVIDER"),
        _user(_utc(2026, 12, 17, 12), email="claudia@predictium.ai"),
        _user(_utc(2026, 12, 17, 12), "UNCONFIRMED"),
    ]
    with caplog.at_level(logging.DEBUG):
        days = C.load_new_account_days(lambda: FakeCognito(users))
    assert C.count_in_range(days, date(2026, 12, 15), date(2026, 12, 15)) == 2
    assert C.count_in_range(days, date(2026, 12, 15), date(2026, 12, 17)) == 2
    assert "@" not in caplog.text


def test_failure_raises_unavailable_and_logs_only_the_type(caplog):
    users = [_user(_utc(2026, 12, 15, 18), email="secret@example.com") for _ in range(70)]
    with caplog.at_level(logging.WARNING), pytest.raises(C.AccountsUnavailable):
        C.load_new_account_days(lambda: FakeCognito(users, fail_on_page=1))
    assert "RuntimeError" in caplog.text and "secret" not in caplog.text

    def broken_factory():
        raise ValueError("no credentials")

    with pytest.raises(C.AccountsUnavailable):
        C.load_new_account_days(broken_factory)


def test_endless_pagination_is_unavailable(monkeypatch):
    class Endless:
        def list_users(self, **kwargs):
            return {"Users": [], "PaginationToken": "again"}

    monkeypatch.setattr(C, "MAX_PAGES", 3)
    with pytest.raises(C.AccountsUnavailable):
        C.load_new_account_days(lambda: Endless())


@pytest.mark.asyncio
async def test_safe_wrapper_never_raises(monkeypatch):
    def boom():
        raise C.AccountsUnavailable("x")

    monkeypatch.setattr(C, "load_new_account_days", boom)
    assert await S._new_accounts_safe() is None

    monkeypatch.setattr(C, "load_new_account_days", lambda: [date(2026, 12, 15)])
    assert await S._new_accounts_safe() == [date(2026, 12, 15)]


def _report(day_extra):
    day = {"pageviews": 10, "visitors": 5, "signups": 0, "bot_hits": 0, **day_extra}
    return {
        "date": "2026-12-15", "day": day, "previous_day": day, "last_7d": day,
        "prev_7d": day, "mtd": day, "ytd": day, "top_pages": [], "top_referrers": [],
        "countries": [], "bots": [], "sport_countries_7d": [], "signup_sources_7d": {},
    }


def test_report_shows_both_figures():
    report = _report({"new_accounts": 4})
    assert "4 new accounts (0 first signed in)" in S.render_report_slack(report)["text"]
    assert "4 new accounts (0 first signed in)" in S.render_report_html(report)
    one = _report({"new_accounts": 1, "signups": 1})
    assert "1 new account (1 first signed in)" in S.render_report_html(one)


def test_report_falls_back_when_cognito_unreadable():
    report = _report({"new_accounts": None})
    assert "0 signups (new accounts unavailable)" in S.render_report_slack(report)["text"]
    assert "0 signups (new accounts unavailable)" in S.render_report_html(report)


def test_build_daily_report_fills_every_period(monkeypatch):
    days = [date(2026, 12, 15), date(2026, 12, 15), date(2026, 12, 10), date(2026, 11, 30)]

    async def fake_accounts():
        return days

    async def fake_count(db, start, end, extra=""):
        return {"pageviews": 0, "visitors": 0}

    async def zero(*a, **k):
        return 0

    async def empty(*a, **k):
        return []

    async def none_dict(*a, **k):
        return {}

    monkeypatch.setattr(S, "_new_accounts_safe", fake_accounts)
    monkeypatch.setattr(S, "_count_range", fake_count)
    monkeypatch.setattr(S, "_signup_count", zero)
    for name in ("_bot_hits", "_daily_series", "_twitter_follower_series", "_top_list",
                 "_top_referrers", "_sport_countries"):
        monkeypatch.setattr(S, name, empty)
    for name in ("_direct_one_page_visitors", "_signup_sources_summary_safe"):
        monkeypatch.setattr(S, name, none_dict)

    import asyncio
    report = asyncio.run(S.build_daily_report(None, date(2026, 12, 15)))
    assert report["day"]["new_accounts"] == 2
    assert report["last_7d"]["new_accounts"] == 3
    assert report["mtd"]["new_accounts"] == 3
    assert report["ytd"]["new_accounts"] == 4

    async def unavailable():
        return None

    monkeypatch.setattr(S, "_new_accounts_safe", unavailable)
    report = asyncio.run(S.build_daily_report(None, date(2026, 12, 15)))
    assert report["day"]["new_accounts"] is None
    assert report["day"]["signups"] == 0


def test_slow_loader_times_out_and_report_falls_back(monkeypatch):
    import asyncio
    import time

    def slow():
        time.sleep(0.5)
        return [date(2026, 12, 15)]

    monkeypatch.setattr(C, "load_new_account_days", slow)
    monkeypatch.setattr(S, "NEW_ACCOUNTS_TIMEOUT_S", 0.05)
    days = asyncio.run(S._new_accounts_safe())
    assert days is None
    report = _report({"new_accounts": S._new_accounts(days, date(2026, 12, 15), date(2026, 12, 15))})
    assert "0 signups (new accounts unavailable)" in S.render_report_slack(report)["text"]
    assert "0 signups (new accounts unavailable)" in S.render_report_html(report)


def test_default_client_sets_timeouts():
    cfg = C._default_client().meta.config
    assert cfg.connect_timeout == 5 and cfg.read_timeout == 10
    # botocore stores max_attempts=3 (retries) as total_max_attempts=4.
    assert cfg.retries["mode"] == "standard"
    assert cfg.retries.get("total_max_attempts", cfg.retries.get("max_attempts")) in (3, 4)
