"""
Analytics service — first-party traffic aggregation + daily report.

All date bucketing uses US Eastern time (site audience is US sports),
computed in SQL via `ts AT TIME ZONE :tz`.
"""
import asyncio
import html
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import boto3
import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.services import cognito_accounts

logger = logging.getLogger(__name__)

TZ = "America/New_York"

# Referrer hosts that are ourselves (excluded from top-referrer lists)
SELF_HOSTS = ("predictium.ai", "40pfrom3.com", "localhost")


def _local_date_expr(col: str = "ts") -> str:
    return f"({col} AT TIME ZONE :tz)::date"


async def _count_range(
    db: AsyncSession, start: date, end: date, extra: str = "AND NOT is_bot"
) -> dict[str, int]:
    """Pageviews + unique visitors for local dates in [start, end]."""
    q = text(
        f"""
        SELECT COUNT(*) AS pageviews,
               COUNT(DISTINCT visitor_id) AS visitors
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end {extra}
        """
    )
    row = (await db.execute(q, {"tz": TZ, "start": start, "end": end})).one()
    return {"pageviews": int(row.pageviews or 0), "visitors": int(row.visitors or 0)}


async def _signup_count(db: AsyncSession, start: date, end: date) -> int:
    q = text(
        f"""
        SELECT COUNT(*) FROM users
        WHERE {_local_date_expr('created_at')} BETWEEN :start AND :end
        """
    )
    return int((await db.execute(q, {"tz": TZ, "start": start, "end": end})).scalar() or 0)


NEW_ACCOUNTS_TIMEOUT_S = 30


async def _new_accounts_safe() -> list[date] | None:
    """Each new confirmed Cognito account's Eastern day, or None when the
    pool cannot be read in time. Never raises: the report goes out without it."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(cognito_accounts.load_new_account_days),
            timeout=NEW_ACCOUNTS_TIMEOUT_S,
        )
    except (cognito_accounts.AccountsUnavailable, TimeoutError):
        logger.warning("New account count unavailable; the report shows the old figure")
        return None
    except Exception as e:  # noqa: BLE001  the report must go out whatever the pool does
        logger.warning("New account count unavailable (%s)", type(e).__name__)
        return None


def _new_accounts(days: list[date] | None, start: date, end: date) -> int | None:
    if days is None:
        return None
    return cognito_accounts.count_in_range(days, start, end)


def _signups_text(period: dict[str, Any]) -> str:
    """The sign-up cell, e.g. 4 new accounts (0 first signed in).

    `signups` (users rows, written on a first signed-in API call) stays as
    it was; `new_accounts` is the confirmed Cognito count, None when the
    pool could not be read. A report without the key reads as before."""
    reached = period.get("signups", 0)
    new = period.get("new_accounts")
    if new is None:
        if "new_accounts" in period:
            return f"{reached} signups (new accounts unavailable)"
        return f"{reached} signups"
    noun = "account" if new == 1 else "accounts"
    return f"{new} new {noun} ({reached} first signed in)"


async def _top_list(
    db: AsyncSession,
    select_expr: str,
    alias: str,
    start: date,
    end: date,
    where_extra: str = "AND NOT is_bot",
    limit: int = 15,
) -> list[dict[str, Any]]:
    q = text(
        f"""
        SELECT {select_expr} AS {alias},
               COUNT(*) AS views,
               COUNT(DISTINCT visitor_id) AS visitors
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end {where_extra}
        GROUP BY 1
        ORDER BY views DESC
        LIMIT :limit
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end, "limit": limit})).all()
    return [
        {alias: getattr(r, alias), "views": int(r.views), "visitors": int(r.visitors)}
        for r in rows
    ]


# First path segment -> sport label. Mirrors the frontend's SECTION_TO_SPORT
# (Predictium_Front_End lib/sport-order.ts): NBA's tools live at the top level.
SPORT_SECTIONS: dict[str, str] = {
    "nba": "NBA",
    "rapm": "NBA",
    "minutes": "NBA",
    "fantasy": "NBA",
    "nfl": "NFL",
    "cfb": "CFB",
    "mlb": "MLB",
    "tennis": "Tennis",
    "wnba": "WNBA",
    "soccer": "Soccer",
    "golf": "Golf",
    "world-cup": "World Cup",
    "bubble-watch": "Markets",
}
OTHER_SPORT = "Other"

SPORT_EXPR = (
    "CASE lower(split_part(path, '/', 2)) "
    + " ".join(f"WHEN '{seg}' THEN '{label}'" for seg, label in SPORT_SECTIONS.items())
    + f" ELSE '{OTHER_SPORT}' END"
)
COUNTRY_EXPR = "COALESCE(NULLIF(country, ''), 'unknown')"
HOME_COUNTRY = "US"


def summarize_sport_countries(
    rows: list[dict[str, Any]], top_n: int = 3
) -> list[dict[str, Any]]:
    """Fold (sport, country, views, visitors) rows into one entry per sport.

    `rows` carry `country=None` for the sport total (its own distinct-visitor
    count, which a sum over countries would overstate) and a country code for
    each sport x country cell. Sports sort by views, "Other" last; inside each,
    the top non-US countries by views.
    """
    by_sport: dict[str, dict[str, Any]] = {}
    for r in rows:
        s = by_sport.setdefault(
            r["sport"],
            {"sport": r["sport"], "views": 0, "visitors": 0, "us_views": 0, "unknown_views": 0, "countries": []},
        )
        if r["country"] is None:
            s["views"], s["visitors"] = int(r["views"]), int(r["visitors"])
        elif r["country"] == HOME_COUNTRY:
            s["us_views"] = int(r["views"])
        elif r["country"] == "unknown":
            # No geo header: not evidence of a reader abroad, so it counts
            # toward neither side of the share.
            s["unknown_views"] = int(r["views"])
        else:
            s["countries"].append(
                {"country": r["country"], "views": int(r["views"]), "visitors": int(r["visitors"])}
            )
    out = []
    for s in by_sport.values():
        s["countries"] = sorted(s["countries"], key=lambda c: (-c["views"], c["country"]))[:top_n]
        s["non_us_views"] = s["views"] - s["us_views"] - s["unknown_views"]
        s["non_us_share"] = round(s["non_us_views"] / s["views"], 3) if s["views"] else 0.0
        out.append(s)
    return sorted(out, key=lambda s: (s["sport"] == OTHER_SPORT, -s["views"], s["sport"]))


