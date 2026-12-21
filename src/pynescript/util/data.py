# Copyright (C) 2024-2026 jango_blockchained
#
# This file is part of pynescript.
#
# pynescript is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# pynescript is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with pynescript.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Historical market data providers for Pine evaluation and CLI ``data``.

Providers:

- :class:`MockDataProvider` — deterministic synthetic OHLCV (tests / demos)
- :class:`YahooFinanceProvider` — yfinance bars
- :class:`AlphaVantageProvider` — Alpha Vantage REST
- :class:`CCXTProvider` — crypto OHLCV via CCXT
- :class:`ChartOHLCVProvider` — in-memory chart bars for ``request.security``

Factory helpers: :func:`get_provider`, :func:`resolve_request_sources`
(wires Runtime / Pro API ``data_source`` options).

Usage::

    from pynescript.util.data import YahooFinanceProvider

    provider = YahooFinanceProvider()
    data = provider.fetch("AAPL", "1y", "1d")
    print(data['close'][:5])
"""

from __future__ import annotations

import logging
import random
import time

from abc import ABC
from abc import abstractmethod
from datetime import datetime
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from pynescript import stats as _stats
from pynescript.debug import scoped_debug


_log = logging.getLogger(__name__)

#: Emit one debug line for this module when ``PYNE_DEBUG`` is enabled.
_dbg = scoped_debug(__name__, _log)


class DataProvider(ABC):
    """Abstract base class for data providers."""

    @abstractmethod
    def fetch(
        self,
        symbol: str,
        period: str = "1y",
        interval: str = "1d",
    ) -> dict[str, Any]:
        """Fetch historical data.

        Args:
            symbol: Stock/asset symbol (e.g., "AAPL", "BTC-USD")
            period: Time period (e.g., "1d", "1w", "1mo", "1y", "5y")
            interval: Data interval (e.g., "1m", "5m", "1h", "1d", "1w")

        Returns:
            Dictionary with 'open', 'high', 'low', 'close', 'volume' keys

        Raises:
            DataProviderError: If data fetch fails
        """
        ...

    @abstractmethod
    def fetch_quote(self, symbol: str) -> dict[str, Any]:
        """Fetch current quote.

        Args:
            symbol: Stock/asset symbol

        Returns:
            Dictionary with price data
        """
        ...


class DataProviderError(Exception):
    """Error raised by data providers."""

    pass


class ChartOHLCVProvider(DataProvider):
    """Historical provider backed by in-memory chart bars (Runtime OHLCV).

    Used so ``request.security`` on the chart symbol returns the same series
    the script is evaluating, without network I/O.
    """

    def __init__(self, bars: list[dict[str, Any]], symbol: str = "CHART"):
        self._bars = list(bars or [])
        self._symbol = str(symbol).upper()

    def _matches_chart(self, symbol: str) -> bool:
        """Only serve bars for the chart symbol (not foreign fundamentals)."""
        s = str(symbol or "").strip().upper()
        chart = (self._symbol or "CHART").strip().upper()
        if not s or s in {"CHART", "SYMBOL", "TICKER", "NONE", chart}:
            return True
        if s.split(":")[-1] == chart.split(":")[-1]:
            return True
        return False

    def fetch(
        self,
        symbol: str = "CHART",
        period: str = "1y",
        interval: str = "1d",
    ) -> dict[str, Any]:
        _ = period, interval
        empty = {
            "open": [],
            "high": [],
            "low": [],
            "close": [],
            "volume": [],
            "time": [],
            "symbol": self._symbol,
        }
        if not self._matches_chart(symbol):
            return empty
        bars = self._bars
        if not bars:
            return empty
        return {
            "open": [float(b.get("open", 0.0)) for b in bars],
            "high": [float(b.get("high", 0.0)) for b in bars],
            "low": [float(b.get("low", 0.0)) for b in bars],
            "close": [float(b.get("close", 0.0)) for b in bars],
            "volume": [float(b.get("volume", 0.0)) for b in bars],
            "time": [b.get("time", 0) for b in bars],
            "symbol": self._symbol,
        }

    def fetch_quote(self, symbol: str) -> dict[str, Any]:
        if not self._matches_chart(symbol) or not self._bars:
            return {"last": 0.0, "close": 0.0, "symbol": self._symbol}
        last = self._bars[-1]
        c = float(last.get("close", 0.0))
        return {
            "symbol": self._symbol,
            "last": c,
            "close": c,
            "open": float(last.get("open", c)),
            "high": float(last.get("high", c)),
            "low": float(last.get("low", c)),
            "volume": float(last.get("volume", 0.0)),
            "timestamp": last.get("time", 0),
        }


class MockDataProvider(DataProvider):
    """Mock data provider for testing and development.

    Generates realistic-looking OHLCV data without external API calls.
    """

    def __init__(self, seed: int | None = None):
        """Initialize mock provider.

        Args:
            seed: Random seed for reproducible data
        """
        self._rng = random.Random(seed)

    def fetch(
        self,
        symbol: str = "TEST",
        period: str = "1y",
        interval: str = "1d",
    ) -> dict[str, Any]:
        """Generate mock OHLCV data.

        Args:
            symbol: Symbol name (used for seed)
            period: Time period
            interval: Data interval

        Returns:
            Dictionary with mock OHLCV data
        """
        period_map = {
            "1d": 1,
            "1w": 7,
            "1mo": 30,
            "3mo": 90,
            "6mo": 180,
            "1y": 365,
            "2y": 730,
            "5y": 1825,
        }
        days = period_map.get(period, 365)

        num_bars = min(days, 5000)
        start_price = self._get_seed_price(symbol)

        close = [start_price]
        for _ in range(num_bars - 1):
            change = self._rng.gauss(0.0005, 0.02) * close[-1]
            close.append(max(close[-1] + change, 0.01))

        opens = close[:-1]
        opens.insert(0, start_price * (1 + self._rng.uniform(-0.01, 0.01)))

        volatility = 0.02
        highs = [max(o, c) * (1 + self._rng.uniform(0, volatility)) for o, c in zip(opens, close, strict=False)]
        lows = [min(o, c) * (1 - self._rng.uniform(0, volatility)) for o, c in zip(opens, close, strict=False)]

        base_volume = 1000000 if not symbol.startswith("BTC") else 100000
        volumes = [int(self._rng.gauss(base_volume, base_volume * 0.3)) for _ in range(num_bars)]
        volumes = [max(v, 1) for v in volumes]

        return {
            "symbol": symbol,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": close,
            "volume": volumes,
        }

    def fetch_quote(self, symbol: str = "TEST") -> dict[str, Any]:
        """Generate mock quote.

        Args:
            symbol: Symbol name

        Returns:
            Dictionary with mock quote data
        """
        price = self._get_seed_price(symbol)
        spread = price * 0.001

        return {
            "symbol": symbol,
            "bid": price - spread,
            "ask": price + spread,
            "last": price,
            "open": price * (1 + self._rng.uniform(-0.02, 0.02)),
            "high": price * (1 + self._rng.uniform(0, 0.05)),
            "low": price * (1 - self._rng.uniform(0, 0.05)),
            "volume": int(self._rng.gauss(1000000, 300000)),
            "timestamp": datetime.now().isoformat(),
        }

    def _get_seed_price(self, symbol: str) -> float:
        """Get base price for symbol."""
        seed_map = {
            "BTC": 50000,
            "ETH": 3000,
            "SPY": 500,
            "QQQ": 400,
            "AAPL": 180,
            "GOOGL": 140,
            "MSFT": 380,
            "TSLA": 250,
            "NVDA": 500,
            "AMZN": 180,
        }
        return seed_map.get(symbol.upper(), 100.0)


class YahooFinanceProvider(DataProvider):
    """Yahoo Finance data provider using yfinance library.

    Requires: pip install yfinance
    """

    def __init__(self):
        """Initialize Yahoo Finance provider."""
        self._yf: Any | None = None

    def _get_yf(self):
        """Lazy import yfinance."""
        if self._yf is None:
            try:
                import yfinance as yf

                self._yf = yf
            except ImportError:
                msg = "yfinance not installed. Install with: pip install yfinance"
                raise DataProviderError(msg)
        return self._yf

    def fetch(
        self,
        symbol: str,
        period: str = "1y",
        interval: str = "1d",
    ) -> dict[str, Any]:
        """Fetch data from Yahoo Finance.

        Args:
            symbol: Stock/asset symbol
            period: Time period (1d, 1w, 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max)
            interval: Data interval (1m, 5m, 15m, 30m, 60m, 1h, 1d, 1w, 1mo)

        Returns:
            Dictionary with OHLCV data
        """
        yf = self._get_yf()

        ticker = yf.Ticker(symbol)
        data = ticker.history(period=period, interval=interval)

        if data.empty:
            msg = f"No data found for symbol: {symbol}"
            raise DataProviderError(msg)

        return {
            "symbol": symbol,
            "open": data["Open"].tolist(),
            "high": data["High"].tolist(),
            "low": data["Low"].tolist(),
            "close": data["Close"].tolist(),
            "volume": data["Volume"].tolist(),
        }

    def fetch_quote(self, symbol: str) -> dict[str, Any]:
        """Fetch current quote from Yahoo Finance.

        Args:
            symbol: Stock/asset symbol

        Returns:
            Dictionary with quote data
        """
        yf = self._get_yf()

        ticker = yf.Ticker(symbol)
        info = ticker.info

        return {
            "symbol": symbol,
            "bid": info.get("bid", 0) or 0,
            "ask": info.get("ask", 0) or 0,
            "last": info.get("currentPrice", 0) or 0,
            "open": info.get("open", 0) or 0,
            "high": info.get("dayHigh", 0) or 0,
            "low": info.get("dayLow", 0) or 0,
            "volume": info.get("volume", 0) or 0,
            "timestamp": datetime.now().isoformat(),
        }


class AlphaVantageProvider(DataProvider):
    """Alpha Vantage data provider.

    Requires: pip install alpha-vantage
    Get free API key: https://www.alphavantage.co/support/#api-key
    """

    def __init__(self, api_key: str = "demo"):
        """Initialize Alpha Vantage provider.

        Args:
            api_key: Alpha Vantage API key (default: "demo" has limited access)
        """
        self._api_key = api_key
        self._client: dict[str, Any] | None = None

    def _get_client(self) -> dict[str, Any]:
        """Lazy import alpha-vantage."""
        if self._client is None:
            try:
                from alpha_vantage.foreignexchange import ForeignExchange
                from alpha_vantage.techindicators import TechIndicators

                self._client = {"fx": ForeignExchange(key=self._api_key), "ti": TechIndicators(key=self._api_key)}
            except ImportError:
                msg = "alpha-vantage not installed. Install with: pip install alpha-vantage"
                raise DataProviderError(msg)
        return self._client

    def fetch(
        self,
        symbol: str,
        period: str = "1y",
        interval: str = "1d",
    ) -> dict[str, Any]:
        """Fetch data from Alpha Vantage.

        Args:
            symbol: Stock/asset symbol (e.g., "IBM", "EUR/USD")
            period: Time period (compact, full)
            interval: Data interval

        Returns:
            Dictionary with OHLCV data
        """
        client = self._get_client()

        try:
            data, _meta = client["ti"].get_daily(symbol=symbol, outputsize="full" if period == "full" else "compact")
        except Exception as e:
            msg = f"Failed to fetch data: {e}"
            raise DataProviderError(msg)

        dates = sorted(data.keys(), reverse=True)
        limit = 365 if period == "compact" else None
        if limit:
            dates = dates[:limit]

        return {
            "symbol": symbol,
            "open": [float(data[d]["1. open"]) for d in dates],
            "high": [float(data[d]["2. high"]) for d in dates],
            "low": [float(data[d]["3. low"]) for d in dates],
            "close": [float(data[d]["4. close"]) for d in dates],
            "volume": [int(data[d]["5. volume"]) for d in dates],
        }

    def fetch_quote(self, symbol: str) -> dict[str, Any]:
        """Fetch current quote from Alpha Vantage.

        Args:
            symbol: Stock/asset symbol

        Returns:
            Dictionary with quote data
        """
        client = self._get_client()

        try:
            data, _ = client["ti"].get_quote_endpoint(symbol=symbol)
        except Exception as e:
            msg = f"Failed to fetch quote: {e}"
            raise DataProviderError(msg)

        return {
            "symbol": symbol,
            "last": float(data.get("05. price", 0)),
            "open": float(data.get("02. open", 0)),
            "high": float(data.get("03. high", 0)),
            "low": float(data.get("04. low", 0)),
            "volume": int(data.get("06. volume", 0)),
            "timestamp": data.get("07. latest trading day", ""),
        }


# Spot market-data CDN. api.binance.com / fapi.binance.com return HTTP 451
# from restricted regions (e.g. US VPS). Vision serves public klines + exchangeInfo.
_BINANCE_PUBLIC_HOST = "https://data-api.binance.vision"
# Public market-data WS mirror of stream.binance.com (same 451 from restricted
# regions). wss://data-stream.binance.vision serves the same public streams.
_BINANCE_PUBLIC_WS_HOST = "wss://data-stream.binance.vision"


def normalize_ccxt_symbol(exchange_name: str, symbol: str) -> str:
    """AXIS-aligned unified-symbol aliases (Coinbase has no USDT spot book)."""
    name = str(exchange_name or "").lower().strip()
    s = str(symbol or "").strip()
    if not s:
        return s
    if name in {"coinbase", "coinbaseexchange"}:
        upper = s.upper()
        if upper.endswith("/USDT"):
            return s[: -len("USDT")] + "USD"
        if upper.endswith("/USDC"):
            return s[: -len("USDC")] + "USD"
        if upper.endswith("USDT") and "/" not in s:
            return s[: -len("USDT")] + "/USD"
    return s


def geo_block_message(exchange_name: str, err: BaseException) -> str | None:
    """Short operator hint when a venue CDN refuses this host's region."""
    text = str(err)
    blocked = "block access from your country" in text or "restricted location" in text or "Eligibility" in text
    if not blocked:
        return None
    name = str(exchange_name or "").strip() or "exchange"
    return f"{name} public API is blocked from this host's region. Use kraken, okx, gate, or binance (spot)."


