"""Price feeds.

YahooFeed  - real (delayed) quotes from Yahoo Finance's public chart endpoint, cached.
SimFeed    - offline random-walk feed, clearly labelled source="simulated".
AutoFeed   - tries Yahoo first and falls back to SimFeed per request if Yahoo is unreachable.

Extended hours: during PRE/AFTER, Yahoo prefers preMarketPrice / postMarketPrice when
present; otherwise falls back to regularMarketPrice with price_source=regular_fallback.
Overnight (24h) is not supported.
"""
import hashlib
import math
import random
import threading
import time
from dataclasses import dataclass, asdict

import requests

from .market_session import (
    SESSION_AFTER,
    SESSION_OVERNIGHT,
    SESSION_PRE,
    SESSION_RTH,
    is_extended,
    session_at,
)
from .symbols import currency_of, market_of

HK_TZ_OFFSET = 8 * 3600


@dataclass
class Quote:
    symbol: str
    name: str
    currency: str
    price: float
    prev_close: float
    source: str  # "yahoo" | "simulated" | "test"
    as_of: float  # unix ts
    session: str = SESSION_RTH  # PRE | RTH | AFTER | CLOSED
    # How the `price` was chosen: extended | regular | regular_fallback | simulated
    price_source: str = "regular"
    # Yahoo regularMarketVolume (shares). None when feed has no volume.
    volume: float | None = None
    regular_price: float | None = None
    pre_price: float | None = None
    post_price: float | None = None
    overnight_price: float | None = None
    overnight_is_ref: bool = False

    @property
    def change(self):
        return self.price - self.prev_close if self.prev_close else 0.0

    @property
    def change_pct(self):
        return (self.price / self.prev_close - 1) * 100 if self.prev_close else 0.0

    @property
    def dollar_volume(self):
        """Display price × regular volume (None if volume missing)."""
        if self.volume is None:
            return None
        return float(self.price) * float(self.volume)

    def to_dict(self):
        d = asdict(self)
        d["change"] = round(self.change, 4)
        d["change_pct"] = round(self.change_pct, 3)
        dv = self.dollar_volume
        d["dollarVolume"] = round(dv, 2) if dv is not None else None

        reg_px = float(self.regular_price) if self.regular_price is not None else float(self.price)
        prev = float(self.prev_close or 0.0)
        d["regular_price"] = round(reg_px, 4)
        d["regular_change"] = round(reg_px - prev, 4) if prev else 0.0
        d["regular_change_pct"] = round((reg_px / prev - 1) * 100, 3) if prev else 0.0

        if self.pre_price is not None:
            pre_px = float(self.pre_price)
            d["pre_price"] = round(pre_px, 4)
            d["pre_change"] = round(pre_px - prev, 4) if prev else 0.0
            d["pre_change_pct"] = round((pre_px / prev - 1) * 100, 3) if prev else 0.0
        else:
            d["pre_price"] = None
            d["pre_change"] = None
            d["pre_change_pct"] = None

        post_base = reg_px if reg_px else prev
        if self.post_price is not None:
            post_px = float(self.post_price)
            d["post_price"] = round(post_px, 4)
            d["post_change"] = round(post_px - post_base, 4) if post_base else 0.0
            d["post_change_pct"] = round((post_px / post_base - 1) * 100, 3) if post_base else 0.0
        else:
            d["post_price"] = None
            d["post_change"] = None
            d["post_change_pct"] = None

        ov_base = reg_px if reg_px else prev
        if self.overnight_price is not None:
            ov_px = float(self.overnight_price)
            d["overnight_price"] = round(ov_px, 4)
            d["overnight_change"] = round(ov_px - ov_base, 4) if ov_base else 0.0
            d["overnight_change_pct"] = round((ov_px / ov_base - 1) * 100, 3) if ov_base else 0.0
        else:
            d["overnight_price"] = None
            d["overnight_change"] = None
            d["overnight_change_pct"] = None
        d["overnight_is_ref"] = bool(self.overnight_is_ref)
        return d


class UnknownSymbol(ValueError):
    pass


class FeedUnavailable(RuntimeError):
    pass


