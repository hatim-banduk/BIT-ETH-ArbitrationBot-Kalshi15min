#!/usr/bin/env python3
"""
PAPER TRADING pair strategy (BTC/ETH 15m Kalshi markets) - Python port of the AHK script.

Paper mode only: no orders are ever sent. The live-order / credential / signing
stubs from the original were dropped because they were no-ops with
enableLiveOrders := false.

Things the original script used but did not define (Log, LogStream, HttpGet,
GetKalshiPrice) are implemented here. GetKalshiPrice in particular is replaced
by `fetch_underlying_price()` (Coinbase spot). Swap it for your own source if
you have one; if you can return an "open15m" value, the behavior gate will use it.

Stdlib only. Python 3.8+.
"""
from __future__ import annotations
import json
import math
import random
import time
import traceback
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# =========================
#  Strategy configuration
# =========================
ASSETS = ["BTC", "ETH"]
TIME_DELAY = 15              # activation window in minutes (15 = whole market)
ENTRY_RANGE = (0.80, 0.93)   # enter only when inverse pair sum is within [min, max]
PAIR_EXIT = 0.60             # stop loss on locked pair sum
ORDER_SIZE = 50               # contracts per leg per shot
SHOTS = 10                   # max pair entry shots per 15m market
COOLDOWN_SEC = 40            # seconds between shots
NO_ENTRY_MINUTES = 1         # last N minutes: no new entries
INITIAL_BALANCE = 80.00   # paper starting balance

# =========================
#  Internals
# =========================
BEHAVIOR_LOOKBACK_MS = 10000 # The bot look at 10ms = 10 sec of price history for decisions
BEHAVIOR_SIGN_EPS_BPS = 0.25 #BPS = 1 basis points = 0.01% of price. 0.25 = .0025% of price.
BEHAVIOR_EMA_ALPHA = 0.22 # EMA = Exponential Movinf Average. Here the newest observation is weighted 22% and the previous EMA is weighted 78% to produce a new EMA.
POLL_INTERVAL_MS = 700 #700ms between information polls/updates.
MARKET_REFRESH_MS = 500
PRICE_REFRESH_MS = 1500 
PAPER_LOSS_EXIT_FLOOR = 0.05
STREAM_PRINT_INTERVAL_S = 5.0
KALSHI_API_BASE = "https://api.elections.kalshi.com" #API base, needs endpoint appended
ASSET_SERIES_MAP = {
    "BTC": "KXBTC15M", "ETH": "KXETH15M", "SOL": "KXSOL15M", "XRP": "KXXRP15M",
    "DOGE": "KXDOGE15M", "HYPE": "KXHYPE15M", "BNB": "KXBNB15M",
}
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


def http_get(url: str, timeout: float = 5.0) -> Optional[dict]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "pair-paper-bot/1.0",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def find_key(obj: Any, key: str) -> Any:
    """Depth-first search for `key` anywhere in a JSON structure."""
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


def fetch_underlying_price(asset: str) -> Optional[dict]:
    """Replacement for GetKalshiPrice. Return {"price": float, optional "open15m": float}."""
    pair = COINBASE_PAIRS.get(asset)
    if not pair:
        return None
    data = http_get(f"https://api.coinbase.com/v2/prices/{pair}/spot")
    try:
        price = float(data["data"]["amount"])
    except Exception:
        return None
    return {"price": price} if price > 0 else None


# ----- formatting -----
def fmt_pair_sum(v: Optional[float]) -> str:
    return "n/a" if v is None else str(round(float(v), 4))


def fmt_or_na(v: Optional[float]) -> str:
    return "n/a" if v is None else str(round(float(v), 2))


def fmt_money(v: float) -> str:
    v = float(v)
    return f"-${abs(v):.2f}" if v < 0 else f"${abs(v):.2f}"


def fmt_signed_money(v: float) -> str:
    v = float(v)
    return f"-${abs(v):.2f}" if v < 0 else f"+${abs(v):.2f}"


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


