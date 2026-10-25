"""Read-only market data and the BTC/ETH behavior gate.

Sections: Coinbase spot + Kalshi snapshots/best asks -> behavior (SYNC) gate.
"""
from __future__ import annotations

import math
import time
from collections import deque
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from .config import (ASSET_SERIES_MAP, BEHAVIOR_EMA_ALPHA, BEHAVIOR_LOOKBACK_MS,
                     BEHAVIOR_SIGN_EPS_BPS, COINBASE_PAIRS, current_quarter_index, find_key,
                     fmt_behavior_score, fmt_pair_sum, http_get_json, KALSHI_API_BASE,
                     MARKET_REFRESH_MS, minutes_remaining_in_quarter, minutes_until_iso, Pair,
                     PRICE_REFRESH_MS, Snap, tick_ms, to_float)


# ======================================================================
#  market data
# ======================================================================
# =========================
#  Module-level helpers
# =========================
def fetch_underlying_price(asset: str) -> Optional[dict]:
    """Replacement for GetKalshiPrice. Return {"price": float, optional "open15m": float}."""
    pair = COINBASE_PAIRS.get(asset)
    if not pair:
        return None
    data = http_get_json(f"https://api.coinbase.com/v2/prices/{pair}/spot")
    try:
        price = float(data["data"]["amount"])
    except Exception:
        return None
    return {"price": price} if price > 0 else None


def pair_market_suffix(ticker: str) -> str:
    if not ticker:
        return ""
    return ticker.split("-", 1)[1] if "-" in ticker else ticker


def build_session_key(btc: Optional[Snap], eth: Optional[Snap]) -> str:
    bk = btc.market_ticker if btc and btc.market_ticker else f"BTC_{current_quarter_index()}"
    ek = eth.market_ticker if eth and eth.market_ticker else f"ETH_{current_quarter_index()}"
    return f"{bk}|{ek}"


def snapshots_aligned(btc: Optional[Snap], eth: Optional[Snap]) -> bool:
    """True when BTC and ETH snapshots describe the same 15m window."""
    if btc is None or eth is None:
        return False
    bs, es = pair_market_suffix(btc.market_ticker), pair_market_suffix(eth.market_ticker)
    if bs and es and bs != es:
        return False
    if btc.close_time and eth.close_time and btc.close_time != eth.close_time:
        return False
    return True


def snapshot_minutes_left(snap: Optional[Snap]) -> Optional[float]:
    if snap is None:
        return None
    if snap.close_time:
        m = minutes_until_iso(snap.close_time)
        if m is not None:
            return m
    return snap.minutes_left


def pair_minutes_left(btc: Optional[Snap], eth: Optional[Snap]) -> float:
    bm, em = snapshot_minutes_left(btc), snapshot_minutes_left(eth)
    if bm is None and em is None:
        return minutes_remaining_in_quarter()
    if bm is None:
        return em
    if em is None:
        return bm
    return min(bm, em)


# =========================
#  Underlying spot prices
# =========================
class PriceFeed:
    """Rate-limited cache over fetch_underlying_price()."""

    def __init__(self) -> None:
        self._cache: Dict[str, dict] = {}
        self._refresh_tick: Dict[str, float] = {}

    @staticmethod
    def _first_positive(obj: Optional[dict], fields: Iterable[str]) -> Optional[float]:
        if not obj:
            return None
        for f in fields:
            v = to_float(obj.get(f))
            if v is not None and v > 0:
                return v
        return None

    @classmethod
    def price_obj_current(cls, obj: Optional[dict]) -> Optional[float]:
        return cls._first_positive(obj, ("price", "underlyingCurrent", "underlying_current", "current", "close"))

    @classmethod
    def price_obj_open(cls, obj: Optional[dict]) -> Optional[float]:
        return cls._first_positive(obj, ("open15m", "underlyingOpen", "underlying_open", "open"))

    def cached_price_obj(self, asset: str) -> Optional[dict]:
        now = tick_ms()
        if asset in self._cache and asset in self._refresh_tick:
            if now - self._refresh_tick[asset] < PRICE_REFRESH_MS:
                return self._cache[asset]
        obj = fetch_underlying_price(asset)
        self._refresh_tick[asset] = now
        if obj and obj.get("price", 0) > 0:
            obj["fetched_at"] = time.time()
            self._cache[asset] = obj
            return obj
        return self._cache.get(asset)

    def clear(self, assets: Iterable[str]) -> None:
        for a in assets:
            self._cache.pop(a, None)
            self._refresh_tick.pop(a, None)


