#!/usr/bin/env python3
"""Tidekeeper — a drawdown-aware trend bot for the BTC Ledger market.

The bot trades ETH, SOL and RAY quoted in BTC over 288 fifteen-minute steps,
starting from 1 BTC. The score is the final BTC multiplied by one minus the
worst drawdown of the equity curve, so this bot is built around two ideas:

1. Only join a move that is already strong. A weighted multi-horizon momentum
   signal (2h / 8h / 24h log returns) must clear a threshold well above the
   0.6% round-trip fee, the fast EMA must sit above the slow EMA with price
   above the slow EMA, and the asset must be (nearly) the strongest of the
   three. In flat, choppy tape the bot simply keeps its BTC.
2. Size and exits protect the drawdown term. Each position is about 35% of
   equity, total exposure is capped near 75%, at most two positions run at
   once, and a position is closed on a 3.5% trailing stop from its best
   close, a 2.5% stop from entry, or a momentum/EMA trend break. If equity
   drawdown ever exceeds 2.5%, everything is sold and new buys pause for
   48 steps (12 hours) instead of revenge-trading the chop.

Orders fill at the next candle's open with a 0.3% fee and every order is at
least 20% of total holdings, so the bot tracks its own ledger (cash,
quantities, pending orders) with the same integer arithmetic as the market:
a pending order settles when the asset's next line arrives exactly one step
later, and is treated as rejected after a gap.

An entry needs at least one filled trade to be prize-eligible. If no trade
has filled by step 258, the bot buys 20% of the calmest asset (lowest recent
volatility) and sells it on the following step: a one-step, minimum-size
round trip whose expected cost is roughly the 0.12% of equity in fees.

No new trend buys after step 252, so a late entry is not forced to pay both
the buy fee and the end-of-window sale fee for a few steps of exposure.

Protocol: one JSON candle per stdin line, exactly one JSON decision per
stdout line, flushed immediately. Malformed lines are answered "hold".
Standard library only, deterministic, no network, no environment access.
"""

import json
import math
import sys

STEP_MS = 15 * 60_000
UNIT = 10 ** 12            # pBTC per BTC, and quantity units per whole asset
ASSETS = ("ETH", "SOL", "RAY")

# Signal: weighted log returns over 8 / 32 / 96 steps (2h / 8h / 24h).
MOMENTUM_SPANS = (8, 32, 96)
MOMENTUM_WEIGHTS = (0.50, 0.35, 0.15)
ENTRY_SIGNAL = 0.010       # weighted momentum needed to buy
EXIT_SIGNAL = -0.002       # momentum below this (with EMA break) exits
STRONGEST_SLACK = 0.001    # may buy an asset this close to the strongest
EMA_FAST = 12
EMA_SLOW = 48
MIN_HISTORY = 50           # closes needed before the first trend buy

POSITION_PCT = 35          # target size of one position, % of equity
MAX_EXPOSURE = 0.75        # cap on total position value / equity
MAX_POSITIONS = 2
TRAILING_STOP = 0.035      # exit 3.5% below the best close since entry
ENTRY_STOP = 0.025         # exit 2.5% below the entry close
COOLDOWN_STEPS = 16        # steps before re-buying an asset just sold
DRAWDOWN_GUARD = 0.025     # flatten and pause beyond this equity drawdown
GUARD_PAUSE_STEPS = 48
LAST_BUY_STEP = 252        # no new trend buys after this step (of 288)
FALLBACK_STEP = 258        # eligibility trade if nothing has filled by here
FALLBACK_FORCE_STEP = 266  # after this, take any asset for the fallback
FALLBACK_PCT = 20          # minimum order size

HOLD = {"action": "hold"}