# chart range key -> (yahoo range, yahoo interval)
RANGES = {
    "1D": ("1d", "5m"),
    "5D": ("5d", "30m"),
    "1M": ("1mo", "1d"),
    "6M": ("6mo", "1d"),
    "1Y": ("1y", "1d"),
    "5Y": ("5y", "1wk"),
}


def _extract_yahoo_session_prices(res: dict) -> dict:
    """Extract regular, pre-market, post-market, and overnight prices from Yahoo chart JSON."""
    m = res.get("meta") or {}
    ctp = m.get("currentTradingPeriod") or {}
    ts = res.get("timestamp") or []
    closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []

    pre_px = m.get("preMarketPrice")
    pre_ts = m.get("preMarketTime")
    post_px = m.get("postMarketPrice")
    post_ts = m.get("postMarketTime")
    reg_px = m.get("regularMarketPrice")
    ov_px = m.get("overnightMarketPrice")

    if (pre_px is None or post_px is None or reg_px is None) and ts and closes:
        pre_win = ctp.get("pre") or {}
        reg_win = ctp.get("regular") or {}
        post_win = ctp.get("post") or {}
        last_pre = None
        last_reg = None
        last_post = None
        for t, c in zip(ts, closes):
            if c is None:
                continue
            if pre_px is None and pre_win.get("start") is not None and pre_win["start"] <= t < pre_win["end"]:
                last_pre = (float(c), float(t))
            elif reg_win.get("start") is not None and reg_win["start"] <= t < reg_win["end"]:
                last_reg = (float(c), float(t))
            elif post_px is None and post_win.get("start") is not None and post_win["start"] <= t <= post_win["end"] + 300:
                last_post = (float(c), float(t))
        if pre_px is None and last_pre is not None:
            pre_px, pre_ts = last_pre
        if reg_px is None and last_reg is not None:
            reg_px = last_reg[0]
        if post_px is None and last_post is not None:
            post_px, post_ts = last_post

    return {
        "regular_price": float(reg_px) if reg_px is not None else None,
        "pre_price": float(pre_px) if pre_px is not None else None,
        "pre_time": pre_ts,
        "post_price": float(post_px) if post_px is not None else None,
        "post_time": post_ts,
        "overnight_price": float(ov_px) if ov_px is not None else None,
    }


def _pick_yahoo_price(meta: dict, session: str):
    """Choose quote price for the current session from Yahoo chart meta.

    Returns (price, price_source, as_of_unix).
    """
    regular = meta.get("regularMarketPrice")
    regular_time = meta.get("regularMarketTime")
    if session == SESSION_PRE:
        pre = meta.get("preMarketPrice")
        if pre is not None:
            return float(pre), "extended", float(meta.get("preMarketTime") or regular_time or time.time())
        if regular is None:
            return None, None, None
        return float(regular), "regular_fallback", float(regular_time or time.time())
    if session == SESSION_AFTER:
        post = meta.get("postMarketPrice")
        if post is not None:
            return float(post), "extended", float(meta.get("postMarketTime") or regular_time or time.time())
        if regular is None:
            return None, None, None
        return float(regular), "regular_fallback", float(regular_time or time.time())
    if session == SESSION_OVERNIGHT:
        post = meta.get("postMarketPrice")
        if post is not None:
            return float(post), "overnight_ref", float(meta.get("postMarketTime") or regular_time or time.time())
        if regular is None:
            return None, None, None
        return float(regular), "regular_fallback", float(regular_time or time.time())
    # RTH / CLOSED: use regular
    if regular is None:
        return None, None, None
    return float(regular), "regular", float(regular_time or time.time())