def effective_pair_exit() -> float:
    if PAIR_EXIT <= 0 and PAPER_LOSS_EXIT_FLOOR > 0:
        return PAPER_LOSS_EXIT_FLOOR
    return PAIR_EXIT


def effective_pair_exit_note() -> str:
    if PAIR_EXIT <= 0 and PAPER_LOSS_EXIT_FLOOR > 0:
        return f" (PairExit 0 -> {fmt_pair_sum(PAPER_LOSS_EXIT_FLOOR)} paper loss floor)"
    return ""


def pair_market_suffix(ticker: str) -> str:
    if not ticker:
        return ""
    return ticker.split("-", 1)[1] if "-" in ticker else ticker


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
    last_btc_snap: Optional[Snap] = None
    last_eth_snap: Optional[Snap] = None
    shot_number: int = 0
    order_size: int = ORDER_SIZE
    filled_contracts: float = 0


@dataclass
class TradeLeg:
    asset: str
    ticker: str
    side: str
    entry: float
    qty: float


@dataclass
class Trade:
    market_key: str
    pair_name: str
    btc_ticker: str
    eth_ticker: str
    legs: List[TradeLeg] = field(default_factory=list)
    entry_cost: float = 0.0
    qty: float = 0.0


@dataclass
class CloseResult:
    trades: int = 0
    contracts: float = 0
    entry_cost: float = 0.0
    revenue: float = 0.0
    resolution_value: float = 0.0
    pnl: float = 0.0
    outcome: str = ""


