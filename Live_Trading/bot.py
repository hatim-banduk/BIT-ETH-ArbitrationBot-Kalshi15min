"""PairLiveBot: the session state machine, plus the console logger it uses.

Component map
    KalshiClient    signed REST: positions, orders, cancels         (kalshi.py)
    ShardFunding    shard 0 -> shard 2 cash transfers               (kalshi.py)
    MarketData      Kalshi market snapshots + best asks             (market.py)
    PriceFeed       Coinbase spot cache                             (market.py)
    BehaviorTracker "are BTC/ETH in SYNC" entry gate                (market.py)
    PairPositions   "what do we actually hold" checks               (pairs.py)
    ShotTracker     shots submitted/filled + cooldown               (pairs.py)
    pairs.py        pure pair construction / pricing functions

Phases (self.pair_phase)
    WAIT_WINDOW -> MONITORING -> BUY_PENDING -> IN_PAIR
    terminal until next session: BUY_FAILED, EXITED, HAS_POSITION, FUNDING_FAILED
"""
from __future__ import annotations

import math
import random
import time
import traceback
from datetime import datetime
from typing import Dict, List, Optional

from .config import (COOLDOWN_SEC, HTTP_LAST_ERROR, current_quarter_index, ENABLE_LIVE_ORDERS, ENTRY_ORDER_PRICE,
                     fmt, fmt_behavior_score, fmt_pair_sum, KALSHI_CRYPTO_EXCHANGE_INDEX, Leg,
                     NO_ENTRY_MINUTES, ORDER_SIZE, Pair, PAIR_EXIT, PAIR_EXIT_ORDER_PRICE,
                     PARTIAL_ENTRY_RETRY_DELAY_MS, PARTIAL_ENTRY_RETRY_MAX, POLL_INTERVAL_MS,
                     REST_DELAY_MS, SHOTS, Snap, STREAM_PRINT_INTERVAL_S, tick_ms, TIME_DELAY,
                     truncate_log_text)
from .datacol import DataCollector
from .kalshi import KalshiClient, KalshiSigner, ShardFunding
from .market import (BehaviorTracker, build_session_key, MarketData, pair_market_suffix,
                     pair_minutes_left, PriceFeed, snapshots_aligned)
from .pairs import (build_pair_from_name, build_pair_sums, choose_pair_name, fmt_entry_range,
                    pair_session_ended, pair_sum_by_name, pair_sum_in_entry_range, PairPositions,
                    ShotTracker)


# ======================================================================
#  logger
# ======================================================================
class BotLogger:
    def __init__(self) -> None:
        self._once_keys: set = set()
        self._stream: Dict[str, str] = {}
        self._last_stream_print = 0.0

    def log(self, msg: str) -> None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

    def log_once(self, asset: str, reason: str, msg: str) -> None:
        key = f"{asset}|{reason}"
        if key in self._once_keys:
            return
        self._once_keys.add(key)
        self.log(msg)

    def log_once_reset(self, asset: str) -> None:
        prefix = f"{asset}|"
        self._once_keys = {k for k in self._once_keys if not k.startswith(prefix)}

    def log_stream(self, label: str, value: str) -> None:
        self._stream[label] = value

    def maybe_print_stream(self) -> None:
        now = time.monotonic()
        if self._stream and now - self._last_stream_print >= STREAM_PRINT_INTERVAL_S:
            self._last_stream_print = now
            self.log("STREAM | " + " | ".join(f"{k}: {v}" for k, v in self._stream.items()))


# ======================================================================
#  bot
# ======================================================================
# Phases in which the bot just waits for the next 15m session.
TERMINAL_PHASE_MESSAGES = {
    "BUY_FAILED": "PAIR Buy failed earlier, waiting for next session",
    "EXITED": "PAIR Locked pair exited, waiting for next session",
    "HAS_POSITION": "PAIR Existing BTC or ETH position, waiting for next session",
    "FUNDING_FAILED": "PAIR Shard funding failed, waiting for next session",
}
HAS_POSITION_MSG = "PAIR Existing BTC or ETH position found, waiting for next session"
PAIR_ASSETS = ("BTC", "ETH")


