"""Everything that talks to Kalshi's authenticated API.

Sections: credentials + signing -> order JSON formatting -> REST client
(positions / orders / cancels) -> shard funding.
"""
from __future__ import annotations

import base64
import json
import math
import os
import random
import re
import time
import urllib.error
import urllib.request
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from typing import Callable, Dict, List, Optional

from .config import (API_KEY_FILE, ASSETS, current_quarter_index, ENABLE_LIVE_ORDERS, ENTRY_DIFF,
                     fmt, is_numeric_str, json_field, json_unescape, KALSHI_API_BASE,
                     KALSHI_CRYPTO_EXCHANGE_INDEX, Leg, ORDER_SIZE, PRIVATE_KEY_FILE, SHOTS,
                     tick_ms, truncate_log_text, utc_now)


# ======================================================================
#  credentials + signing
# ======================================================================
# Credential file paths in config.py are relative to the folder holding live_trading.py
# (the parent of this package), same as when the script was a single file.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_credential_path(path_spec: str) -> str:
    if not path_spec:
        return ""
    if os.path.exists(path_spec):
        return path_spec
    rel = path_spec.replace("\\", "/").lstrip("/")
    candidate = os.path.join(PROJECT_ROOT, rel)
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


# ======================================================================
#  order formatting
# ======================================================================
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


# ======================================================================
#  REST client
# ======================================================================
class KalshiClient:
    def __init__(self, signer: KalshiSigner, log: Callable[[str], None]) -> None:
        self.signer = signer
        self.log = log
        # optional hook(action, leg, order_id, body) fired after each order POST (used by datacol)
        self.order_listener: Optional[Callable] = None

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

    # ---------- positions ----------
    def _fetch_positions(self, ticker: str) -> Optional[dict]:
        """GET the position record for one market; None unless the call returned HTTP 200."""
        res = self.signed_request(
            "GET", f"/trade-api/v2/portfolio/positions?ticker={ticker}&exchange_index={KALSHI_CRYPTO_EXCHANGE_INDEX}")
        return res if res and res["status"] == 200 else None

    def get_existing_position_qty(self, ticker: str) -> Optional[float]:
        if not ticker:
            return None
        res = self._fetch_positions(ticker)
        return None if res is None else self.position_qty_from_body(res["body"])

    def has_existing_position(self, ticker: str) -> bool:
        if not ticker:
            return False
        res = self._fetch_positions(ticker)
        if res is None:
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

    # ---------- orders ----------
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
            if self.order_listener and order_id:
                try:
                    self.order_listener(api_action, leg, order_id, res["body"])
                except Exception:
                    pass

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


# ======================================================================
#  shard funding
# ======================================================================
class ShardFunding:
    def __init__(self, client: KalshiClient, log: Callable[[str], None]) -> None:
        self.client = client
        self.log = log
        self.status: Dict[str, str] = {}   # "<shard>|<quarter index>" -> PENDING / READY / FAILED

    def shard_balance_snapshot(self, exchange_index: int, max_attempts: int = 1) -> dict:
        snap = {"ok": False, "balance": None, "status": "", "body": ""}
        endpoint = f"/trade-api/v2/portfolio/balance?exchange_index={exchange_index}"
        for attempt in range(1, max_attempts + 1):
            res = self.client.signed_request("GET", endpoint)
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

    def _optional_or_fail(self, key: str, base_ready: bool, context: str, warn: str, error: str) -> bool:
        """A top-up step failed. If the shard already met the base requirement the top-up was only
        the optional extra reserve, so warn and carry on; otherwise mark funding FAILED."""
        if base_ready:
            self.status[key] = "READY"
            self.log(f"WARN: {context} {warn}")
            return True
        self.status[key] = "FAILED"
        self.log(f"ERROR: {context} {error}")
        return False

    def ensure_crypto_shard_funding(self, context: str) -> bool:
        if not ENABLE_LIVE_ORDERS:
            return True

        key = f"{KALSHI_CRYPTO_EXCHANGE_INDEX}|{current_quarter_index()}"
        if key in self.status:
            return self.status[key] == "READY"
        self.status[key] = "PENDING"

        leg_count = max(len(ASSETS), 1)
        shot_count = SHOTS if SHOTS > 0 else 1
        required = ORDER_SIZE * leg_count * shot_count

        dest = self.shard_balance_snapshot(KALSHI_CRYPTO_EXCHANGE_INDEX, 3)
        if not dest["ok"]:
            self.status[key] = "FAILED"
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
            return self._optional_or_fail(
                key, base_ready, context,
                warn="Additional agent reserve unavailable from shard 0; continuing because "
                     "shard 2 met the base requirement before this optional transfer",
                error=f"Shard 2 top-up needs ${transfer:.4f} from shard 0, but sufficient funds are unavailable")

        payload = json.dumps({
            "source": "event_contract", "destination": "event_contract", "amount": centicents,
            "source_exchange_shard": 0, "destination_exchange_shard": 2,
            "source_subaccount": 0, "destination_subaccount": 0,
        }, separators=(",", ":"))
        res = self.client.signed_request("POST", "/trade-api/v2/portfolio/intra_exchange_instance_transfer", payload)
        ambiguous = res is None or res["status"] >= 500
        if not ambiguous and res["status"] != 200:
            return self._optional_or_fail(
                key, base_ready, context,
                warn=f"Additional agent reserve rejected | HTTP {res['status']} | "
                     f"{truncate_log_text(res['body'])} | continuing because shard 2 met the base requirement",
                error=f"Shard 2 top-up rejected | HTTP {res['status']} | {truncate_log_text(res['body'])}")
        if ambiguous:
            self.log(f"WARN: {context} Shard 2 top-up response ambiguous; verifying balance")
        else:
            self.log(f"{context} Shard 2 {reason} requested | ${transfer:.4f} | transfer_id={json_field(res['body'], 'transfer_id')}")

        for _ in range(20):
            time.sleep(0.5)
            dest = self.shard_balance_snapshot(KALSHI_CRYPTO_EXCHANGE_INDEX, 1)
            if dest["ok"] and dest["balance"] >= target - 0.000001:
                self.status[key] = "READY"
                self.log(f"{context} Shard 2 funding confirmed | ${dest['balance']:.4f} available")
                return True
        return self._optional_or_fail(
            key, base_ready, context,
            warn="Additional agent reserve not confirmed within 10 seconds; continuing because shard 2 "
                 "met the base requirement before this optional transfer.",
            error="Shard 2 top-up not confirmed within 10 seconds")
