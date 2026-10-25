"""Passive data collection for the live bot.

Two tables per 15m market, written to <repo>/LiveData once the market is over:
    PRICE  one row per second: spot prices, Kalshi yes/no prices, Kalshi volume, data ages
    BOT    one row per second of bot status (WAITING / SHOOTING / ...) plus event rows:
           SHOT_SENT / SHOT_FILLED / SOLD / HELD_TO_RESOLUTION  (EST: estimated prices)
           FILL_ACTUAL     real fills from Kalshi (price, qty, exchange timestamp)
           RESOLVED        official Kalshi result per leg (payout 1 or 0)
           SESSION_RESULT  realized P&L for the market (fees NOT included)

Files cover exactly one wall-clock 15m market (UTC quarter hour). A file is held back until
late events for that market (last fills, the official result) have landed, then written.

Performance: everything runs in daemon threads. Spot prices come from the collector's own
1s Coinbase poller and volume from its own Kalshi poller, so the bot's tick loop is never
blocked. Quotes come from caches the bot already fills. Every method swallows its own
errors; data collection can never break trading.

Files are CSV text with a .dat extension:
    Data_MM-DD-YYYY_HH-MMAM_LIM<limit>_PRICE.dat   /   ..._BOT.dat
(Windows forbids '/' and ':' in filenames, so '-' is used in their place.)
"""
from __future__ import annotations

import atexit
import json
import os
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .config import (ASSET_SERIES_MAP, COINBASE_PAIRS, ENTRY_RANGE, http_get_json, KALSHI_API_BASE,
                     KALSHI_CRYPTO_EXCHANGE_INDEX, Pair, parse_iso_utc, to_float)

SAMPLE_INTERVAL_S = 1.0
SPOT_REFRESH_S = 1.0
VOLUME_REFRESH_S = 3.0
FLUSH_GRACE_S = 30            # wait this long after a market ends before writing its files
FLUSH_DEADLINE_S = 1500       # ...and never longer than this, even if tasks are still pending
RESOLVE_TIMEOUT_S = 1200      # give up waiting for Kalshi to publish a result after this
LIVE_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "LiveData")

PRICE_COLUMNS = [
    "time", "market_btc", "market_eth",
    "btc_usd", "eth_usd", "btc_eth",
    "btc_yes_ask", "btc_no_ask", "btc_yes_bid", "btc_no_bid",
    "eth_yes_ask", "eth_no_ask", "eth_yes_bid", "eth_no_bid",
    "btc_volume", "btc_open_interest", "eth_volume", "eth_open_interest",
    "btc_volume_delta", "eth_volume_delta",
    # data age in ms at sample time: how stale each source was when this row was written
    "btc_spot_age_ms", "eth_spot_age_ms", "btc_book_age_ms", "eth_book_age_ms", "volume_age_ms",
]
BOT_COLUMNS = [
    "time", "row_type", "activity", "phase", "trend", "trend_score",
    "btc_move_bps", "eth_move_bps", "pair", "pair_sum", "shot_number", "shots_filled/submitted",
    "leg", "contract", "side", "qty", "price", "detail", "order_id",
]

# bot.pair_phase -> what the user sees as "activity"
ACTIVITY = {
    "WAIT_WINDOW": "WAITING", "MONITORING": "WAITING", "BUY_PENDING": "SHOOTING", "IN_PAIR": "HOLDING",
    "BUY_FAILED": "WAITING", "EXITED": "WAITING", "HAS_POSITION": "WAITING", "FUNDING_FAILED": "WAITING",
}


def _f(v: Optional[float], nd: int = 4) -> str:
    return "" if v is None else str(round(float(v), nd))


def _csv(cells: List[Any]) -> str:
    out = []
    for c in cells:
        s = "" if c is None else str(c)
        if any(ch in s for ch in ',"\n'):
            s = '"' + s.replace('"', '""') + '"'
        out.append(s)
    return ",".join(out)


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _qstart(t: datetime) -> datetime:
    """Start (UTC) of the 15m market containing t."""
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


