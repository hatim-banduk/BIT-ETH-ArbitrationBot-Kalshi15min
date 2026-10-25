"""Pair logic: construction/pricing (pure), position checks, and shot tracking.
"""
from __future__ import annotations

import math
from typing import Callable, Dict, List, Optional

from .config import (COOLDOWN_SEC, current_quarter_index, ENTRY_RANGE, fmt_pair_sum, Leg,
                     NO_ENTRY_MINUTES, ORDER_SIZE, Pair, SHOTS, Snap, tick_ms, TIME_DELAY)
from .kalshi import KalshiClient


# ======================================================================
#  pair construction + pricing
# ======================================================================
# pair name -> (BTC side, ETH side). Each pair holds opposite directions on the two coins.
PAIR_SIDES = {
    "BTC_UP_ETH_DOWN": ("UP", "DOWN"),
    "BTC_DOWN_ETH_UP": ("DOWN", "UP"),
}


# ----- entry range -----
def entry_range_min() -> float:
    return min(ENTRY_RANGE)


def entry_range_max() -> float:
    return max(ENTRY_RANGE)


def fmt_entry_range() -> str:
    return f"{fmt_pair_sum(entry_range_min())}-{fmt_pair_sum(entry_range_max())}"


def pair_sum_in_entry_range(s: Optional[float]) -> bool:
    return s is not None and entry_range_min() <= s <= entry_range_max()


# ----- pricing -----
def _ask(snap: Snap, side: str) -> Optional[float]:
    return snap.up if side == "UP" else snap.down


def pair_sum_by_name(name: str, btc: Optional[Snap], eth: Optional[Snap]) -> Optional[float]:
    """Sum of the two asks that make up pair `name`, or None if unknown / any price missing."""
    sides = PAIR_SIDES.get(name)
    if not (btc and eth) or sides is None:
        return None
    btc_ask, eth_ask = _ask(btc, sides[0]), _ask(eth, sides[1])
    if btc_ask is None or eth_ask is None:
        return None
    return btc_ask + eth_ask


def build_pair_sums(btc: Optional[Snap], eth: Optional[Snap]) -> Dict[str, Optional[float]]:
    return {"up_down": pair_sum_by_name("BTC_UP_ETH_DOWN", btc, eth),
            "down_up": pair_sum_by_name("BTC_DOWN_ETH_UP", btc, eth)}


def choose_pair_name(sums: dict) -> str:
    """Pick whichever pair is inside the entry range; if both are, the one with the lower sum."""
    selected = ""
    if pair_sum_in_entry_range(sums["up_down"]):
        selected = "BTC_UP_ETH_DOWN"
    if pair_sum_in_entry_range(sums["down_up"]):
        if selected == "" or sums["down_up"] < sums["up_down"]:
            selected = "BTC_DOWN_ETH_UP"
    return selected


def build_pair_from_name(name: str, btc: Optional[Snap], eth: Optional[Snap]) -> Optional[Pair]:
    if btc is None or eth is None:
        return None
    total = pair_sum_by_name(name, btc, eth)
    if total is None:
        return None
    btc_side, eth_side = PAIR_SIDES[name]
    pair = Pair(name=name, quarter_index=current_quarter_index(),
                btc_ticker=btc.market_ticker, eth_ticker=eth.market_ticker)
    pair.sum = total
    pair.legs.append(Leg("BTC", btc.market_ticker, btc_side, _ask(btc, btc_side)))
    pair.legs.append(Leg("ETH", eth.market_ticker, eth_side, _ask(eth, eth_side)))
    return pair


def pair_session_ended(pair: Pair, btc: Optional[Snap] = None, eth: Optional[Snap] = None) -> bool:
    if current_quarter_index() != pair.quarter_index:
        return True
    if btc and btc.market_ticker and pair.btc_ticker and btc.market_ticker != pair.btc_ticker:
        return True
    if eth and eth.market_ticker and pair.eth_ticker and eth.market_ticker != pair.eth_ticker:
        return True
    return False


# ======================================================================
#  position checks
# ======================================================================
EPS = 0.0001