async def _sport_countries(db: AsyncSession, start: date, end: date) -> list[dict[str, Any]]:
    """Human page views per sport, split by visitor country, for [start, end].

    Tells us which sections actually earn readers outside the US (Doyle,
    2026-11-03) before we spend on coverage aimed at them.
    """
    q = text(
        f"""
        SELECT {SPORT_EXPR} AS sport,
               CASE WHEN GROUPING({COUNTRY_EXPR}) = 1 THEN NULL ELSE {COUNTRY_EXPR} END AS country,
               COUNT(*) AS views,
               COUNT(DISTINCT visitor_id) AS visitors
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end AND NOT is_bot
        GROUP BY GROUPING SETS (({SPORT_EXPR}), ({SPORT_EXPR}, {COUNTRY_EXPR}))
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end})).all()
    return summarize_sport_countries(
        [{"sport": r.sport, "country": r.country, "views": r.views, "visitors": r.visitors} for r in rows]
    )


def _top_countries_text(s: dict[str, Any]) -> str:
    return ", ".join(f"{c['country']} {c['views']:,}" for c in s["countries"]) or "none"


def _sport_country_line(s: dict[str, Any]) -> str:
    """'Tennis: 1,204 views · 380 visitors · 31% outside US (top: GB 120, CA 88, AU 40)'."""
    return (
        f"{s['sport']}: {s['views']:,} views · {s['visitors']:,} visitors · "
        f"{s['non_us_share'] * 100:.0f}% outside US (top: {_top_countries_text(s)})"
    )


# --- Sign-up sources (Doyle, 2026-11-14) -----------------------------------
# Which channel brought each new user. Nothing new is collected: the tracker
# already logs a persistent visitor_id on every hit and the Cognito sub as
# user_id once someone is signed in, so a user's visitor ids lead back to
# their first visit (first touch), and the session of their first signed-in
# hit leads back to the page that session landed on (the sign-up visit).
# A user who cleared storage or switched devices before signing up has no
# trail and reads "Unknown", never a guess.

SIGNUP_CHANNELS = (
    "X", "Search", "AI assistant", "Reddit", "Email", "Other site", "Direct", "Unknown",
)
_X_HOSTS = ("t.co", "x.com", "twitter.com", "mobile.twitter.com")
# Checked before search so gemini.google.com is not read as Google search.
_AI_HOSTS = (
    "chatgpt.com", "chat.openai.com", "perplexity.ai", "gemini.google.com",
    "claude.ai", "copilot.microsoft.com", "grok.com", "meta.ai", "you.com",
)
_SEARCH_HOSTS = (
    "google.", "bing.com", "duckduckgo.com", "yahoo.com", "ecosia.org",
    "search.brave.com", "baidu.com", "yandex.", "startpage.com",
    "com.google.android.googlequicksearchbox",  # android-app:// referrer
)
# Checked before search, so Gmail and Yahoo Mail are not read as search.
_EMAIL_HOSTS = (
    "mail.google.com", "mail.yahoo.com", "outlook.live.com", "outlook.office.com",
    "com.google.android.gm",  # the Gmail app (android-app:// referrer)
)
_PAID_SEARCH_MEDIUMS = ("cpc", "ppc", "paid", "paidsearch", "paid_search", "sem")
# Our own pages and the sign-in round trip are not a source.
_NOT_A_SOURCE_HOSTS = SELF_HOSTS + ("amazoncognito.com", "accounts.google.com")


def referrer_host(referrer: Optional[str]) -> Optional[str]:
    """'https://www.google.com/search?q=x' -> 'google.com'; None for empty."""
    if not referrer:
        return None
    host = referrer.strip().lower()
    if "://" in host:  # http, https, android-app ...
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host or None


def _host_matches(host: str, patterns: tuple[str, ...]) -> bool:
    for p in patterns:
        if p.endswith("."):
            if host.startswith(p) or f".{p}" in f".{host}":
                return True
        elif host == p or host.endswith(f".{p}"):
            return True
    return False


def classify_channel(
    referrer: Optional[str], utm_source: Optional[str], utm_medium: Optional[str]
) -> str:
    """One channel per visit. UTM tags win over the referrer because our own
    links carry them (the X threads tag utm_source=x)."""
    src = (utm_source or "").strip().lower()
    med = (utm_medium or "").strip().lower()
    if src:
        if src in ("x", "twitter", "t.co", "x.com"):
            return "X"
        if src == "reddit":
            return "Reddit"
        if src in ("email", "newsletter") or med in ("email", "newsletter"):
            return "Email"
        if src in ("chatgpt", "chatgpt.com", "openai", "perplexity", "gemini", "claude"):
            return "AI assistant"
        if src in ("google", "bing", "duckduckgo") and (
            med in ("organic", "") or med in _PAID_SEARCH_MEDIUMS
        ):
            return "Search"
        return "Other site"
    host = referrer_host(referrer)
    if host is None or _host_matches(host, _NOT_A_SOURCE_HOSTS):
        return "Direct"
    if _host_matches(host, _X_HOSTS):
        return "X"
    if _host_matches(host, _AI_HOSTS):
        return "AI assistant"
    if _host_matches(host, _EMAIL_HOSTS):
        return "Email"
    if _host_matches(host, _SEARCH_HOSTS):
        return "Search"
    if _host_matches(host, ("reddit.com", "redd.it")):
        return "Reddit"
    return "Other site"


def _touch(row: Any, prefix: str) -> Optional[dict[str, Any]]:
    ts = getattr(row, f"{prefix}_ts")
    if ts is None:
        return None
    referrer = getattr(row, f"{prefix}_referrer")
    utm_source = getattr(row, f"{prefix}_utm_source")
    utm_medium = getattr(row, f"{prefix}_utm_medium")
    return {
        "at": ts.isoformat(),
        "path": getattr(row, f"{prefix}_path"),
        "referrer_host": referrer_host(referrer),
        "utm_source": utm_source,
        "utm_medium": utm_medium,
        "utm_campaign": getattr(row, f"{prefix}_utm_campaign"),
        "channel": classify_channel(referrer, utm_source, utm_medium),
    }


SIGNUP_LOOKBACK_DAYS = 180


async def _signup_attribution(
    db: AsyncSession, start: date, end: date
) -> list[dict[str, Any]]:
    """One row per user who signed up on local dates [start, end], keyed by
    Cognito sub. The sign-up time is users.created_at.

    Only hits strictly BEFORE the user's first signed-in hit count as a
    visit: that hit is usually the return from the sign-in round trip
    (/dashboard from the Cognito or Google host), so counting it read every
    new-device sign-up as Direct on /dashboard (#21 review). A user with no
    earlier hit has no trail and reads "Unknown".

    Every page_views scan is bounded to SIGNUP_LOOKBACK_DAYS before the
    window, so the cost follows the window, not all-time history (#21
    review: four unbounded scans, 424 ms on 600k rows). `recent` is NOT
    MATERIALIZED so the planner pushes the joins into it; materialized,
    the plan crosses Postgres's JIT threshold (about 1,030 ms against
    341 ms on 600k rows, #22 review).

    Known limit: page views were first logged around 2026-07. Once a window
    starts more than 180 days after that (about 2027-01-08), a user whose
    true first visit is older than the lookback shows their earliest visit
    inside it as the first visit. Widen SIGNUP_LOOKBACK_DAYS deliberately if
    that matters; it is not an error."""
    scan_from = datetime.combine(
        start - timedelta(days=SIGNUP_LOOKBACK_DAYS), datetime.min.time(), tzinfo=timezone.utc
    )
    q = text(
        f"""
        WITH new_users AS (
            SELECT cognito_id AS user_id, created_at
            FROM users
            WHERE {_local_date_expr('created_at')} BETWEEN :start AND :end
        ),
        recent AS NOT MATERIALIZED (
            SELECT ts, path, referrer, utm_source, utm_medium, utm_campaign,
                   visitor_id, session_id, user_id
            FROM page_views
            WHERE ts >= :scan_from AND NOT is_bot
        ),
        first_auth AS (
            SELECT DISTINCT ON (pv.user_id)
                   pv.user_id, pv.ts AS signed_in_at, pv.session_id
            FROM recent pv
            JOIN new_users n ON n.user_id = pv.user_id
            ORDER BY pv.user_id, pv.ts
        ),
        user_visitors AS (
            SELECT DISTINCT pv.user_id, pv.visitor_id
            FROM recent pv
            JOIN new_users n ON n.user_id = pv.user_id
            WHERE pv.visitor_id IS NOT NULL
        ),
        first_touch AS (
            SELECT DISTINCT ON (v.user_id)
                   v.user_id, pv.ts, pv.path, pv.referrer,
                   pv.utm_source, pv.utm_medium, pv.utm_campaign
            FROM user_visitors v
            JOIN first_auth fa ON fa.user_id = v.user_id
            JOIN recent pv ON pv.visitor_id = v.visitor_id
            WHERE pv.ts < fa.signed_in_at
            ORDER BY v.user_id, pv.ts
        ),
        signup_visit AS (
            SELECT DISTINCT ON (fa.user_id)
                   fa.user_id, pv.ts, pv.path, pv.referrer,
                   pv.utm_source, pv.utm_medium, pv.utm_campaign
            FROM first_auth fa
            JOIN recent pv ON pv.session_id = fa.session_id
            WHERE fa.session_id IS NOT NULL AND pv.ts < fa.signed_in_at
            ORDER BY fa.user_id, pv.ts
        )
        SELECT n.user_id, n.created_at,
               ft.ts AS ft_ts, ft.path AS ft_path, ft.referrer AS ft_referrer,
               ft.utm_source AS ft_utm_source, ft.utm_medium AS ft_utm_medium,
               ft.utm_campaign AS ft_utm_campaign,
               sv.ts AS sv_ts, sv.path AS sv_path, sv.referrer AS sv_referrer,
               sv.utm_source AS sv_utm_source, sv.utm_medium AS sv_utm_medium,
               sv.utm_campaign AS sv_utm_campaign
        FROM new_users n
        LEFT JOIN first_touch ft ON ft.user_id = n.user_id
        LEFT JOIN signup_visit sv ON sv.user_id = n.user_id
        ORDER BY n.created_at DESC
        """
    )
    rows = (
        await db.execute(q, {"tz": TZ, "start": start, "end": end, "scan_from": scan_from})
    ).all()
    out = []
    for r in rows:
        first = _touch(r, "ft")
        signup = _touch(r, "sv")
        out.append({
            "user_id": r.user_id,
            "signed_up_at": r.created_at.isoformat(),
            "channel": first["channel"] if first else "Unknown",
            "first_visit": first,
            "signup_visit": signup,
        })
    return out


def summarize_signup_sources(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts by first-visit channel (fixed order, zeros dropped) plus the
    first pages those users landed on. No emails and no user ids."""
    counts = {c: 0 for c in SIGNUP_CHANNELS}
    landings: dict[str, int] = {}
    for r in rows:
        counts[r["channel"]] = counts.get(r["channel"], 0) + 1
        first = r.get("first_visit")
        if first and first.get("path"):
            landings[first["path"]] = landings.get(first["path"], 0) + 1
    return {
        "signups": len(rows),
        "by_channel": [{"channel": c, "signups": n} for c, n in counts.items() if n],
        "first_pages": [
            {"path": p, "signups": n}
            for p, n in sorted(landings.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ],
    }


async def get_signup_sources(db: AsyncSession, days: int = 90) -> dict[str, Any]:
    days = max(1, min(int(days), 366))
    today = _now_local_date()
    rows = await _signup_attribution(db, today - timedelta(days=days - 1), today)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "timezone": TZ,
        "days": days,
        "summary": summarize_signup_sources(rows),
        "users": rows,
    }


SIGNUP_SOURCES_UNAVAILABLE: dict[str, Any] = {"unavailable": True, "signups": 0, "by_channel": [], "first_pages": []}


async def _signup_sources_summary_safe(db: AsyncSession, start: date, end: date) -> dict[str, Any]:
    """The report's sign-up summary, never its failure. A savepoint keeps a
    failed statement from aborting the report's own transaction (#21
    review); the error is logged and the summary reads unavailable."""
    try:
        async with db.begin_nested():
            rows = await _signup_attribution(db, start, end)
        return summarize_signup_sources(rows)
    except Exception:
        logger.exception("Sign-up sources failed; the report goes out without them")
        return dict(SIGNUP_SOURCES_UNAVAILABLE)


def _signup_sources_line(summary: dict[str, Any]) -> str:
    """'X 2 · Search 1 · Unknown 1 (first pages: /blog/x 2, /nfl 1)'."""
    if summary.get("unavailable"):
        return "not available today (see API logs)"
    if not summary.get("signups"):
        return "no sign-ups"
    channels = " · ".join(f"{c['channel']} {c['signups']}" for c in summary["by_channel"])
    pages = ", ".join(f"{p['path']} {p['signups']}" for p in summary.get("first_pages", []))
    return f"{channels} (first pages: {pages})" if pages else channels


# Normalize a referrer URL to its host in SQL (strip scheme, path, www.)
REFERRER_HOST_EXPR = (
    "regexp_replace(regexp_replace(regexp_replace(referrer, '^https?://', ''), '/.*$', ''), '^www\\.', '')"
)


async def _campaign_content(
    db: AsyncSession, start: date, end: date, limit: int = 30
) -> list[dict[str, Any]]:
    """Campaign × content: which slot inside a campaign (board, edges,
    receipts, midday ...) earned the visit. The admin could only show the
    campaign total before, so a five-tweet thread was one row."""
    q = text(
        f"""
        SELECT utm_campaign,
               COALESCE(utm_content, '') AS utm_content,
               COUNT(*) AS views,
               COUNT(DISTINCT visitor_id) AS visitors
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end
          AND NOT is_bot AND utm_campaign IS NOT NULL
        GROUP BY 1, 2
        ORDER BY views DESC
        LIMIT :limit
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end, "limit": limit})).all()
    return [
        {
            "utm_campaign": r.utm_campaign,
            "utm_content": r.utm_content,
            "views": int(r.views),
            "visitors": int(r.visitors),
        }
        for r in rows
    ]


async def _twitter_landing_pages(
    db: AsyncSession, start: date, end: date, limit: int = 15
) -> list[dict[str, Any]]:
    """Top landing paths for visits that came from X: a utm_source=twitter
    tag, or a t.co / x.com / twitter.com referrer (untagged clicks from the
    profile link and replies arrive that way)."""
    q = text(
        f"""
        SELECT path,
               COUNT(*) AS views,
               COUNT(DISTINCT visitor_id) AS visitors
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end
          AND NOT is_bot
          AND (utm_source = 'twitter'
               OR (referrer IS NOT NULL AND referrer <> ''
                   AND {REFERRER_HOST_EXPR} IN ('t.co', 'x.com', 'twitter.com',
                                                'mobile.twitter.com')))
        GROUP BY 1
        ORDER BY views DESC
        LIMIT :limit
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end, "limit": limit})).all()
    return [
        {"path": r.path, "views": int(r.views), "visitors": int(r.visitors)}
        for r in rows
    ]


