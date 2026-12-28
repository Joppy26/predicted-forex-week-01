#!/usr/bin/env python3
"""Live paper forex bot for predicted-forex-week-01 (predicted.gg).

Design notes, in plain terms
----------------------------
The score is annualised MPPM at gamma = 10 over five daily splits.  That
utility function punishes variance roughly (gamma / 2) * sigma^2, so a
heroic leveraged week is scored worse than a quiet, slightly positive one,
and a single liquidation pins the entry to the -100 floor.  Everything
here is therefore deliberately small:

* Per-pair target notional is at most 2% of equity, built in four staged
  tranches of about 0.5% of equity, so no single order is anywhere near
  the race rule that one order may open at most 25% of equity, and margin
  (5-10% of position) stays a rounding error against the account.
* Entries need a trend signal (fast/slow EMA spread plus short momentum)
  to clear a hysteresis band; exits use a tighter band, a take-profit, a
  stop-loss and a maximum holding time, whichever fires first.
* Qualification (>= 10 window fills) is reached with spaced, genuine,
  tiny legs on liquid majors: at most one qualification leg opens per
  spacing interval, each leg is held for a minimum period before it may
  close, legs rotate across symbols, and the bot never crosses its own
  resting orders (it only sends market orders, one direction per symbol,
  and checks positions/open orders first).  No wash trades, no
  self-crossing, no rapid-fire churn.
* Every race order carries client_order_id "mf1.<RACE_COMMIT8>.<n>" with
  a monotonically increasing counter persisted outside the repository
  (default ~/.predicted-forex-week-01/state.json, override BOT_STATE_PATH).
  The counter is reserved and flushed to disk *before* the order is sent,
  so a crash can waste a number but can never reuse one.
* The bot never orders in the daily rollover pause (16:55-17:15 New York),
  during the New Year closure (31 Dec 17:00 New York to 3 Jan 17:00 New
  York), or on a closed weekend, and it flattens everything ahead of the
  deadline (2027-01-04T22:00:00Z, i.e. 17:00 New York) starting 40
  minutes earlier, because no order is taken from 16:55 that day.

Only asset_class "fx" instruments returned by
GET /v1/instruments?asset_class=fx are ever traded.  predicted.gg serves
no quotes, so reference prices come from Kraken's public ticker endpoint
(no key) as a fallback feed; a pair whose price cannot be fetched is
simply skipped that cycle.

Credentials come from the environment (PREDICTED_API_KEY, falling back to
CT_API_KEY) and are never printed or written to the repository.  This is
paper trading only: no real money moves anywhere in this file.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from zoneinfo import ZoneInfo

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker"
NEW_YORK = ZoneInfo("America/New_York")
UTC = timezone.utc

# Race calendar (UTC).  Deadline is Mon 4 Jan 2027 17:00 New York.
DEADLINE = datetime(2027, 1, 4, 22, 0, tzinfo=UTC)
FLATTEN_FROM = DEADLINE - timedelta(minutes=40)
# New Year closure: Thu 31 Dec 2026 17:00 NY -> Sun 3 Jan 2027 17:00 NY.
CLOSED_FROM = datetime(2026, 12, 31, 22, 0, tzinfo=UTC)
CLOSED_UNTIL = datetime(2027, 1, 3, 22, 0, tzinfo=UTC)

# Sizing / risk knobs (fractions of equity unless stated otherwise).
MAX_PAIR_NOTIONAL_FRAC = 0.02      # 2% of equity per pair, hard cap
TRANCHE_FRAC = 0.005               # staged entries of ~0.5% of equity
QUAL_NOTIONAL_FRAC = 0.004         # qualification legs are even smaller
MAX_ORDER_FRAC = 0.05              # self-imposed, far under the 25% rule
TAKE_PROFIT = 0.0035               # +0.35% on the position's price move
STOP_LOSS = 0.0022                 # -0.22%
MAX_HOLD = timedelta(hours=30)
MAX_TRANCHES = 4                   # staged build: 4 x ~0.5% = 2% cap
TRANCHE_SPACING = timedelta(minutes=30)
MIN_HOLD = timedelta(minutes=90)   # qualification legs: genuine holding
QUAL_SPACING = timedelta(hours=2)  # at most one qual leg per interval
MIN_FILLS_TARGET = 12              # aim above the >=10 hard gate
CYCLE_SECONDS = 60

# Liquid majors preferred for qualification legs, in rotation order.
QUAL_PREFERENCE = ("EUR-USD", "GBP-USD", "AUD-USD", "USD-CAD",
                   "USD-CHF", "USD-JPY", "EUR-GBP")


# --------------------------------------------------------------------------
# Calendar guards
# --------------------------------------------------------------------------

def in_rollover_pause(now: datetime) -> bool:
    """True during the daily 16:55-17:15 New York rollover pause."""
    ny = now.astimezone(NEW_YORK)
    minutes = ny.hour * 60 + ny.minute
    return 16 * 60 + 55 <= minutes < 17 * 60 + 15


def market_open(now: datetime) -> bool:
    """True when predicted.gg should accept a forex order at ``now``."""
    now = now.astimezone(UTC)
    if now >= DEADLINE:
        return False
    if CLOSED_FROM <= now < CLOSED_UNTIL:
        return False
    if in_rollover_pause(now):
        return False
    ny = now.astimezone(NEW_YORK)
    # Weekend: closed Fri 17:00 NY through Sun 17:00 NY.
    if ny.weekday() == 5:  # Saturday
        return False
    if ny.weekday() == 6 and ny.hour < 17:  # Sunday before the open
        return False
    if ny.weekday() == 4 and ny.hour >= 17:  # Friday after the close
        return False
    return True


def should_flatten(now: datetime) -> bool:
    """True once we should be closing everything ahead of the deadline."""
    return now.astimezone(UTC) >= FLATTEN_FROM


# --------------------------------------------------------------------------
# Instruments and prices
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Instrument:
    symbol: str                 # e.g. "EUR-USD.KRAKEN"
    min_qty: Decimal
    qty_increment: Decimal
    price_increment: Decimal

    @property
    def pair(self) -> str:
        """The bare pair, e.g. "EUR-USD" (venue suffix stripped)."""
        return self.symbol.split(".", 1)[0]

    @property
    def base(self) -> str:
        return self.pair.split("-", 1)[0]

    @property
    def quote(self) -> str:
        return self.pair.split("-", 1)[1]


def parse_instruments(payload: object) -> list[Instrument]:
    """Extract fx instruments from a GET /v1/instruments response.

    Tolerates the list living at the top level or under a wrapper key, and
    drops anything that is not explicitly asset_class fx when that field
    is present: forex only, no exceptions.
    """
    rows: list = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("instruments", "data", "items", "results"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    out: list[Instrument] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        klass = row.get("asset_class") or row.get("class")
        if klass is not None and str(klass).lower() != "fx":
            continue
        symbol = str(row.get("symbol") or row.get("id") or "").strip()
        if "-" not in symbol:
            continue
        out.append(Instrument(
            symbol=symbol,
            min_qty=Decimal(str(row.get("min_qty") or "0")),
            qty_increment=Decimal(str(row.get("qty_increment") or "0")),
            price_increment=Decimal(str(row.get("price_increment") or "0")),
        ))
    return out


def kraken_pair(symbol: str) -> str:
    """Map "EUR-USD.KRAKEN"/"USD-JPY.MASSIVE_FX" to Kraken's "EURUSD"."""
    return symbol.split(".", 1)[0].replace("-", "")