def tune_ccxt_public_urls(exchange: Any, exchange_name: str) -> None:
    """Retarget geo-blocked public REST + WS hosts (Binance spot → binance.vision).

    api.binance.com answers HTTP 451 and stream.binance.com refuses the WS
    upgrade from restricted regions (e.g. US VPS); the vision mirrors serve the
    same public klines, exchangeInfo and kline streams. Does not touch futures
    (fapi/dapi) hosts or authenticated user-data streams. Call after
    constructing the CCXT instance. Safe no-op for other venues.
    """
    name = str(exchange_name or "").lower().strip()
    if name != "binance":
        return
    opts = getattr(exchange, "options", None)
    if not isinstance(opts, dict):
        opts = {}
    default = str(opts.get("defaultType") or "spot")
    if default != "spot":
        return
    opts["defaultType"] = "spot"
    opts["fetchMarkets"] = ["spot"]
    exchange.options = opts
    urls = getattr(exchange, "urls", None)
    if not isinstance(urls, dict):
        return
    api = urls.get("api")
    if not isinstance(api, dict):
        return
    for key, val in list(api.items()):
        if isinstance(val, str):
            parsed = urlparse(val)
            if parsed.scheme == "https" and parsed.hostname == "api.binance.com":
                api[key] = val.replace("https://api.binance.com", _BINANCE_PUBLIC_HOST, 1)
        elif key == "ws" and isinstance(val, dict):
            # ccxt keeps the per-market WS bases in urls['api']['ws'][spot|margin|…].
            # Retarget only the spot/margin kline mirror (stream.binance.com);
            # futures (fstream/dstream) hosts are untouched.
            for sub, ws_url in list(val.items()):
                if not isinstance(ws_url, str):
                    continue
                parsed = urlparse(ws_url)
                if parsed.scheme == "wss" and parsed.hostname == "stream.binance.com":
                    rest = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                    val[sub] = f"{_BINANCE_PUBLIC_WS_HOST}{rest}"
    urls["api"] = api