class YahooFeed:
    URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) sim-trading/1.0"}

    def __init__(self, quote_ttl=15, history_ttl=300, timeout=6):
        self.quote_ttl = quote_ttl
        self.history_ttl = history_ttl
        self.timeout = timeout
        self._cache = {}
        self._lock = threading.Lock()
        self.session = requests.Session()

    def _fetch(self, symbol, rng, interval, ttl, include_prepost=False):
        want_ext = bool(include_prepost or rng in ("1d", "5d"))
        key = (symbol, rng, interval, want_ext)
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        params = {"range": rng, "interval": interval}
        if want_ext:
            params["includePrePost"] = "true"
        try:
            r = self.session.get(self.URL.format(symbol=symbol), headers=self.HEADERS,
                                 params=params, timeout=self.timeout)
        except requests.RequestException as e:
            raise FeedUnavailable(str(e))
        if r.status_code in (400, 404):
            raise UnknownSymbol(f"搵唔到股票代號 {symbol}")
        if r.status_code != 200:
            raise FeedUnavailable(f"Yahoo HTTP {r.status_code}")
        try:
            res = r.json()["chart"]["result"][0]
        except Exception:
            raise UnknownSymbol(f"搵唔到股票代號 {symbol}")
        with self._lock:
            self._cache[key] = (now, res)
        return res

    def quote(self, symbol):
        res = self._fetch(symbol, "1d", "5m", self.quote_ttl)
        m = res["meta"]
        sess = session_at()
        ext = _extract_yahoo_session_prices(res)
        meta_aug = dict(m)
        if meta_aug.get("preMarketPrice") is None and ext["pre_price"] is not None:
            meta_aug["preMarketPrice"] = ext["pre_price"]
            meta_aug["preMarketTime"] = ext["pre_time"]
        if meta_aug.get("postMarketPrice") is None and ext["post_price"] is not None:
            meta_aug["postMarketPrice"] = ext["post_price"]
            meta_aug["postMarketTime"] = ext["post_time"]
        price, price_source, as_of = _pick_yahoo_price(meta_aug, sess)
        if price is None:
            raise UnknownSymbol(f"{symbol} 冇報價")
        ov_px = ext["overnight_price"]
        ov_ref = False
        if ov_px is None and (ext["post_price"] is not None or sess == SESSION_OVERNIGHT):
            ov_px = ext["post_price"] if ext["post_price"] is not None else ext["regular_price"]
            ov_ref = ov_px is not None
        vol_raw = m.get("regularMarketVolume")
        volume = float(vol_raw) if vol_raw is not None else None
        return Quote(
            symbol=symbol,
            name=m.get("longName") or m.get("shortName") or symbol,
            currency=m.get("currency") or currency_of(symbol),
            price=float(price),
            prev_close=float(m.get("chartPreviousClose") or m.get("previousClose") or price),
            source="yahoo",
            as_of=float(as_of),
            session=sess,
            price_source=price_source,
            volume=volume,
            regular_price=ext["regular_price"],
            pre_price=ext["pre_price"],
            post_price=ext["post_price"],
            overnight_price=ov_px,
            overnight_is_ref=ov_ref,
        )

    def history(self, symbol, range_key):
        rng, interval = RANGES[range_key]
        res = self._fetch(symbol, rng, interval, 60 if range_key in ("1D", "5D") else self.history_ttl)
        ts = res.get("timestamp") or []
        closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        points = [[int(t), round(float(c), 4)] for t, c in zip(ts, closes) if c is not None]
        return {"symbol": symbol, "range": range_key, "source": "yahoo",
                "prev_close": res["meta"].get("chartPreviousClose"), "points": points}

    def fx_usd_hkd(self):
        return self.quote("HKD=X").price


# ---------------------------------------------------------------------------
SEED_PRICES = {
    "AAPL": 230.0, "TSLA": 300.0, "NVDA": 150.0, "MSFT": 450.0, "GOOGL": 180.0,
    "AMZN": 200.0, "META": 600.0, "JPM": 200.0, "JNJ": 160.0, "SPY": 500.0,
    "QQQ": 450.0, "AMD": 160.0, "BRK-B": 450.0,
}


def _seed(symbol):
    return int(hashlib.md5(symbol.encode()).hexdigest()[:8], 16)


