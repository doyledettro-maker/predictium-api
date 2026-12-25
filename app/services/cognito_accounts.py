"""
New Cognito accounts per US Eastern day, for the daily traffic report.

Why (Doyle, 2026-12-18): the report's sign-up figure counts `users` rows,
and a `users` row is written only on a user's first signed-in API call
(`get_current_user_with_db`). Someone who confirms an account and never
reaches the app is not in that table, so Dec 15 to 17 read 0 sign-ups
while 4 accounts were confirmed. This module counts the accounts
themselves, from the Cognito user pool, so the report can show both.

Counted: accounts whose status is CONFIRMED (email sign-ups that confirmed)
or EXTERNAL_PROVIDER (Google sign-ups), bucketed by `UserCreateDate` in US
Eastern time, the report's day boundary. Unconfirmed, reset-required and
other statuses are not counted. An account is counted on the day it was
created, whatever day it was confirmed.

Excluded: any account whose email is in SIGNUP_EXCLUDE_EMAILS (comma
separated; an entry starting with "@" excludes a whole domain). Emails are
compared in memory only and are never logged or returned.

Cognito's ListUsers filter cannot match on creation date, so this pages
through the pool (60 users a page) and filters here. Needs
`cognito-idp:ListUsers` on the user pool's ARN.
"""
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import boto3
from botocore.config import Config

from app.config import get_settings

logger = logging.getLogger(__name__)

TZ = ZoneInfo("America/New_York")
COUNTED_STATUSES = frozenset({"CONFIRMED", "EXTERNAL_PROVIDER"})
PAGE_LIMIT = 60  # ListUsers maximum
MAX_PAGES = 500  # 30,000 accounts; a guard against a token that never ends


class AccountsUnavailable(Exception):
    """The user pool could not be read in full; the caller falls back."""


def parse_exclusions(raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """(emails, domains) from a comma-separated list, lower-cased."""
    emails: set[str] = set()
    domains: set[str] = set()
    for item in (raw or "").split(","):
        item = item.strip().lower()
        if not item:
            continue
        if item.startswith("@"):
            if len(item) > 1:
                domains.add(item[1:])
        else:
            emails.add(item)
    return frozenset(emails), frozenset(domains)


def _email(user: dict[str, Any]) -> str | None:
    for attr in user.get("Attributes") or []:
        if attr.get("Name") == "email":
            value = attr.get("Value")
            return value.strip().lower() if isinstance(value, str) else None
    return None


def _excluded(email: str | None, emails: frozenset[str], domains: frozenset[str]) -> bool:
    if not email:
        return False
    if email in emails:
        return True
    return email.rpartition("@")[2] in domains


def _local_day(created: Any) -> date | None:
    if not isinstance(created, datetime):
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return created.astimezone(TZ).date()


def new_account_days(
    users: Iterable[dict[str, Any]], exclude_raw: str = ""
) -> list[date]:
    """The US Eastern creation day of every counted account."""
    emails, domains = parse_exclusions(exclude_raw)
    days: list[date] = []
    for user in users:
        if user.get("UserStatus") not in COUNTED_STATUSES:
            continue
        if _excluded(_email(user), emails, domains):
            continue
        day = _local_day(user.get("UserCreateDate"))
        if day is not None:
            days.append(day)
    return days


def count_in_range(days: Iterable[date], start: date, end: date) -> int:
    return sum(1 for d in days if start <= d <= end)


def _default_client():
    return boto3.client(
        "cognito-idp",
        region_name=get_settings().cognito_region,
        config=Config(
            connect_timeout=5,
            read_timeout=10,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def list_pool_users(client: Any, pool_id: str) -> list[dict[str, Any]]:
    """Every user in the pool, all pages. Raises AccountsUnavailable."""
    users: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(MAX_PAGES):
        kwargs: dict[str, Any] = {
            "UserPoolId": pool_id,
            "Limit": PAGE_LIMIT,
            "AttributesToGet": ["email"],
        }
        if token:
            kwargs["PaginationToken"] = token
        page = client.list_users(**kwargs)
        users.extend(page.get("Users") or [])
        token = page.get("PaginationToken")
        if not token:
            return users
    raise AccountsUnavailable("user pool listing did not end")


def load_new_account_days(
    client_factory: Callable[[], Any] = _default_client,
) -> list[date]:
    """Read the pool and return each counted account's Eastern day.

    Raises AccountsUnavailable on any failure, naming only the error type
    in the log (never a user, an email or the response body).
    """
    settings = get_settings()
    try:
        client = client_factory()
        users = list_pool_users(client, settings.cognito_user_pool_id)
    except AccountsUnavailable:
        logger.warning("New account count unavailable: user pool listing did not end")
        raise
    except Exception as e:
        logger.warning("New account count unavailable (%s)", type(e).__name__)
        raise AccountsUnavailable(type(e).__name__) from e
    return new_account_days(users, settings.signup_exclude_emails)
