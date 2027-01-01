"""
Application configuration using Pydantic Settings.
All settings are loaded from environment variables.
"""

import re
from functools import lru_cache
from typing import FrozenSet, List, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Hosts that only the machine itself can serve a browser page from.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})

# A Cognito sub, the id of one account.
_SUB = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        hide_input_in_errors=True,  # the input holds every secret below
    )

    # Database
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/predictium"
    database_password: str = ""

    # AWS Cognito
    cognito_user_pool_id: str
    cognito_client_id: str
    cognito_region: str = "us-east-1"
    # Comma-separated app clients whose tokens the API accepts (the website,
    # then the mobile app's "predictium-mobile"). Empty means the single
    # COGNITO_CLIENT_ID, exactly as before.
    cognito_client_ids: str = ""

    # Stripe
    stripe_secret_key: str
    stripe_webhook_secret: str
    stripe_premium_price_id: str = ""  # backwards compat → maps to monthly
    stripe_weekly_price_id: str = ""
    stripe_monthly_price_id: str = ""
    stripe_season_price_id: str = ""
    stripe_data_api_price_id: str = ""
    # Paid launch catalog (2026-11-13, Doyle: Pro for every sport except
    # tennis, a standalone Tennis tier, and a Pro + Tennis bundle; monthly and
    # annual; no day or season pass). TEST-mode price ids until launch.
    stripe_pro_monthly_price_id: str = ""
    stripe_pro_annual_price_id: str = ""
    stripe_tennis_monthly_price_id: str = ""
    stripe_tennis_annual_price_id: str = ""
    stripe_bundle_monthly_price_id: str = ""
    stripe_bundle_annual_price_id: str = ""
    # Prices no longer sold that existing subscribers still pay, as
    # "plan:price_id" separated by commas. Move an id here when you replace
    # it above, or its subscribers lose access at their next renewal.
    stripe_retired_price_ids: str = ""
    # FOUNDER50: percent_off 50, duration forever. Applied server-side to a
    # founder's checkout. Empty refuses a founder's checkout (503) rather than
    # charging them full price. Who is a founder is not a setting: see
    # app.billing_catalog.FOUNDER_CUTOFF.
    stripe_founder_coupon_id: str = ""
    # Accounts Doyle honors as founders although they signed up after the
    # close: their Cognito subs, separated by commas. Keep it in the secret
    # store. Empty means nobody. An entry that is not a sub is ignored.
    founder_exception_subs: SecretStr = SecretStr("")
    # Stripe Managed Payments (Stripe as merchant of record) on new Checkout
    # Sessions. Chosen, waiting for Stripe's approval: off means the session is built exactly as if this
    # did not exist. Read docs/BILLING_CONTRACT.md before turning it on.
    stripe_managed_payments: bool = False
    # Where Stripe sends the buyer back. Checkout and portal URLs are built
    # here from this, never taken from the client.
    frontend_url: str = "https://www.predictium.ai"
    # BETA: every new user is created with plan "premium". Set False at paid
    # launch so new users start on "free".
    beta_auto_premium: bool = True
    # A paid subscription stays active this long past current_period_end, so
    # a late renewal webhook does not lock a paying user out.
    subscription_grace_hours: int = 72
    # A renewal failed and Stripe is retrying the card: they keep access
    # (Doyle, 2026-12-25) until Stripe cancels it or marks it unpaid.
    past_due_grants_access: bool = True
    # ...and never longer than this after the unpaid invoice, in case the
    # event that ends it is lost. It must outlast the retry window set in the
    # Stripe Dashboard: 14 days, plus 3 for Stripe to redeliver, plus slack.
    past_due_access_days: int = 21
    # True from paid launch. Startup then refuses a configuration that would
    # be wrong for paying users: no founder coupon (founders cannot check out)
    # or the beta auto-grant once Pro is on sale. With a key for real money,
    # checkout sells nothing until this is True.
    paid_launch: bool = False

    @model_validator(mode="after")
    def _retired_prices_are_readable(self) -> "Settings":
        from app.billing_catalog import PLANS, retired_prices  # it imports Settings

        retired = retired_prices(self.stripe_retired_price_ids)
        for plan in PLANS.values():
            on_sale = getattr(self, plan.price_setting)
            if retired.get(on_sale, plan.id) != plan.id:
                raise ValueError(f"{on_sale} is on sale as {plan.id} and retired as {retired[on_sale]}")
        return self

    @model_validator(mode="after")
    def _paid_launch_is_closed(self) -> "Settings":
        if self.paid_launch:
            missing = [
                name
                for name, ok in (
                    ("STRIPE_FOUNDER_COUPON_ID", bool(self.stripe_founder_coupon_id)),
                    ("BETA_AUTO_PREMIUM=false", not self.beta_auto_premium or not self.pro_on_sale),
                    ("a live Stripe key when APP_ENV=production", self.stripe_key_is_known_live or not self.is_production),
                )
                if not ok
            ]
            if missing:
                raise ValueError(f"PAID_LAUNCH requires: {', '.join(missing)}")
        return self

    # RevenueCat (mobile in-app purchases). DELETE /me uses the secret key to
    # delete the subscriber keyed on the Cognito sub. Empty skips that step.
    revenuecat_secret_key: str = ""

    # AWS S3
    s3_predictions_bucket: str = "predictium-predictions"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_region: str = "us-east-1"

    # Analytics (first-party traffic tracking)
    analytics_ingest_key: str = ""  # shared secret; frontend server sends X-Analytics-Key
    report_email_to: str = ""       # comma-separated recipients for the daily traffic report
    report_email_from: str = ""     # SES-verified sender address
    report_hour_utc: int = 11       # daily report send hour (11 UTC ≈ 6-7am US Eastern)
    ses_region: str = ""            # defaults to aws_region when empty
    slack_webhook_url: str = ""     # Slack incoming webhook; posts the daily report to a channel
    # Accounts left out of the report's new-account count (comma-separated
    # emails; an entry starting with "@" excludes a domain). Empty counts all.
    signup_exclude_emails: str = ""

    # CORS
    allowed_origins: str = "http://localhost:3000"

    # App
    app_env: str = "development"
    log_level: str = "INFO"

    @property
    def cors_origins(self) -> List[str]:
        """Parse comma-separated CORS origins into a list."""
        return [origin.strip() for origin in self.allowed_origins.split(",")]

    @property
    def cognito_issuer(self) -> str:
        """Construct the Cognito issuer URL."""
        return f"https://cognito-idp.{self.cognito_region}.amazonaws.com/{self.cognito_user_pool_id}"

    @property
    def cognito_client_id_allowlist(self) -> frozenset:
        """The app clients whose tokens are accepted."""
        listed = [c.strip() for c in (self.cognito_client_ids or "").split(",") if c.strip()]
        return frozenset(listed or ([self.cognito_client_id] if self.cognito_client_id else []))

    @property
    def cognito_jwks_url(self) -> str:
        """Construct the Cognito JWKS URL."""
        return f"{self.cognito_issuer}/.well-known/jwks.json"

    def cors_origins_warning(self) -> str | None:
        """A startup warning when a non-development server would refuse the
        site's own browser calls: ALLOWED_ORIGINS unset, empty, or listing only
        local origins. Logged only; behaviour is unchanged (2026-11-16: the
        production API ran on the localhost default and every call from
        www.predictium.ai failed its CORS preflight). Never raises: an origin
        urlsplit cannot parse (e.g. "http://[::1") counts as not local and is
        named in the warning, since the server starts with it either way."""
        if self.app_env.lower() == "development":
            return None
        origins = [o for o in self.cors_origins if o]
        unparseable: list[str] = []
        local = True
        for o in origins:
            try:
                host = urlsplit(o).hostname or ""
            except ValueError:
                unparseable.append(o)
                local = False
                continue
            if host not in _LOCAL_HOSTS:
                local = False
        if "allowed_origins" not in self.model_fields_set:
            why = "ALLOWED_ORIGINS is not set"
        elif not origins:
            why = "ALLOWED_ORIGINS is empty"
        elif unparseable:
            why = f"ALLOWED_ORIGINS has origins that cannot be parsed: {unparseable}"
        elif local:
            why = "ALLOWED_ORIGINS lists only local origins"
        else:
            return None
        return (
            f"{why} (APP_ENV={self.app_env}); CORS allows only {self.cors_origins}, so browser "
            "calls from the site will fail. Set ALLOWED_ORIGINS=https://www.predictium.ai,https://predictium.ai."
        )

    def _founder_exception_entries(self) -> Tuple[FrozenSet[str], int]:
        """The subs listed, and how many entries are not one."""
        entries = [e for e in re.split(r"[\s,]+", self.founder_exception_subs.get_secret_value().lower()) if e]
        subs = [e for e in entries if _SUB.fullmatch(e)]
        return frozenset(subs), len(entries) - len(subs)

    @property
    def founder_exceptions(self) -> FrozenSet[str]:
        """Accounts that are founders whatever day they signed up."""
        return self._founder_exception_entries()[0]

    @property
    def founder_exceptions_malformed(self) -> int:
        """Entries that were ignored. Say how many, never what they were."""
        return self._founder_exception_entries()[1]

    @property
    def pro_on_sale(self) -> bool:
        """Whether any plan that opens Pro has a price. Tennis opens first."""
        return bool(
            self.stripe_pro_monthly_price_id or self.stripe_pro_annual_price_id
            or self.stripe_bundle_monthly_price_id or self.stripe_bundle_annual_price_id
        )

    @property
    def stripe_live_key(self) -> bool:
        """Whether to treat the Stripe key as one for real money.

        Everything that is not plainly a TEST key is: a stray space or quote
        mark, capitals, an organization key. Mistaking a TEST key for a live
        one sells nothing; the other way round charges people by accident and
        refuses the events that say they paid.
        """
        return not self.stripe_secret_key.startswith(("sk_test_", "rk_test_"))

    @property
    def stripe_key_is_known_live(self) -> bool:
        """A live key exactly as Stripe writes it: what paid launch needs."""
        return self.stripe_secret_key.startswith(("sk_live_", "rk_live_"))

    @property
    def sales_open(self) -> bool:
        """Whether checkout may sell. Price ids and a live key are not enough:
        real money also needs PAID_LAUNCH. A TEST key always may."""
        return self.paid_launch or not self.stripe_live_key

    @property
    def is_production(self) -> bool:
        """Check if running in production environment."""
        return self.app_env.lower() == "production"

    @property
    def effective_database_url(self) -> str:
        """Return the database URL, overlaying a managed secret password if present."""
        if not self.database_password:
            return self.database_url
        parsed = urlsplit(self.database_url)
        if parsed.username is None or parsed.hostname is None:
            return self.database_url
        username = quote(parsed.username, safe="")
        password = quote(self.database_password, safe="")
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{username}:{password}@{host}"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return urlunsplit(
            (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
        )


@lru_cache()
def get_settings() -> Settings:
    """
    Get cached settings instance.
    Uses lru_cache to ensure settings are only loaded once.
    """
    return Settings()