async def _top_referrers(
    db: AsyncSession, start: date, end: date, limit: int = 15
) -> list[dict[str, Any]]:
    # Exclude self-referrals; regex operator avoids LIKE's %-escaping pitfalls
    self_pattern = "|".join(h.replace(".", "\\.") for h in SELF_HOSTS)
    self_filter = f"{REFERRER_HOST_EXPR} !~ '{self_pattern}'"
    q = text(
        f"""
        SELECT {REFERRER_HOST_EXPR} AS referrer,
               COUNT(*) AS views,
               COUNT(DISTINCT visitor_id) AS visitors
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end
          AND NOT is_bot
          AND referrer IS NOT NULL AND referrer <> ''
          AND {self_filter}
        GROUP BY 1
        ORDER BY views DESC
        LIMIT :limit
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end, "limit": limit})).all()
    return [
        {"referrer": r.referrer, "views": int(r.views), "visitors": int(r.visitors)}
        for r in rows
    ]


async def _bot_hits(
    db: AsyncSession, start: date, end: date, limit: int = 20
) -> list[dict[str, Any]]:
    q = text(
        f"""
        SELECT COALESCE(bot_name, 'Other bot') AS bot, COUNT(*) AS hits
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end AND is_bot
        GROUP BY 1 ORDER BY hits DESC LIMIT :limit
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end, "limit": limit})).all()
    return [{"bot": r.bot, "hits": int(r.hits)} for r in rows]


