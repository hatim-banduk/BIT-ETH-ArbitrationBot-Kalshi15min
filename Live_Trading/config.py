"""Strategy configuration, shared helpers and data containers.

Everything here is plain data or stateless functions; nothing talks to the network.
Sections: constants -> helpers (time/http/json/format) -> dataclasses (Snap, Leg, Pair).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, List, Optional


# ======================================================================
#  constants
# ======================================================================
# =========================
#  Strategy configuration
# =========================
ASSETS = ["BTC", "ETH"]
TIME_DELAY = 15              # activation window in minutes (15 = whole market)
ENTRY_RANGE = (0.80, 0.93)   # enter only when inverse pair sum is within [min, max]
PAIR_EXIT = 0.70             # stop loss on locked pair sum
ORDER_SIZE = 2               # contracts per leg per shot
SHOTS = 4                    # max pair entry shots per 15m market
COOLDOWN_SEC = 60            # seconds between shots
NO_ENTRY_MINUTES = 1         # last N minutes: no new entries; hold to resolution

# =========================
#  Kalshi / internals
# =========================
ENABLE_LIVE_ORDERS = os.environ.get("KALSHI_LIVE_ORDERS", "0") == "1"
POLL_INTERVAL_MS = 700
MARKET_REFRESH_MS = 5000
PRICE_REFRESH_MS = 1500
REST_DELAY_MS = 2000
ENTRY_DIFF = 0.00
KALSHI_API_BASE = "https://external-api.kalshi.com"
KALSHI_CRYPTO_EXCHANGE_INDEX = 2
ASSET_SERIES_MAP = {
    "BTC": "KXBTC15M", "ETH": "KXETH15M", "SOL": "KXSOL15M", "XRP": "KXXRP15M",
    "DOGE": "KXDOGE15M", "HYPE": "KXHYPE15M", "BNB": "KXBNB15M",
}
API_KEY_FILE = "liveAPIKeys/apikey.json"
PRIVATE_KEY_FILE = "liveAPIKeys/privatekey.json"
PAIR_EXIT_ORDER_PRICE = 0.01
BEHAVIOR_LOOKBACK_MS = 10000
BEHAVIOR_SIGN_EPS_BPS = 0.25
BEHAVIOR_EMA_ALPHA = 0.22
ENTRY_ORDER_PRICE = 1.00     # clamped to 0.99: buys cross the book and take the best ask
PARTIAL_ENTRY_RETRY_MAX = 3
PARTIAL_ENTRY_RETRY_DELAY_MS = 1750
STREAM_PRINT_INTERVAL_S = 5.0
COINBASE_PAIRS = {"BTC": "BTC-USD", "ETH": "ETH-USD"}


# ======================================================================
#  helpers
# ======================================================================
def tick_ms() -> float:
    return time.monotonic() * 1000.0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso_utc(iso: str) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def minutes_until_iso(iso: str) -> Optional[float]:
    ts = parse_iso_utc(iso)
    if ts is None:
        return None
    return (ts - utc_now()).total_seconds() / 60.0


def minutes_remaining_in_quarter() -> float:
    now = utc_now()
    return 15 - (now.minute % 15) - now.second / 60.0


def current_quarter_index() -> int:
    now = utc_now()
    return (now.hour * 60 + now.minute) // 15


# host -> last failure text ("HTTP 429", "timed out", ...); cleared on the next success.
# Lets the bot say *why* data is missing instead of failing silently.
HTTP_LAST_ERROR: dict = {}


def http_get_json(url: str, timeout: float = 5.0) -> Optional[dict]:
    host = url.split("/")[2] if "//" in url else url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json",
                                                   "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        HTTP_LAST_ERROR.pop(host, None)
        return data
    except urllib.error.HTTPError as e:
        HTTP_LAST_ERROR[host] = f"HTTP {e.code}"
    except Exception as e:
        HTTP_LAST_ERROR[host] = f"{type(e).__name__}: {e}"[:120]
    return None


def find_key(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def to_float(v: Any) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def is_numeric_str(s: str) -> bool:
    return bool(re.match(r"^-?\d+(\.\d+)?$", (s or "").strip()))


def json_field(text: str, field_name: str) -> str:
    """Same semantics as the AHK JsonField: last non-empty match of "field": value in raw text."""
    pattern = r'"' + re.escape(field_name) + r'"\s*:\s*("([^"]*)"|[^,}\s][^,}\r\n]*)'
    result = ""
    for m in re.finditer(pattern, text or ""):
        val = m.group(1).strip().strip('"')
        if val != "":
            result = val
    return result


def json_unescape(s: str) -> str:
    return (s.replace("\\/", "/").replace("\\n", "\n").replace("\\r", "\r")
             .replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\"))


def truncate_log_text(text: str, max_len: int = 240) -> str:
    text = (text or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= max_len else text[:max_len] + "..."



# ----- formatting -----
def fmt(v: float) -> str:
    return str(round(float(v), 2))


def fmt_pair_sum(v: Optional[float]) -> str:
    return "n/a" if v is None else str(round(float(v), 4))


def fmt_behavior_score(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return str(round(v, 1)) if abs(v) >= 100 else str(round(v, 2))


# ======================================================================
#  data containers
# ======================================================================
@dataclass
class Snap:
    market_ticker: str
    up: Optional[float]
    down: Optional[float]
    minutes_left: Optional[float]
    close_time: str
    fetched_at: float = 0.0   # wall-clock time the order book was last refreshed


@dataclass
class Leg:
    asset: str
    ticker: str
    side: str          # "UP" | "DOWN"
    price: float
    before_qty: float = 0
    target_qty: Optional[float] = None
    count: int = ORDER_SIZE
    current_qty: Optional[float] = None


@dataclass
class Pair:
    name: str
    quarter_index: int
    btc_ticker: str
    eth_ticker: str
    legs: List[Leg] = field(default_factory=list)
    sum: float = 0.0
    behavior_state: Optional[str] = None
    behavior_score: Optional[float] = None
    btc_move_bps: Optional[float] = None
    eth_move_bps: Optional[float] = None
    shot_number: int = 0
    order_size: int = ORDER_SIZE
    filled_contracts: float = 0
    partial_retry_count: int = 0
    partial_retry_next_tick: Optional[float] = None
    partial_retry_exhausted: bool = False
    partial_unfilled_text: str = ""