# =========================
#  Kalshi public market data
# =========================
class MarketData:
    """Fetches the currently open 15m market per asset and derives UP/DOWN asks from the order book."""

    def __init__(self) -> None:
        self.snapshot_cache: Dict[str, Snap] = {}
        self.market_refresh_tick: Dict[str, float] = {}

    def clear_market_cache(self, asset: str) -> None:
        self.snapshot_cache.pop(asset, None)
        self.market_refresh_tick.pop(asset, None)

    @staticmethod
    def is_snapshot_expired(snap: Snap, cutoff: float = 0.0) -> bool:
        m = snapshot_minutes_left(snap)
        return m is not None and m <= cutoff

    def get_market_snapshot(self, asset: str, max_retries: int = 4) -> Optional[Snap]:
        series = ASSET_SERIES_MAP.get(asset)
        if not series:
            return None
        now = tick_ms()

        cached = self.snapshot_cache.get(asset)
        if cached and asset in self.market_refresh_tick and (now - self.market_refresh_tick[asset]) < MARKET_REFRESH_MS:
            if self.is_snapshot_expired(cached, 0.5):
                self.clear_market_cache(asset)
            else:
                return cached if self.refresh_best_asks(cached) else None

        for attempt in range(1, max_retries + 1):
            url = (f"{KALSHI_API_BASE}/trade-api/v2/markets?series_ticker={series}"
                   f"&status=open&limit=1&_={int(tick_ms())}-{attempt}")
            data = http_get_json(url)
            market = None
            if data and isinstance(data.get("markets"), list) and data["markets"]:
                market = data["markets"][0]

            if market:
                ticker = market.get("ticker") or ""
                yes_p = self.dollar_price(market, "yes_ask_dollars", "yes_ask")
                no_p = self.dollar_price(market, "no_ask_dollars", "no_ask")
                close_iso = ""
                for f in ("close_time", "expected_expiration_time", "expiration_time", "settlement_time"):
                    if market.get(f):
                        close_iso = market[f]
                        break
                mins_left = minutes_until_iso(close_iso)

                if mins_left is not None and mins_left < 0.5 and attempt < max_retries:
                    time.sleep(0.2)
                    continue

                if ticker:
                    snap = Snap(ticker, yes_p, no_p, mins_left, close_iso)
                    self.snapshot_cache[asset] = snap
                    self.market_refresh_tick[asset] = now
                    if self.refresh_best_asks(snap) or (snap.up is not None and snap.down is not None):
                        return snap

            if attempt < max_retries:
                time.sleep(0.2)

        cached = self.snapshot_cache.get(asset)
        if cached:
            if self.is_snapshot_expired(cached, 0.5):
                self.clear_market_cache(asset)
                return None
            if self.refresh_best_asks(cached):
                return cached
        return None

    @staticmethod
    def dollar_price(market: dict, dollar_field: str, cents_field: str) -> Optional[float]:
        v = to_float(market.get(dollar_field))
        if v is not None:
            return v
        c = to_float(market.get(cents_field))
        return c / 100.0 if c is not None else None

    def refresh_best_asks(self, snap: Snap) -> bool:
        """Derive UP/DOWN asks from the opposite side's best bid (ask_yes = 1 - best_no_bid)."""
        if not snap or not snap.market_ticker:
            return False
        url = f"{KALSHI_API_BASE}/trade-api/v2/markets/{snap.market_ticker}/orderbook?depth=1&_={int(tick_ms())}"
        data = http_get_json(url)
        if not data:
            return False
        yes_bid = self.best_bid(find_key(data, "yes_dollars"))
        no_bid = self.best_bid(find_key(data, "no_dollars"))
        updated = False
        if no_bid is not None:
            snap.up = round(1 - no_bid, 4)
            updated = True
        if yes_bid is not None:
            snap.down = round(1 - yes_bid, 4)
            updated = True
        if updated:
            snap.fetched_at = time.time()
        return updated

    @staticmethod
    def best_bid(levels: Any) -> Optional[float]:
        prices = []
        if isinstance(levels, list):
            for lvl in levels:
                if isinstance(lvl, (list, tuple)) and lvl:
                    p = to_float(lvl[0])
                    if p is not None:
                        prices.append(p)
        return max(prices) if prices else None


# ======================================================================
#  behavior gate
# ======================================================================
MIN_UPDATE_INTERVAL_MS = 250


def behavior_sign(v: Optional[float]) -> int:
    if v is None or abs(v) <= BEHAVIOR_SIGN_EPS_BPS:
        return 0
    return 1 if v > 0 else -1