class DataCollector:
    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._lock = threading.Lock()
        # market start (UTC) -> {"price": [...], "bot": [...], "pending": int}
        self._buf: Dict[datetime, dict] = {}
        self._spot: Dict[str, dict] = {}
        self._volume: Dict[str, dict] = {}
        self._prev_volume: Dict[str, tuple] = {}
        # contract ticker -> {"q", "asset", "side", "bq", "bc", "sq", "sp"}: what we bought/sold
        self._pos: Dict[str, dict] = {}
        self._resolving: set = set()
        self._started = False

    # ======================================================================
    #  lifecycle
    # ======================================================================
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for name, fn in (("spot", self._spot_loop), ("volume", self._volume_loop), ("sample", self._sample_loop)):
            threading.Thread(target=fn, name=f"datacol-{name}", daemon=True).start()
        atexit.register(self.flush_all)

    @staticmethod
    def _every(period: float, fn: Any, label: str) -> None:
        while True:
            t0 = time.monotonic()
            try:
                fn()
            except Exception:
                print(f"[datacol] {label} error:\n" + traceback.format_exc(), flush=True)
            time.sleep(max(period - (time.monotonic() - t0), 0.05))

    def _sample_loop(self) -> None:
        self._every(SAMPLE_INTERVAL_S, self._tick, "sample")

    def _spot_loop(self) -> None:
        self._every(SPOT_REFRESH_S, self._poll_spot, "spot")

    def _volume_loop(self) -> None:
        self._every(VOLUME_REFRESH_S, self._poll_volume, "volume")

    # ======================================================================
    #  pollers (own threads, own connections)
    # ======================================================================
    def _poll_spot(self) -> None:
        for asset, pair in COINBASE_PAIRS.items():
            data = http_get_json(f"https://api.coinbase.com/v2/prices/{pair}/spot", timeout=2.0)
            try:
                price = float(data["data"]["amount"])
            except Exception:
                continue
            if price > 0:
                self._spot[asset] = {"price": price, "fetched_at": time.time()}

    def _poll_volume(self) -> None:
        for asset in ("BTC", "ETH"):
            data = http_get_json(f"{KALSHI_API_BASE}/trade-api/v2/markets?series_ticker={ASSET_SERIES_MAP[asset]}"
                                 f"&status=open&limit=1", timeout=3.0)
            if not data or not data.get("markets"):
                continue
            m = data["markets"][0]

            def pick(*names: str) -> Optional[float]:
                for n in names:
                    v = to_float(m.get(n))
                    if v is not None:
                        return v
                return None

            self._volume[asset] = {"ticker": m.get("ticker", ""), "fetched_at": time.time(),
                                   "volume": pick("volume_fp", "volume"),
                                   "open_interest": pick("open_interest_fp", "open_interest")}

    # ======================================================================
    #  buffers
    # ======================================================================
    def _buffer(self, q: datetime) -> dict:
        return self._buf.setdefault(q, {"price": [], "bot": [], "pending": 0})

    def _add(self, q: datetime, table: str, row: str) -> None:
        with self._lock:
            self._buffer(q)[table].append(row)

    def _pend(self, q: datetime, delta: int) -> None:
        with self._lock:
            self._buffer(q)["pending"] += delta

    # ======================================================================
    #  sampling (once per second)
    # ======================================================================
    def _tick(self) -> None:
        now = datetime.now(timezone.utc)
        q = _qstart(now)
        qend = q + timedelta(minutes=15)
        self._sample(q, qend)
        self._start_resolvers(q)
        self._flush_ready(now)

    def _sample(self, q: datetime, qend: datetime) -> None:
        bot = self.bot
        ts = _now_str()

        def current(asset: str) -> Any:
            """The bot's snapshot, but only if it is for THIS market (not the one that just closed)."""
            snap = bot.market.snapshot_cache.get(asset)
            return snap if snap and parse_iso_utc(snap.close_time) == qend else None

        snaps = {a: current(a) for a in ("BTC", "ETH")}

        def quote(snap: Any) -> List[str]:
            if not snap:
                return ["", "", "", ""]
            up, down = snap.up, snap.down
            # asks are what the bot trades on; bid(yes) = 1 - ask(no), bid(no) = 1 - ask(yes)
            return [_f(up), _f(down), _f(1 - down) if down is not None else "", _f(1 - up) if up is not None else ""]

        def age(t: Optional[float]) -> str:
            return "" if not t else str(int((time.time() - t) * 1000))

        btc_usd = (self._spot.get("BTC") or {}).get("price")
        eth_usd = (self._spot.get("ETH") or {}).get("price")

        vols, deltas, vol_times = [], [], []
        for asset in ("BTC", "ETH"):
            v = self._volume.get(asset) or {}
            snap = snaps[asset]
            # volume belongs to whichever market the poller saw; use it only if that is our market
            match = bool(snap) and v.get("ticker") == snap.market_ticker
            cur = v.get("volume") if match else None
            vols += [_f(cur, 2), _f(v.get("open_interest") if match else None, 2)]
            prev = self._prev_volume.get(asset)
            deltas.append(_f(cur - prev[1], 2) if match and cur is not None and prev and prev[0] == v["ticker"] else "")
            if match:
                self._prev_volume[asset] = (v["ticker"], cur)
                vol_times.append(v.get("fetched_at"))

        price_row = _csv([ts, snaps["BTC"].market_ticker if snaps["BTC"] else "",
                          snaps["ETH"].market_ticker if snaps["ETH"] else "",
                          _f(btc_usd, 2), _f(eth_usd, 2),
                          _f(btc_usd / eth_usd, 4) if btc_usd and eth_usd else ""]
                         + quote(snaps["BTC"]) + quote(snaps["ETH"]) + vols + deltas
                         + [age((self._spot.get("BTC") or {}).get("fetched_at")),
                            age((self._spot.get("ETH") or {}).get("fetched_at")),
                            age(snaps["BTC"].fetched_at if snaps["BTC"] else None),
                            age(snaps["ETH"].fetched_at if snaps["ETH"] else None),
                            age(min(vol_times)) if vol_times else ""])

        beh = bot.behavior.snapshot()
        phase = bot.pair_phase
        pair = bot.active_pair or bot.pending_pair
        sh = bot.shots
        bot_row = _csv([ts, "STATUS", ACTIVITY.get(phase, phase), phase, beh["state"], _f(beh["score"], 2),
                        _f(beh["btc_move_bps"], 2), _f(beh["eth_move_bps"], 2),
                        pair.name if pair else "", _f(pair.sum) if pair else "",
                        pair.shot_number if pair else "", f"{sh.filled}/{sh.submitted}",
                        "", "", "", "", "", "", ""])
        self._add(q, "price", price_row)
        self._add(q, "bot", bot_row)

    # ======================================================================
    #  events (called from the bot's thread; must stay cheap)
    # ======================================================================
    def shot_sent(self, pair: Pair) -> None:
        self._event("SHOT_SENT", pair, lambda leg: leg.price, "EST: ask at trigger; order sent at 0.99 cap, crosses book")

    def shot_filled(self, pair: Pair) -> None:
        self._event("SHOT_FILLED", pair, lambda leg: leg.price, "EST: ask at trigger (see FILL_ACTUAL rows for real prices)")

    def sold(self, pair: Pair, reason: str = "pair exit") -> None:
        self._event("SOLD", pair, self._current_bid, f"EST: {reason}; bid at time of exit (see FILL_ACTUAL rows)")

    def held_to_resolution(self, pair: Pair) -> None:
        # fires a few seconds after the market closed, so file it under the market that just ended
        self._event("HELD_TO_RESOLUTION", pair, lambda leg: None, "no sell; settles at 0 or 1 (see RESOLVED rows)",
                    when=datetime.now(timezone.utc) - timedelta(seconds=30))

    def _current_bid(self, leg: Any) -> Optional[float]:
        snap = self.bot.market.snapshot_cache.get(leg.asset)
        if not snap:
            return None
        opposite_ask = snap.down if leg.side == "UP" else snap.up
        return None if opposite_ask is None else 1 - opposite_ask

    def _bot_row(self, kind: str, leg: Any, qty: Any, price: Optional[float], detail: str, order_id: str = "",
                 pair: Optional[Pair] = None) -> str:
        bot = self.bot
        beh = bot.behavior.snapshot()
        phase = bot.pair_phase
        return _csv([_now_str(), kind, ACTIVITY.get(phase, phase), phase, beh["state"], _f(beh["score"], 2),
                     _f(beh["btc_move_bps"], 2), _f(beh["eth_move_bps"], 2),
                     pair.name if pair else "", _f(pair.sum) if pair else "", pair.shot_number if pair else "",
                     f"{bot.shots.filled}/{bot.shots.submitted}",
                     leg.asset, leg.ticker, leg.side, qty, _f(price), detail, order_id])

    def _event(self, kind: str, pair: Optional[Pair], price_of: Any, detail: str,
               when: Optional[datetime] = None) -> None:
        try:
            if pair is None:
                return
            q = _qstart(when or datetime.now(timezone.utc))
            for leg in pair.legs:
                self._add(q, "bot", self._bot_row(kind, leg, leg.count, price_of(leg), detail, pair=pair))
        except Exception:
            print("[datacol] event error:\n" + traceback.format_exc(), flush=True)

    # ======================================================================
    #  real fill prices, pulled from Kalshi's fills endpoint
    # ======================================================================
    def order_submitted(self, action: str, leg: Any, order_id: str, body: str) -> None:
        """KalshiClient hook. Looks up the order's real fills on a worker thread (never blocks the bot)."""
        q = _qstart(datetime.now(timezone.utc))
        self._pend(q, 1)
        threading.Thread(target=self._track_fills, args=(q, action, leg, order_id), daemon=True).start()

    def _track_fills(self, q: datetime, action: str, leg: Any, order_id: str) -> None:
        """Poll fills for one order until the contracts are filled or ~60s pass; one row per fill."""
        try:
            seen: set = set()
            filled = 0.0
            for delay in (0.5, 1, 2, 4, 8, 15, 30):
                time.sleep(delay)
                res = self.bot.client.signed_request(
                    "GET", f"/trade-api/v2/portfolio/fills?order_id={order_id}&exchange_index={KALSHI_CRYPTO_EXCHANGE_INDEX}")
                if not res or res["status"] != 200:
                    continue
                for fill in json.loads(res["body"]).get("fills", []):
                    fid = str(fill.get("fill_id") or fill.get("trade_id") or json.dumps(fill, sort_keys=True))
                    if fid in seen:
                        continue
                    seen.add(fid)
                    qty = to_float(fill.get("count_fp") if fill.get("count_fp") is not None else fill.get("count"))
                    price = self._fill_price(fill, leg.side)
                    filled += qty or 0
                    self._record_position(q, action, leg, qty, price)
                    detail = (f"{action.upper()} fill; exchange time {fill.get('created_time') or ''}"
                              + ("" if price is not None else f"; PRICE UNPARSED raw={json.dumps(fill)[:300]}"))
                    self._add(q, "bot", self._bot_row("FILL_ACTUAL", leg, qty, price, detail, order_id))
                if filled >= (leg.count or 0) - 1e-9 and filled > 0:
                    return
        except Exception:
            print("[datacol] fill tracking error:\n" + traceback.format_exc(), flush=True)
        finally:
            self._pend(q, -1)

    @staticmethod
    def _fill_price(fill: dict, leg_side: str) -> Optional[float]:
        """Price of the contract the leg holds (UP = yes, DOWN = no), in dollars."""
        names = ("yes_price_dollars", "yes_price") if leg_side == "UP" else ("no_price_dollars", "no_price")
        for n in names + ("price_dollars", "price"):
            v = to_float(fill.get(n))
            if v is not None:
                return v / 100.0 if (v > 1 and not n.endswith("dollars")) else v
        return None

    def _record_position(self, q: datetime, action: str, leg: Any, qty: Optional[float], price: Optional[float]) -> None:
        if not qty:
            return
        with self._lock:
            p = self._pos.setdefault(leg.ticker, {"q": q, "asset": leg.asset, "side": leg.side,
                                                  "bq": 0.0, "bc": 0.0, "sq": 0.0, "sp": 0.0, "unpriced": 0})
            if price is None:
                price = leg.price or 0.0
                p["unpriced"] += 1
            if action == "buy":
                p["bq"] += qty
                p["bc"] += qty * price
            else:
                p["sq"] += qty
                p["sp"] += qty * price

    # ======================================================================
    #  official results
    # ======================================================================
    def _start_resolvers(self, current_q: datetime) -> None:
        """When a market with positions has closed, wait for Kalshi's official result on a worker thread."""
        with self._lock:
            due: Dict[datetime, list] = {}
            for ticker, p in self._pos.items():
                if p["q"] < current_q and ticker not in self._resolving:
                    self._resolving.add(ticker)
                    due.setdefault(p["q"], []).append(ticker)
        for q, tickers in due.items():
            self._pend(q, 1)
            threading.Thread(target=self._resolve, args=(q, tickers), daemon=True).start()

    def _resolve(self, q: datetime, tickers: List[str]) -> None:
        try:
            results: Dict[str, str] = {}
            deadline = time.monotonic() + RESOLVE_TIMEOUT_S
            while len(results) < len(tickers) and time.monotonic() < deadline:
                for t in tickers:
                    if t in results:
                        continue
                    data = http_get_json(f"{KALSHI_API_BASE}/trade-api/v2/markets/{t}", timeout=4.0)
                    m = (data or {}).get("market", data or {})
                    if str(m.get("result", "")).lower() in ("yes", "no"):
                        results[t] = str(m["result"]).lower()
                if len(results) < len(tickers):
                    time.sleep(15)

            cost = payout = 0.0
            incomplete = len(results) < len(tickers)
            for t in tickers:
                p = self._pos[t]
                leg = type("L", (), {"asset": p["asset"], "ticker": t, "side": p["side"]})()
                held = max(p["bq"] - p["sq"], 0.0)
                res = results.get(t)
                win = None if res is None else ((res == "yes") == (p["side"] == "UP"))
                leg_payout = held * (1.0 if win else 0.0) if win is not None else 0.0
                cost += p["bc"]
                payout += p["sp"] + leg_payout
                note = f"result={res or 'UNRESOLVED'}; bought {_f(p['bq'], 2)} @ avg {_f(p['bc'] / p['bq'], 4) if p['bq'] else ''}"
                note += f"; sold {_f(p['sq'], 2)}; held to settle {_f(held, 2)}"
                if p["unpriced"]:
                    note += f"; {p['unpriced']} fill(s) priced from EST"
                self._add(q, "bot", self._bot_row("RESOLVED", leg, _f(held, 2), None if win is None else (1.0 if win else 0.0), note))
            leg = type("L", (), {"asset": "ALL", "ticker": "", "side": ""})()
            pnl = payout - cost
            self._add(q, "bot", self._bot_row(
                "SESSION_RESULT", leg, "", pnl,
                f"realized P&L {pnl:+.4f} = payout {payout:.4f} - cost {cost:.4f}; fees NOT included"
                + ("; INCOMPLETE: some legs unresolved" if incomplete else "")))
        except Exception:
            print("[datacol] resolve error:\n" + traceback.format_exc(), flush=True)
        finally:
            self._pend(q, -1)

    # ======================================================================
    #  output
    # ======================================================================
    def _flush_ready(self, now: datetime) -> None:
        with self._lock:
            ready = []
            for q, b in self._buf.items():
                age = (now - (q + timedelta(minutes=15))).total_seconds()
                if age >= FLUSH_GRACE_S and (b["pending"] <= 0 or age >= FLUSH_DEADLINE_S):
                    ready.append(q)
        for q in sorted(ready):
            self._write(q)

    def flush_all(self) -> None:
        """Write every buffered market (called at exit, so a Ctrl+C keeps partial data)."""
        with self._lock:
            qs = sorted(self._buf)
        for q in qs:
            self._write(q)

    def _write(self, q: datetime) -> None:
        try:
            with self._lock:
                b = self._buf.pop(q, None)
            if not b or not (b["price"] or b["bot"]):
                return
            os.makedirs(LIVE_DATA_DIR, exist_ok=True)
            limit = _f(max(ENTRY_RANGE), 2)
            stamp = q.astimezone().strftime("%m-%d-%Y_%I-%M%p")
            for suffix, cols, rows in (("PRICE", PRICE_COLUMNS, b["price"]), ("BOT", BOT_COLUMNS, b["bot"])):
                path = os.path.join(LIVE_DATA_DIR, f"Data_{stamp}_LIM{limit}_{suffix}.dat")
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(",".join(cols) + "\n")
                    fh.write("\n".join(rows) + "\n")
            print(f"[datacol] saved {stamp} PRICE/BOT tables to {LIVE_DATA_DIR}", flush=True)
        except Exception:
            print("[datacol] write error:\n" + traceback.format_exc(), flush=True)