class SimFeed:
    """Geometric random walk. Annualised vol ~35%, advances with wall-clock time."""
    VOL = 0.35

    def __init__(self, seed_prices=None):
        self.seed_prices = dict(SEED_PRICES)
        if seed_prices:
            self.seed_prices.update(seed_prices)
        self._state = {}
        self._lock = threading.Lock()

    def _base(self, symbol):
        if symbol in self.seed_prices:
            return self.seed_prices[symbol]
        return round(5 + (_seed(symbol) % 50000) / 100, 2)

    def set_anchor(self, symbol, price):
        """Continue the walk from a last-known real price."""
        with self._lock:
            st = self._state.get(symbol)
            if st is None:
                self._state[symbol] = {"price": price, "t": time.time(), "prev": price}

    def quote(self, symbol):
        now = time.time()
        with self._lock:
            st = self._state.get(symbol)
            if st is None:
                p = self._base(symbol)
                st = self._state[symbol] = {"price": p, "t": now, "prev": p}
            dt_years = max(now - st["t"], 0) / (252 * 6.5 * 3600)
            if dt_years > 0:
                z = random.gauss(0, 1)
                st["price"] *= math.exp(-0.5 * self.VOL ** 2 * dt_years + self.VOL * math.sqrt(dt_years) * z)
                st["t"] = now
            tick = 0.01 if market_of(symbol) == "US" else 0.001
            price = max(round(round(st["price"] / tick) * tick, 3), 0.01)
            sess = session_at()
            # Simulated feed has no separate pre/post print — tag as extended when in PRE/AFTER
            # so matching still works; price_source distinguishes from a real Yahoo extended print.
            price_source = "extended" if is_extended(sess) else "simulated"
            return Quote(
                symbol,
                f"{symbol}（模擬）",
                currency_of(symbol),
                price,
                st["prev"],
                "simulated",
                now,
                session=sess,
                price_source=price_source,
                regular_price=price,
                pre_price=price if sess == SESSION_PRE else None,
                post_price=price if sess == SESSION_AFTER else None,
                overnight_price=price if sess == SESSION_OVERNIGHT else None,
                overnight_is_ref=(sess == SESSION_OVERNIGHT),
            )

    def history(self, symbol, range_key):
        _, interval = RANGES[range_key]
        n, step = {"1D": (78, 300), "5D": (65, 1800), "1M": (22, 86400), "6M": (126, 86400),
                   "1Y": (252, 86400), "5Y": (260, 7 * 86400)}[range_key]
        end = self.quote(symbol).price
        rnd = random.Random(_seed(symbol + range_key))
        vol_step = self.VOL * math.sqrt(step / (252 * 6.5 * 3600 if step < 86400 else 252 * 86400))
        prices = [end]
        for _ in range(n - 1):
            prices.append(prices[-1] / math.exp(rnd.gauss(0, vol_step)))
        prices.reverse()
        now = int(time.time())
        pts = [[now - (n - 1 - i) * step, round(p, 3)] for i, p in enumerate(prices)]
        return {"symbol": symbol, "range": range_key, "source": "simulated",
                "prev_close": prices[0], "points": pts}

    def fx_usd_hkd(self):
        return 7.8  # HKD peg mid-point


class AutoFeed:
    """Yahoo first; fall back to the simulated feed if Yahoo is unreachable.
    After a failure Yahoo is skipped for `cooldown` seconds to keep the UI snappy."""

    def __init__(self, yahoo=None, sim=None, cooldown=60):
        self.yahoo = yahoo or YahooFeed()
        self.sim = sim or SimFeed()
        self.cooldown = cooldown
        self._down_until = 0.0

    def _try(self, fn_name, *args):
        if time.time() >= self._down_until:
            try:
                out = getattr(self.yahoo, fn_name)(*args)
                if fn_name == "quote":
                    self.sim.set_anchor(args[0], out.price)
                return out
            except FeedUnavailable:
                self._down_until = time.time() + self.cooldown
        return getattr(self.sim, fn_name)(*args)

    def quote(self, symbol):
        return self._try("quote", symbol)

    def history(self, symbol, range_key):
        return self._try("history", symbol, range_key)

    def fx_usd_hkd(self):
        return self._try("fx_usd_hkd")


def make_feed(mode: str):
    mode = (mode or "auto").lower()
    if mode == "yahoo":
        return YahooFeed()
    if mode in ("sim", "simulated"):
        return SimFeed()
    return AutoFeed()