class PairPositions:
    def __init__(self, client: KalshiClient) -> None:
        self.client = client

    def all_open(self, pair: Pair) -> bool:
        """Every leg has reached its target quantity (or, for legs without a target, has any position)."""
        for leg in pair.legs:
            if leg.target_qty is not None:
                qty = self.client.get_existing_position_qty(leg.ticker)
                if qty is None:
                    if not self.client.has_existing_position(leg.ticker):
                        return False
                    if leg.before_qty > 0:
                        return False
                    continue
                if qty + EPS < leg.target_qty:
                    return False
            elif not self.client.has_existing_position(leg.ticker):
                return False
        return True

    def any_open(self, pair: Pair) -> bool:
        return any(self.client.has_existing_position(leg.ticker) for leg in pair.legs)

    def any_target_progress(self, pair: Pair) -> bool:
        for leg in pair.legs:
            qty = self.client.get_existing_position_qty(leg.ticker)
            if qty is None:
                continue
            if qty + EPS > leg.before_qty:
                return True
        return False

    def filled_contracts_from_market(self, pair: Pair) -> Optional[float]:
        """Smallest position across the legs (the number of complete pairs held), None if unknown."""
        min_qty: Optional[float] = None
        for leg in pair.legs:
            qty = self.client.get_existing_position_qty(leg.ticker)
            if qty is None:
                return None
            if min_qty is None or qty < min_qty:
                min_qty = qty
        return min_qty

    def missing_entry_legs(self, pair: Pair) -> dict:
        state = {"legs": [], "unknown": False, "any_progress": False}
        for leg in pair.legs:
            qty = self.client.get_existing_position_qty(leg.ticker)
            if qty is None:
                state["unknown"] = True
                continue
            before = leg.before_qty or 0
            target = leg.target_qty if leg.target_qty is not None else before + 1
            if qty + EPS > before:
                state["any_progress"] = True
            if qty + EPS >= target:
                continue
            missing = max(math.ceil(target - qty), 1)
            state["legs"].append(Leg(leg.asset, leg.ticker, leg.side, leg.price,
                                     count=missing, current_qty=qty, target_qty=target))
        return state

    @staticmethod
    def missing_entry_text(missing_state: dict) -> str:
        if not missing_state["legs"]:
            return "none"
        return ", ".join(f"{l.asset} {l.side} {fmt_pair_sum(l.current_qty)}/{fmt_pair_sum(l.target_qty)}"
                         for l in missing_state["legs"])


# ======================================================================
#  shot tracking
# ======================================================================
def entry_window_open(mins_left: Optional[float]) -> bool:
    return mins_left is not None and NO_ENTRY_MINUTES < mins_left <= TIME_DELAY


class ShotTracker:
    def __init__(self, log_stream: Callable[[str, str], None]) -> None:
        self._emit = log_stream
        self.submitted = 0
        self.filled = 0
        self.filled_contracts = 0.0
        self.last_shot_tick: Optional[float] = None
        self.partial_entry_failures: List[str] = []

    def reset(self) -> None:
        self.submitted = 0
        self.filled = 0
        self.filled_contracts = 0.0
        self.last_shot_tick = None
        self.partial_entry_failures = []
        self.log_stream()

    def cooldown_remaining_ms(self) -> float:
        if self.last_shot_tick is None:
            return 0.0
        return max(COOLDOWN_SEC * 1000 - (tick_ms() - self.last_shot_tick), 0.0)

    def log_stream(self) -> None:
        self._emit("shots", f"{self.filled}/{self.submitted}/{SHOTS}")
        r = self.cooldown_remaining_ms()
        self._emit("cooldown", f"{math.ceil(r / 1000)}s" if r > 0 else "ready")

    def can_submit_next(self, mins_left: Optional[float], has_pending_entry: bool) -> bool:
        if self.submitted >= SHOTS:
            return False
        if has_pending_entry:
            return False
        if not entry_window_open(mins_left):
            return False
        if self.cooldown_remaining_ms() > 0:
            return False
        return True

    def mark_submitted(self, pair: Pair) -> None:
        if pair.shot_number > self.submitted:
            self.submitted = pair.shot_number
        self.last_shot_tick = tick_ms()
        self.log_stream()

    def mark_filled(self, pair: Pair, market_qty: Optional[float]) -> None:
        """`market_qty` is the complete-pair count read from Kalshi (None if the lookup failed)."""
        if pair.shot_number > self.filled:
            self.filled = pair.shot_number
        self.filled_contracts = market_qty if market_qty is not None else self.filled * ORDER_SIZE
        pair.filled_contracts = self.filled_contracts
        self.log_stream()

    def tracked_contracts(self) -> float:
        if self.filled_contracts > 0:
            return self.filled_contracts
        if self.filled > 0:
            return self.filled * ORDER_SIZE
        return 0
