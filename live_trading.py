#!/usr/bin/env python3
"""
LIVE pair strategy (BTC/ETH 15m Kalshi markets) - Python port of the AHK script.

Requires:  pip install cryptography

SAFETY: orders are only sent when KALSHI_LIVE_ORDERS=1 is set in the environment.
Without it the bot runs in DRY-RUN mode (no orders, no fund transfers), mirroring
the original's enableLiveOrders := false behavior.

Credentials (never hard-code them):
    KALSHI_API_KEY_ID        your API key id
    KALSHI_PRIVATE_KEY_PATH  path to your RSA private key PEM file
    KALSHI_KEY_PASSPHRASE    (optional) key passphrase
Fallback: the original reactions/apikey.json and reactions/privatekey.json
files (each with a "code" field) are read if the env vars are not set.
The key is held in memory only; no temp file is written.

Request signing is done in-process (RSA-PSS / SHA-256, base64) instead of via the
external nightshark-signer.exe.

Things the original used but did not define (Log, LogStream, HttpGet, GetKalshiPrice)
are implemented here. GetKalshiPrice is replaced by fetch_underlying_price()
(Coinbase spot) - swap in your own source if you have one.
"""
from __future__ import annotations

import base64
import json
import math
import os
import random
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

# =========================
#  Strategy configuration
# =========================
ASSETS = ["BTC", "ETH"]
TIME_DELAY = 15              # activation window in minutes (15 = whole market)
ENTRY_RANGE = (0.80, 0.93)   # enter only when inverse pair sum is within [min, max]
PAIR_EXIT = 0.70             # stop loss on locked pair sum
ORDER_SIZE = 2               # contracts per leg per shot
SHOTS = 1                    # max pair entry shots per 15m market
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
API_KEY_FILE = "live_reactions/apikey.json"
PRIVATE_KEY_FILE = "live_reactions/privatekey.json"
PAIR_EXIT_ORDER_PRICE = 0.01
BEHAVIOR_LOOKBACK_MS = 10000
BEHAVIOR_SIGN_EPS_BPS = 0.25
BEHAVIOR_EMA_ALPHA = 0.22
ENTRY_ORDER_PRICE = 2.00     # clamped to 0.99: buys cross the book and take the best ask
PARTIAL_ENTRY_RETRY_MAX = 3
PARTIAL_ENTRY_RETRY_DELAY_MS = 1750
STREAM_PRINT_INTERVAL_S = 5.0
COINBASE_PAIRS = {"BTC": "BTC-USD", "ETH": "ETH-USD"}


# =========================
#  Helpers
# =========================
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


def http_get_json(url: str, timeout: float = 5.0) -> Optional[dict]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json",
                                                   "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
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


# ----- formatting -----
def fmt(v: float) -> str:
    return str(round(float(v), 2))


def fmt_pair_sum(v: Optional[float]) -> str:
    return "n/a" if v is None else str(round(float(v), 4))


def fmt_or_na(v: Optional[float]) -> str:
    return "n/a" if v is None else fmt(v)


