# Tidekeeper — strategy

Tidekeeper trades ETH, SOL and RAY quoted in BTC over 288 fifteen-minute
steps, starting from 1 BTC. The score is the final BTC multiplied by one
minus the worst drawdown of the equity curve, so the bot is deliberately
patient: in flat or falling tape it keeps its BTC, and it only joins a move
that is already strong enough to pay the 0.3%-per-trade fees (0.6% round
trip on the traded notional) and still be worth the drawdown risk.

## How it decides

**Signal.** For each asset, a weighted momentum score from log returns of
the BTC-quoted close over 8, 32 and 96 steps (2h / 8h / 24h), weighted
0.50 / 0.35 / 0.15. No trend buy before 50 closes of history.

**Entry.** Buy only when all of these hold:

- momentum signal above 0.010 (well clear of the fee hurdle);
- EMA(12) above EMA(48) and price above EMA(48);
- the asset is the strongest of the three by signal, or within 0.001 of it
  (cross-sectional relative strength — capital follows the leader);
- fewer than two positions open, the asset is not in cooldown, the
  drawdown guard is not pausing buys, and it is step 252 or earlier, so a
  late entry is not forced to pay both the buy fee and the end-of-window
  sale fee for a few steps of exposure.

**Sizing.** About 35% of total equity per position, at most two positions,
total exposure capped near 75% of equity, and never more than the cash
actually available after reserving pending buys (with a 1-point safety
margin, because same-step fills of other assets are not visible yet when
the first line of a step is answered). Orders are whole percents, at least
20% as the rules require.

**Exit.** A position is sold in full (sell 100%) when any of these hits:

- trailing stop: close 3.5% below the best close since entry;
- entry stop: close 2.5% below the entry (fill) price;
- trend break: momentum signal below -0.002 with EMA(12) below EMA(48);
- drawdown guard: equity drawdown from its peak exceeds 2.5% — everything
  is sold and new buys pause for 48 steps (12 hours). The peak reference
  then resets to the flattened equity level, so the guard watches fresh
  drawdown instead of halting the bot forever below an old peak.

After a sale, that asset cools down for 16 steps before it can be re-bought.

**Ledger tracking.** The bot keeps its own exact integer ledger (cash in
pBTC, quantities, pending orders). An order decided on one line settles at
the open of the asset's next line only if that line is exactly one step
later, using the market's own fill arithmetic (0.3% fee floored the same
way); after a gap the order is treated as rejected, as the market does.
Equity for sizing and the guard is cash plus positions at latest closes,
with pending buys still counting as cash.

**Eligibility fallback.** An entry needs at least one filled trade of its
own to be prize-eligible. If nothing has filled by step 258, the bot buys
the minimum 20% of the calmest asset (lowest return volatility over the
last 32 closes) and sells it on the following step — a one-step round trip
whose expected cost is roughly the 0.12% of equity in fees. If that order
is rejected (a missing candle), it retries, and from step 266 it takes any
asset rather than risk finishing with no trade.

## Practice result (not a promise)

On the practice window (288 steps, 2026-12-01 to 2026-12-04), graded with
the kit's own `grade-local`, Tidekeeper scored **1.029118 BTC**
(final 1.044731 BTC, worst drawdown 1.494%, 6 filled trades, 0.849% of
equity paid in fees). For scale on the same window: holding BTC scores
1.000000 but is prize-ineligible (no trade), and the kit's candle-momentum
baseline scores about 0.621 (440 trades, 21.2% drawdown — the fee and
drawdown terms punish churn). The practice window was mostly flat, then
alts rallied hard against BTC in the last quarter; the bot lost a little
in the chop, then held two 35% positions through the rally. The final
window is future data: the same patience that helped here will simply sit
in BTC through a falling or directionless window, apart from the small
fallback round trip.

Parameters were chosen for a plateau, not a peak: entry signal 0.009–0.011
and trailing stop 3.5–4% give near-identical practice results, and the
35% size sits between the calmer 30% and the more aggressive 40% variants.

## Running it

```sh
python3 main.py
```

Reads one JSON candle per line on stdin
(`{"asset":"ETH","t":...,"open":"...","high":"...","low":"...","close":"...","volume":"0"}`,
prices in pBTC per unit) and writes exactly one JSON decision per line on
stdout — `{"action":"hold"}`, `{"action":"buy","pct":N}` or
`{"action":"sell","pct":N}` — flushed immediately, until stdin closes.
Malformed lines are answered `hold`. Python 3 standard library only,
deterministic, no network and no environment access.