class Tidekeeper:
    def __init__(self):
        self.cash = UNIT                       # pBTC
        self.quantity = {a: 0 for a in ASSETS}  # 10^-12 units held
        self.latest_close = {}                 # asset -> pBTC per unit
        self.closes = {a: [] for a in ASSETS}
        self.pending = {}                      # asset -> order dict
        self.positions = {}                    # asset -> entry record
        self.cooldown_until = {a: -1 for a in ASSETS}
        self.guard_until = -1
        self.peak_equity = float(UNIT)
        self.filled_trades = 0
        self.step = -1
        self.last_t = None

    # ----- ledger -------------------------------------------------------
    def equity(self):
        """Total holdings in pBTC: cash plus positions at latest closes.
        Pending buys still count as cash and pending sells as positions,
        matching how the market values total holdings."""
        total = self.cash
        for asset, qty in self.quantity.items():
            if qty and asset in self.latest_close:
                total += qty * self.latest_close[asset] // UNIT
        return total

    def settle_pending(self, asset, t, open_price):
        """Fill or drop the pending order for this asset. It fills at this
        candle's open only if this is exactly the next step; after a gap
        the market rejected it and nothing changed."""
        order = self.pending.pop(asset, None)
        if order is None or t != order["t"] + STEP_MS:
            return
        if order["side"] == "buy":
            spend = order["amount"]
            qty = (spend * 9970 // 10000) * UNIT // open_price
            if qty == 0 or spend > self.cash:
                return
            self.cash -= spend
            self.quantity[asset] += qty
            self.positions[asset] = {
                "entry_step": self.step,
                "entry_close": open_price,
                "peak_close": open_price,
                "fallback": order["fallback"],
            }
            self.filled_trades += 1
        else:
            qty = min(order["amount"], self.quantity[asset])
            if qty == 0:
                return
            gross = qty * open_price // UNIT
            self.cash += gross * 9970 // 10000
            self.quantity[asset] -= qty
            if self.quantity[asset] == 0:
                self.positions.pop(asset, None)
                self.cooldown_until[asset] = self.step + COOLDOWN_STEPS
            self.filled_trades += 1

    def place_buy(self, asset, t, pct, fallback=False):
        spend = self.equity() * pct // 100
        self.pending[asset] = {
            "side": "buy", "t": t, "amount": spend, "fallback": fallback,
        }
        return {"action": "buy", "pct": pct}

    def place_sell_all(self, asset, t):
        record = self.positions.get(asset, {})
        self.pending[asset] = {
            "side": "sell", "t": t, "amount": self.quantity[asset],
            "fallback": bool(record.get("fallback")),
        }
        return {"action": "sell", "pct": 100}

    # ----- signals ------------------------------------------------------
    @staticmethod
    def ema(values, span):
        k = 2.0 / (span + 1)
        result = float(values[0])
        for value in values[1:]:
            result += k * (value - result)
        return result

    def signal(self, asset):
        """Weighted multi-horizon log-return momentum, or None while the
        history is too short to judge."""
        closes = self.closes[asset]
        if len(closes) < MIN_HISTORY:
            return None
        total = 0.0
        weight = 0.0
        for span, w in zip(MOMENTUM_SPANS, MOMENTUM_WEIGHTS):
            if len(closes) > span:
                total += w * math.log(closes[-1] / closes[-1 - span])
                weight += w
        return total / weight if weight else None

    def calmest_asset(self):
        """Asset with the lowest per-step return volatility over the last
        32 closes; used only for the minimum-size eligibility trade."""
        best = None
        best_vol = None
        for asset in ASSETS:
            closes = self.closes[asset][-33:]
            if len(closes) < 10:
                continue
            rets = [math.log(closes[i] / closes[i - 1])
                    for i in range(1, len(closes))]
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
            if best_vol is None or vol < best_vol:
                best, best_vol = asset, vol
        return best

    # ----- decision -----------------------------------------------------
    def decide(self, candle):
        asset = candle["asset"]
        t = candle["t"]
        open_price = candle["open"]
        close = candle["close"]

        if t != self.last_t:
            self.step += 1
            self.last_t = t
        self.settle_pending(asset, t, open_price)
        self.latest_close[asset] = close
        self.closes[asset].append(close)

        equity = self.equity()
        self.peak_equity = max(self.peak_equity, float(equity))
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        # The guard arms on any line, not just a held asset's: lines arrive
        # ETH, SOL, RAY, so without this an unheld asset could still buy
        # earlier in the same step that a held one is being flattened.
        if (drawdown > DRAWDOWN_GUARD and self.positions
                and self.step >= self.guard_until):
            self.guard_until = self.step + GUARD_PAUSE_STEPS
            # Reset the peak reference: equity stays below the old peak
            # after flattening, and measuring from it forever would either
            # halt the bot permanently or sell every re-entry at once.
            # From here the guard watches drawdown from the flattened level.
            self.peak_equity = float(equity)

        # Exits first: a held asset is only ever sold or held.
        record = self.positions.get(asset)
        if record is not None and self.quantity[asset] > 0:
            record["peak_close"] = max(record["peak_close"], close)
            closes = self.closes[asset]
            sig = self.signal(asset)
            trend_break = (
                sig is not None and sig < EXIT_SIGNAL
                and len(closes) > EMA_SLOW
                and self.ema(closes, EMA_FAST) < self.ema(closes, EMA_SLOW)
            )
            guard_hit = drawdown > DRAWDOWN_GUARD
            if (
                # Fallback exits on the very line the buy settled on: the
                # buy filled at this candle's open, so selling now fills at
                # the next open and exposure is exactly one step.
                record["fallback"]
                or close < record["peak_close"] * (1.0 - TRAILING_STOP)
                or close < record["entry_close"] * (1.0 - ENTRY_STOP)
                or trend_break
                or guard_hit
            ):
                return self.place_sell_all(asset, t)
            return HOLD

        # Eligibility fallback: one minimum-size round trip, late and calm.
        if (
            self.filled_trades == 0
            and not self.positions
            and not self.pending
            and self.step >= FALLBACK_STEP
        ):
            pick = self.calmest_asset()
            if asset == pick or self.step >= FALLBACK_FORCE_STEP:
                return self.place_buy(asset, t, FALLBACK_PCT, fallback=True)
            return HOLD

        # Trend entries.
        if self.step > LAST_BUY_STEP or self.step < self.guard_until:
            return HOLD
        if self.step < self.cooldown_until[asset]:
            return HOLD
        open_slots = MAX_POSITIONS - len(self.positions) - sum(
            1 for o in self.pending.values() if o["side"] == "buy")
        if open_slots <= 0:
            return HOLD
        closes = self.closes[asset]
        sig = self.signal(asset)
        if sig is None or sig <= ENTRY_SIGNAL or len(closes) <= EMA_SLOW:
            return HOLD
        signals = [s for s in (self.signal(a) for a in ASSETS)
                   if s is not None]
        if signals and sig < max(signals) - STRONGEST_SLACK:
            return HOLD
        if not (self.ema(closes, EMA_FAST) > self.ema(closes, EMA_SLOW)
                and close > self.ema(closes, EMA_SLOW)):
            return HOLD

        # Size within the exposure cap and the cash actually available
        # (pending buys reserve their spend; keep a 1-point safety margin
        # because same-step fills of other assets are not visible yet).
        position_value = equity - self.cash
        exposure = position_value / equity if equity else 0.0
        reserved = sum(o["amount"] for o in self.pending.values()
                       if o["side"] == "buy")
        cash_pct = int((self.cash - reserved) * 100 // equity) - 1
        pct = min(POSITION_PCT, int((MAX_EXPOSURE - exposure) * 100),
                  cash_pct)
        if pct < 20:
            return HOLD
        return self.place_buy(asset, t, pct)


def parse_candle(line):
    """Return a validated candle dict, or None for anything malformed."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    asset = data.get("asset")
    t = data.get("t")
    if asset not in ASSETS or type(t) is not int:
        return None
    prices = {}
    for key in ("open", "close"):
        value = data.get(key)
        if (not isinstance(value, str) or not value.isascii()
                or not value.isdigit() or len(value) > 20):
            return None
        prices[key] = int(value)
        if prices[key] <= 0:
            return None
    return {"asset": asset, "t": t,
            "open": prices["open"], "close": prices["close"]}


def main():
    bot = Tidekeeper()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace").strip()
        candle = parse_candle(line) if line else None
        decision = bot.decide(candle) if candle is not None else HOLD
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