async def _direct_one_page_visitors(db: AsyncSession, start: date, end: date) -> dict[str, int]:
    """Visitors with exactly one unattributed, unauthenticated page view.

    This is not automatically excluded from human totals, but it is useful
    for spotting crawler-like bursts that slip past user-agent bot detection.
    """
    q = text(
        f"""
        WITH visitor_rollup AS (
            SELECT visitor_id,
                   COUNT(*) AS views,
                   COUNT(DISTINCT path) AS paths,
                   BOOL_OR(referrer IS NOT NULL AND referrer <> '') AS has_referrer,
                   BOOL_OR(
                       utm_source IS NOT NULL
                       OR utm_medium IS NOT NULL
                       OR utm_campaign IS NOT NULL
                   ) AS has_utm,
                   BOOL_OR(user_id IS NOT NULL) AS has_user
            FROM page_views
            WHERE {_local_date_expr()} BETWEEN :start AND :end
              AND NOT is_bot
              AND visitor_id IS NOT NULL
            GROUP BY visitor_id
        )
        SELECT COUNT(*) AS visitors,
               COALESCE(SUM(views), 0) AS pageviews
        FROM visitor_rollup
        WHERE views = 1
          AND paths = 1
          AND NOT has_referrer
          AND NOT has_utm
          AND NOT has_user
        """
    )
    row = (await db.execute(q, {"tz": TZ, "start": start, "end": end})).one()
    return {"pageviews": int(row.pageviews or 0), "visitors": int(row.visitors or 0)}


async def _daily_series(db: AsyncSession, start: date, end: date) -> list[dict[str, Any]]:
    q = text(
        f"""
        SELECT {_local_date_expr()} AS day,
               COUNT(*) FILTER (WHERE NOT is_bot) AS pageviews,
               COUNT(DISTINCT visitor_id) FILTER (WHERE NOT is_bot) AS visitors,
               COUNT(*) FILTER (WHERE is_bot) AS bot_hits
        FROM page_views
        WHERE {_local_date_expr()} BETWEEN :start AND :end
        GROUP BY 1 ORDER BY 1
        """
    )
    rows = (await db.execute(q, {"tz": TZ, "start": start, "end": end})).all()
    by_day = {
        r.day: {
            "pageviews": int(r.pageviews or 0),
            "visitors": int(r.visitors or 0),
            "bot_hits": int(r.bot_hits or 0),
        }
        for r in rows
    }
    # Fill gaps so charts render a continuous axis
    series = []
    d = start
    while d <= end:
        entry = by_day.get(d, {"pageviews": 0, "visitors": 0, "bot_hits": 0})
        series.append({"date": d.isoformat(), **entry})
        d += timedelta(days=1)
    return series