# =========================
#  Bot
# =========================
class PairPaperBot:
    def __init__(self) -> None:
        # paper accounting
        self.paper_cash = float(INITIAL_BALANCE)
        self.paper_open_trades: List[Trade] = []
        self.paper_positions: Dict[str, dict] = {}
        self.paper_participated: Dict[str, bool] = {}
        self.paper_markets_participated = 0
        self.paper_completed: Dict[str, bool] = {}
        self.paper_completed_sessions = 0
        self.paper_resolution_wins = 0
        self.paper_losses = 0
        self.paper_stop_losses = 0
        self.paper_break_evens = 0
        self.paper_last_pnl = 0.0

        # pair state
        self.positions: Dict[str, dict] = {}
        self.pair_phase = "WAIT_WINDOW"
        self.pair_session_key = ""
        self.active_pair: Optional[Pair] = None
        self.pending_pair: Optional[Pair] = None
        self.pending_entry_order_ids: list = []
        self.shots_submitted = 0
        self.shots_filled = 0
        self.filled_contracts = 0.0
        self.last_shot_tick: Optional[float] = None

        # caches
        self.snapshot_cache: Dict[str, Snap] = {}
        self.market_refresh_tick: Dict[str, float] = {}
        self.price_cache: Dict[str, dict] = {}
        self.price_refresh_tick: Dict[str, float] = {}

        # behavior gate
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

        # logging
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

    # ---------- main loop ---------- #
    def run(self) -> None:
        self.log(
            f"Paper mode started | InitialBalance: {fmt_money(INITIAL_BALANCE)} | EntryRange: {fmt_entry_range()} "
            f"| BehaviorGate: SYNC | Exit < {fmt_pair_sum(effective_pair_exit())}{effective_pair_exit_note()} "
            f"| Window: last {TIME_DELAY}m | Shots: {SHOTS} x {ORDER_SIZE} | Cooldown: {COOLDOWN_SEC}s "
            f"| No entry: last {NO_ENTRY_MINUTES}m | Assets: BTC/ETH"
        )
        if not self.paper_can_afford_minimum_entry():
            self.pair_phase = "NO_BALANCE"
            self.log(f"PAIR not enough balance, nothing left to continue | balance {self.paper_balance_text()} "
                     f"| minimum entry cost {fmt_money(self.paper_minimum_entry_cost())}")

        while True:
            try:
                self.tick()
            except KeyboardInterrupt:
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
                    self.log(f"{self.pending_pair.name} pending entry crossed session boundary with open leg(s); "
                             "canceled remaining buy order(s)")
                    self.clear_pending_pair_entry()
                    self.pair_session_key = session_key
                    self.pair_phase = "HAS_POSITION"
                    self.log("PAIR Existing BTC or ETH position found, waiting for next session")
                else:
                    self.clear_pending_pair_entry()
                    self.start_new_session(session_key, btc, eth)
            else:
                self.pair_session_key = session_key
                self.pair_phase = "WAIT_WINDOW"
                self.reset_pair_shot_state()
                self.clear_pending_pair_entry()
                self.start_new_session(session_key, btc, eth, already_set=True)

            if not self.pending_pair or self.pair_session_ended(self.pending_pair, btc, eth):
                self.paper_set_no_balance_if_needed()
                return

        # ----- pending entry -----
        if self.pending_pair:
            stream_pair = self.active_pair or self.pending_pair
            self.log_pair_stream(btc, eth, stream_pair)

            if self.active_pair and self.try_exit_locked_pair_if_needed(btc, eth):
                return

            if self.pair_all_positions_open(self.pending_pair):
                self.active_pair = self.pending_pair
                self.clear_pending_pair_entry()
                self.mark_pair_shot_filled(self.active_pair)
                self.set_pair_position_state(self.active_pair)
                self.pair_phase = "IN_PAIR"
                self.log(f"{self.active_pair.name} shot {self.shots_filled}/{SHOTS} pending entry filled and locked | monitoring next shots")
                self.try_exit_locked_pair_if_needed(btc, eth)
            else:
                pp = self.pending_pair
                self.pair_phase = "IN_PAIR" if self.active_pair else "BUY_PENDING"
                if self.active_pair:
                    self.log_once("PAIR", f"BUY_PENDING_ADD_{pp.shot_number}", f"{pp.name} shot {pp.shot_number}/{SHOTS} waiting for target quantity")
                elif self.pair_any_position_open(pp):
                    self.log_once("PAIR", f"BUY_PENDING_PARTIAL_{pp.shot_number}", f"{pp.name} partial entry fill open, waiting for remaining leg(s); no unwind")
                else:
                    self.log_once("PAIR", f"BUY_PENDING_{pp.shot_number}", f"{pp.name} entry buy order(s) open, waiting for fill")
            return

        # ----- locked pair: watch exit, look for more shots -----
        if self.active_pair:
            self.pair_phase = "IN_PAIR"
            self.log_pair_stream(btc, eth, self.active_pair)
            if self.try_exit_locked_pair_if_needed(btc, eth):
                return
            self.try_next_pair_shot(btc, eth, True)
            return

        # ----- terminal-ish phases -----
        if self.pair_phase == "BUY_FAILED":
            self.log_once("PAIR", "BUY_FAILED", "PAIR Buy failed earlier, waiting for next session")
            return
        if self.pair_phase == "EXITED":
            self.log_once("PAIR", "EXITED", "PAIR Locked pair exited, waiting for next session")
            return
        if self.pair_phase == "HAS_POSITION":
            self.log_once("PAIR", "HAS_POSITION", "PAIR Existing BTC or ETH position, waiting for next session")
            return
        if self.pair_phase == "NO_BALANCE":
            self.log_pair_stream(btc, eth)
            self.log_once("PAIR", "NO_BALANCE_STOP", f"PAIR not enough balance, nothing left to continue | balance {self.paper_balance_text()}")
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
                     f"| Exit < {fmt_pair_sum(effective_pair_exit())}{effective_pair_exit_note()} | Shots {self.shots_submitted}/{SHOTS}")

        self.log_pair_stream(btc, eth)
        candidate = self.select_pair_entry(btc, eth)
        if candidate is None:
            return
        if not self.pair_entry_signal_met(candidate):
            return

        if self.has_existing_position(btc.market_ticker) or self.has_existing_position(eth.market_ticker):
            self.pair_phase = "HAS_POSITION"
            self.log("PAIR Existing BTC or ETH position found, waiting for next session")
            return

        if not self.try_submit_pair_shot(candidate, False):
            self.pair_phase = "BUY_FAILED"
            self.log(f"{candidate.name} pair order not filled after 4 attempts, skipping session")

    def start_new_session(self, session_key: str, btc: Snap, eth: Snap, already_set: bool = False) -> None:
        if not already_set:
            self.pair_session_key = session_key
            self.pair_phase = "WAIT_WINDOW"
            self.reset_pair_shot_state()
        self.log_once_reset("PAIR")
        self.log(f"PAIR New session | BTC {btc.market_ticker} | ETH {eth.market_ticker}")
        if self.has_existing_position(btc.market_ticker) or self.has_existing_position(eth.market_ticker):
            self.pair_phase = "HAS_POSITION"
            self.log("PAIR Existing BTC or ETH position found, waiting for next session")

    # ---------- shot management ----------
    def reset_pair_shot_state(self) -> None:
        self.shots_submitted = 0
        self.shots_filled = 0
        self.filled_contracts = 0.0
        self.last_shot_tick = None

    def shot_cooldown_remaining_ms(self) -> float:
        if self.last_shot_tick is None:
            return 0.0
        remaining = COOLDOWN_SEC * 1000 - (tick_ms() - self.last_shot_tick)
        return max(remaining, 0.0)

    def shot_cooldown_text(self) -> str:
        r = self.shot_cooldown_remaining_ms()
        return "READY" if r <= 0 else f"{math.ceil(r / 1000.0)}s"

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
            if before < 0:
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
        if not self.prepare_pair_shot(candidate):
            return False
        if not self.paper_ensure_can_afford_entry(candidate):
            return True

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

    def mark_pair_shot_filled(self, pair: Pair) -> None:
        if pair.shot_number > self.shots_filled:
            self.shots_filled = pair.shot_number
        market_qty = self.pair_filled_contracts_from_market(pair)
        self.filled_contracts = market_qty if market_qty is not None else self.shots_filled * ORDER_SIZE
        pair.filled_contracts = self.filled_contracts

    def pair_tracked_contracts(self) -> float:
        if self.filled_contracts > 0:
            return self.filled_contracts
        if self.shots_filled > 0:
            return self.shots_filled * ORDER_SIZE
        return 0

    def pair_filled_contracts_from_market(self, pair: Pair) -> Optional[float]:
        qtys = [self.get_existing_position_qty(leg.ticker) for leg in pair.legs]
        return min(qtys) if qtys else None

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
        self.paper_remember_latest_snapshots(pair, btc, eth)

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
        self.update_behavior_state(btc, eth)
        if locked_pair:
            self.paper_remember_latest_snapshots(locked_pair, btc, eth)
        self.log_stream("bUP-eDOWN", fmt_pair_sum(sums["up_down"]))
        self.log_stream("eUP-bDOWN", fmt_pair_sum(sums["down_up"]))
        self.log_stream("P/L", fmt_signed_money(self.paper_live_pnl(btc, eth)))
        self.log_stream("wins", self.paper_wins_text())
        self.log_stream("balance", self.paper_balance_text(btc, eth))
        self.log_stream("cooldown", self.shot_cooldown_text())

    def pair_session_ended(self, pair: Pair, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> bool:
        if current_quarter_index() != pair.quarter_index:
            return True
        if btc and btc.market_ticker and pair.btc_ticker and btc.market_ticker != pair.btc_ticker:
            return True
        if eth and eth.market_ticker and pair.eth_ticker and eth.market_ticker != pair.eth_ticker:
            return True
        return False

    def pair_all_positions_open(self, pair: Pair) -> bool:
        for leg in pair.legs:
            if leg.target_qty is not None:
                if self.get_existing_position_qty(leg.ticker) + 0.0001 < leg.target_qty:
                    return False
            elif not self.has_existing_position(leg.ticker):
                return False
        return True

    def pair_any_position_open(self, pair: Pair) -> bool:
        return any(self.has_existing_position(leg.ticker) for leg in pair.legs)

    def buy_pair_position(self, pair: Pair, allow_add: bool = False) -> bool:
        return self.paper_buy_pair(pair)   # paper mode: fills immediately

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

    def mark_pair_held_to_resolution(self) -> None:
        ap = self.active_pair
        if not ap:
            return
        res = self.paper_close_pair(ap, ap.last_btc_snap, ap.last_eth_snap, "RESOLUTION")
        self.log(f"{ap.name} PAPER held to resolution | {res.outcome} | payout value {fmt_pair_sum(res.resolution_value)} "
                 f"| revenue {fmt_money(res.revenue)} | close P/L {fmt_signed_money(res.pnl)} "
                 f"| total P/L {fmt_signed_money(self.paper_live_pnl())}")
        self.clear_pair_position_state()
        self.reset_pair_shot_state()
        self.clear_market_cache("BTC")
        self.clear_market_cache("ETH")
        self.pair_phase = "WAIT_WINDOW" if self.paper_can_afford_minimum_entry() else "NO_BALANCE"
        if self.pair_phase == "NO_BALANCE":
            self.log_once("PAIR", "NO_BALANCE_STOP", f"PAIR not enough balance, nothing left to continue | balance {self.paper_balance_text()}")

    def try_exit_locked_pair_if_needed(self, btc: Snap, eth: Snap) -> bool:
        ap = self.active_pair
        if not ap:
            return False
        self.paper_remember_latest_snapshots(ap, btc, eth)
        locked_sum = self.pair_current_sum(ap, btc, eth)
        eff_exit = effective_pair_exit()
        if locked_sum is None or locked_sum >= eff_exit:
            return False

        self.log(f"{ap.name} PAPER exit triggered @ locked sum {fmt_pair_sum(locked_sum)} < {fmt_pair_sum(eff_exit)}"
                 f"{effective_pair_exit_note()} | calculating exit at exact current prices")

        if self.pending_pair:
            self.clear_pending_pair_entry()
            self.log(f"{ap.name} canceled pending add-on buy order(s) before exit")

        if self.exit_pair_position(ap, btc, eth):
            self.log(f"{ap.name} PAPER exit confirmed | P/L {fmt_signed_money(self.paper_live_pnl(btc, eth))}")
            self.clear_pair_position_state()
            self.reset_pair_shot_state()
            self.clear_market_cache("BTC")
            self.clear_market_cache("ETH")
            self.pair_phase = "EXITED" if self.paper_can_afford_minimum_entry() else "NO_BALANCE"
            if self.pair_phase == "NO_BALANCE":
                self.log_once("PAIR", "NO_BALANCE_STOP", f"PAIR not enough balance, nothing left to continue | balance {self.paper_balance_text(btc, eth)}")
        else:
            self.log(f"{ap.name} PAPER EXIT FAILED; will retry while locked sum remains below {fmt_pair_sum(eff_exit)}")
        return True

    def exit_pair_position(self, pair: Pair, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> bool:
        res = self.paper_close_pair(pair, btc, eth, "EXIT")
        self.log(f"{pair.name} PAPER exit @ exact current prices | {res.outcome} | revenue {fmt_money(res.revenue)} "
                 f"| close P/L {fmt_signed_money(res.pnl)} | closed {res.contracts} pair contracts")
        return True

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
        pair_name = pair.name if pair else "PAIR"
        pair_sum = fmt_pair_sum(pair.sum) if pair else "n/a"
        self.log_once("PAIR", f"WAIT_BEHAVIOR_{current_quarter_index()}_{state}",
                      f"{pair_name} entry in range {pair_sum} but behavior {state} score {fmt_behavior_score(score)}; waiting for SYNC")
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
                alt = max(instability - 8, 1)
                alt = -alt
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

    # ---------- paper accounting ----------
    @staticmethod
    def paper_market_key(pair: Pair) -> str:
        return f"{pair.btc_ticker}|{pair.eth_ticker}"

    @staticmethod
    def paper_remember_latest_snapshots(pair: Pair, btc: Optional[Snap], eth: Optional[Snap]) -> None:
        if btc:
            pair.last_btc_snap = btc
        if eth:
            pair.last_eth_snap = eth

    def paper_register_market_participation(self, pair: Pair) -> None:
        key = self.paper_market_key(pair)
        if key and key not in self.paper_participated:
            self.paper_participated[key] = True
            self.paper_markets_participated += 1

    def paper_register_completed_session(self, pair: Pair) -> None:
        key = self.paper_market_key(pair)
        if key and key not in self.paper_completed:
            self.paper_completed[key] = True
            self.paper_completed_sessions += 1

    @staticmethod
    def paper_current_leg_price(asset: str, side: str, btc: Optional[Snap], eth: Optional[Snap]) -> Optional[float]:
        snap = btc if asset == "BTC" else eth
        if not snap:
            return None
        return snap.up if side == "UP" else snap.down

    @staticmethod
    def paper_resolution_leg_value(leg: TradeLeg, pair: Pair) -> int:
        snap = pair.last_btc_snap if leg.asset == "BTC" else pair.last_eth_snap
        if not snap or snap.up is None or snap.down is None:
            return 0
        if leg.side == "UP":
            return 1 if snap.up >= snap.down else 0
        return 1 if snap.down > snap.up else 0

    def paper_add_position(self, ticker: str, asset: str, side: str, qty: float) -> None:
        if not ticker or qty <= 0:
            return
        if ticker in self.paper_positions:
            self.paper_positions[ticker]["qty"] += qty
        else:
            self.paper_positions[ticker] = {"asset": asset, "side": side, "qty": float(qty)}

    def paper_position_qty(self, ticker: str) -> float:
        pos = self.paper_positions.get(ticker)
        return float(pos["qty"]) if pos else 0.0

    def paper_clear_positions_for_pair(self, pair: Pair) -> None:
        for leg in pair.legs:
            self.paper_positions.pop(leg.ticker, None)

    def has_existing_position(self, ticker: str) -> bool:
        return bool(ticker) and self.paper_position_qty(ticker) > 0

    def get_existing_position_qty(self, ticker: str) -> float:
        return self.paper_position_qty(ticker) if ticker else 0.0

    def paper_entry_cost_info(self, pair: Pair) -> dict:
        cost, pair_qty = 0.0, None
        for leg in pair.legs:
            cnt = leg.count if leg.count else ORDER_SIZE
            if pair_qty is None or cnt < pair_qty:
                pair_qty = cnt
            cost += leg.price * cnt
        return {"cost": cost, "qty": pair_qty if pair_qty is not None else ORDER_SIZE}

    def paper_buy_pair(self, pair: Pair) -> bool:
        if not self.paper_ensure_can_afford_entry(pair):
            return False
        trade = Trade(market_key=self.paper_market_key(pair), pair_name=pair.name,
                      btc_ticker=pair.btc_ticker, eth_ticker=pair.eth_ticker)
        pair_qty = None
        for leg in pair.legs:
            cnt = leg.count if leg.count else ORDER_SIZE
            if pair_qty is None or cnt < pair_qty:
                pair_qty = cnt
            trade.entry_cost += leg.price * cnt
            trade.legs.append(TradeLeg(leg.asset, leg.ticker, leg.side, leg.price, cnt))
            self.paper_add_position(leg.ticker, leg.asset, leg.side, cnt)
        trade.qty = pair_qty if pair_qty is not None else ORDER_SIZE
        self.paper_cash -= trade.entry_cost
        self.paper_open_trades.append(trade)
        self.paper_register_market_participation(pair)
        self.log(f"{pair.name} PAPER entry filled @ exact sum {fmt_pair_sum(trade.entry_cost / trade.qty)} "
                 f"| cost {fmt_money(trade.entry_cost)} | cash {fmt_money(self.paper_cash)} | balance {self.paper_balance_text()}")
        return True

    def paper_open_value(self, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> float:
        value = 0.0
        for trade in self.paper_open_trades:
            for leg in trade.legs:
                p = self.paper_current_leg_price(leg.asset, leg.side, btc, eth)
                if p is None:
                    p = leg.entry
                value += p * leg.qty
        return value

    def paper_live_pnl(self, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> float:
        self.paper_last_pnl = (self.paper_cash + self.paper_open_value(btc, eth)) - INITIAL_BALANCE
        return self.paper_last_pnl

    def paper_equity(self, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> float:
        return self.paper_cash + self.paper_open_value(btc, eth)

    def paper_balance_text(self, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> str:
        return fmt_money(self.paper_equity(btc, eth))

    def paper_wins_text(self) -> str:
        return f"{self.paper_resolution_wins}/{self.paper_completed_sessions}"

    def paper_minimum_entry_cost(self) -> float:
        return entry_range_min() * ORDER_SIZE

    def paper_can_afford_minimum_entry(self) -> bool:
        return (self.paper_cash + 0.000001) >= self.paper_minimum_entry_cost()

    def paper_ensure_can_afford_entry(self, pair: Pair) -> bool:
        required = self.paper_entry_cost_info(pair)["cost"]
        available = self.paper_cash
        if available + 0.000001 >= required:
            return True
        self.log_once("PAIR", f"NO_BALANCE_ENTRY_{current_quarter_index()}",
                      f"{pair.name} PAPER entry blocked: not enough balance | required {fmt_money(required)} "
                      f"| cash {fmt_money(available)} | balance {self.paper_balance_text()}")
        if not self.active_pair and not self.paper_can_afford_minimum_entry():
            self.pair_phase = "NO_BALANCE"
            self.log_once("PAIR", "NO_BALANCE_STOP", f"PAIR not enough balance, nothing left to continue | balance {self.paper_balance_text()}")
        return False

    def paper_set_no_balance_if_needed(self) -> bool:
        if self.active_pair or self.pending_pair:
            return False
        if self.paper_can_afford_minimum_entry():
            return False
        self.pair_phase = "NO_BALANCE"
        self.log_once("PAIR", "NO_BALANCE_STOP", f"PAIR not enough balance, nothing left to continue | balance {self.paper_balance_text()}")
        return True

    def paper_close_pair(self, pair: Pair, btc: Optional[Snap] = None, eth: Optional[Snap] = None,
                         mode: str = "EXIT") -> CloseResult:
        result = CloseResult()
        self.paper_remember_latest_snapshots(pair, btc, eth)
        key = self.paper_market_key(pair)
        kept: List[Trade] = []

        for trade in self.paper_open_trades:
            if trade.market_key != key:
                kept.append(trade)
                continue
            trade_revenue = 0.0
            trade_res_value = 0
            for leg in trade.legs:
                if mode == "RESOLUTION":
                    lv = self.paper_resolution_leg_value(leg, pair)
                    leg_revenue = lv * leg.qty
                    trade_res_value += lv
                else:
                    p = self.paper_current_leg_price(leg.asset, leg.side, btc, eth)
                    leg_revenue = (p if p is not None else 0.0) * leg.qty
                trade_revenue += leg_revenue

            result.trades += 1
            result.contracts += trade.qty
            result.entry_cost += trade.entry_cost
            result.revenue += trade_revenue
            result.resolution_value = max(result.resolution_value, trade_res_value)
            self.paper_cash += trade_revenue

        self.paper_open_trades = kept
        self.paper_clear_positions_for_pair(pair)
        result.pnl = result.revenue - result.entry_cost

        if result.trades > 0:
            self.paper_register_completed_session(pair)
            if result.pnl > 0:
                self.paper_resolution_wins += 1
                result.outcome = "WIN"
            elif result.pnl < 0:
                self.paper_losses += 1
                if mode == "EXIT":
                    self.paper_stop_losses += 1
                result.outcome = "LOSS"
            else:
                self.paper_break_evens += 1
                result.outcome = "BREAKEVEN"
        return result

    # ---------- Kalshi market data ----------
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
            data = http_get(url)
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

                # skip markets already closed / closing in < 30s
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
        data = http_get(url)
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
        PairPaperBot().run()
    except KeyboardInterrupt:
        print("\nStopped.")





'''
Yes | No


BIT Kalshi 15 min market: 
ETH Kalshi 15 min market:

Kalshi: Price threshold: Yes | No





'''