def fetch_kraken_prices(symbols: list[str], opener=urllib.request.urlopen) -> dict[str, float]:
    """Last-trade prices from Kraken's public ticker, keyed by our symbol.

    A fallback reference feed only.  Any failure returns whatever subset
    succeeded (possibly empty); callers skip pairs without a price.
    """
    if not symbols:
        return {}
    known = {"EURUSD", "GBPUSD", "AUDUSD", "USDCAD", "USDCHF", "USDJPY",
             "EURJPY", "EURGBP"}
    wanted = {kraken_pair(s): s for s in symbols if kraken_pair(s) in known}
    query = urllib.parse.urlencode({"pair": ",".join(sorted(wanted))})
    try:
        with opener(f"{KRAKEN_TICKER}?{query}", timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        try:  # urllib dies through some egress proxies; curl survives
            import subprocess
            proc = subprocess.run(
                ["curl", "-s", "--max-time", "30",
                 "-H", "User-Agent: predicted-race-bot/1.0",
                 f"{KRAKEN_TICKER}?{query}"],
                capture_output=True, text=True, timeout=45)
            payload = json.loads(proc.stdout)
        except Exception:
            return {}
    prices: dict[str, float] = {}
    for kraken_name, row in (payload.get("result") or {}).items():
        # Kraken renames pairs (ZEURZUSD for EURUSD); strip its Z/X marks.
        cleaned = kraken_name.replace("Z", "").replace("X", "")
        match = next((k for k in wanted if cleaned == k or kraken_name.endswith(k)), None)
        if match is None:
            continue
        try:
            prices[wanted[match]] = float(row["c"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return prices


# --------------------------------------------------------------------------
# Signal and sizing (pure functions, unit-tested offline)
# --------------------------------------------------------------------------

def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1)
    acc = values[0]
    for value in values[1:]:
        acc = alpha * value + (1 - alpha) * acc
    return acc


def realised_vol(values: list[float]) -> float:
    """Std-dev of log returns; 0.0 when there is not enough history."""
    if len(values) < 3:
        return 0.0
    rets = [math.log(b / a) for a, b in zip(values, values[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return 0.0
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


def signal(history: list[float]) -> int:
    """+1 long bias, -1 short bias, 0 flat, from EMA spread + momentum.

    Needs at least 14 samples.  The entry band (6 bp of EMA spread) is
    deliberately wide for forex so the bot trades trends, not noise; at
    gamma = 10, churn is a variance tax with no expected edge.
    """
    if len(history) < 14 or history[-1] <= 0:
        return 0
    spread = (ema(history, 5) - ema(history, 13)) / history[-1]
    momentum = (history[-1] - history[-6]) / history[-6] if history[-6] > 0 else 0.0
    score = spread + 0.5 * momentum
    if score > 0.0006:
        return 1
    if score < -0.0006:
        return -1
    return 0


def vol_scale(history: list[float]) -> float:
    """Shrink size when realised volatility is elevated (gamma = 10)."""
    vol = realised_vol(history[-30:])
    if vol <= 0.0004:
        return 1.0
    if vol >= 0.002:
        return 0.25
    # Linear glide between the two anchors.
    return 1.0 - 0.75 * (vol - 0.0004) / (0.002 - 0.0004)


def round_qty(qty: Decimal, inst: Instrument) -> Decimal:
    """Round a quantity down to the instrument's step; 0 if below min."""
    if qty <= 0:
        return Decimal("0")
    step = inst.qty_increment
    if step > 0:
        qty = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    if inst.min_qty > 0 and qty < inst.min_qty:
        return Decimal("0")
    return qty.normalize() if qty == qty.to_integral_value() else qty


def usd_value_per_unit(inst: Instrument, price: float) -> float:
    """Approximate USD value of one unit of base currency.

    Exact when the quote is USD.  For USD-base pairs (USD-JPY, USD-CAD)
    one unit is one dollar by construction.  Crosses (EUR-JPY, EUR-GBP)
    are approximated with the pair price itself, which only feeds a
    conservative sizing cap, never an order price.
    """
    if inst.quote == "USD":
        return price
    if inst.base == "USD":
        return 1.0
    return price


def tranche_qty(equity: float, inst: Instrument, price: float,
                frac: float = TRANCHE_FRAC, scale: float = 1.0) -> Decimal:
    """Quantity for one staged tranche, capped well under every limit."""
    if equity <= 0 or price <= 0:
        return Decimal("0")
    frac = min(frac, MAX_ORDER_FRAC, MAX_PAIR_NOTIONAL_FRAC)
    notional = equity * frac * max(0.0, min(1.0, scale))
    unit = usd_value_per_unit(inst, price)
    if unit <= 0:
        return Decimal("0")
    return round_qty(Decimal(str(notional / unit)), inst)


def can_add_tranche(leg: dict, direction: int, now: datetime) -> bool:
    """True when a trend leg may stage in one more tranche.

    Same direction only (never flip or hedge inside one pair), at most
    MAX_TRANCHES tranches in total so the 2%-of-equity pair cap holds,
    and tranches are spaced so a single noisy hour cannot fill the cap.
    """
    if leg.get("kind") != "trend" or int(leg.get("direction") or 0) != direction:
        return False
    if int(leg.get("tranches") or 1) >= MAX_TRANCHES:
        return False
    last = leg.get("last_tranche_at") or leg.get("opened_at")
    if last and now - datetime.fromisoformat(last) < TRANCHE_SPACING:
        return False
    return True


def exit_reason(direction: int, entry_price: float, price: float,
                opened_at: datetime, now: datetime) -> str | None:
    """Why an open leg should close now, or None to keep holding."""
    if direction == 0 or entry_price <= 0 or price <= 0:
        return None
    move = direction * (price - entry_price) / entry_price
    if move >= TAKE_PROFIT:
        return "take-profit"
    if move <= -STOP_LOSS:
        return "stop-loss"
    if now - opened_at >= MAX_HOLD:
        return "max-hold"
    return None


# --------------------------------------------------------------------------
# Persistent state (outside the repository) and order tagging
# --------------------------------------------------------------------------

def default_state_path() -> Path:
    override = os.environ.get("BOT_STATE_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".predicted-forex-week-01" / "state.json"


@dataclass
class BotState:
    """Counter, fill count and leg bookkeeping, persisted as JSON."""

    path: Path
    counter: int = 0
    fills: int = 0
    last_qual_open: str = ""          # ISO timestamp or ""
    qual_rotation: int = 0
    legs: dict = field(default_factory=dict)  # symbol -> leg record

    @classmethod
    def load(cls, path: Path) -> "BotState":
        state = cls(path=path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return state
        state.counter = int(raw.get("counter") or 0)
        state.fills = int(raw.get("fills") or 0)
        state.last_qual_open = str(raw.get("last_qual_open") or "")
        state.qual_rotation = int(raw.get("qual_rotation") or 0)
        if isinstance(raw.get("legs"), dict):
            state.legs = raw["legs"]
        return state

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "counter": self.counter,
            "fills": self.fills,
            "last_qual_open": self.last_qual_open,
            "qual_rotation": self.qual_rotation,
            "legs": self.legs,
        }, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)  # atomic on POSIX

    def next_client_order_id(self, commit8: str) -> str:
        """Reserve the next mf1.<commit8>.<n> tag and persist it first."""
        commit8 = commit8.strip().lower()
        if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
            raise ValueError("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit")
        self.counter += 1
        self.save()  # reserve before sending: gaps are fine, reuse is not
        return f"mf1.{commit8}.{self.counter}"


def commit8_from_env() -> str:
    value = os.environ.get("RACE_COMMIT8", "").strip()
    if not value:
        raise SystemExit("set RACE_COMMIT8 to the first 8 hex chars of the submitted commit SHA")
    return value


# --------------------------------------------------------------------------
# Qualification planning (pure; the live loop executes the plan)
# --------------------------------------------------------------------------

def qual_leg_due(state: BotState, now: datetime) -> bool:
    """True when another spaced qualification leg may open."""
    if state.fills >= MIN_FILLS_TARGET:
        return False
    if should_flatten(now) or not market_open(now):
        return False
    # Leave room to hold the leg and still close it before flattening.
    if now + MIN_HOLD + timedelta(minutes=30) >= FLATTEN_FROM:
        return False
    if state.last_qual_open:
        last = datetime.fromisoformat(state.last_qual_open)
        if now - last < QUAL_SPACING:
            return False
    return True


def pick_qual_instrument(state: BotState, instruments: list[Instrument],
                         open_symbols: set[str]) -> Instrument | None:
    """Next liquid major in rotation that we are not already holding."""
    by_pair: dict[str, Instrument] = {}
    for inst in instruments:  # prefer the KRAKEN listing when both exist
        current = by_pair.get(inst.pair)
        if current is None or inst.symbol.endswith(".KRAKEN"):
            by_pair[inst.pair] = inst
    ordered = [by_pair[p] for p in QUAL_PREFERENCE if p in by_pair]
    ordered += [i for i in instruments if i not in ordered]
    if not ordered:
        return None
    for offset in range(len(ordered)):
        candidate = ordered[(state.qual_rotation + offset) % len(ordered)]
        if candidate.symbol not in open_symbols:
            return candidate
    return None


# --------------------------------------------------------------------------
# predicted.gg API client (curl transport, key from environment only)

def curl_json(method, url, api_key, body=None):
    """predicted.gg via curl: urllib dies through some egress proxies.

    The Authorization header travels in curl's stdin config, never argv.
    Retries reuse the same body, so a repeated client_order_id is
    idempotent on the venue.
    """
    import subprocess, time
    last = None
    for attempt in range(4):
        lines = [f'url = "{url}"', f'request = "{method}"',
                 f'header = "Authorization: Bearer {api_key}"',
                 'header = "Content-Type: application/json"',
                 'header = "Accept: application/json"',
                 'header = "User-Agent: predicted-race-bot/1.0"',
                 "silent = true", "show-error = true", "max-time = 60"]
        if body is not None:
            payload = json.dumps(body).replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'data = "{payload}"')
        proc = subprocess.run(["curl", "--config", "-", "-w", "\nHTTP_STATUS:%{http_code}"],
                              input="\n".join(lines) + "\n",
                              capture_output=True, text=True, timeout=90)
        out = proc.stdout
        if "HTTP_STATUS:" in out:
            text, _, status = out.rpartition("\nHTTP_STATUS:")
            code = int(status.strip() or 0)
            if 200 <= code < 300:
                return json.loads(text) if text.strip() else {}
            last = RuntimeError(f"HTTP {code}: {text[:400]}")
            if code < 500 and code != 429:
                raise last
        else:
            last = RuntimeError(f"curl rc={proc.returncode} {proc.stderr[:300]}")
        time.sleep(3 * (attempt + 1))
    raise last

# --------------------------------------------------------------------------

class PredictedClient:
    def __init__(self, api_key: str, base: str = API_BASE):
        if not api_key:
            raise SystemExit("set PREDICTED_API_KEY (or CT_API_KEY) in the environment")
        self._key = api_key
        self.base = base.rstrip("/")

    def _call(self, method: str, path: str, body: dict | None = None) -> object:
        return curl_json(method, self.base + path, self._key, body)

    def instruments(self) -> list[Instrument]:
        return parse_instruments(self._call("GET", "/v1/instruments?asset_class=fx"))

    def account(self) -> dict:
        result = self._call("GET", "/v1/account")
        return result if isinstance(result, dict) else {}

    def positions(self) -> list[dict]:
        result = self._call("GET", "/v1/positions")
        if isinstance(result, dict):
            for key in ("positions", "data", "items"):
                if isinstance(result.get(key), list):
                    return result[key]
            return []
        return result if isinstance(result, list) else []

    def place_market(self, inst: Instrument, side: str, qty: Decimal,
                     client_order_id: str) -> dict:
        """One fx market order.  side is "buy" or "sell"."""
        body = {
            "symbol": inst.symbol,
            "asset_class": "fx",
            "side": side,
            "type": "market",
            "qty": format(qty, "f"),
            "time_in_force": "gtc",
            "client_order_id": client_order_id,
        }
        result = self._call("POST", "/v1/orders", body)
        return result if isinstance(result, dict) else {"raw": result}


def equity_of(account: dict) -> float:
    for key in ("equity", "equity_usd", "balance", "cash", "nav"):
        try:
            value = float(account.get(key))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0.0


def position_qty(position: dict) -> float:
    for key in ("qty", "quantity", "size", "amount"):
        try:
            return float(position.get(key))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return 0.0


# --------------------------------------------------------------------------
# Live loop
# --------------------------------------------------------------------------

class ForexBot:
    def __init__(self, client: PredictedClient, state: BotState, commit8: str):
        self.client = client
        self.state = state
        self.commit8 = commit8
        self.history: dict[str, list[float]] = {}

    def _send(self, inst: Instrument, side: str, qty: Decimal, why: str) -> bool:
        if qty <= 0:
            return False
        tag = self.state.next_client_order_id(self.commit8)
        try:
            reply = self.client.place_market(inst, side, qty, tag)
        except Exception as exc:  # refused orders are not fills; log and move on
            print(f"order refused {inst.symbol} {side} {qty} ({why}): {exc}")
            return False
        status = str(reply.get("status") or "").lower()
        filled = status in ("filled", "partially_filled", "closed") or \
            float(reply.get("filled_qty") or 0) > 0
        if filled:
            self.state.fills += 1
        self.state.save()
        print(f"order {tag} {inst.symbol} {side} {qty} ({why}) status={status or 'accepted'}")
        return True

    def cycle(self, now: datetime) -> None:
        instruments = self.client.instruments()
        if not instruments:
            print("no fx instruments listed this cycle")
            return
        prices = fetch_kraken_prices([i.symbol for i in instruments])
        for symbol, price in prices.items():
            hist = self.history.setdefault(symbol, [])
            hist.append(price)
            del hist[:-120]
        equity = equity_of(self.client.account())
        positions = {str(p.get("symbol")): p for p in self.client.positions()
                     if position_qty(p) != 0}
        by_symbol = {i.symbol: i for i in instruments}

        if should_flatten(now):
            self._flatten(positions, by_symbol, now)
            return
        if not market_open(now):
            print(f"market closed/paused at {now.isoformat()}; holding")
            return
        if equity <= 0:
            print("equity unknown; not sizing any order this cycle")
            return

        self._manage_legs(positions, by_symbol, prices, now)
        self._maybe_qual_leg(instruments, positions, prices, equity, now)
        self._maybe_trend_entries(instruments, positions, prices, equity, now)

    def _flatten(self, positions: dict, by_symbol: dict, now: datetime) -> None:
        if not market_open(now) and now < DEADLINE and in_rollover_pause(now):
            return  # cannot order in the pause; retry next cycle
        for symbol, position in positions.items():
            inst = by_symbol.get(symbol)
            qty = position_qty(position)
            if inst is None or qty == 0:
                continue
            side = "sell" if qty > 0 else "buy"
            self._send(inst, side, round_qty(Decimal(str(abs(qty))), inst)
                       or Decimal(str(abs(qty))), "flatten-before-deadline")
            self.state.legs.pop(symbol, None)
        self.state.save()

    def _manage_legs(self, positions: dict, by_symbol: dict,
                     prices: dict, now: datetime) -> None:
        for symbol, leg in list(self.state.legs.items()):
            position = positions.get(symbol)
            inst = by_symbol.get(symbol)
            price = prices.get(symbol)
            if position is None:
                self.state.legs.pop(symbol, None)  # already flat
                continue
            if inst is None or not price:
                continue
            opened = datetime.fromisoformat(leg["opened_at"])
            reason = exit_reason(int(leg["direction"]), float(leg["entry_price"]),
                                 price, opened, now)
            # Qualification legs are held genuinely: TP/SL may cut them,
            # but a plain time exit waits for the minimum hold.
            if reason == "max-hold" and now - opened < MIN_HOLD:
                reason = None
            if reason is None:
                continue
            qty = position_qty(position)
            side = "sell" if qty > 0 else "buy"
            if self._send(inst, side, Decimal(str(abs(qty))), f"exit:{reason}"):
                self.state.legs.pop(symbol, None)
        self.state.save()

    def _maybe_qual_leg(self, instruments, positions, prices, equity, now) -> None:
        if not qual_leg_due(self.state, now):
            return
        inst = pick_qual_instrument(self.state, instruments, set(positions))
        if inst is None:
            return
        if inst.symbol not in prices:
            priced = [i for i in instruments if i.symbol in prices]
            inst = pick_qual_instrument(self.state, priced, set(positions))
            if inst is None:
                return
        hist = self.history.get(inst.symbol, [])
        direction = signal(hist) or 1  # follow trend if any, else long major
        qty = tranche_qty(equity, inst, prices[inst.symbol],
                          frac=QUAL_NOTIONAL_FRAC, scale=vol_scale(hist))
        side = "buy" if direction > 0 else "sell"
        if self._send(inst, side, qty, "qualification-leg"):
            self.state.last_qual_open = now.isoformat()
            self.state.qual_rotation += 1
            self.state.legs[inst.symbol] = {
                "direction": direction,
                "entry_price": prices[inst.symbol],
                "opened_at": now.isoformat(),
                "kind": "qualification",
            }
            self.state.save()

    def _maybe_trend_entries(self, instruments, positions, prices, equity, now) -> None:
        for inst in instruments:
            price = prices.get(inst.symbol)
            hist = self.history.get(inst.symbol, [])
            if not price:
                continue
            direction = signal(hist)
            if direction == 0:
                continue
            leg = self.state.legs.get(inst.symbol)
            if leg is not None:
                # Staged build-up of an existing trend leg, nothing else:
                # no flipping, no hedging, no adding to qual legs.
                if not can_add_tranche(leg, direction, now):
                    continue
                qty = tranche_qty(equity, inst, price, scale=vol_scale(hist))
                side = "buy" if direction > 0 else "sell"
                if self._send(inst, side, qty, "trend-tranche-add"):
                    leg["tranches"] = int(leg.get("tranches") or 1) + 1
                    leg["last_tranche_at"] = now.isoformat()
                    self.state.save()
                break
            if inst.symbol in positions:
                continue  # a position we did not open: leave it alone
            qty = tranche_qty(equity, inst, price, scale=vol_scale(hist))
            side = "buy" if direction > 0 else "sell"
            if self._send(inst, side, qty, "trend-tranche"):
                self.state.legs[inst.symbol] = {
                    "direction": direction,
                    "entry_price": price,
                    "opened_at": now.isoformat(),
                    "last_tranche_at": now.isoformat(),
                    "tranches": 1,
                    "kind": "trend",
                }
                self.state.save()
            break  # at most one fresh trend entry per cycle: staged, calm


def main() -> int:
    api_key = os.environ.get("PREDICTED_API_KEY") or os.environ.get("CT_API_KEY") or ""
    bot = ForexBot(PredictedClient(api_key),
                   BotState.load(default_state_path()),
                   commit8_from_env())
    print(f"forex bot up; deadline {DEADLINE.isoformat()}; "
          f"state {bot.state.path}; fills so far {bot.state.fills}")
    while datetime.now(UTC) < DEADLINE:
        try:
            bot.cycle(datetime.now(UTC))
        except Exception as exc:  # keep the loop alive across API hiccups
            print(f"cycle error (continuing): {exc}")
        time.sleep(CYCLE_SECONDS)
    print("deadline reached; bot stopping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
