import pytest
from predictium_odds.books import kalshi


def test_public_series_reader_owns_pagination(monkeypatch):
    calls = []

    def fake(path, key, **params):
        calls.append((path, key, params))
        return [{"ticker": "KXNCAAMBTOTAL-GAME-140"}]

    monkeypatch.setattr(kalshi, "_paged", fake)
    assert kalshi.fetch_series_markets("KXNCAAMBTOTAL") == [
        {"ticker": "KXNCAAMBTOTAL-GAME-140"}
    ]
    assert calls == [("markets", "markets", {
        "series_ticker": "KXNCAAMBTOTAL", "status": "open", "limit": 1000,
    })]


@pytest.mark.parametrize("series,status,limit", [
    ("NCAAMBTOTAL", "open", 1000),
    ("KXNCAAMBTOTAL", "trading", 1000),
    ("KXNCAAMBTOTAL", "open", 0),
])
def test_public_series_reader_rejects_invalid_scope(series, status, limit):
    with pytest.raises(ValueError):
        kalshi.fetch_series_markets(series, status=status, limit=limit)