async def record_twitter_followers(
    db: AsyncSession,
    followers: int,
    account: str = "PredictiumAI",
    source: str = "predictium-x-daily-engagement",
) -> dict[str, Any]:
    q = text(
        """
        INSERT INTO twitter_follower_snapshots (account, followers, source)
        VALUES (:account, :followers, :source)
        RETURNING id, observed_at, account, followers, source
        """
    )
    row = (
        await db.execute(
            q,
            {
                "account": account.lstrip("@"),
                "followers": followers,
                "source": source[:64] if source else None,
            },
        )
    ).one()
    return {
        "id": int(row.id),
        "observed_at": row.observed_at.isoformat(),
        "account": row.account,
        "followers": int(row.followers),
        "source": row.source,
    }


async def _twitter_follower_series(
    db: AsyncSession, start: date, end: date, account: str = "PredictiumAI"
) -> list[dict[str, Any]]:
    """Latest follower snapshot per local date in [start, end], with gaps filled."""
    q = text(
        f"""
        SELECT DISTINCT ON ({_local_date_expr('observed_at')})
               {_local_date_expr('observed_at')} AS day,
               observed_at,
               followers
        FROM twitter_follower_snapshots
        WHERE account = :account
          AND {_local_date_expr('observed_at')} BETWEEN :start AND :end
        ORDER BY {_local_date_expr('observed_at')}, observed_at DESC
        """
    )
    rows = (
        await db.execute(q, {"tz": TZ, "account": account.lstrip("@"), "start": start, "end": end})
    ).all()
    by_day = {
        r.day: {
            "followers": int(r.followers),
            "observed_at": r.observed_at.isoformat(),
        }
        for r in rows
    }
    series = []
    last_known: dict[str, Any] | None = None
    d = start
    while d <= end:
        if d in by_day:
            last_known = by_day[d]
            series.append({"date": d.isoformat(), **by_day[d], "filled": False})
        elif last_known:
            series.append({"date": d.isoformat(), **last_known, "filled": True})
        else:
            series.append({"date": d.isoformat(), "followers": None, "filled": True})
        d += timedelta(days=1)
    return series


async def _twitter_follower_summary(
    db: AsyncSession, today: date, account: str = "PredictiumAI"
) -> dict[str, Any]:
    series = await _twitter_follower_series(db, today - timedelta(days=89), today, account)
    points = [p for p in series if p.get("followers") is not None]
    current = points[-1] if points else None
    previous = points[-2] if len(points) > 1 else None
    return {
        "account": account.lstrip("@"),
        "current": current,
        "previous": previous,
        "delta": (
            int(current["followers"]) - int(previous["followers"])
            if current and previous
            else None
        ),
        "series": series,
    }


def _now_local_date() -> date:
    # Eastern is UTC-4/-5; subtracting 5h from UTC is wrong half the year,
    # so use zoneinfo for the app-side "today" anchor.
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(TZ)).date()


async def get_stats(db: AsyncSession) -> dict[str, Any]:
    """Full stats payload for the admin Traffic dashboard."""
    today = _now_local_date()
    yesterday = today - timedelta(days=1)
    jan1 = date(today.year, 1, 1)
    far_past = date(2020, 1, 1)

    summary = {
        "today": await _count_range(db, today, today),
        "yesterday": await _count_range(db, yesterday, yesterday),
        "last_7d": await _count_range(db, today - timedelta(days=6), today),
        "prev_7d": await _count_range(db, today - timedelta(days=13), today - timedelta(days=7)),
        "last_30d": await _count_range(db, today - timedelta(days=29), today),
        "prev_30d": await _count_range(db, today - timedelta(days=59), today - timedelta(days=30)),
        "ytd": await _count_range(db, jan1, today),
        "all_time": await _count_range(db, far_past, today),
    }

    window_30 = (today - timedelta(days=29), today)
    signups = {
        "today": await _signup_count(db, today, today),
        "last_7d": await _signup_count(db, today - timedelta(days=6), today),
        "last_30d": await _signup_count(db, *window_30),
        "ytd": await _signup_count(db, jan1, today),
    }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "timezone": TZ,
        "summary": summary,
        "signups": signups,
        "twitter_followers": await _twitter_follower_summary(db, today),
        "daily_series": await _daily_series(db, today - timedelta(days=89), today),
        "top_pages": await _top_list(db, "path", "path", *window_30),
        # Page views per first path segment ("nba", "tennis", "world-cup"),
        # human traffic only, last 30 days. The site orders its sport menu
        # by these (Predictium_Front_End /api/nav-order, Doyle 2026-10-26).
        "top_sections": await _top_list(
            db,
            "COALESCE(NULLIF(lower(split_part(path, '/', 2)), ''), '(root)')",
            "section",
            *window_30,
            limit=40,
        ),
        "top_referrers": await _top_referrers(db, *window_30),
        "utm_sources": await _top_list(
            db, "utm_source", "utm_source", *window_30,
            where_extra="AND NOT is_bot AND utm_source IS NOT NULL", limit=10,
        ),
        "utm_campaigns": await _top_list(
            db, "utm_campaign", "utm_campaign", *window_30,
            where_extra="AND NOT is_bot AND utm_campaign IS NOT NULL", limit=15,
        ),
        "utm_campaign_content": await _campaign_content(db, *window_30),
        "twitter_landing_pages": await _twitter_landing_pages(db, *window_30),
        "devices": await _top_list(db, "COALESCE(device, 'unknown')", "device", *window_30, limit=5),
        "countries": await _top_list(
            db, "COALESCE(country, '??')", "country", *window_30, limit=10
        ),
        "sport_countries": await _sport_countries(db, *window_30),
        "domains": await _top_list(db, "COALESCE(domain, 'unknown')", "domain", *window_30, limit=5),
        "bots": {
            "today": await _bot_hits(db, today, today),
            "last_30d": await _bot_hits(db, *window_30),
        },
        "anomaly_signals": {
            "today": await _direct_one_page_visitors(db, today, today),
            "last_30d": await _direct_one_page_visitors(db, *window_30),
        },
    }