class CCXTProvider(DataProvider):
    """CCXT crypto exchange data provider.

    Supports 100+ exchanges including Binance, Coinbase, Kraken, etc.
    Requires: pip install ccxt

    Usage:
        >>> provider = get_provider("ccxt", exchange="binance")
        >>> data = provider.fetch("BTC/USDT", "1y")
    """

    def __init__(
        self,
        exchange: str = "binance",
        api_key: str = "",
        secret: str = "",
        password: str = "",
        uid: str = "",
        default_type: str = "spot",
    ):
        """Initialize CCXT provider.

        Args:
            exchange: Exchange name (binance, coinbase, kraken, etc.)
            api_key: API key for authenticated requests
            secret: API secret for authenticated requests
            password: Optional passphrase (OKX, KuCoin, Coinbase)
            uid: Optional account uid (some CCXT venues)
        """
        self._exchange_name = exchange
        self._api_key = api_key
        self._secret = secret
        self._password = password
        self._uid = uid
        self._default_type = (default_type or "spot").lower()
        self._exchange: Any | None = None
        _dbg("CCXTProvider init exchange=%s has_key=%s", exchange, bool(api_key and secret))
        _stats.count("provider.created", dim="ccxt")

    def _get_exchange(self):
        """Lazy import and initialize CCXT."""
        if self._exchange is None:
            _t_ex0 = time.perf_counter()
            try:
                import ccxt

                exchange_class = getattr(ccxt, self._exchange_name.lower(), None)
                if exchange_class is None:
                    msg = f"Exchange '{self._exchange_name}' not found in CCXT"
                    _dbg("unknown CCXT exchange=%s", self._exchange_name)
                    _stats.count("provider.errors", dim="unknown_exchange")
                    raise DataProviderError(msg)

                params: dict[str, Any] = {"enableRateLimit": True, "timeout": 20_000}
                if self._api_key and self._secret:
                    params["apiKey"] = self._api_key
                    params["secret"] = self._secret
                if self._password:
                    params["password"] = self._password
                if self._uid:
                    params["uid"] = self._uid
                default = self._default_type if self._default_type in ("spot", "swap", "future") else "spot"
                if self._exchange_name.lower() == "binance" or default != "spot":
                    params["options"] = {"defaultType": default, "fetchMarkets": [default]}

                self._exchange = exchange_class(params)
                tune_ccxt_public_urls(self._exchange, self._exchange_name)
                _dbg(
                    "ccxt REST exchange ready exchange=%s in %.1fms",
                    self._exchange_name,
                    (time.perf_counter() - _t_ex0) * 1000.0,
                )
                _stats.count("provider.exchanges_connected", dim=str(self._exchange_name).lower())
            except ImportError:
                msg = "ccxt not installed. Install with: pip install ccxt"
                _dbg("ccxt REST unavailable")
                _stats.count("provider.errors", dim="ccxt_missing")
                raise DataProviderError(msg)
        return self._exchange

    def _parse_timeframe(self, interval: str) -> str:
        """Pass interval through to CCXT (unknown TFs must not silently become 1d)."""
        raw = str(interval or "1d").strip()
        return raw or "1d"

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1h",
        since: int | None = None,
        limit: int | None = None,
    ) -> list[list[Any]]:
        """CCXT ``fetch_ohlcv(symbol, timeframe, since, limit)`` — raw candles.

        ``since`` is milliseconds (AXIS walk-back). Each candle is
        ``[ms, open, high, low, close, volume]``.
        """
        exchange = self._get_exchange()
        tf = self._parse_timeframe(timeframe)
        unified = normalize_ccxt_symbol(self._exchange_name, symbol)
        _dbg(
            "fetch_ohlcv exchange=%s symbol=%s -> %s timeframe=%s since=%s limit=%s",
            self._exchange_name,
            symbol,
            unified,
            tf,
            since,
            limit,
        )
        _t_fetch0 = time.perf_counter()
        _stats.count("provider.fetches", dim="ccxt")
        try:
            raw = exchange.fetch_ohlcv(unified, tf, since, limit)
        except Exception as e:
            hint = geo_block_message(self._exchange_name, e)
            msg = hint or f"Failed to fetch data from {self._exchange_name}: {e}"
            _dbg(
                "fetch_ohlcv FAILED exchange=%s %s in %.1fms: %s",
                self._exchange_name,
                unified,
                (time.perf_counter() - _t_fetch0) * 1000.0,
                e,
            )
            _stats.count("provider.fetch_errors", dim="ccxt")
            _stats.latency("provider.fetch", time.perf_counter() - _t_fetch0)
            raise DataProviderError(msg)
        rows = list(raw or [])
        _dbg(
            "fetch_ohlcv exchange=%s %s %s -> %d bars in %.1fms",
            self._exchange_name,
            unified,
            tf,
            len(rows),
            (time.perf_counter() - _t_fetch0) * 1000.0,
        )
        _stats.count("provider.bars_fetched", len(rows))
        _stats.latency("provider.fetch", time.perf_counter() - _t_fetch0)
        return rows

    def fetch(
        self,
        symbol: str,
        period: str = "1y",
        interval: str = "1d",
    ) -> dict[str, Any]:
        """Fetch OHLCV data from CCXT exchange.

        Args:
            symbol: Trading pair (e.g., "BTC/USDT", "ETH/BTC")
            period: Time period (used to calculate since timestamp)
            interval: Data interval

        Returns:
            Dictionary with OHLCV data
        """
        period_map = {
            "1d": 1,
            "1w": 7,
            "1mo": 30,
            "3mo": 90,
            "6mo": 180,
            "1y": 365,
            "2y": 730,
        }
        days = period_map.get(period, 365)
        since = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
        ohlcv = self.fetch_ohlcv(symbol, interval, since=since)

        return {
            "symbol": symbol,
            "open": [c[1] for c in ohlcv],
            "high": [c[2] for c in ohlcv],
            "low": [c[3] for c in ohlcv],
            "close": [c[4] for c in ohlcv],
            "volume": [c[5] for c in ohlcv],
        }

    def fetch_quote(self, symbol: str) -> dict[str, Any]:
        """Fetch current quote from CCXT exchange.

        Args:
            symbol: Trading pair

        Returns:
            Dictionary with quote data
        """
        exchange = self._get_exchange()
        unified = normalize_ccxt_symbol(self._exchange_name, symbol)

        _dbg("fetch_quote exchange=%s symbol=%s -> %s", self._exchange_name, symbol, unified)
        _stats.count("provider.fetches", dim="ccxt_quote")
        try:
            ticker = exchange.fetch_ticker(unified)
        except Exception as e:
            hint = geo_block_message(self._exchange_name, e)
            msg = hint or f"Failed to fetch quote: {e}"
            _dbg("fetch_quote FAILED exchange=%s %s: %s", self._exchange_name, unified, e)
            _stats.count("provider.fetch_errors", dim="ccxt_quote")
            raise DataProviderError(msg)

        return {
            "symbol": symbol,
            "bid": ticker.get("bid", 0) or 0,
            "ask": ticker.get("ask", 0) or 0,
            "last": ticker.get("last", 0) or 0,
            "open": ticker.get("open", 0) or 0,
            "high": ticker.get("high", 0) or 0,
            "low": ticker.get("low", 0) or 0,
            "volume": ticker.get("baseVolume", 0) or 0,
            "timestamp": datetime.now().isoformat(),
        }