class PairLiveBot:
    def __init__(self) -> None:
        self.logger = BotLogger()
        # shorthand: these are used on nearly every line of the state machine
        self.log = self.logger.log
        self.log_once = self.logger.log_once
        self.log_once_reset = self.logger.log_once_reset
        self.log_stream = self.logger.log_stream

        self.client = KalshiClient(KalshiSigner(), self.log)
        self.funding = ShardFunding(self.client, self.log)
        self.prices = PriceFeed()
        self.market = MarketData()
        self.behavior = BehaviorTracker(self.prices, self.log, self.log_once)
        self.pair_pos = PairPositions(self.client)
        self.shots = ShotTracker(self.log_stream)

        self.positions: Dict[str, dict] = {}
        self.pair_phase = "WAIT_WINDOW"
        self.pair_session_key = ""
        self.active_pair: Optional[Pair] = None
        self.pending_pair: Optional[Pair] = None
        self.pending_entry_order_ids: List[str] = []
        self.datacol = DataCollector(self)
        self.client.order_listener = self.datacol.order_submitted

    # =========================
    #  Main loop
    # =========================
    def run(self) -> None:
        self.log(
            f"Application Started | Live orders: {ENABLE_LIVE_ORDERS} | EntryRange: {fmt_entry_range()} | BehaviorGate: SYNC "
            f"| Exit < {fmt_pair_sum(PAIR_EXIT)} | Window: last {TIME_DELAY}m | Shots: {SHOTS} x {ORDER_SIZE} "
            f"| Cooldown: {COOLDOWN_SEC}s | No entry: last {NO_ENTRY_MINUTES}m | Assets: BTC/ETH"
        )
        self.client.startup_credential_check()
        self.datacol.start()

        while True:
            try:
                self.tick()
            except KeyboardInterrupt:
                raise
            except SystemExit:
                raise
            except Exception:
                self.log("ERROR in tick:\n" + traceback.format_exc())
            self.logger.maybe_print_stream()
            time.sleep((POLL_INTERVAL_MS + random.uniform(0, 250)) / 1000.0)

    def tick(self) -> None:
        btc = self.market.get_market_snapshot("BTC")
        eth = self.market.get_market_snapshot("ETH")
        self.log_stream("phase", self.pair_phase)

        if btc is None or eth is None:
            if self.active_pair and pair_session_ended(self.active_pair, btc, eth):
                self.mark_pair_held_to_resolution()
            missing = "/".join(a for a, s in (("BTC", btc), ("ETH", eth)) if s is None)
            errors = "; ".join(f"{h}: {e}" for h, e in HTTP_LAST_ERROR.items()) or "no HTTP error (no open market / empty book?)"
            self.log_stream("data", f"MISSING {missing} | {errors}")
            self.log_once("PAIR", f"NO_DATA_{current_quarter_index()}_{errors}",
                          f"PAIR Waiting for BTC/ETH market data | missing {missing} | {errors}")
            return
        self.log_stream("data", f"ok {btc.market_ticker[-9:]} {pair_minutes_left(btc, eth):.1f}m left")

        if not snapshots_aligned(btc, eth):
            self.log_once("PAIR", f"MISALIGNED_{pair_market_suffix(btc.market_ticker)}_{pair_market_suffix(eth.market_ticker)}",
                          f"PAIR Waiting for aligned BTC/ETH market | BTC {btc.market_ticker} | ETH {eth.market_ticker}")
            return

        session_key = build_session_key(btc, eth)

        if self.active_pair and pair_session_ended(self.active_pair, btc, eth):
            self.mark_pair_held_to_resolution()
            return

        if self.pair_session_key != session_key:
            if self._handle_session_change(session_key, btc, eth):
                return

        if self.pending_pair:
            self._handle_pending_entry(btc, eth)
            return

        if self.active_pair:
            self._handle_locked_pair(btc, eth)
            return

        if self._waiting_in_terminal_phase():
            return

        self._look_for_entry(btc, eth)

    # =========================
    #  tick() steps
    # =========================
    def _handle_session_change(self, session_key: str, btc: Snap, eth: Snap) -> bool:
        """The market key changed. Returns True if tick() should stop here."""
        pending = self.pending_pair
        if pending and not pair_session_ended(pending, btc, eth):
            self.pair_session_key = session_key
            self.log_once_reset("PAIR")
            self.log(f"PAIR Session key refreshed while entry pending | BTC {btc.market_ticker} | ETH {eth.market_ticker}")
        elif pending and self.pair_pos.any_open(pending):
            name = pending.name
            self._cancel_pending_entry()
            self.log(f"{name} pending entry crossed session boundary with open leg(s); canceled remaining buy order(s)")
            self.pair_session_key = session_key
            self._mark_has_position()
        else:
            self.clear_pending_pair_entry()
            self.start_new_session(session_key, btc, eth)

        return not self.pending_pair or pair_session_ended(self.pending_pair, btc, eth)

    def _handle_pending_entry(self, btc: Snap, eth: Snap) -> None:
        self.log_pair_stream(btc, eth)

        if self.active_pair and self.try_exit_locked_pair_if_needed(btc, eth):
            return

        if not self.pair_pos.all_open(self.pending_pair):
            self.try_retry_pending_pair_missing_legs(self.pending_pair)

        if self.pending_pair and self.pair_pos.all_open(self.pending_pair):
            self.active_pair = self.pending_pair
            self.clear_pending_pair_entry()
            self._mark_shot_filled(self.active_pair)
            self.set_pair_position_state(self.active_pair)
            self.pair_phase = "IN_PAIR"
            self.log(f"{self.active_pair.name} shot {self.shots.filled}/{SHOTS} pending entry filled and locked | monitoring next shots")
            self.try_exit_locked_pair_if_needed(btc, eth)
        elif self.pending_pair:
            pp = self.pending_pair
            self.pair_phase = "IN_PAIR" if self.active_pair else "BUY_PENDING"
            if self.active_pair:
                self.log_once("PAIR", f"BUY_PENDING_ADD_{pp.shot_number}", f"{pp.name} shot {pp.shot_number}/{SHOTS} waiting for target quantity")
            elif self.pair_pos.any_target_progress(pp):
                self.log_once("PAIR", f"BUY_PENDING_PARTIAL_{pp.shot_number}", f"{pp.name} partial entry fill open, retrying remaining leg(s); no unwind")
            else:
                self.log_once("PAIR", f"BUY_PENDING_{pp.shot_number}", f"{pp.name} entry buy order(s) open, waiting for fill")

    def _handle_locked_pair(self, btc: Snap, eth: Snap) -> None:
        self.pair_phase = "IN_PAIR"
        self.log_pair_stream(btc, eth)
        if self.try_exit_locked_pair_if_needed(btc, eth):
            return
        self.try_next_pair_shot(btc, eth, True)

    def _waiting_in_terminal_phase(self) -> bool:
        msg = TERMINAL_PHASE_MESSAGES.get(self.pair_phase)
        if msg is None:
            return False
        self.log_once("PAIR", self.pair_phase, msg)
        return True

    def _look_for_entry(self, btc: Snap, eth: Snap) -> None:
        mins_left = pair_minutes_left(btc, eth)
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
                     f"| Exit < {fmt_pair_sum(PAIR_EXIT)} | Shots {self.shots.submitted}/{SHOTS}")

        self.log_pair_stream(btc, eth)
        candidate = self.select_pair_entry(btc, eth)
        if candidate is None:
            return
        if not self.pair_entry_signal_met(candidate):
            return

        if not self.client.can_place_order_now():
            self.log_once("PAIR", "NO_CREDS", "PAIR Missing credentials, cannot place orders")
            return

        if self._either_has_position(btc, eth):
            self._mark_has_position()
            return

        if not self.try_submit_pair_shot(candidate, False):
            self.pair_phase = "BUY_FAILED"
            self.log(f"{candidate.name} pair order not filled after 4 attempts, skipping session")

    def start_new_session(self, session_key: str, btc: Snap, eth: Snap) -> None:
        self.pair_session_key = session_key
        self.pair_phase = "WAIT_WINDOW"
        self.shots.reset()
        self.log_once_reset("PAIR")
        self.log(f"PAIR New session | BTC {btc.market_ticker} | ETH {eth.market_ticker} | shard {KALSHI_CRYPTO_EXCHANGE_INDEX}")
        if not self.funding.ensure_crypto_shard_funding("PAIR"):
            self.pair_phase = "FUNDING_FAILED"
            self.log("PAIR Shard funding unavailable; skipping this session")
        elif self._either_has_position(btc, eth):
            self._mark_has_position()

    # =========================
    #  Small shared helpers (each replaces a block that used to be copy-pasted)
    # =========================
    def _either_has_position(self, btc: Snap, eth: Snap) -> bool:
        return (self.client.has_existing_position(btc.market_ticker)
                or self.client.has_existing_position(eth.market_ticker))

    def _mark_has_position(self) -> None:
        self.pair_phase = "HAS_POSITION"
        self.log(HAS_POSITION_MSG)

    def _cancel_pending_entry(self) -> None:
        self.client.cancel_orders(self.pending_entry_order_ids)
        self.clear_pending_pair_entry()

    def _end_pair(self, phase: str) -> None:
        """Forget the locked pair and reset per-session state; used after an exit or at resolution."""
        self.clear_pair_position_state()
        self.shots.reset()
        for asset in PAIR_ASSETS:
            self.market.clear_market_cache(asset)
        self.pair_phase = phase

    def _mark_shot_filled(self, pair: Pair) -> None:
        self.shots.mark_filled(pair, self.pair_pos.filled_contracts_from_market(pair))
        self.datacol.shot_filled(pair)

    # =========================
    #  Entry selection
    # =========================
    def select_pair_entry(self, btc: Snap, eth: Snap) -> Optional[Pair]:
        sums = build_pair_sums(btc, eth)
        behavior = self.behavior.update(btc, eth)
        name = choose_pair_name(sums)
        if name == "":
            return None
        pair = build_pair_from_name(name, btc, eth)
        self.behavior.attach(pair, behavior)
        return pair

    def pair_entry_signal_met(self, pair: Optional[Pair]) -> bool:
        if pair is None:
            return False
        if not pair_sum_in_entry_range(pair.sum):
            return False
        if len(pair.legs) < 2:
            return False
        if not self.behavior.entry_allowed(pair):
            return False
        return True

    def log_pair_stream(self, btc: Snap, eth: Snap) -> None:
        sums = build_pair_sums(btc, eth)
        behavior = self.behavior.update(btc, eth)
        self.log_stream("bup+edown", fmt_pair_sum(sums["up_down"]))
        self.log_stream("bdown+eup", fmt_pair_sum(sums["down_up"]))
        self.log_stream("behavior", behavior["state"])
        self.shots.log_stream()

    # =========================
    #  Shot submission
    # =========================
    def try_next_pair_shot(self, btc: Snap, eth: Snap, allow_add: bool = True) -> bool:
        if not self.active_pair:
            return False
        mins_left = pair_minutes_left(btc, eth)
        if self.shots.submitted >= SHOTS:
            self.log_once("PAIR", "SHOTS_DONE", f"{self.active_pair.name} max shots reached {self.shots.submitted}/{SHOTS}")
            return False
        if mins_left is not None and mins_left <= NO_ENTRY_MINUTES:
            self.log_once("PAIR", "NO_ENTRY_ZONE_ACTIVE", f"{self.active_pair.name} last {NO_ENTRY_MINUTES} minute no-entry zone; holding only")
            return False
        if not self.shots.can_submit_next(mins_left, self.pending_pair is not None):
            return False

        candidate = build_pair_from_name(self.active_pair.name, btc, eth)
        if candidate is None:
            return False
        self.behavior.attach(candidate, self.behavior.update(btc, eth))
        if not self.pair_entry_signal_met(candidate):
            return False
        return self.try_submit_pair_shot(candidate, allow_add)

    def prepare_pair_shot(self, pair: Pair) -> bool:
        pair.shot_number = self.shots.submitted + 1
        pair.order_size = ORDER_SIZE
        for leg in pair.legs:
            before = self.client.get_existing_position_qty(leg.ticker)
            if before is None or before < 0:
                before = 0
            if before == 0:
                tracked = self.shots.tracked_contracts()
                if tracked > 0:
                    before = tracked
            leg.before_qty = before
            leg.target_qty = before + ORDER_SIZE
            leg.count = ORDER_SIZE
        return True

    def try_submit_pair_shot(self, candidate: Optional[Pair], allow_add: bool = False) -> bool:
        if candidate is None:
            return False
        if self.shots.submitted >= SHOTS:
            return False
        if not self.client.can_place_order_now():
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
        self.datacol.shot_sent(candidate)

        buy_confirmed = False
        for attempt in range(1, 5):
            if attempt > 1 and self.pair_pos.all_open(candidate):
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
            self.shots.mark_submitted(candidate)
            self._mark_shot_filled(candidate)
            self.active_pair = candidate
            self.set_pair_position_state(candidate)
            self.pair_phase = "IN_PAIR"
            self.log(f"{candidate.name} shot {self.shots.submitted}/{SHOTS} locked | monitoring next shots")
            return True

        if self.pending_pair:
            self.shots.mark_submitted(self.pending_pair)
            self.pair_phase = "IN_PAIR" if self.active_pair else "BUY_PENDING"
            self.log_once("PAIR", f"BUY_PENDING_{self.pending_pair.shot_number}",
                          f"{self.pending_pair.name} shot {self.pending_pair.shot_number}/{SHOTS} entry submitted, waiting for fill")
            return True
        return False

    def buy_pair_position(self, pair: Pair, allow_add: bool = False) -> bool:
        if not ENABLE_LIVE_ORDERS:
            return True
        submit = self.client.submit_orders("BUY", pair.legs, ENTRY_ORDER_PRICE, not allow_add)
        if not submit["ok"]:
            pending_detected = bool(submit["order_ids"]) or (not allow_add and self.pair_pos.any_open(pair))
            if pending_detected:
                self.set_pending_pair_entry(pair, submit["order_ids"])
                self.log(f"{pair.name} entry submit incomplete; leaving buy order(s) open, waiting for fill")
            return False

        time.sleep(REST_DELAY_MS / 1000.0)
        if self.pair_pos.all_open(pair):
            return True

        self.set_pending_pair_entry(pair, submit["order_ids"])
        if allow_add:
            self.log(f"{pair.name} shot {pair.shot_number} submitted but target quantity not filled yet; leaving buy order(s) open")
        elif self.pair_pos.any_open(pair):
            self.log(f"{pair.name} partial entry fill detected; leaving open leg(s) and buy order(s), no unwind")
        else:
            self.log(f"{pair.name} entry buy order(s) submitted but not filled yet; leaving open")
        return False

    # =========================
    #  Partial-fill retry
    # =========================
    def try_retry_pending_pair_missing_legs(self, pair: Pair) -> bool:
        if pair.partial_retry_exhausted:
            return False
        if pair.partial_retry_next_tick is not None and tick_ms() < pair.partial_retry_next_tick:
            return False

        missing = self.pair_pos.missing_entry_legs(pair)
        if missing["unknown"]:
            pair.partial_retry_next_tick = tick_ms() + PARTIAL_ENTRY_RETRY_DELAY_MS
            self.log_once("PAIR", f"PARTIAL_POSITION_UNKNOWN_{pair.shot_number}",
                          f"{pair.name} partial entry position check unavailable; retry deferred")
            return False
        if not missing["any_progress"] or not missing["legs"]:
            return not missing["legs"]

        missing_text = self.pair_pos.missing_entry_text(missing)
        if pair.partial_retry_count >= PARTIAL_ENTRY_RETRY_MAX:
            pair.partial_retry_exhausted = True
            pair.partial_unfilled_text = missing_text
            self.shots.partial_entry_failures.append(f"shot {pair.shot_number} | {missing_text}")
            self.log(f"{pair.name} PARTIAL ENTRY UNFILLED after retries | {missing_text} | existing leg(s) remain open; no unwind")
            return False

        pair.partial_retry_count += 1
        pair.partial_retry_next_tick = tick_ms() + PARTIAL_ENTRY_RETRY_DELAY_MS * pair.partial_retry_count
        tag = f"{pair.name} partial entry retry {pair.partial_retry_count}/{PARTIAL_ENTRY_RETRY_MAX}"
        self.log(f"{tag} | missing {missing_text}")

        if self.pending_entry_order_ids:
            cancel_ok = self.client.cancel_orders(self.pending_entry_order_ids)
            self.pending_entry_order_ids = []
            if not cancel_ok:
                self.log(f"{pair.name} partial entry retry deferred because a prior order could not be canceled")
                return False
            time.sleep(0.35)

        if self.pair_pos.all_open(pair):
            return True

        missing = self.pair_pos.missing_entry_legs(pair)
        if missing["unknown"] or not missing["legs"]:
            return not missing["legs"]

        submit = self.client.submit_orders("BUY", missing["legs"], ENTRY_ORDER_PRICE, False)
        self.pending_entry_order_ids = submit["order_ids"]
        if not submit["ok"]:
            self.log(f"{tag} submit failed | HTTP {submit['status']} | {truncate_log_text(submit['body'])}")
            return False

        time.sleep(REST_DELAY_MS / 1000.0)
        if self.pair_pos.all_open(pair):
            self.log(f"{tag} filled missing leg(s)")
            return True
        remaining = self.pair_pos.missing_entry_legs(pair)
        self.log(f"{tag} still unfilled | {self.pair_pos.missing_entry_text(remaining)}")
        return False

    # =========================
    #  Pair state
    # =========================
    def set_pair_position_state(self, pair: Pair) -> None:
        for leg in pair.legs:
            self.positions[leg.asset] = {
                "side": leg.side, "entry": leg.price, "ticker": leg.ticker,
                "quarter_index": pair.quarter_index, "pair_name": pair.name,
                "qty": self.client.get_existing_position_qty(leg.ticker),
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

    # =========================
    #  Exit
    # =========================
    def mark_pair_held_to_resolution(self) -> None:
        if not self.active_pair:
            return
        self.log(f"{self.active_pair.name} held to resolution")
        self.datacol.held_to_resolution(self.active_pair)
        self._end_pair("WAIT_WINDOW")

    def try_exit_locked_pair_if_needed(self, btc: Snap, eth: Snap) -> bool:
        ap = self.active_pair
        if not ap:
            return False
        locked_sum = pair_sum_by_name(ap.name, btc, eth)
        if locked_sum is None or locked_sum >= PAIR_EXIT:
            return False

        self.log(f"{ap.name} exit triggered @ locked sum {fmt_pair_sum(locked_sum)} < {fmt_pair_sum(PAIR_EXIT)} "
                 f"| selling all open pair legs with reduce-only IOC floor {fmt(PAIR_EXIT_ORDER_PRICE)}")

        if self.pending_pair:
            self._cancel_pending_entry()
            self.log(f"{ap.name} canceled pending add-on buy order(s) before exit")

        if self.exit_pair_position(ap):
            self.log(f"{ap.name} exit confirmed")
            self.datacol.sold(ap)
            self._end_pair("EXITED")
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
            submit = self.client.submit_orders("SELL", exit_legs, PAIR_EXIT_ORDER_PRICE, False)
            if not submit["ok"]:
                self.log(f"{pair.name} exit sell submit incomplete | status {submit['status'] or 'no response'} | {submit['body']}")
            time.sleep(0.15)
            if not self.pair_pos.any_open(pair):
                return True
            if attempt < 4:
                self.log(f"{pair.name} exit sell retry {attempt}/3")
                time.sleep(1.0)
        return False

    def build_pair_exit_legs(self, pair: Pair) -> List[Leg]:
        legs: List[Leg] = []
        for leg in pair.legs:
            qty = self.client.get_existing_position_qty(leg.ticker)
            if qty is None or qty <= 0:
                if not self.client.has_existing_position(leg.ticker):
                    continue
                qty = self.shots.tracked_contracts()
            qty = math.floor(qty)
            if qty < 1:
                continue
            legs.append(Leg(leg.asset, leg.ticker, leg.side, 0.0, count=qty))
            self.log(f"{pair.name} exit leg {leg.asset} {leg.side} {leg.ticker} qty {qty}")
        return legs
