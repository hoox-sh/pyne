# Copyright (C) 2024-2026 jango_blockchained
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Requested-feed registry and stale-feed gap closing (PYNE_PERSIST_FEEDS).

A request that matches a stored feed whose last update lies far outside the
requested window must not be served a recent island on top of ancient data:
the missing range is fetched and the internal hole is closed. The behavior is
on by default and can be disabled with ``PYNE_PERSIST_FEEDS=0``.
"""

from __future__ import annotations

import pytest

from backend.api import data_series as data_api
from backend.api import gap_healer
from backend.api.live_ensure import ensure_live_session
from backend.datastore import series as series_store
from backend.datastore.series import make_key


NOW = 1_700_000_040
MIN = 60
KEY_TEXT = "binance|spot|BTC/USDT|1m"
KEY = make_key("binance", "BTC/USDT", "1m")
MONTH_S = 30 * 24 * 3600


def candle(t_s: int, px: float = 100.0) -> list[float]:
    return [t_s * 1000, px, px + 1.0, px - 1.0, px + 0.5, 10.0]


def bar(t_s: int, px: float = 100.0) -> dict:
    return {"time": t_s, "open": px, "high": px + 1.0, "low": px - 1.0, "close": px + 0.5, "volume": 10.0}


class FakeExchange:
    """Serves ``fetch_ohlcv`` from memory; records every call."""

    def __init__(self) -> None:
        self.candles: list[list[float]] = []
        self.calls: list[dict] = []

    def fetch_ohlcv(self, symbol, timeframe="1m", since=None, limit=None):
        self.calls.append({"symbol": symbol, "timeframe": timeframe, "since": since, "limit": limit})
        rows = [c for c in self.candles if since is None or c[0] >= since]
        return rows[:limit] if limit else rows


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PYNE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("PYNE_FEED", raising=False)
    monkeypatch.delenv("PYNE_PERSIST_FEEDS", raising=False)
    monkeypatch.setattr(series_store, "now_seconds", lambda: NOW)
    data_api._reset_walk_cache_for_tests()
    gap_healer._reset_gap_healer_for_tests()
    yield
    data_api._reset_walk_cache_for_tests()
    gap_healer._reset_gap_healer_for_tests()


@pytest.fixture
def store():
    return series_store.get_store()


@pytest.fixture
def exchange(monkeypatch) -> FakeExchange:
    fake = FakeExchange()
    from backend.api import datafeed as datafeed_mod

    monkeypatch.setattr(datafeed_mod, "_make_provider", lambda _exchange, _credentials=None, _market="spot": fake)
    return fake


# ── registry ──────────────────────────────────────────────────────────────


class TestRegistry:
    def test_provide_records_the_feed(self, store):
        data_api.record_feed_request(KEY)
        data_api.record_feed_request(KEY)
        feeds = store.requested_feeds()
        assert [f.text for f in feeds] == [KEY_TEXT]
        assert store.requested_feed_count() == 1

    def test_distinct_feeds_are_all_kept(self, store):
        other = make_key("binance", "ETH/USDT", "1h", "swap")
        data_api.record_feed_request(KEY)
        data_api.record_feed_request(other)
        assert {f.text for f in store.requested_feeds()} == {KEY_TEXT, other.text}
        assert store.requested_feed_count() == 2

    def test_flag_off_disables_recording(self, store, monkeypatch):
        monkeypatch.setenv("PYNE_PERSIST_FEEDS", "0")
        data_api.record_feed_request(KEY)
        assert store.requested_feeds() == []

    def test_registry_survives_store_reopen(self, store, monkeypatch, tmp_path):
        data_api.record_feed_request(KEY)
        # Reopen the database from disk: the registry must persist.
        monkeypatch.setenv("PYNE_DATA_DIR", str(tmp_path / "data"))
        series_store._STORE = None
        reopened = series_store.get_store()
        assert [f.text for f in reopened.requested_feeds()] == [KEY_TEXT]

    def test_purge_forgets_the_feed(self, store):
        data_api.record_feed_request(KEY)
        store.provide(KEY, [bar(NOW + i * MIN) for i in range(3)])
        store.purge(KEY)
        assert store.requested_feeds() == []
        assert store.requested_feed_count() == 0


# ── gap close on fetch ──────────────────────────────────────────────────────


class TestGapCloseOnFetch:
    def _seed_old_bars(self, store):
        # Two months of silence after a batch of old bars.
        old = [bar(NOW - 2 * MONTH_S + i * MIN) for i in range(30)]
        store.provide(KEY, old, source="test")

    def test_stale_feed_is_backfilled_on_fetch(self, store, exchange):
        self._seed_old_bars(store)
        exchange.candles = [candle(t) for t in range(NOW - 2 * MONTH_S, NOW + MIN, MIN)]
        result = data_api.fetch_history(KEY, 10)
        assert result["backfilled"] >= 1
        assert store.holes(KEY, MIN) == []

    def test_flag_off_leaves_the_gap(self, store, exchange, monkeypatch):
        monkeypatch.setenv("PYNE_PERSIST_FEEDS", "0")
        self._seed_old_bars(store)
        exchange.candles = [candle(t) for t in range(NOW - 2 * MONTH_S, NOW + MIN, MIN)]
        result = data_api.fetch_history(KEY, 10)
        assert result["backfilled"] == 0
        assert store.holes(KEY, MIN) != []

    def test_fetch_response_reports_backfilled(self, store, exchange):
        self._seed_old_bars(store)
        exchange.candles = [candle(t) for t in range(NOW - 2 * MONTH_S, NOW + MIN, MIN)]
        result = data_api.fetch_history(KEY, 10)
        assert "backfilled" in result


# ── ensure path (WS subscribe / session create) ─────────────────────────────


class TestEnsureRefreshesStaleFeed:
    def test_stale_but_long_series_is_refreshed(self, store, exchange):
        # Enough stored bars to satisfy history_bars, but all two months old.
        old = [bar(NOW - 2 * MONTH_S + i * MIN) for i in range(60)]
        store.provide(KEY, old, source="test")
        exchange.candles = [candle(t) for t in range(NOW - 2 * MIN, NOW + MIN, MIN)]
        out = ensure_live_session("series", KEY_TEXT, 10)
        assert out["outcome"] == "ready"
        assert out["newest"] >= NOW - MIN  # served fresh data, not the 2-month-old tip
        assert exchange.calls, "stale feed must trigger an upstream fetch"

    def test_fresh_series_is_not_refetched(self, store, exchange):
        fresh = [bar(NOW - i * MIN) for i in range(20)]
        store.provide(KEY, fresh, source="test")
        out = ensure_live_session("series", KEY_TEXT, 10)
        assert out["outcome"] == "ready"
        assert exchange.calls == []


# ── healer covers dormant requested feeds ────────────────────────────────────


class TestHealerCoversRequestedFeeds:
    def _seed_dormant_holed_feed(self, store, monkeypatch):
        old_now = NOW - 10_000
        monkeypatch.setattr(series_store, "now_seconds", lambda: old_now)
        first = [bar(old_now - 20 * MIN + i * MIN) for i in range(10)]
        second = [bar(old_now + 20 * MIN + i * MIN) for i in range(10)]
        store.provide(KEY, first, source="test")
        store.provide(KEY, second, source="test")
        data_api.record_feed_request(KEY)  # registry entry written at old time
        monkeypatch.setattr(series_store, "now_seconds", lambda: NOW)

    def test_dormant_requested_feed_is_healed(self, store, exchange, monkeypatch):
        self._seed_dormant_holed_feed(store, monkeypatch)
        old_now = NOW - 10_000
        exchange.candles = [candle(t) for t in range(old_now - 30 * MIN, NOW + MIN, MIN)]
        report = gap_healer.sweep_once(now_s=NOW)
        assert report["filled"] >= 1
        assert store.holes(KEY, MIN) == []

    def test_flag_off_skips_dormant_requested_feed(self, store, exchange, monkeypatch):
        monkeypatch.setenv("PYNE_PERSIST_FEEDS", "0")
        self._seed_dormant_holed_feed(store, monkeypatch)
        exchange.candles = [candle(t) for t in range(NOW - 10_000 - 30 * MIN, NOW + MIN, MIN)]
        report = gap_healer.sweep_once(now_s=NOW)
        assert report["filled"] == 0
        assert store.holes(KEY, MIN) != []