def get_provider(name: str = "yahoo", **kwargs) -> DataProvider:
    """Get a data provider by name.

    Args:
        name: Provider name ("mock", "yahoo", "alphavantage", "ccxt")
        **kwargs: Provider-specific options

    Returns:
        DataProvider instance

    Examples:
        >>> provider = get_provider("mock")
        >>> provider = get_provider("yahoo")
        >>> provider = get_provider("alphavantage", api_key="YOUR_KEY")
        >>> provider = get_provider("ccxt", exchange="binance")
    """
    providers: dict[str, type[DataProvider]] = {
        "mock": MockDataProvider,
        "yahoo": YahooFinanceProvider,
        "alphavantage": AlphaVantageProvider,
        "ccxt": CCXTProvider,
        "chart": ChartOHLCVProvider,  # needs bars= kwargs
    }

    if name not in providers:
        msg = f"Unknown provider: {name}. Available: {list(providers.keys())}"
        _dbg("get_provider unknown name=%s", name)
        _stats.count("provider.errors", dim="unknown_factory")
        raise DataProviderError(msg)

    provider_kwargs = {}
    _dbg("get_provider name=%s kwargs=%s", name, sorted(kwargs))
    _stats.count("provider.created", dim=str(name))
    if name == "alphavantage":
        provider_kwargs["api_key"] = kwargs.get("api_key", "demo")
    elif name == "ccxt":
        provider_kwargs["exchange"] = kwargs.get("exchange", "binance")
        provider_kwargs["api_key"] = kwargs.get("api_key", "")
        provider_kwargs["secret"] = kwargs.get("secret", "")
        provider_kwargs["password"] = kwargs.get("password", "")
        provider_kwargs["uid"] = kwargs.get("uid", "")
    elif name == "chart":
        provider_kwargs["bars"] = kwargs.get("bars", [])
        provider_kwargs["symbol"] = kwargs.get("symbol", "CHART")

    return providers[name](**provider_kwargs)


