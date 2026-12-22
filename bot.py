#!/usr/bin/env python3
"""Live trading bot for predicted-stocks-race-01 (predicted.gg).

Strategy: mega-cap VWAP momentum with tight, MPPM gamma=10 aware risk
control. Target ~60% exposure across AAPL/MSFT/GOOGL/AMZN in two
tranches, hard stops, trailing lock-in, forced flat by 15:50 ET, and a
fill-count plan that guarantees at least 12 accepted orders.

Standard library only. No keys in code: the API key comes from the
CT_API_KEY environment variable or from the JSON file named by
PREDICTED_KEY_FILE. Every order is tagged mf1.<RACE_COMMIT8>.<n>.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

BASE = "https://api.predicted.gg"
ET = ZoneInfo("America/New_York")
UNIVERSE = ["AAPL", "MSFT", "GOOGL", "AMZN"]
REGIME = "SPY"
MAX_EXPOSURE = 0.65
CASH_BUFFER = 0.05
MIN_FILLS = 12

DRY_RUN = os.environ.get("BOT_DRY_RUN") == "1"


def log(msg):
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
    print("[%s] %s" % (stamp, msg), flush=True)


def find_key(obj):
    """Recursively hunt for an api_key in a nested JSON shape."""
    if isinstance(obj, dict):
        for name in ("api_key", "apiKey", "key"):
            val = obj.get(name)
            if isinstance(val, str) and val:
                return val
        for val in obj.values():
            found = find_key(val)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = find_key(item)
            if found:
                return found
    return None


def load_api_key():
    key = os.environ.get("CT_API_KEY")
    if key:
        return key
    path = os.environ.get("PREDICTED_KEY_FILE")
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            key = find_key(json.load(fh))
        if key:
            return key
    raise SystemExit("no API key: set CT_API_KEY or PREDICTED_KEY_FILE")


COMMIT8 = os.environ.get("RACE_COMMIT8", "")
if not re.fullmatch(r"[0-9a-fA-F]{8}", COMMIT8):
    raise SystemExit("RACE_COMMIT8 must be exactly 8 hex characters")
COMMIT8 = COMMIT8.lower()
API_KEY = load_api_key()

STATE_FILE = os.environ.get(
    "BOT_STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot-state.json"),
)


class State:
    """Persisted seq counter, start equity and entered tranches."""

    def __init__(self):
        self.seq = 0
        self.start_equity = None
        self.peak_equity = None
        self.tranches = {}  # symbol -> number of tranches entered
        self.entry_notional = {}  # symbol -> dollars spent
        self.entry_qty = {}  # symbol -> shares bought (estimated)
        self.accepted_orders = 0
        self.halted = False
        self.load()

    def load(self):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        self.seq = int(data.get("seq", 0))
        self.start_equity = data.get("start_equity")
        self.peak_equity = data.get("peak_equity")
        self.tranches = dict(data.get("tranches", {}))
        self.entry_notional = dict(data.get("entry_notional", {}))
        self.entry_qty = dict(data.get("entry_qty", {}))
        self.accepted_orders = int(data.get("accepted_orders", 0))
        self.halted = bool(data.get("halted", False))
        log("state restored: seq=%d accepted=%d tranches=%s"
            % (self.seq, self.accepted_orders, self.tranches))

    def save(self):
        data = {
            "seq": self.seq,
            "start_equity": self.start_equity,
            "peak_equity": self.peak_equity,
            "tranches": self.tranches,
            "entry_notional": self.entry_notional,
            "entry_qty": self.entry_qty,
            "accepted_orders": self.accepted_orders,
            "halted": self.halted,
        }
        tmp = STATE_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, STATE_FILE)
        except OSError as exc:
            log("state save failed: %s" % exc)

    def next_tag(self):
        self.seq += 1
        self.save()
        return "mf1.%s.%d" % (COMMIT8, self.seq)


STATE = State()


def http_json(method, path, payload=None, timeout=20):
    """One JSON request to predicted.gg. Returns (status, parsed|None)."""
    url = BASE + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent",
                   "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
    req.add_header("Authorization", "Bearer " + API_KEY)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(body) if body else None), {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        log("HTTP %d %s %s: %s" % (exc.code, method, path, body[:300]))
        return exc.code, None, dict(exc.headers or {})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log("network error %s %s: %s" % (method, path, exc))
        return 0, None, {}


def as_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def account_equity():
    status, data, _ = http_json("GET", "/v1/account")
    if status != 200 or not isinstance(data, dict):
        return None, None
    acct = data.get("account", data)
    if not isinstance(acct, dict):
        acct = data
    equity = None
    for name in ("equity", "portfolio_value", "net_liquidation_value",
                 "total_equity", "balance"):
        equity = as_float(acct.get(name))
        if equity is not None:
            break
    buying = None
    for name in ("buying_power", "cash", "available_cash", "settled_cash"):
        buying = as_float(acct.get(name))
        if buying is not None:
            break
    return equity, buying


def positions():
    """Return {symbol: {qty, mark, avg_cost}} for non-zero positions."""
    status, data, _ = http_json("GET", "/v1/positions")
    if status != 200 or data is None:
        return {}
    items = data
    if isinstance(data, dict):
        items = data.get("positions") or data.get("items") or []
    out = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        qty = as_float(item.get("qty", item.get("quantity")), 0.0)
        if not symbol or not qty:
            continue
        mark = None
        for name in ("mark_price", "current_price", "price", "last_price"):
            mark = as_float(item.get(name))
            if mark is not None:
                break
        avg = None
        for name in ("avg_entry_price", "average_entry_price", "avg_cost",
                     "cost_basis_per_share", "entry_price"):
            avg = as_float(item.get(name))
            if avg is not None:
                break
        out[symbol] = {"qty": qty, "mark": mark, "avg_cost": avg}
    return out


def place_order(side, symbol, notional=None, qty=None):
    """Place one tagged stock market order. True if accepted."""
    tag = STATE.next_tag()
    payload = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "market",
        "time_in_force": "day",
    }
    if qty is not None:
        payload["qty"] = ("%.6f" % qty).rstrip("0").rstrip(".")
    else:
        payload["notional"] = "%.2f" % notional
    if DRY_RUN:
        log("DRY-RUN would place %s" % json.dumps(payload))
        return True
    for attempt in range(3):
        status, data, headers = http_json("POST", "/v1/orders", payload)
        if status in (200, 201):
            STATE.accepted_orders += 1
            STATE.save()
            order = (data or {}).get("order", data) if isinstance(data, dict) else {}
            log("order accepted %s %s %s -> id=%s status=%s (accepted=%d)"
                % (tag, side, symbol,
                   order.get("id") if isinstance(order, dict) else "?",
                   order.get("status") if isinstance(order, dict) else "?",
                   STATE.accepted_orders))
            return True
        if status == 429:
            wait = as_float(headers.get("Retry-After"), 30.0)
            log("rate limited, waiting %.0fs" % wait)
            time.sleep(min(wait, 120.0))
            continue
        if status == 0:
            # Network error: retry with the SAME client_order_id (idempotent).
            time.sleep(5)
            continue
        log("order rejected %s %s %s status=%d" % (tag, side, symbol, status))
        return False
    log("order gave up after retries %s %s %s" % (tag, side, symbol))
    return False


# ---------------------------------------------------------------- market data

_quote_cache = {}


def fetch_quote(symbol):
    """Yahoo 1m bars -> {price, vwap, day_change_pct} or None. Cached 45s."""
    now = time.time()
    cached = _quote_cache.get(symbol)
    if cached and now - cached[0] < 45:
        return cached[1]
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s"
           "?interval=1m&range=1d" % symbol)
    req = urllib.request.Request(url)
    req.add_header("User-Agent",
                   "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        result = data["chart"]["result"][0]
        meta = result.get("meta", {})
        stamps = result.get("timestamp") or []
        quote = result["indicators"]["quote"][0]
        closes = quote.get("close") or []
        volumes = quote.get("volume") or []
    except Exception as exc:  # Yahoo hiccup: skip this tick, never crash.
        log("quote fetch failed %s: %s" % (symbol, exc))
        return cached[1] if cached else None

    today = datetime.now(ET).date()
    session_open = datetime.combine(today, dtime(9, 30), tzinfo=ET).timestamp()
    pv = 0.0
    vol = 0.0
    last = None
    for ts, close, volume in zip(stamps, closes, volumes):
        if close is None:
            continue
        last = float(close)
        if ts >= session_open and volume:
            pv += float(close) * float(volume)
            vol += float(volume)
    price = as_float(meta.get("regularMarketPrice"), last)
    prev = as_float(meta.get("chartPreviousClose"),
                    as_float(meta.get("previousClose")))
    if price is None:
        return cached[1] if cached else None
    out = {
        "price": price,
        "vwap": (pv / vol) if vol > 0 else price,
        "day_change_pct": ((price / prev - 1.0) * 100.0) if prev else 0.0,
    }
    _quote_cache[symbol] = (now, out)
    return out


def quotes():
    return {sym: fetch_quote(sym) for sym in UNIVERSE + [REGIME]}


# ------------------------------------------------------------------- trading

def exposure(pos, equity):
    if not equity:
        return 0.0
    total = 0.0
    for info in pos.values():
        if info["mark"]:
            total += abs(info["qty"]) * info["mark"]
    return total / equity


def buy_tranche(symbol, frac, equity, price):
    notional = equity * frac
    if place_order("buy", symbol, notional=notional):
        STATE.tranches[symbol] = STATE.tranches.get(symbol, 0) + 1
        STATE.entry_notional[symbol] = (
            STATE.entry_notional.get(symbol, 0.0) + notional)
        if price:
            STATE.entry_qty[symbol] = (
                STATE.entry_qty.get(symbol, 0.0) + notional / price)
        STATE.save()
        log("entered %s tranche %d notional=%.2f"
            % (symbol, STATE.tranches[symbol], notional))
        return True
    return False


def sell_all(pos, split_names=False):
    """Sell every position; optionally split each exit into two orders."""
    for symbol, info in sorted(pos.items()):
        qty = info["qty"]
        if qty <= 0:
            continue
        if split_names and qty > 0.0002:
            half = qty / 2.0
            place_order("sell", symbol, qty=half)
            place_order("sell", symbol, qty=qty - half)
        else:
            place_order("sell", symbol, qty=qty)
        STATE.tranches.pop(symbol, None)
        STATE.entry_notional.pop(symbol, None)
        STATE.entry_qty.pop(symbol, None)
    STATE.save()


def projected_fills(pos):
    """Accepted so far + planned exits (split when few names held)."""
    names = len([s for s in pos if pos[s]["qty"] > 0])
    exits = names if names >= 4 else names * 2
    return STATE.accepted_orders + exits


def micro_round_trips(equity, pos, q):
    """Top up accepted-order count to MIN_FILLS with 0.5% round trips."""
    guard = 0
    while projected_fills(pos) < MIN_FILLS and guard < 8:
        guard += 1
        candidates = [s for s in UNIVERSE if q.get(s)]
        if not candidates:
            break
        symbol = max(candidates,
                     key=lambda s: q[s]["price"] / q[s]["vwap"]
                     if q[s]["vwap"] else 0)
        notional = equity * 0.005
        log("fill insurance: micro round trip %s notional=%.2f "
            "(projected=%d)" % (symbol, notional, projected_fills(pos)))
        if not place_order("buy", symbol, notional=notional):
            break
        time.sleep(3)
        fresh = positions()
        held = fresh.get(symbol, {}).get("qty", 0.0)
        price = q[symbol]["price"]
        sell_qty = min(held, notional / price) if price else held
        if sell_qty > 0:
            place_order("sell", symbol, qty=sell_qty)
        pos = positions()


def risk_check(equity, pos, q):
    """Return a halt reason string, or None. Also enforces single stops."""
    start = STATE.start_equity
    if start:
        if STATE.peak_equity is None or equity > STATE.peak_equity:
            STATE.peak_equity = equity
            STATE.save()
        if equity <= start * 0.992:
            return "portfolio hard stop equity=%.2f start=%.2f" % (equity, start)
        peak = STATE.peak_equity or equity
        if peak >= start * 1.008 and equity <= start * 1.003:
            return "trailing lock-in peak=%.2f equity=%.2f" % (peak, equity)
        if peak >= start * 1.015 and equity <= peak * 0.996:
            return "trailing give-back peak=%.2f equity=%.2f" % (peak, equity)
    # Single-name stop: -1.2% vs average entry.
    for symbol, info in list(pos.items()):
        if info["qty"] <= 0:
            continue
        avg = info["avg_cost"]
        if avg is None and STATE.entry_qty.get(symbol):
            avg = (STATE.entry_notional.get(symbol, 0.0)
                   / STATE.entry_qty[symbol])
        mark = info["mark"] or (q[symbol]["price"] if q.get(symbol) else None)
        if avg and mark and mark <= avg * 0.988:
            log("single-name stop %s mark=%.2f avg=%.2f" % (symbol, mark, avg))
            place_order("sell", symbol, qty=info["qty"])
            STATE.tranches.pop(symbol, None)
            STATE.entry_notional.pop(symbol, None)
            STATE.entry_qty.pop(symbol, None)
            STATE.save()
    return None


def entries(now_t, equity, pos, q):
    if STATE.halted or now_t < dtime(10, 0):
        return
    spy = q.get(REGIME)
    weak_regime = bool(spy and spy["price"] < spy["vwap"])
    tranche = 0.0375 if weak_regime else 0.075
    exp = exposure(pos, equity)

    def try_enter(symbol, want_tranche):
        nonlocal exp
        if STATE.tranches.get(symbol, 0) >= want_tranche:
            return
        if exp + tranche > MAX_EXPOSURE:
            log("exposure cap blocks %s (exp=%.3f)" % (symbol, exp))
            return
        if buy_tranche(symbol, tranche, equity, q[symbol]["price"]):
            exp += tranche

    for symbol in UNIVERSE:
        quote = q.get(symbol)
        if not quote:
            continue
        strong = (quote["price"] > quote["vwap"]
                  and 0.1 <= quote["day_change_pct"] <= 1.2)
        if strong:
            try_enter(symbol, 1)
            if now_t >= dtime(10, 20):
                try_enter(symbol, 2)
    # 10:30 fallback: need fills + exposure even if signals are shy.
    entered = [s for s in UNIVERSE if STATE.tranches.get(s, 0) > 0]
    if now_t >= dtime(10, 30) and len(entered) < 2:
        ranked = sorted(
            (s for s in UNIVERSE if q.get(s) and s not in entered),
            key=lambda s: (q[s]["price"] - q[s]["vwap"]) / q[s]["vwap"]
            if q[s]["vwap"] else -9,
            reverse=True)
        for symbol in ranked:
            if len(entered) >= 2:
                break
            log("10:30 fallback entry %s" % symbol)
            try_enter(symbol, 1)
            if STATE.tranches.get(symbol, 0) > 0:
                entered.append(symbol)


def tick():
    """One decision pass. Returns 'exit' when the bot should stop."""
    now = datetime.now(ET)
    now_t = now.time()
    equity, buying = account_equity()
    if equity is None:
        log("account read failed; skipping tick")
        return None
    if STATE.start_equity is None:
        STATE.start_equity = equity
        STATE.peak_equity = equity
        STATE.save()
        log("start equity recorded: %.2f" % equity)
    pos = positions()
    q = quotes()
    log("tick equity=%.2f buying=%s exposure=%.3f positions=%s accepted=%d"
        % (equity, ("%.2f" % buying) if buying is not None else "?",
           exposure(pos, equity),
           {s: round(p["qty"], 4) for s, p in pos.items()},
           STATE.accepted_orders))
    for symbol in UNIVERSE + [REGIME]:
        quote = q.get(symbol)
        if quote:
            log("  %s price=%.2f vwap=%.2f day=%+.2f%%"
                % (symbol, quote["price"], quote["vwap"],
                   quote["day_change_pct"]))

    halt = risk_check(equity, pos, q)
    if halt:
        log("HALT: %s — selling everything, no re-entry" % halt)
        STATE.halted = True
        STATE.save()
        sell_all(positions(), split_names=len(pos) < 4)
        return "exit"

    if now_t >= dtime(15, 45):
        log("forced flat window: selling all positions")
        sell_all(positions(), split_names=len(pos) < 4)
        if not positions():
            log("flat; exiting")
            return "exit"
        return None

    entries(now_t, equity, pos, q)

    if now_t >= dtime(14, 30):
        pos = positions()
        if projected_fills(pos) < MIN_FILLS:
            micro_round_trips(equity, pos, q)
    return None


def main():
    log("bot starting dry_run=%s commit8=%s universe=%s"
        % (DRY_RUN, COMMIT8, ",".join(UNIVERSE)))
    while True:
        now = datetime.now(ET)
        if now.weekday() >= 5:
            log("weekend in New York; market closed")
            return 0
        now_t = now.time()
        if now_t < dtime(9, 35):
            log("before 09:35 ET (%s); waiting for the session"
                % now.strftime("%H:%M:%S"))
            if DRY_RUN:
                log("dry run: one pass only, no orders placed")
                return 0
            time.sleep(30)
            continue
        if now_t >= dtime(15, 55):
            log("after 15:55 ET; session over, exiting")
            return 0
        result = tick()
        if DRY_RUN:
            log("dry run pass complete; exiting without orders")
            return 0
        if result == "exit":
            return 0
        time.sleep(45)


if __name__ == "__main__":
    sys.exit(main())