def fmt_behavior_score(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return str(round(v, 1)) if abs(v) >= 100 else str(round(v, 2))


def entry_range_min() -> float:
    return min(ENTRY_RANGE)


def entry_range_max() -> float:
    return max(ENTRY_RANGE)


def fmt_entry_range() -> str:
    return f"{fmt_pair_sum(entry_range_min())}-{fmt_pair_sum(entry_range_max())}"


def pair_sum_in_entry_range(s: Optional[float]) -> bool:
    return s is not None and entry_range_min() <= s <= entry_range_max()


def pair_market_suffix(ticker: str) -> str:
    if not ticker:
        return ""
    return ticker.split("-", 1)[1] if "-" in ticker else ticker


# ----- Kalshi order formatting -----
def kalshi_clamp_price(price: float) -> float:
    return min(max(float(price), 0.01), 0.99)


def kalshi_fixed_price(price: float) -> str:
    units = int(kalshi_clamp_price(price) * 10000 + 0.5)
    return f"{units // 10000}.{str(units % 10000).zfill(4)}"


def kalshi_fixed_count(size: float) -> str:
    units = max(int(float(size) * 100 + 0.5), 100)
    return f"{units // 100}.{str(units % 100).zfill(2)}"


def kalshi_event_order_side(api_action: str, contract_side: str) -> str:
    # Event-order V2 quotes the YES book: bid = buy YES, ask = sell YES.
    if api_action == "buy":
        return "bid" if contract_side == "UP" else "ask"
    return "ask" if contract_side == "UP" else "bid"


def kalshi_event_order_price(contract_side: str, outcome_price: float) -> float:
    p = kalshi_clamp_price(outcome_price)
    return p if contract_side == "UP" else kalshi_clamp_price(1 - p)


def build_client_order_id(ticker: str, action: str, side: str) -> str:
    token = re.sub(r"^KX([A-Z0-9]+)15M.*$", r"\1", ticker)
    if token == ticker or token == "":
        token = re.sub(r"[^A-Za-z0-9]", "", ticker)[:12]
    cid = f"{token}-{action}-{side}-{utc_now().strftime('%Y%m%d%H%M%S')}-{int(tick_ms())}-{random.randint(100000, 999999)}"
    return cid[:64]


def build_kalshi_order_json(action: str, ticker: str, side: str, price: float, size: float) -> str:
    api_action = action.lower()
    is_buy = api_action == "buy"
    if not is_buy and api_action != "sell":
        return ""
    if is_buy:
        price = price + ENTRY_DIFF
    outcome_price = kalshi_clamp_price(price)
    book_price = kalshi_event_order_price(side, outcome_price)
    book_side = kalshi_event_order_side(api_action, side)
    payload = {
        "ticker": ticker,
        "client_order_id": build_client_order_id(ticker, api_action, book_side),
        "side": book_side,
        "count": kalshi_fixed_count(size),
        "price": kalshi_fixed_price(book_price),
        "time_in_force": "good_till_canceled" if is_buy else "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": False,
        "cancel_order_on_pause": True,
        "reduce_only": (not is_buy),
        "exchange_index": KALSHI_CRYPTO_EXCHANGE_INDEX,
    }
    return json.dumps(payload, separators=(",", ":"))


# =========================
#  Credentials + signing
# =========================
def resolve_credential_path(path_spec: str) -> str:
    if not path_spec:
        return ""
    if os.path.exists(path_spec):
        return path_spec
    script_dir = os.path.dirname(os.path.abspath(__file__))
    rel = path_spec.replace("\\", "/").lstrip("/")
    candidate = os.path.join(script_dir, rel)
    return candidate if os.path.exists(candidate) else ""


def _read_code_field(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return ""
    try:
        return str(json.loads(raw).get("code", "")).strip()
    except Exception:
        code = json_field(raw, "code")
        return json_unescape(code).strip() if code else ""


class KalshiSigner:
    def __init__(self) -> None:
        self.key_id = os.environ.get("KALSHI_API_KEY_ID", "").strip()
        pem = ""
        pem_path = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "").strip()
        if pem_path and os.path.exists(pem_path):
            with open(pem_path, "r", encoding="utf-8") as f:
                pem = f.read()

        if not self.key_id:
            p = resolve_credential_path(API_KEY_FILE)
            if p:
                self.key_id = _read_code_field(p)
        if not pem:
            p = resolve_credential_path(PRIVATE_KEY_FILE)
            if p:
                pem = _read_code_field(p)

        self.private_key = None
        if pem:
            passphrase = os.environ.get("KALSHI_KEY_PASSPHRASE", "")
            try:
                self.private_key = serialization.load_pem_private_key(
                    pem.encode("utf-8"), password=passphrase.encode("utf-8") if passphrase else None)
            except Exception as e:
                print(f"ERROR: could not load private key: {e}", flush=True)

    @property
    def ready(self) -> bool:
        return bool(self.key_id) and self.private_key is not None

    def sign(self, message: str) -> str:
        sig = self.private_key.sign(
            message.encode("utf-8"),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return base64.b64encode(sig).decode("utf-8")


# =========================
#  Data classes
# =========================
@dataclass
class Snap:
    market_ticker: str
    up: Optional[float]
    down: Optional[float]
    minutes_left: Optional[float]
    close_time: str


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


# =========================
#  Bot
# =========================
class PairLiveBot:
    def __init__(self) -> None:
        self.signer = KalshiSigner()

        self.positions: Dict[str, dict] = {}
        self.pair_phase = "WAIT_WINDOW"
        self.pair_session_key = ""
        self.active_pair: Optional[Pair] = None
        self.pending_pair: Optional[Pair] = None
        self.pending_entry_order_ids: List[str] = []
        self.shots_submitted = 0
        self.shots_filled = 0
        self.filled_contracts = 0.0
        self.last_shot_tick: Optional[float] = None
        self.partial_entry_failures: List[str] = []

        self.snapshot_cache: Dict[str, Snap] = {}
        self.market_refresh_tick: Dict[str, float] = {}
        self.price_cache: Dict[str, dict] = {}
        self.price_refresh_tick: Dict[str, float] = {}
        self.funding_status: Dict[str, str] = {}

        self.beh_session_key = ""
        self.beh_btc_open: Optional[float] = None
        self.beh_eth_open: Optional[float] = None
        self.beh_last_update = 0.0
        self.beh_prev_btc_move: Optional[float] = None
        self.beh_prev_eth_move: Optional[float] = None
        self.beh_ema: Optional[float] = None
        self.beh_state = "WAITING"
        self.beh_score: Optional[float] = None
        self.beh_history: List[dict] = []

        self.log_once_keys: set = set()
        self.stream: Dict[str, str] = {}
        self.last_stream_print = 0.0

    # ---------- logging ----------
    def log(self, msg: str) -> None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

    def log_once(self, asset: str, reason: str, msg: str) -> None:
        key = f"{asset}|{reason}"
        if key in self.log_once_keys:
            return
        self.log_once_keys.add(key)
        self.log(msg)

    def log_once_reset(self, asset: str) -> None:
        prefix = f"{asset}|"
        self.log_once_keys = {k for k in self.log_once_keys if not k.startswith(prefix)}

    def log_stream(self, label: str, value: str) -> None:
        self.stream[label] = value

    def maybe_print_stream(self) -> None:
        now = time.monotonic()
        if self.stream and now - self.last_stream_print >= STREAM_PRINT_INTERVAL_S:
            self.last_stream_print = now
            self.log("STREAM | " + " | ".join(f"{k}: {v}" for k, v in self.stream.items()))

    # ---------- signed HTTP ----------
    def signed_request(self, method: str, endpoint: str, body: str = "") -> Optional[dict]:
        if not self.signer.ready:
            return None
        ts = str(int(time.time() * 1000))
        sign_path = endpoint.split("?", 1)[0]
        try:
            signature = self.signer.sign(ts + method + sign_path)
        except Exception:
            return None

        headers = {
            "User-Agent": "Mozilla/5.0",
            "Cache-Control": "no-cache, no-store",
            "Pragma": "no-cache",
            "KALSHI-ACCESS-KEY": self.signer.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": signature,
            "Content-Type": "application/json",
        }
        data = body.encode("utf-8") if method in ("POST", "PUT") else None
        if method in ("POST", "PUT") and data is None:
            data = b""
        req = urllib.request.Request(KALSHI_API_BASE + endpoint, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return {"status": resp.status, "body": resp.read().decode("utf-8", errors="replace")}
        except urllib.error.HTTPError as e:
            return {"status": e.code, "body": e.read().decode("utf-8", errors="replace")}
        except Exception:
            return None

    # ---------- startup ----------
    def startup_credential_check(self) -> None:
        if not ENABLE_LIVE_ORDERS:
            self.log("DRY-RUN mode: no orders or transfers will be sent (set KALSHI_LIVE_ORDERS=1 to go live)")
            return
        if self.signer.ready:
            res = self.signed_request("GET", "/trade-api/v2/portfolio/balance")
            if res and res["status"] == 200:
                self.log("Credentials processed successfully")
                return
            if res and res["status"] in (401, 403):
                self.log(f"ERROR: API key or private key is incorrect (HTTP {res['status']})")
                self.log("Please fix your API key / private key and restart.")
                raise SystemExit(1)
            self.log(f"WARNING: Could not verify credentials (HTTP {res['status'] if res else 'no response'})")
            raise SystemExit(1)
        if not self.signer.key_id:
            self.log("ERROR: API key not loaded")
        if self.signer.private_key is None:
            self.log("ERROR: Private key not loaded")
        self.log("Please fix API credentials. Stopping script.")
        raise SystemExit(1)

    def can_place_order_now(self) -> bool:
        if not ENABLE_LIVE_ORDERS:
            return True
        return self.signer.ready

    # ---------- main loop ----------
    def run(self) -> None:
        self.log(
            f"Application Started | Live orders: {ENABLE_LIVE_ORDERS} | EntryRange: {fmt_entry_range()} | BehaviorGate: SYNC "
            f"| Exit < {fmt_pair_sum(PAIR_EXIT)} | Window: last {TIME_DELAY}m | Shots: {SHOTS} x {ORDER_SIZE} "
            f"| Cooldown: {COOLDOWN_SEC}s | No entry: last {NO_ENTRY_MINUTES}m | Assets: BTC/ETH"
        )
        self.startup_credential_check()

        while True:
            try:
                self.tick()
            except KeyboardInterrupt:
                raise
            except SystemExit:
                raise
            except Exception:
                self.log("ERROR in tick:\n" + traceback.format_exc())
            self.maybe_print_stream()
            time.sleep((POLL_INTERVAL_MS + random.uniform(0, 250)) / 1000.0)

    def tick(self) -> None:
        btc = self.get_market_snapshot("BTC")
        eth = self.get_market_snapshot("ETH")

        if btc is None or eth is None:
            if self.active_pair and self.pair_session_ended(self.active_pair, btc, eth):
                self.mark_pair_held_to_resolution()
            self.log_once("PAIR", f"NO_DATA_{current_quarter_index()}", "PAIR Waiting for BTC/ETH market data")
            return

        if not self.snapshots_aligned(btc, eth):
            self.log_once("PAIR", f"MISALIGNED_{pair_market_suffix(btc.market_ticker)}_{pair_market_suffix(eth.market_ticker)}",
                          f"PAIR Waiting for aligned BTC/ETH market | BTC {btc.market_ticker} | ETH {eth.market_ticker}")
            return

        session_key = self.build_session_key(btc, eth)

        if self.active_pair and self.pair_session_ended(self.active_pair, btc, eth):
            self.mark_pair_held_to_resolution()
            return

        # ----- new session handling -----
        if self.pair_session_key == "" or self.pair_session_key != session_key:
            if self.pending_pair:
                if not self.pair_session_ended(self.pending_pair, btc, eth):
                    self.pair_session_key = session_key
                    self.log_once_reset("PAIR")
                    self.log(f"PAIR Session key refreshed while entry pending | BTC {btc.market_ticker} | ETH {eth.market_ticker}")
                elif self.pair_any_position_open(self.pending_pair):
                    self.cancel_orders(self.pending_entry_order_ids)
                    self.log(f"{self.pending_pair.name} pending entry crossed session boundary with open leg(s); canceled remaining buy order(s)")
                    self.clear_pending_pair_entry()
                    self.pair_session_key = session_key
                    self.pair_phase = "HAS_POSITION"
                    self.log("PAIR Existing BTC or ETH position found, waiting for next session")
                else:
                    self.clear_pending_pair_entry()
                    self.start_new_session(session_key, btc, eth)
            else:
                self.clear_pending_pair_entry()
                self.start_new_session(session_key, btc, eth)

            if not self.pending_pair or self.pair_session_ended(self.pending_pair, btc, eth):
                return

        # ----- entry pending -----
        if self.pending_pair:
            stream_pair = self.active_pair or self.pending_pair
            self.log_pair_stream(btc, eth, stream_pair)

            if self.active_pair and self.try_exit_locked_pair_if_needed(btc, eth):
                return

            if not self.pair_all_positions_open(self.pending_pair):
                self.try_retry_pending_pair_missing_legs(self.pending_pair)

            if self.pending_pair and self.pair_all_positions_open(self.pending_pair):
                self.active_pair = self.pending_pair
                self.clear_pending_pair_entry()
                self.mark_pair_shot_filled(self.active_pair)
                self.set_pair_position_state(self.active_pair)
                self.pair_phase = "IN_PAIR"
                self.log(f"{self.active_pair.name} shot {self.shots_filled}/{SHOTS} pending entry filled and locked | monitoring next shots")
                self.try_exit_locked_pair_if_needed(btc, eth)
            elif self.pending_pair:
                pp = self.pending_pair
                self.pair_phase = "IN_PAIR" if self.active_pair else "BUY_PENDING"
                if self.active_pair:
                    self.log_once("PAIR", f"BUY_PENDING_ADD_{pp.shot_number}", f"{pp.name} shot {pp.shot_number}/{SHOTS} waiting for target quantity")
                elif self.pair_any_target_progress(pp):
                    self.log_once("PAIR", f"BUY_PENDING_PARTIAL_{pp.shot_number}", f"{pp.name} partial entry fill open, retrying remaining leg(s); no unwind")
                else:
                    self.log_once("PAIR", f"BUY_PENDING_{pp.shot_number}", f"{pp.name} entry buy order(s) open, waiting for fill")
            return

        # ----- locked pair -----
        if self.active_pair:
            self.pair_phase = "IN_PAIR"
            self.log_pair_stream(btc, eth, self.active_pair)
            if self.try_exit_locked_pair_if_needed(btc, eth):
                return
            self.try_next_pair_shot(btc, eth, True)
            return

        if self.pair_phase == "BUY_FAILED":
            self.log_once("PAIR", "BUY_FAILED", "PAIR Buy failed earlier, waiting for next session")
            return
        if self.pair_phase == "EXITED":
            self.log_once("PAIR", "EXITED", "PAIR Locked pair exited, waiting for next session")
            return
        if self.pair_phase == "HAS_POSITION":
            self.log_once("PAIR", "HAS_POSITION", "PAIR Existing BTC or ETH position, waiting for next session")
            return
        if self.pair_phase == "FUNDING_FAILED":
            self.log_once("PAIR", "FUNDING_FAILED", "PAIR Shard funding failed, waiting for next session")
            return

        # ----- entry window -----
        mins_left = self.pair_minutes_left(btc, eth)
        in_entry_window = 0 < mins_left <= TIME_DELAY
        entry_allowed = in_entry_window and mins_left > NO_ENTRY_MINUTES

        if not in_entry_window:
            if mins_left <= 0:
                self.log_once("PAIR", "SESSION_ENDED", "PAIR End of session, waiting for new market")
            else:
                self.log_once("PAIR", "WAIT_WINDOW", f"PAIR Waiting for last {TIME_DELAY} minutes")
            self.pair_phase = "WAIT_WINDOW"
            return

        if not entry_allowed:
            self.log_pair_stream(btc, eth)
            self.log_once("PAIR", "NO_ENTRY_ZONE", f"PAIR Last {NO_ENTRY_MINUTES} minute no-entry zone; holding only")
            self.pair_phase = "WAIT_WINDOW"
            return

        if self.pair_phase != "MONITORING":
            self.pair_phase = "MONITORING"
            self.log(f"PAIR Monitoring BTC/ETH inverse sums | EntryRange {fmt_entry_range()} | BehaviorGate SYNC "
                     f"| Exit < {fmt_pair_sum(PAIR_EXIT)} | Shots {self.shots_submitted}/{SHOTS}")

        self.log_pair_stream(btc, eth)
        candidate = self.select_pair_entry(btc, eth)
        if candidate is None:
            return
        if not self.pair_entry_signal_met(candidate):
            return

        if not self.can_place_order_now():
            self.log_once("PAIR", "NO_CREDS", "PAIR Missing credentials, cannot place orders")
            return

        if self.has_existing_position(btc.market_ticker) or self.has_existing_position(eth.market_ticker):
            self.pair_phase = "HAS_POSITION"
            self.log("PAIR Existing BTC or ETH position found, waiting for next session")
            return

        if not self.try_submit_pair_shot(candidate, False):
            self.pair_phase = "BUY_FAILED"
            self.log(f"{candidate.name} pair order not filled after 4 attempts, skipping session")

    def start_new_session(self, session_key: str, btc: Snap, eth: Snap) -> None:
        self.pair_session_key = session_key
        self.pair_phase = "WAIT_WINDOW"
        self.reset_pair_shot_state()
        self.log_once_reset("PAIR")
        self.log(f"PAIR New session | BTC {btc.market_ticker} | ETH {eth.market_ticker} | shard {KALSHI_CRYPTO_EXCHANGE_INDEX}")
        if not self.ensure_crypto_shard_funding("PAIR"):
            self.pair_phase = "FUNDING_FAILED"
            self.log("PAIR Shard funding unavailable; skipping this session")
        elif self.has_existing_position(btc.market_ticker) or self.has_existing_position(eth.market_ticker):
            self.pair_phase = "HAS_POSITION"
            self.log("PAIR Existing BTC or ETH position found, waiting for next session")

    # ---------- shot management ----------
    def reset_pair_shot_state(self) -> None:
        self.shots_submitted = 0
        self.shots_filled = 0
        self.filled_contracts = 0.0
        self.last_shot_tick = None
        self.partial_entry_failures = []
        self.log_stream("shots", f"0/0/{SHOTS}")
        self.log_stream("cooldown", "ready")

    def shot_cooldown_remaining_ms(self) -> float:
        if self.last_shot_tick is None:
            return 0.0
        return max(COOLDOWN_SEC * 1000 - (tick_ms() - self.last_shot_tick), 0.0)

    def log_pair_shot_stream(self) -> None:
        self.log_stream("shots", f"{self.shots_filled}/{self.shots_submitted}/{SHOTS}")
        r = self.shot_cooldown_remaining_ms()
        self.log_stream("cooldown", f"{math.ceil(r / 1000)}s" if r > 0 else "ready")

    def entry_window_open(self, mins_left: Optional[float]) -> bool:
        return mins_left is not None and NO_ENTRY_MINUTES < mins_left <= TIME_DELAY

    def can_submit_next_shot(self, mins_left: Optional[float]) -> bool:
        if self.shots_submitted >= SHOTS:
            return False
        if self.pending_pair:
            return False
        if not self.entry_window_open(mins_left):
            return False
        if self.shot_cooldown_remaining_ms() > 0:
            return False
        return True

    def try_next_pair_shot(self, btc: Snap, eth: Snap, allow_add: bool = True) -> bool:
        if not self.active_pair:
            return False
        mins_left = self.pair_minutes_left(btc, eth)
        if self.shots_submitted >= SHOTS:
            self.log_once("PAIR", "SHOTS_DONE", f"{self.active_pair.name} max shots reached {self.shots_submitted}/{SHOTS}")
            return False
        if mins_left is not None and mins_left <= NO_ENTRY_MINUTES:
            self.log_once("PAIR", "NO_ENTRY_ZONE_ACTIVE", f"{self.active_pair.name} last {NO_ENTRY_MINUTES} minute no-entry zone; holding only")
            return False
        if not self.can_submit_next_shot(mins_left):
            return False

        candidate = self.build_pair_from_name(self.active_pair.name, btc, eth)
        if candidate is None:
            return False
        self.attach_behavior(candidate, self.update_behavior_state(btc, eth))
        if not self.pair_entry_signal_met(candidate):
            return False
        return self.try_submit_pair_shot(candidate, allow_add)

    def pair_entry_signal_met(self, pair: Optional[Pair]) -> bool:
        if pair is None:
            return False
        if not pair_sum_in_entry_range(pair.sum):
            return False
        if len(pair.legs) < 2:
            return False
        if not self.behavior_entry_allowed(pair):
            return False
        return True

    def prepare_pair_shot(self, pair: Pair) -> bool:
        pair.shot_number = self.shots_submitted + 1
        pair.order_size = ORDER_SIZE
        for leg in pair.legs:
            before = self.get_existing_position_qty(leg.ticker)
            if before is None or before < 0:
                before = 0
            if before == 0:
                tracked = self.pair_tracked_contracts()
                if tracked > 0:
                    before = tracked
            leg.before_qty = before
            leg.target_qty = before + ORDER_SIZE
            leg.count = ORDER_SIZE
        return True

    def try_submit_pair_shot(self, candidate: Optional[Pair], allow_add: bool = False) -> bool:
        if candidate is None:
            return False
        if self.shots_submitted >= SHOTS:
            return False
        if not self.can_place_order_now():
            self.log_once("PAIR", "NO_CREDS", "PAIR Missing credentials, cannot place orders")
            return False
        if not self.prepare_pair_shot(candidate):
            return False

        behavior_text = ""
        if candidate.behavior_state is not None:
            behavior_text = f" | Behavior {candidate.behavior_state} score {fmt_behavior_score(candidate.behavior_score)}"
        self.log(f"{candidate.name} shot {candidate.shot_number}/{SHOTS} triggered @ sum {fmt_pair_sum(candidate.sum)} "
                 f"in range {fmt_entry_range()}{behavior_text} | BTC {candidate.btc_ticker} | ETH {candidate.eth_ticker} "
                 f"| placing {candidate.order_size} contracts per leg")

        buy_confirmed = False
        for attempt in range(1, 5):
            if attempt > 1 and self.pair_all_positions_open(candidate):
                self.log(f"{candidate.name} shot {candidate.shot_number} positions detected before retry {attempt}")
                buy_confirmed = True
                break
            if self.buy_pair_position(candidate, allow_add):
                self.log(f"{candidate.name} shot {candidate.shot_number} position confirmed")
                buy_confirmed = True
                break
            if self.pending_pair:
                self.log(f"{candidate.name} shot {self.pending_pair.shot_number} entry pending, waiting for remaining fill")
                break
            if attempt < 4:
                self.log(f"{candidate.name} shot {candidate.shot_number} pair retry {attempt}/3")
                time.sleep(1.0)

        if buy_confirmed:
            self.mark_pair_shot_submitted(candidate)
            self.mark_pair_shot_filled(candidate)
            self.active_pair = candidate
            self.set_pair_position_state(candidate)
            self.pair_phase = "IN_PAIR"
            self.log(f"{candidate.name} shot {self.shots_submitted}/{SHOTS} locked | monitoring next shots")
            return True

        if self.pending_pair:
            self.mark_pair_shot_submitted(self.pending_pair)
            self.pair_phase = "IN_PAIR" if self.active_pair else "BUY_PENDING"
            self.log_once("PAIR", f"BUY_PENDING_{self.pending_pair.shot_number}",
                          f"{self.pending_pair.name} shot {self.pending_pair.shot_number}/{SHOTS} entry submitted, waiting for fill")
            return True
        return False

    def mark_pair_shot_submitted(self, pair: Pair) -> None:
        if pair.shot_number > self.shots_submitted:
            self.shots_submitted = pair.shot_number
        self.last_shot_tick = tick_ms()
        self.log_pair_shot_stream()

    def mark_pair_shot_filled(self, pair: Pair) -> None:
        if pair.shot_number > self.shots_filled:
            self.shots_filled = pair.shot_number
        market_qty = self.pair_filled_contracts_from_market(pair)
        self.filled_contracts = market_qty if market_qty is not None else self.shots_filled * ORDER_SIZE
        pair.filled_contracts = self.filled_contracts
        self.log_pair_shot_stream()

    def pair_tracked_contracts(self) -> float:
        if self.filled_contracts > 0:
            return self.filled_contracts
        if self.shots_filled > 0:
            return self.shots_filled * ORDER_SIZE
        return 0

    def pair_filled_contracts_from_market(self, pair: Pair) -> Optional[float]:
        min_qty: Optional[float] = None
        for leg in pair.legs:
            qty = self.get_existing_position_qty(leg.ticker)
            if qty is None:
                return None
            if min_qty is None or qty < min_qty:
                min_qty = qty
        return min_qty

    # ---------- pair / snapshot logic ----------
    def build_session_key(self, btc: Optional[Snap], eth: Optional[Snap]) -> str:
        bk = btc.market_ticker if btc and btc.market_ticker else f"BTC_{current_quarter_index()}"
        ek = eth.market_ticker if eth and eth.market_ticker else f"ETH_{current_quarter_index()}"
        return f"{bk}|{ek}"

    def snapshots_aligned(self, btc: Optional[Snap], eth: Optional[Snap]) -> bool:
        if btc is None or eth is None:
            return False
        bs, es = pair_market_suffix(btc.market_ticker), pair_market_suffix(eth.market_ticker)
        if bs and es and bs != es:
            return False
        if btc.close_time and eth.close_time and btc.close_time != eth.close_time:
            return False
        return True

    def snapshot_minutes_left(self, snap: Optional[Snap]) -> Optional[float]:
        if snap is None:
            return None
        if snap.close_time:
            m = minutes_until_iso(snap.close_time)
            if m is not None:
                return m
        return snap.minutes_left

    def is_snapshot_expired(self, snap: Snap, cutoff: float = 0.0) -> bool:
        m = self.snapshot_minutes_left(snap)
        return m is not None and m <= cutoff

    def pair_minutes_left(self, btc: Optional[Snap], eth: Optional[Snap]) -> float:
        bm, em = self.snapshot_minutes_left(btc), self.snapshot_minutes_left(eth)
        if bm is None and em is None:
            return minutes_remaining_in_quarter()
        if bm is None:
            return em
        if em is None:
            return bm
        return min(bm, em)

    def build_pair_sums(self, btc: Optional[Snap], eth: Optional[Snap]) -> dict:
        sums = {"up_down": None, "down_up": None}
        if btc and eth:
            if btc.up is not None and eth.down is not None:
                sums["up_down"] = btc.up + eth.down
            if btc.down is not None and eth.up is not None:
                sums["down_up"] = btc.down + eth.up
        return sums

    def select_pair_entry(self, btc: Snap, eth: Snap) -> Optional[Pair]:
        sums = self.build_pair_sums(btc, eth)
        behavior = self.update_behavior_state(btc, eth)
        selected = ""
        if pair_sum_in_entry_range(sums["up_down"]):
            selected = "BTC_UP_ETH_DOWN"
        if pair_sum_in_entry_range(sums["down_up"]):
            if selected == "" or sums["down_up"] < sums["up_down"]:
                selected = "BTC_DOWN_ETH_UP"
        if selected == "":
            return None
        pair = self.build_pair_from_name(selected, btc, eth)
        self.attach_behavior(pair, behavior)
        return pair

    def build_pair_from_name(self, name: str, btc: Optional[Snap], eth: Optional[Snap]) -> Optional[Pair]:
        if btc is None or eth is None:
            return None
        pair = Pair(name=name, quarter_index=current_quarter_index(),
                    btc_ticker=btc.market_ticker, eth_ticker=eth.market_ticker)
        if name == "BTC_UP_ETH_DOWN":
            if btc.up is None or eth.down is None:
                return None
            pair.sum = btc.up + eth.down
            pair.legs.append(Leg("BTC", btc.market_ticker, "UP", btc.up))
            pair.legs.append(Leg("ETH", eth.market_ticker, "DOWN", eth.down))
            return pair
        if name == "BTC_DOWN_ETH_UP":
            if btc.down is None or eth.up is None:
                return None
            pair.sum = btc.down + eth.up
            pair.legs.append(Leg("BTC", btc.market_ticker, "DOWN", btc.down))
            pair.legs.append(Leg("ETH", eth.market_ticker, "UP", eth.up))
            return pair
        return None

    def pair_current_sum(self, pair: Pair, btc: Optional[Snap], eth: Optional[Snap]) -> Optional[float]:
        if not (btc and eth):
            return None
        if pair.name == "BTC_UP_ETH_DOWN":
            if btc.up is not None and eth.down is not None:
                return btc.up + eth.down
        elif pair.name == "BTC_DOWN_ETH_UP":
            if btc.down is not None and eth.up is not None:
                return btc.down + eth.up
        return None

    def log_pair_stream(self, btc: Snap, eth: Snap, locked_pair: Optional[Pair] = None) -> None:
        sums = self.build_pair_sums(btc, eth)
        behavior = self.update_behavior_state(btc, eth)
        self.log_stream("bup+edown", fmt_pair_sum(sums["up_down"]))
        self.log_stream("bdown+eup", fmt_pair_sum(sums["down_up"]))
        self.log_stream("behavior", behavior["state"])
        self.log_pair_shot_stream()

    def pair_session_ended(self, pair: Pair, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> bool:
        if current_quarter_index() != pair.quarter_index:
            return True
        if btc and btc.market_ticker and pair.btc_ticker and btc.market_ticker != pair.btc_ticker:
            return True
        if eth and eth.market_ticker and pair.eth_ticker and eth.market_ticker != pair.eth_ticker:
            return True
        return False

    # ---------- position checks ----------
    def pair_all_positions_open(self, pair: Pair) -> bool:
        for leg in pair.legs:
            if leg.target_qty is not None:
                qty = self.get_existing_position_qty(leg.ticker)
                if qty is None:
                    if not self.has_existing_position(leg.ticker):
                        return False
                    if leg.before_qty > 0:
                        return False
                    continue
                if qty + 0.0001 < leg.target_qty:
                    return False
            elif not self.has_existing_position(leg.ticker):
                return False
        return True

    def pair_any_position_open(self, pair: Pair) -> bool:
        return any(self.has_existing_position(leg.ticker) for leg in pair.legs)

    def pair_any_target_progress(self, pair: Pair) -> bool:
        for leg in pair.legs:
            qty = self.get_existing_position_qty(leg.ticker)
            if qty is None:
                continue
            if qty + 0.0001 > leg.before_qty:
                return True
        return False

    def get_pair_missing_entry_legs(self, pair: Pair) -> dict:
        state = {"legs": [], "unknown": False, "any_progress": False}
        for leg in pair.legs:
            qty = self.get_existing_position_qty(leg.ticker)
            if qty is None:
                state["unknown"] = True
                continue
            before = leg.before_qty or 0
            target = leg.target_qty if leg.target_qty is not None else before + 1
            if qty + 0.0001 > before:
                state["any_progress"] = True
            if qty + 0.0001 >= target:
                continue
            missing = max(math.ceil(target - qty), 1)
            state["legs"].append(Leg(leg.asset, leg.ticker, leg.side, leg.price,
                                     count=missing, current_qty=qty, target_qty=target))
        return state

    @staticmethod
    def pair_missing_entry_text(missing_state: dict) -> str:
        if not missing_state["legs"]:
            return "none"
        return ", ".join(f"{l.asset} {l.side} {fmt_pair_sum(l.current_qty)}/{fmt_pair_sum(l.target_qty)}"
                         for l in missing_state["legs"])

    def track_pair_partial_entry_failure(self, pair: Pair, missing_text: str) -> None:
        self.partial_entry_failures.append(f"shot {pair.shot_number} | {missing_text}")
        self.log(f"{pair.name} PARTIAL ENTRY UNFILLED after retries | {missing_text} | existing leg(s) remain open; no unwind")

    def try_retry_pending_pair_missing_legs(self, pair: Pair) -> bool:
        if pair.partial_retry_exhausted:
            return False
        if pair.partial_retry_next_tick is not None and tick_ms() < pair.partial_retry_next_tick:
            return False

        missing = self.get_pair_missing_entry_legs(pair)
        if missing["unknown"]:
            pair.partial_retry_next_tick = tick_ms() + PARTIAL_ENTRY_RETRY_DELAY_MS
            self.log_once("PAIR", f"PARTIAL_POSITION_UNKNOWN_{pair.shot_number}",
                          f"{pair.name} partial entry position check unavailable; retry deferred")
            return False
        if not missing["any_progress"] or not missing["legs"]:
            return not missing["legs"]

        missing_text = self.pair_missing_entry_text(missing)
        if pair.partial_retry_count >= PARTIAL_ENTRY_RETRY_MAX:
            pair.partial_retry_exhausted = True
            pair.partial_unfilled_text = missing_text
            self.track_pair_partial_entry_failure(pair, missing_text)
            return False

        pair.partial_retry_count += 1
        pair.partial_retry_next_tick = tick_ms() + PARTIAL_ENTRY_RETRY_DELAY_MS * pair.partial_retry_count
        self.log(f"{pair.name} partial entry retry {pair.partial_retry_count}/{PARTIAL_ENTRY_RETRY_MAX} | missing {missing_text}")

        if self.pending_entry_order_ids:
            cancel_ok = self.cancel_orders(self.pending_entry_order_ids)
            self.pending_entry_order_ids = []
            if not cancel_ok:
                self.log(f"{pair.name} partial entry retry deferred because a prior order could not be canceled")
                return False
            time.sleep(0.35)

        if self.pair_all_positions_open(pair):
            return True

        missing = self.get_pair_missing_entry_legs(pair)
        if missing["unknown"] or not missing["legs"]:
            return not missing["legs"]

        submit = self.submit_orders("BUY", missing["legs"], ENTRY_ORDER_PRICE, False)
        self.pending_entry_order_ids = submit["order_ids"]
        if not submit["ok"]:
            self.log(f"{pair.name} partial entry retry {pair.partial_retry_count}/{PARTIAL_ENTRY_RETRY_MAX} "
                     f"submit failed | HTTP {submit['status']} | {truncate_log_text(submit['body'])}")
            return False

        time.sleep(REST_DELAY_MS / 1000.0)
        if self.pair_all_positions_open(pair):
            self.log(f"{pair.name} partial entry retry {pair.partial_retry_count}/{PARTIAL_ENTRY_RETRY_MAX} filled missing leg(s)")
            return True
        remaining = self.get_pair_missing_entry_legs(pair)
        self.log(f"{pair.name} partial entry retry {pair.partial_retry_count}/{PARTIAL_ENTRY_RETRY_MAX} "
                 f"still unfilled | {self.pair_missing_entry_text(remaining)}")
        return False

    def set_pair_position_state(self, pair: Pair) -> None:
        for leg in pair.legs:
            self.positions[leg.asset] = {
                "side": leg.side, "entry": leg.price, "ticker": leg.ticker,
                "quarter_index": pair.quarter_index, "pair_name": pair.name,
                "qty": self.get_existing_position_qty(leg.ticker),
            }

    def clear_pair_position_state(self) -> None:
        self.positions.pop("BTC", None)
        self.positions.pop("ETH", None)
        self.active_pair = None

    def clear_pending_pair_entry(self) -> None:
        self.pending_pair = None
        self.pending_entry_order_ids = []

    def set_pending_pair_entry(self, pair: Pair, order_ids: Optional[List[str]] = None) -> None:
        if pair.partial_retry_next_tick is None:
            pair.partial_retry_next_tick = tick_ms() + PARTIAL_ENTRY_RETRY_DELAY_MS
        self.pending_pair = pair
        self.pending_entry_order_ids = list(order_ids) if order_ids else []

    def mark_pair_held_to_resolution(self) -> None:
        if not self.active_pair:
            return
        self.log(f"{self.active_pair.name} held to resolution")
        self.clear_pair_position_state()
        self.reset_pair_shot_state()
        self.clear_market_cache("BTC")
        self.clear_market_cache("ETH")
        self.pair_phase = "WAIT_WINDOW"

    def try_exit_locked_pair_if_needed(self, btc: Snap, eth: Snap) -> bool:
        ap = self.active_pair
        if not ap:
            return False
        locked_sum = self.pair_current_sum(ap, btc, eth)
        if locked_sum is None or locked_sum >= PAIR_EXIT:
            return False

        self.log(f"{ap.name} exit triggered @ locked sum {fmt_pair_sum(locked_sum)} < {fmt_pair_sum(PAIR_EXIT)} "
                 f"| selling all open pair legs with reduce-only IOC floor {fmt(PAIR_EXIT_ORDER_PRICE)}")

        if self.pending_pair:
            self.cancel_orders(self.pending_entry_order_ids)
            self.clear_pending_pair_entry()
            self.log(f"{ap.name} canceled pending add-on buy order(s) before exit")

        if self.exit_pair_position(ap):
            self.log(f"{ap.name} exit confirmed")
            self.clear_pair_position_state()
            self.reset_pair_shot_state()
            self.clear_market_cache("BTC")
            self.clear_market_cache("ETH")
            self.pair_phase = "EXITED"
        else:
            self.log(f"{ap.name} EXIT FAILED; will retry while locked sum remains below {fmt_pair_sum(PAIR_EXIT)}")
        return True

    def exit_pair_position(self, pair: Pair) -> bool:
        if not ENABLE_LIVE_ORDERS:
            return True
        for attempt in range(1, 5):
            exit_legs = self.build_pair_exit_legs(pair)
            if not exit_legs:
                return True
            submit = self.submit_orders("SELL", exit_legs, PAIR_EXIT_ORDER_PRICE, False)
            if not submit["ok"]:
                self.log(f"{pair.name} exit sell submit incomplete | status {submit['status'] or 'no response'} | {submit['body']}")
            time.sleep(0.15)
            if not self.pair_any_position_open(pair):
                return True
            if attempt < 4:
                self.log(f"{pair.name} exit sell retry {attempt}/3")
                time.sleep(1.0)
        return False

    def build_pair_exit_legs(self, pair: Pair) -> List[Leg]:
        legs: List[Leg] = []
        for leg in pair.legs:
            qty = self.get_existing_position_qty(leg.ticker)
            if qty is None or qty <= 0:
                if not self.has_existing_position(leg.ticker):
                    continue
                qty = self.pair_tracked_contracts()
            qty = math.floor(qty)
            if qty < 1:
                continue
            legs.append(Leg(leg.asset, leg.ticker, leg.side, 0.0, count=qty))
            self.log(f"{pair.name} exit leg {leg.asset} {leg.side} {leg.ticker} qty {qty}")
        return legs

    def buy_pair_position(self, pair: Pair, allow_add: bool = False) -> bool:
        if not ENABLE_LIVE_ORDERS:
            return True
        submit = self.submit_orders("BUY", pair.legs, ENTRY_ORDER_PRICE, not allow_add)
        if not submit["ok"]:
            pending_detected = bool(submit["order_ids"]) or (not allow_add and self.pair_any_position_open(pair))
            if pending_detected:
                self.set_pending_pair_entry(pair, submit["order_ids"])
                self.log(f"{pair.name} entry submit incomplete; leaving buy order(s) open, waiting for fill")
            return False

        time.sleep(REST_DELAY_MS / 1000.0)
        if self.pair_all_positions_open(pair):
            return True

        self.set_pending_pair_entry(pair, submit["order_ids"])
        if allow_add:
            self.log(f"{pair.name} shot {pair.shot_number} submitted but target quantity not filled yet; leaving buy order(s) open")
        elif self.pair_any_position_open(pair):
            self.log(f"{pair.name} partial entry fill detected; leaving open leg(s) and buy order(s), no unwind")
        else:
            self.log(f"{pair.name} entry buy order(s) submitted but not filled yet; leaving open")
        return False

    # ---------- Kalshi orders / positions ----------
    def get_existing_position_qty(self, ticker: str) -> Optional[float]:
        if not ticker:
            return None
        res = self.signed_request(
            "GET", f"/trade-api/v2/portfolio/positions?ticker={ticker}&exchange_index={KALSHI_CRYPTO_EXCHANGE_INDEX}")
        if not res or res["status"] != 200:
            return None
        return self.position_qty_from_body(res["body"])

    def has_existing_position(self, ticker: str) -> bool:
        if not ticker:
            return False
        res = self.signed_request(
            "GET", f"/trade-api/v2/portfolio/positions?ticker={ticker}&exchange_index={KALSHI_CRYPTO_EXCHANGE_INDEX}")
        if not res or res["status"] != 200:
            return False
        qty = self.position_qty_from_body(res["body"])
        if qty is not None:
            return abs(qty) > 0
        exposure = json_field(res["body"], "market_exposure_dollars")
        return exposure != "" and is_numeric_str(exposure) and abs(float(exposure)) > 0

    @staticmethod
    def position_qty_from_body(body: str) -> Optional[float]:
        q = json_field(body, "position")
        if q != "" and is_numeric_str(q):
            return abs(float(q))
        q = json_field(body, "position_fp")
        if q != "" and is_numeric_str(q):
            v = abs(float(q))
            if v <= 10000:
                return v
        for f in ("contracts", "count"):
            q = json_field(body, f)
            if q != "" and is_numeric_str(q):
                return abs(float(q))
        return None

    def submit_orders(self, action: str, legs: List[Leg], override_price: Optional[float] = None,
                      skip_existing: bool = True) -> dict:
        result = {"ok": False, "order_ids": [], "status": "", "body": ""}
        if not ENABLE_LIVE_ORDERS:
            result["ok"] = True
            return result
        if not self.signer.ready or not legs:
            return result

        api_action = action.lower()
        for leg in legs:
            if not leg.ticker:
                return result
            if api_action == "buy" and skip_existing and self.has_existing_position(leg.ticker):
                continue

            leg_price = override_price if override_price is not None else leg.price
            leg_count = leg.count if leg.count else ORDER_SIZE
            payload = build_kalshi_order_json(action, leg.ticker, leg.side, leg_price, leg_count)
            if not payload:
                return result
            res = self.signed_request("POST", "/trade-api/v2/portfolio/events/orders", payload)
            if not res:
                return result

            result["status"] = res["status"]
            result["body"] = res["body"]

            order_id = json_field(res["body"], "order_id")
            if order_id:
                result["order_ids"].append(order_id)
            fill_count = json_field(res["body"], "fill_count")
            remaining_count = json_field(res["body"], "remaining_count")

            text = (f"ORDER {api_action} {leg.asset} {leg.side} {leg.ticker} shard={KALSHI_CRYPTO_EXCHANGE_INDEX} "
                    f"qty {leg_count} price {fmt(leg_price)} | HTTP {res['status']}")
            if order_id:
                text += f" | order {order_id}"
            if fill_count:
                text += f" | filled {fill_count}"
            if remaining_count:
                text += f" | remaining {remaining_count}"
            if res["status"] not in (200, 201):
                text += f" | {truncate_log_text(res['body'])}"
            self.log(text)

            if res["status"] == 429:
                self.log(f"WARN: Kalshi order rate limit reached on {leg.asset}; missing leg retry will back off")
                return result
            if res["status"] in (401, 403):
                self.log(f"WARN: HTTP {res['status']} on order submit, will retry")
                return result
            if res["status"] not in (200, 201):
                return result

        result["ok"] = True
        return result

    def cancel_orders(self, order_ids: List[str]) -> bool:
        all_ok = True
        for oid in order_ids or []:
            if not self.cancel_order(oid):
                all_ok = False
        return all_ok

    def cancel_order(self, order_id: str) -> bool:
        if not order_id:
            return True
        if not ENABLE_LIVE_ORDERS:
            return True
        res = self.signed_request(
            "DELETE", f"/trade-api/v2/portfolio/events/orders/{order_id}?exchange_index={KALSHI_CRYPTO_EXCHANGE_INDEX}")
        if not res:
            self.log(f"WARN: no response while canceling order {order_id}")
            return False
        if res["status"] in (200, 204, 404):
            return True
        self.log(f"WARN: cancel order {order_id} failed | HTTP {res['status']} | {truncate_log_text(res['body'])}")
        return False

    # ---------- shard funding ----------
    def shard_balance_snapshot(self, exchange_index: int, max_attempts: int = 1) -> dict:
        snap = {"ok": False, "balance": None, "status": "", "body": ""}
        endpoint = f"/trade-api/v2/portfolio/balance?exchange_index={exchange_index}"
        for attempt in range(1, max_attempts + 1):
            res = self.signed_request("GET", endpoint)
            if res:
                snap["status"], snap["body"] = res["status"], res["body"]
                if res["status"] == 200:
                    bal = json_field(res["body"], "balance_dollars")
                    if is_numeric_str(bal):
                        snap["ok"], snap["balance"] = True, float(bal)
                        return snap
                if json_field(res["body"], "code").startswith("user_not_found"):
                    snap["ok"], snap["balance"] = True, 0.0
                    return snap
            if attempt < max_attempts:
                time.sleep(0.15)
        return snap

    def ensure_crypto_shard_funding(self, context: str) -> bool:
        if not ENABLE_LIVE_ORDERS:
            return True

        key = f"{KALSHI_CRYPTO_EXCHANGE_INDEX}|{current_quarter_index()}"
        if key in self.funding_status:
            return self.funding_status[key] == "READY"
        self.funding_status[key] = "PENDING"

        leg_count = max(len(ASSETS), 1)
        shot_count = SHOTS if SHOTS > 0 else 1
        required = ORDER_SIZE * leg_count * shot_count

        dest = self.shard_balance_snapshot(KALSHI_CRYPTO_EXCHANGE_INDEX, 3)
        if not dest["ok"]:
            self.funding_status[key] = "FAILED"
            self.log(f"ERROR: {context} Could not read crypto shard balance; automatic funding skipped")
            return False

        current = dest["balance"]
        base_ready = current >= required - 0.000001
        if base_ready:
            # extra per-agent reserve: one orderSize for every configured shot
            centicents = math.ceil(ORDER_SIZE * shot_count * 10000 - 0.000001)
            transfer = centicents / 10000.0
            target = current + transfer
            reason = "additional agent reserve"
        else:
            centicents = math.ceil((required - current) * 10000 - 0.000001)
            transfer = centicents / 10000.0
            target = required
            reason = "shortfall top-up"

        source = self.shard_balance_snapshot(0, 3)
        if not source["ok"] or source["balance"] < transfer - 0.000001:
            if base_ready:
                self.funding_status[key] = "READY"
                self.log(f"WARN: {context} Additional agent reserve unavailable from shard 0; continuing because "
                         "shard 2 met the base requirement before this optional transfer")
                return True
            self.funding_status[key] = "FAILED"
            self.log(f"ERROR: {context} Shard 2 top-up needs ${transfer:.4f} from shard 0, but sufficient funds are unavailable")
            return False

        payload = json.dumps({
            "source": "event_contract", "destination": "event_contract", "amount": centicents,
            "source_exchange_shard": 0, "destination_exchange_shard": 2,
            "source_subaccount": 0, "destination_subaccount": 0,
        }, separators=(",", ":"))
        res = self.signed_request("POST", "/trade-api/v2/portfolio/intra_exchange_instance_transfer", payload)
        ambiguous = res is None or res["status"] >= 500
        if not ambiguous and res["status"] != 200:
            if base_ready:
                self.funding_status[key] = "READY"
                self.log(f"WARN: {context} Additional agent reserve rejected | HTTP {res['status']} | "
                         f"{truncate_log_text(res['body'])} | continuing because shard 2 met the base requirement")
                return True
            self.funding_status[key] = "FAILED"
            self.log(f"ERROR: {context} Shard 2 top-up rejected | HTTP {res['status']} | {truncate_log_text(res['body'])}")
            return False
        if ambiguous:
            self.log(f"WARN: {context} Shard 2 top-up response ambiguous; verifying balance")
        else:
            self.log(f"{context} Shard 2 {reason} requested | ${transfer:.4f} | transfer_id={json_field(res['body'], 'transfer_id')}")

        for _ in range(20):
            time.sleep(0.5)
            dest = self.shard_balance_snapshot(KALSHI_CRYPTO_EXCHANGE_INDEX, 1)
            if dest["ok"] and dest["balance"] >= target - 0.000001:
                self.funding_status[key] = "READY"
                self.log(f"{context} Shard 2 funding confirmed | ${dest['balance']:.4f} available")
                return True
        if base_ready:
            self.funding_status[key] = "READY"
            self.log(f"WARN: {context} Additional agent reserve not confirmed within 10 seconds; continuing because shard 2 "
                     "met the base requirement before this optional transfer.")
            return True
        self.funding_status[key] = "FAILED"
        self.log(f"ERROR: {context} Shard 2 top-up not confirmed within 10 seconds")
        return False

    # ---------- behavior gate ----------
    def attach_behavior(self, pair: Optional[Pair], behavior: Optional[dict]) -> None:
        if pair is None or behavior is None:
            return
        pair.behavior_state = behavior["state"]
        pair.behavior_score = behavior["score"]
        pair.btc_move_bps = behavior["btc_move_bps"]
        pair.eth_move_bps = behavior["eth_move_bps"]

    def behavior_entry_allowed(self, pair: Optional[Pair]) -> bool:
        state, score = self.beh_state, self.beh_score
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

    def reset_behavior_state(self, session_key: str = "") -> None:
        self.beh_session_key = session_key
        self.beh_btc_open = None
        self.beh_eth_open = None
        self.beh_last_update = 0.0
        self.beh_prev_btc_move = None
        self.beh_prev_eth_move = None
        self.beh_ema = None
        self.beh_state = "WAITING"
        self.beh_score = None
        self.beh_history = []
        for a in ("BTC", "ETH"):
            self.price_cache.pop(a, None)
            self.price_refresh_tick.pop(a, None)

    def behavior_snapshot(self) -> dict:
        return {"state": self.beh_state or "WAITING", "score": self.beh_score,
                "btc_move_bps": self.beh_prev_btc_move, "eth_move_bps": self.beh_prev_eth_move}

    @staticmethod
    def behavior_sign(v: Optional[float]) -> int:
        if v is None or abs(v) <= BEHAVIOR_SIGN_EPS_BPS:
            return 0
        return 1 if v > 0 else -1

    @staticmethod
    def price_obj_current(obj: Optional[dict]) -> Optional[float]:
        if not obj:
            return None
        for f in ("price", "underlyingCurrent", "underlying_current", "current", "close"):
            v = to_float(obj.get(f))
            if v is not None and v > 0:
                return v
        return None

    @staticmethod
    def price_obj_open(obj: Optional[dict]) -> Optional[float]:
        if not obj:
            return None
        for f in ("open15m", "underlyingOpen", "underlying_open", "open"):
            v = to_float(obj.get(f))
            if v is not None and v > 0:
                return v
        return None

    def cached_price_obj(self, asset: str) -> Optional[dict]:
        now = tick_ms()
        if asset in self.price_cache and asset in self.price_refresh_tick:
            if now - self.price_refresh_tick[asset] < PRICE_REFRESH_MS:
                return self.price_cache[asset]
        obj = fetch_underlying_price(asset)
        self.price_refresh_tick[asset] = now
        if obj and obj.get("price", 0) > 0:
            self.price_cache[asset] = obj
            return obj
        return self.price_cache.get(asset)

    def behavior_lookback_point(self, now: float) -> Optional[dict]:
        target = now - BEHAVIOR_LOOKBACK_MS
        result = None
        for p in self.beh_history:
            if p["tick"] <= target:
                result = p
            else:
                break
        return result

    def update_behavior_state(self, btc: Snap, eth: Snap) -> dict:
        session_key = self.build_session_key(btc, eth)
        now = tick_ms()
        if self.beh_session_key == "" or self.beh_session_key != session_key:
            self.reset_behavior_state(session_key)

        if self.beh_last_update != 0 and (now - self.beh_last_update) < 250:
            return self.behavior_snapshot()

        btc_obj = self.cached_price_obj("BTC")
        eth_obj = self.cached_price_obj("ETH")
        btc_price = self.price_obj_current(btc_obj)
        eth_price = self.price_obj_current(eth_obj)

        if btc_price is None or eth_price is None:
            self.beh_state, self.beh_score = "WAITING", None
            return self.behavior_snapshot()

        if self.beh_btc_open is None:
            o = self.price_obj_open(btc_obj)
            self.beh_btc_open = o if o else btc_price
        if self.beh_eth_open is None:
            o = self.price_obj_open(eth_obj)
            self.beh_eth_open = o if o else eth_price

        btc_move = math.log(btc_price / self.beh_btc_open) * 10000.0
        eth_move = math.log(eth_price / self.beh_eth_open) * 10000.0
        lb = self.behavior_lookback_point(now)
        if lb:
            btc_vel = btc_move - lb["btc"]
            eth_vel = eth_move - lb["eth"]
        else:
            btc_vel = eth_vel = 0.0

        btc_sign = self.behavior_sign(btc_move)
        eth_sign = self.behavior_sign(eth_move)
        distance = abs(btc_move - eth_move)
        momentum_gap = abs(btc_vel - eth_vel)
        opposite = btc_sign != 0 and eth_sign != 0 and btc_sign != eth_sign
        delayed = btc_sign != eth_sign and not opposite

        if opposite:
            state = "DIVERGENCE"
            raw = -(distance + 14 + momentum_gap * 2)
        elif delayed:
            state = "DELAYED FOLLOW"
            raw = -(distance * 0.85 + 6 + momentum_gap * 1.5)
        else:
            instability = distance * 0.42 + momentum_gap * 1.2
            raw = 10 - instability
            min_move = min(abs(btc_move), abs(eth_move))
            if raw < 0 or (min_move < 1 and momentum_gap > 0.4):
                state = "CROSSOVER INSTABILITY"
                alt = -max(instability - 8, 1)
                if alt < raw:
                    raw = alt
            else:
                state = "SYNC"

        if self.beh_ema is None:
            self.beh_ema = raw
        else:
            self.beh_ema = self.beh_ema + BEHAVIOR_EMA_ALPHA * (raw - self.beh_ema)

        self.beh_state = state
        self.beh_score = self.beh_ema
        self.beh_prev_btc_move = btc_move
        self.beh_prev_eth_move = eth_move
        self.beh_last_update = now

        self.beh_history.append({"tick": now, "btc": btc_move, "eth": eth_move})
        cutoff = now - BEHAVIOR_LOOKBACK_MS * 3
        while self.beh_history and self.beh_history[0]["tick"] < cutoff:
            self.beh_history.pop(0)
        return self.behavior_snapshot()

    # ---------- Kalshi public market data ----------
    def clear_market_cache(self, asset: str) -> None:
        self.snapshot_cache.pop(asset, None)
        self.market_refresh_tick.pop(asset, None)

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


if __name__ == "__main__":
    try:
        PairLiveBot().run()
    except KeyboardInterrupt:
        print("\nStopped.")