"""Test defaults: the settings the app refuses to start without.

Only fills what is unset, so a real environment always wins, and the values
here are dummies: no test reaches Cognito, Stripe, S3 or a real database.
"""

import os

for key, value in {
    "COGNITO_USER_POOL_ID": "us-east-1_test",
    "COGNITO_CLIENT_ID": "test-client",
    "STRIPE_SECRET_KEY": "sk_test_dummy",
    "STRIPE_WEBHOOK_SECRET": "whsec_dummy",
}.items():
    os.environ.setdefault(key, value)

import pytest  # noqa: E402  (after the settings above, which the app reads on import)


@pytest.fixture(autouse=True)
def stripe_is_never_reached(monkeypatch):
    """A Stripe call a test forgot to fake fails here instead of going out."""
    import stripe

    def refuse(self, method, url, *args, **kwargs):
        raise AssertionError(f"a test tried to reach Stripe: {method} {url}")
    monkeypatch.setattr(type(stripe.new_default_http_client()), "request", refuse)
    monkeypatch.setattr(stripe._http_client.HTTPXClient, "request_async", refuse)