def classify_behavior(btc_move: float, eth_move: float, btc_vel: float, eth_vel: float) -> Tuple[str, float]:
    """Pure scoring: (state, raw_score) from each coin's move-since-open and recent velocity, in bps."""
    btc_sign = behavior_sign(btc_move)
    eth_sign = behavior_sign(eth_move)
    distance = abs(btc_move - eth_move)
    momentum_gap = abs(btc_vel - eth_vel)
    opposite = btc_sign != 0 and eth_sign != 0 and btc_sign != eth_sign
    delayed = btc_sign != eth_sign and not opposite

    if opposite:
        return "DIVERGENCE", -(distance + 14 + momentum_gap * 2)
    if delayed:
        return "DELAYED FOLLOW", -(distance * 0.85 + 6 + momentum_gap * 1.5)

    instability = distance * 0.42 + momentum_gap * 1.2
    raw = 10 - instability
    min_move = min(abs(btc_move), abs(eth_move))
    if raw < 0 or (min_move < 1 and momentum_gap > 0.4):
        alt = -max(instability - 8, 1)
        return "CROSSOVER INSTABILITY", (alt if alt < raw else raw)
    return "SYNC", raw


class BehaviorTracker:
    def __init__(self, prices: PriceFeed, log: Callable[[str], None],
                 log_once: Callable[[str, str, str], None]) -> None:
        self.prices = prices
        self.log = log
        self.log_once = log_once
        self.reset("")

    # ---------- state ----------
    def reset(self, session_key: str = "") -> None:
        self.session_key = session_key
        self.btc_open: Optional[float] = None
        self.eth_open: Optional[float] = None
        self.last_update = 0.0
        self.prev_btc_move: Optional[float] = None
        self.prev_eth_move: Optional[float] = None
        self.ema: Optional[float] = None
        self.state = "WAITING"
        self.score: Optional[float] = None
        self.history: deque = deque()
        self.prices.clear(("BTC", "ETH"))

    def snapshot(self) -> dict:
        return {"state": self.state or "WAITING", "score": self.score,
                "btc_move_bps": self.prev_btc_move, "eth_move_bps": self.prev_eth_move}

    def lookback_point(self, now: float) -> Optional[dict]:
        target = now - BEHAVIOR_LOOKBACK_MS
        result = None
        for p in self.history:
            if p["tick"] <= target:
                result = p
            else:
                break
        return result

    # ---------- update ----------
    def update(self, btc: Snap, eth: Snap) -> dict:
        session_key = build_session_key(btc, eth)
        now = tick_ms()
        if self.session_key != session_key:
            self.reset(session_key)

        if self.last_update != 0 and (now - self.last_update) < MIN_UPDATE_INTERVAL_MS:
            return self.snapshot()

        btc_obj = self.prices.cached_price_obj("BTC")
        eth_obj = self.prices.cached_price_obj("ETH")
        btc_price = self.prices.price_obj_current(btc_obj)
        eth_price = self.prices.price_obj_current(eth_obj)

        if btc_price is None or eth_price is None:
            self.state, self.score = "WAITING", None
            return self.snapshot()

        if self.btc_open is None:
            self.btc_open = self.prices.price_obj_open(btc_obj) or btc_price
        if self.eth_open is None:
            self.eth_open = self.prices.price_obj_open(eth_obj) or eth_price

        btc_move = math.log(btc_price / self.btc_open) * 10000.0
        eth_move = math.log(eth_price / self.eth_open) * 10000.0
        lb = self.lookback_point(now)
        if lb:
            btc_vel = btc_move - lb["btc"]
            eth_vel = eth_move - lb["eth"]
        else:
            btc_vel = eth_vel = 0.0

        state, raw = classify_behavior(btc_move, eth_move, btc_vel, eth_vel)

        if self.ema is None:
            self.ema = raw
        else:
            self.ema = self.ema + BEHAVIOR_EMA_ALPHA * (raw - self.ema)

        self.state = state
        self.score = self.ema
        self.prev_btc_move = btc_move
        self.prev_eth_move = eth_move
        self.last_update = now

        self.history.append({"tick": now, "btc": btc_move, "eth": eth_move})
        cutoff = now - BEHAVIOR_LOOKBACK_MS * 3
        while self.history and self.history[0]["tick"] < cutoff:
            self.history.popleft()
        return self.snapshot()

    # ---------- gate ----------
    @staticmethod
    def attach(pair: Optional[Pair], behavior: Optional[dict]) -> None:
        if pair is None or behavior is None:
            return
        pair.behavior_state = behavior["state"]
        pair.behavior_score = behavior["score"]
        pair.btc_move_bps = behavior["btc_move_bps"]
        pair.eth_move_bps = behavior["eth_move_bps"]

    def entry_allowed(self, pair: Optional[Pair]) -> bool:
        state, score = self.state, self.score
        if pair is not None and pair.behavior_state is not None:
            state, score = pair.behavior_state, pair.behavior_score
        if state == "SYNC":
            return True
        state = state or "WAITING"
        name = pair.name if pair else "PAIR"
        psum = fmt_pair_sum(pair.sum) if pair else "n/a"
        self.log_once("PAIR", f"WAIT_BEHAVIOR_{current_quarter_index()}_{state}",
                      f"{name} entry in range {psum} but behavior {state} score {fmt_behavior_score(score)}; waiting for SYNC")
        return False