async def build_daily_report(db: AsyncSession, report_date: Optional[date] = None) -> dict[str, Any]:
    """Daily report: the given day (default: yesterday) + WTD/MTD/YTD context."""
    if report_date is None:
        report_date = _now_local_date() - timedelta(days=1)

    prev_day = report_date - timedelta(days=1)
    week_ago = report_date - timedelta(days=6)
    prev_week_start, prev_week_end = report_date - timedelta(days=13), report_date - timedelta(days=7)
    month_start = date(report_date.year, report_date.month, 1)
    jan1 = date(report_date.year, 1, 1)

    account_days = await _new_accounts_safe()

    day = await _count_range(db, report_date, report_date)
    day["bot_hits"] = sum(b["hits"] for b in await _bot_hits(db, report_date, report_date))
    day["signups"] = await _signup_count(db, report_date, report_date)
    day["new_accounts"] = _new_accounts(account_days, report_date, report_date)
    day["direct_one_page"] = await _direct_one_page_visitors(db, report_date, report_date)

    prev = await _count_range(db, prev_day, prev_day)

    last7 = await _count_range(db, week_ago, report_date)
    last7["signups"] = await _signup_count(db, week_ago, report_date)
    last7["new_accounts"] = _new_accounts(account_days, week_ago, report_date)
    prev7 = await _count_range(db, prev_week_start, prev_week_end)

    mtd = await _count_range(db, month_start, report_date)
    mtd["signups"] = await _signup_count(db, month_start, report_date)
    mtd["new_accounts"] = _new_accounts(account_days, month_start, report_date)

    ytd = await _count_range(db, jan1, report_date)
    ytd["signups"] = await _signup_count(db, jan1, report_date)
    ytd["new_accounts"] = _new_accounts(account_days, jan1, report_date)

    return {
        "date": report_date.isoformat(),
        "timezone": TZ,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "day": day,
        "previous_day": prev,
        "last_7d": last7,
        "prev_7d": prev7,
        "mtd": mtd,
        "ytd": ytd,
        "daily_series_14d": await _daily_series(db, report_date - timedelta(days=13), report_date),
        "twitter_followers_14d": await _twitter_follower_series(
            db, report_date - timedelta(days=13), report_date
        ),
        "top_pages": await _top_list(db, "path", "path", report_date, report_date, limit=10),
        "top_referrers": await _top_referrers(db, report_date, report_date, limit=10),
        "countries": await _top_list(
            db,
            "COALESCE(NULLIF(country, ''), 'unknown')",
            "country",
            report_date,
            report_date,
            limit=10,
        ),
        # Seven days, not one: a single day per sport per country is too
        # thin to read.
        "sport_countries_7d": await _sport_countries(db, week_ago, report_date),
        "signup_sources_7d": await _signup_sources_summary_safe(db, week_ago, report_date),
        "bots": await _bot_hits(db, report_date, report_date, limit=10),
        "anomaly_signals": {
            "direct_one_page": day["direct_one_page"],
        },
    }


def _pct_change(current: int, previous: int) -> str:
    if previous == 0:
        return "—" if current == 0 else "new"
    sign = "+" if current >= previous else ""
    return f"{sign}{(current - previous) / previous * 100:.0f}%"