def resolve_request_sources(
    *,
    data_feed: Any = None,
    data_provider: Any = None,
    chart_bars: list[dict[str, Any]] | None = None,
    symbol: str = "CHART",
    data_source: str | None = None,
    source_options: dict[str, Any] | None = None,
) -> tuple[Any, Any]:
    """Resolve (data_feed, data_provider) for Runtime / request.* wiring.

    Priority:
    1. Explicit ``data_feed`` / ``data_provider`` arguments
    2. ``data_source`` factory: mock | ccxt | ccxtpro | yahoo | alphavantage
    3. Chart bars as historical provider (always attached when bars given and
       no other provider was set)

    Returns:
        ``(data_feed, data_provider)`` possibly None.
    """
    opts = dict(source_options or {})
    feed = data_feed
    provider = data_provider
    _dbg(
        "resolve_request_sources symbol=%s data_source=%s have_feed=%s have_provider=%s chart_bars=%d",
        symbol,
        data_source,
        feed is not None,
        provider is not None,
        len(chart_bars or []),
    )

    if data_source:
        src = str(data_source).lower()
        if src in {"mock", "ccxtpro", "ccxt", "pro"} and feed is None:
            from pynescript.util.datafeed import get_datafeed

            if src == "mock":
                feed = get_datafeed("mock", **opts)
            else:
                feed = get_datafeed(
                    "ccxtpro",
                    exchange=opts.get("exchange", "binance"),
                    api_key=opts.get("api_key", ""),
                    secret=opts.get("secret", ""),
                    password=opts.get("password", ""),
                    sandbox=bool(opts.get("sandbox", False)),
                )
        elif src in {"yahoo", "alphavantage", "ccxt"} and provider is None:
            # historical-only providers
            if src == "ccxt":
                provider = get_provider("ccxt", **opts)
            else:
                provider = get_provider(src, **opts)
        elif src == "mock" and provider is None and feed is None:
            provider = get_provider("mock", seed=opts.get("seed"))

    if provider is None and chart_bars:
        provider = ChartOHLCVProvider(chart_bars, symbol=symbol)
        _dbg("resolve_request_sources: using ChartOHLCVProvider for %s (%d bars)", symbol, len(chart_bars))
        _stats.count("provider.created", dim="chart")

    _dbg(
        "resolve_request_sources: resolved feed=%s provider=%s",
        type(feed).__name__ if feed is not None else None,
        type(provider).__name__ if provider is not None else None,
    )
    return feed, provider


__all__ = [
    "AlphaVantageProvider",
    "CCXTProvider",
    "ChartOHLCVProvider",
    "DataProvider",
    "DataProviderError",
    "MockDataProvider",
    "YahooFinanceProvider",
    "geo_block_message",
    "get_provider",
    "normalize_ccxt_symbol",
    "resolve_request_sources",
    "tune_ccxt_public_urls",
]