def _format_day_label(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%b %-d")


def _render_html_views_chart(series: list[dict[str, Any]]) -> str:
    max_views = max((int(d.get("pageviews") or 0) for d in series), default=0)
    if max_views <= 0:
        return "<p style='color:#666;margin:6px 0 0'>No page views recorded in the last 14 days.</p>"

    rows = []
    for point in series:
        views = int(point.get("pageviews") or 0)
        width = max(2, round((views / max_views) * 100)) if views else 0
        label = _format_day_label(point["date"])
        rows.append(
            "<tr>"
            f"<td style='padding:3px 8px 3px 0;white-space:nowrap;color:#555;font-size:12px'>{label}</td>"
            "<td style='padding:3px 8px;width:100%'>"
            f"<div style='background:#e6edf7;height:12px;width:{width}%;border-radius:2px'></div>"
            "</td>"
            f"<td style='padding:3px 0;text-align:right;font-size:12px'><b>{views:,}</b></td>"
            "</tr>"
        )
    return (
        "<table style='border-collapse:collapse;width:100%;margin-top:6px'>"
        + "".join(rows)
        + "</table>"
    )


def _render_slack_views_chart(series: list[dict[str, Any]]) -> str:
    max_views = max((int(d.get("pageviews") or 0) for d in series), default=0)
    if max_views <= 0:
        return "  (no page views recorded in the last 14 days)"

    rows = []
    max_bar_width = 18
    for point in series:
        views = int(point.get("pageviews") or 0)
        filled = max(1, round((views / max_views) * max_bar_width)) if views else 0
        bar = "█" * filled
        label = _format_day_label(point["date"])
        rows.append(f"  `{label:>6}` {bar:<{max_bar_width}} {views:,}")
    return "\n".join(rows)


def _render_html_follower_chart(series: list[dict[str, Any]]) -> str:
    points = [p for p in series if p.get("followers") is not None]
    if not points:
        return "<p style='color:#666;margin:6px 0 0'>No X follower snapshots recorded yet.</p>"

    min_followers = min(int(p["followers"]) for p in points)
    max_followers = max(int(p["followers"]) for p in points)
    spread = max(1, max_followers - min_followers)

    rows = []
    for point in series:
        label = _format_day_label(point["date"])
        followers = point.get("followers")
        if followers is None:
            rows.append(
                "<tr>"
                f"<td style='padding:3px 8px 3px 0;white-space:nowrap;color:#555;font-size:12px'>{label}</td>"
                "<td style='padding:3px 8px;width:100%;color:#999;font-size:12px'>No snapshot</td>"
                "<td style='padding:3px 0;text-align:right;font-size:12px'>-</td>"
                "</tr>"
            )
            continue
        value = int(followers)
        width = max(2, round(((value - min_followers) / spread) * 100)) if spread else 100
        rows.append(
            "<tr>"
            f"<td style='padding:3px 8px 3px 0;white-space:nowrap;color:#555;font-size:12px'>{label}</td>"
            "<td style='padding:3px 8px;width:100%'>"
            f"<div style='background:#e3f4ee;height:12px;width:{width}%;border-radius:2px'></div>"
            "</td>"
            f"<td style='padding:3px 0;text-align:right;font-size:12px'><b>{value:,}</b></td>"
            "</tr>"
        )
    return (
        "<table style='border-collapse:collapse;width:100%;margin-top:6px'>"
        + "".join(rows)
        + "</table>"
    )


def _render_slack_follower_chart(series: list[dict[str, Any]]) -> str:
    points = [p for p in series if p.get("followers") is not None]
    if not points:
        return "  (no X follower snapshots recorded yet)"

    min_followers = min(int(p["followers"]) for p in points)
    max_followers = max(int(p["followers"]) for p in points)
    spread = max(1, max_followers - min_followers)
    max_bar_width = 18
    rows = []
    for point in series:
        label = _format_day_label(point["date"])
        followers = point.get("followers")
        if followers is None:
            rows.append(f"  `{label:>6}` {'':<{max_bar_width}} -")
            continue
        value = int(followers)
        filled = max(1, round(((value - min_followers) / spread) * max_bar_width))
        bar = "█" * filled
        rows.append(f"  `{label:>6}` {bar:<{max_bar_width}} {value:,}")
    return "\n".join(rows)


def _escape_strings(value: Any, escape: Any) -> Any:
    """Copy of a report with every string escaped.

    Paths, referrers and other report values come from page-view rows that any
    visitor can write through the public tracking beacon, so they are escaped
    before they reach the HTML email or the Slack text.
    """
    if isinstance(value, str):
        return escape(value)
    if isinstance(value, dict):
        return {k: _escape_strings(v, escape) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_escape_strings(v, escape) for v in value]
    return value


def _slack_escape(text: str) -> str:
    """Slack mrkdwn control characters (&, <, >), per Slack's formatting docs."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_report_html(report: dict[str, Any]) -> str:
    """Simple, email-client-safe HTML for the daily report."""
    report = _escape_strings(report, lambda t: html.escape(t, quote=True))
    day, prev = report["day"], report["previous_day"]
    last7, prev7 = report["last_7d"], report["prev_7d"]
    mtd, ytd = report["mtd"], report["ytd"]

    def row(label: str, pv: Any, uv: Any, extra: str = "") -> str:
        return (
            f"<tr><td style='padding:6px 12px'>{label}</td>"
            f"<td style='padding:6px 12px;text-align:right'><b>{pv}</b></td>"
            f"<td style='padding:6px 12px;text-align:right'>{uv}</td>"
            f"<td style='padding:6px 12px;text-align:right'>{extra}</td></tr>"
        )

    pages = "".join(
        f"<tr><td style='padding:4px 12px'>{p['path']}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{p['views']}</td></tr>"
        for p in report["top_pages"]
    ) or "<tr><td style='padding:4px 12px' colspan='2'>No page views recorded</td></tr>"

    refs = "".join(
        f"<tr><td style='padding:4px 12px'>{r['referrer']}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{r['views']}</td></tr>"
        for r in report["top_referrers"]
    ) or "<tr><td style='padding:4px 12px' colspan='2'>No external referrers</td></tr>"

    bots = "".join(
        f"<tr><td style='padding:4px 12px'>{b['bot']}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{b['hits']}</td></tr>"
        for b in report["bots"]
    ) or "<tr><td style='padding:4px 12px' colspan='2'>No AI/search crawler hits</td></tr>"

    countries = "".join(
        f"<tr><td style='padding:4px 12px'>{c['country']}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{c['views']}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{c['visitors']}</td></tr>"
        for c in report.get("countries", [])
    ) or "<tr><td style='padding:4px 12px' colspan='3'>No country data recorded</td></tr>"

    sport_rows = "".join(
        f"<tr><td style='padding:4px 12px'>{s['sport']}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{s['views']:,}</td>"
        f"<td style='padding:4px 12px;text-align:right'>{s['non_us_share'] * 100:.0f}%</td>"
        f"<td style='padding:4px 12px'>{_top_countries_text(s)}</td></tr>"
        for s in report.get("sport_countries_7d", [])
    ) or "<tr><td style='padding:4px 12px' colspan='4'>No page views recorded</td></tr>"

    th = "padding:6px 12px;text-align:left;border-bottom:1px solid #ddd"
    thr = "padding:6px 12px;text-align:right;border-bottom:1px solid #ddd"

    return f"""
<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:0 auto;color:#111">
  <h2 style="margin-bottom:4px">Predictium Traffic Report — {report['date']}</h2>
  <p style="color:#666;margin-top:0">All times US Eastern. Bots excluded from page views/visitors.</p>

  <table style="border-collapse:collapse;width:100%;border:1px solid #ddd">
    <tr style="background:#f5f5f5">
      <th style="{th}">Period</th><th style="{thr}">Page views</th>
      <th style="{thr}">Visitors</th><th style="{thr}">Signups</th>
    </tr>
    {row(f"{report['date']} (vs prev day {_pct_change(day['pageviews'], prev['pageviews'])})", day['pageviews'], day['visitors'], _signups_text(day))}
    {row(f"Last 7 days (vs prior 7d {_pct_change(last7['pageviews'], prev7['pageviews'])})", last7['pageviews'], last7['visitors'], _signups_text(last7))}
    {row("Month to date", mtd['pageviews'], mtd['visitors'], _signups_text(mtd))}
    {row("Year to date", ytd['pageviews'], ytd['visitors'], _signups_text(ytd))}
  </table>

  <p style="margin:16px 0 4px"><b>Views per day</b></p>
  {_render_html_views_chart(report.get('daily_series_14d', []))}

  <p style="margin:16px 0 4px"><b>@PredictiumAI followers</b></p>
  {_render_html_follower_chart(report.get('twitter_followers_14d', []))}

  <p style="margin:16px 0 4px"><b>AI &amp; search crawler hits ({day.get('bot_hits', 0)} total)</b></p>
  <table style="border-collapse:collapse;width:100%;border:1px solid #ddd">{bots}</table>

  <p style="margin:16px 0 4px"><b>Top pages</b></p>
  <table style="border-collapse:collapse;width:100%;border:1px solid #ddd">{pages}</table>

  <p style="margin:16px 0 4px"><b>Top referrers</b></p>
  <table style="border-collapse:collapse;width:100%;border:1px solid #ddd">{refs}</table>

  <p style="margin:16px 0 4px"><b>Top countries</b></p>
  <table style="border-collapse:collapse;width:100%;border:1px solid #ddd">{countries}</table>

  <p style="margin:16px 0 4px"><b>By sport, last 7 days: share of views from outside the US</b></p>
  <table style="border-collapse:collapse;width:100%;border:1px solid #ddd">
    <tr style="background:#f5f5f5">
      <th style="{th}">Sport</th><th style="{thr}">Views</th>
      <th style="{thr}">Outside US</th><th style="{th}">Top other countries</th>
    </tr>
    {sport_rows}
  </table>

  <p style="margin:16px 0 4px"><b>Sign-ups by source, last 7 days (where each new user first came from)</b></p>
  <p style="margin:0">{_signup_sources_line(report.get("signup_sources_7d", {}))}</p>

  <p style="color:#999;font-size:12px;margin-top:20px">
    Full dashboard: <a href="https://www.predictium.ai/admin/traffic">predictium.ai/admin/traffic</a>
  </p>
</div>
"""


def send_report_email(report: dict[str, Any]) -> bool:
    """Send the daily report via AWS SES. Returns True on success."""
    settings = get_settings()
    if not settings.report_email_to or not settings.report_email_from:
        logger.info("Daily report email skipped: REPORT_EMAIL_TO/FROM not configured")
        return False

    ses = boto3.client(
        "ses",
        region_name=settings.ses_region or settings.aws_region,
        aws_access_key_id=settings.aws_access_key_id or None,
        aws_secret_access_key=settings.aws_secret_access_key or None,
    )
    day = report["day"]
    subject = (
        f"Predictium traffic {report['date']}: {day['pageviews']} views, "
        f"{day['visitors']} visitors, {_signups_text(day)}"
    )
    ses.send_email(
        Source=settings.report_email_from,
        Destination={"ToAddresses": [a.strip() for a in settings.report_email_to.split(",") if a.strip()]},
        Message={
            "Subject": {"Data": subject},
            "Body": {"Html": {"Data": render_report_html(report)}},
        },
    )
    logger.info("Daily traffic report emailed for %s", report["date"])
    return True


def render_report_slack(report: dict[str, Any]) -> dict[str, Any]:
    """Slack incoming-webhook payload (mrkdwn) for the daily report."""
    report = _escape_strings(report, _slack_escape)
    day, prev = report["day"], report["previous_day"]
    last7, prev7 = report["last_7d"], report["prev_7d"]
    mtd, ytd = report["mtd"], report["ytd"]

    bots = ", ".join(f"{b['bot']} {b['hits']}" for b in report["bots"][:6]) or "none"
    pages = "\n".join(
        f"  {i + 1}. `{p['path']}` — {p['views']}"
        for i, p in enumerate(report["top_pages"][:5])
    ) or "  (no page views recorded)"
    refs = "\n".join(
        f"  {i + 1}. {r['referrer']} — {r['views']}"
        for i, r in enumerate(report["top_referrers"][:5])
    ) or "  (no external referrers)"
    countries = "\n".join(
        f"  {i + 1}. {c['country']} — {c['views']} views · {c['visitors']} visitors"
        for i, c in enumerate(report.get("countries", [])[:5])
    ) or "  (no country data recorded)"
    by_sport = "\n".join(
        f"  {_sport_country_line(s)}" for s in report.get("sport_countries_7d", [])
    ) or "  (no page views recorded)"
    views_chart = _render_slack_views_chart(report.get("daily_series_14d", []))
    follower_chart = _render_slack_follower_chart(report.get("twitter_followers_14d", []))
    follower_points = [p for p in report.get("twitter_followers_14d", []) if p.get("followers") is not None]
    follower_line = "X followers: no snapshots yet"
    if follower_points:
        current_followers = int(follower_points[-1]["followers"])
        previous_followers = int(follower_points[-2]["followers"]) if len(follower_points) > 1 else current_followers
        delta = current_followers - previous_followers
        follower_line = f"X followers: *{current_followers:,}* ({delta:+,} vs prior snapshot)"

    text_lines = [
        f"*Predictium Traffic — {report['date']}* (US Eastern, bots excluded)",
        f"Yesterday: *{day['pageviews']:,}* views · {day['visitors']:,} visitors · "
        f"{_signups_text(day)} ({_pct_change(day['pageviews'], prev['pageviews'])} vs prior day)",
        f"Last 7d: {last7['pageviews']:,} views ({_pct_change(last7['pageviews'], prev7['pageviews'])} vs prior 7d) · "
        f"MTD {mtd['pageviews']:,} · YTD {ytd['pageviews']:,}",
        f"*Views per day:*\n{views_chart}",
        follower_line,
        f"*@PredictiumAI followers:*\n{follower_chart}",
        f"AI/search crawler hits: {day.get('bot_hits', 0)} ({bots})",
        f"*Top pages:*\n{pages}",
        f"*Top referrers:*\n{refs}",
        f"*Top countries:*\n{countries}",
        f"*By sport, last 7 days (share of views from outside the US):*\n{by_sport}",
        f"*Sign-ups by source, last 7 days:* {_signup_sources_line(report.get('signup_sources_7d', {}))}",
        "<https://www.predictium.ai/admin/traffic|Full dashboard →>",
    ]
    return {"text": "\n".join(text_lines)}


async def send_report_slack(report: dict[str, Any]) -> bool:
    """Post the daily report to Slack via incoming webhook. True on success."""
    settings = get_settings()
    if not settings.slack_webhook_url:
        logger.info("Daily report Slack post skipped: SLACK_WEBHOOK_URL not configured")
        return False
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(settings.slack_webhook_url, json=render_report_slack(report))
        resp.raise_for_status()
    logger.info("Daily traffic report posted to Slack for %s", report["date"])
    return True


async def send_daily_report(db: AsyncSession, report_date: Optional[date] = None) -> dict[str, Any]:
    """Build the report, then email it and post it to Slack.

    Delivery failures are logged, never raised — each channel is independent.
    """
    report = await build_daily_report(db, report_date)
    try:
        report["emailed"] = await asyncio.to_thread(send_report_email, report)
    except Exception:
        logger.exception("Failed to send daily traffic report email")
        report["emailed"] = False
    try:
        report["slacked"] = await send_report_slack(report)
    except Exception:
        logger.exception("Failed to post daily traffic report to Slack")
        report["slacked"] = False
    return report
