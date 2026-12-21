# THOR 3-Bar Reversal — Versioned Strategies

Each `vN.pine` is a self-contained Pine Script v6 strategy. Paste it into TradingView (Pine Editor → "Add to chart") and run the Strategy Tester to backtest.

## Version map

| Version | Tagline | Core idea | Notable knobs |
|--------:|---------|-----------|---------------|
| **v1** | Baseline | Original v3.3 logic, unchanged. Visual upgrades only. | strict bar 3, 1.25 ATR stop, 2.0 ATR target |
| **v2** | Selective | Higher-quality entries, fewer trades, better R:R. | bar 2 close in lower/upper 40%, bar 3 overruns bar 1, ATR floor, 1.5× volume, 1.0/2.5 ATR |
| **v3** | Trend-Strength | Use trend slope as the quality filter; ride winners further. | EMA + HTF slope required, relaxed bar 3, adaptive target (+1 ATR in strong trend), ATR trailing stop |

## Fixes applied

### 2026-12-01 — early-close session exit (all three versions)

The session-close rule fired only on the first bar **outside** the `0835-1455` window, which on a normal day is the 1455 CT bar. On a US early close the trading day ends *inside* that window and simply runs out of bars, so the rule never fired and any open position was carried into the next session.

Confirmed on **2026-11-27**, whose session ended 11:55 CT. A forced AMD short on that final bar was carried **69 hours** and stopped out on the 2026-11-30 open — **$3.74 per share of pure gap risk** over a closed market.

The rule is now:

```
sessionEnd = useSession and (leftWindow or (inSessionWindow and regularDayEnd))
```

`session.islastbar_regular` catches the real end of the regular session. On a normal day both conditions land on the same bar.

**This fix is a verified no-op on existing results.** Running the v1 short-only logic over the committed 14-session AMD/MU window under both rules gives *identical* signals, trades, exit reasons and P&L on all four source/symbol combinations — so no prior backtest number is invalidated. Re-check with:

```bash
node analysis/qa/verify-session-exit-fix.mjs
```

**Fill timing (2026-12-08).** The session close uses `strategy.close_all(..., immediately=true)`. Without it, TradingView queues the close on the last bar and fills it at the *next* bar's open, which on a regular-hours-only chart is the next session's open, so the gap risk the fix removes would come straight back. `immediately=true` fills at the close of the bar that triggers the exit, matching `verify-session-exit-fix.mjs`. Entries, stops and targets are unaffected. Confirm in TradingView on an early-close day that the "Session Close" fill lands on the 11:55 CT bar, not the next open.

Next US early closes to re-check against: **2026-12-24, 2027-07-02, 2027-11-26**.

### 2026-12-21 — 3-bar pattern could straddle the overnight gap (all three versions)

The pattern reads bar1 = `[i-2]`, bar2 = `[i-1]`, bar3 = `[i]`. Nothing required all three to be in the **same session**, so on an early in-session bar the lookback reached into the previous trading day — describing an overnight **gap**, not an intraday reversal.

Caught on **AMD 2026-12-08T14:35Z**, which was a *cross-source confirmed forward short event on both feeds*:

| bar | timestamp | what it actually was |
|---|---|---|
| bar1 | 2026-12-07T20:55Z | the **previous** session's closing-auction bar |
| bar2 | 2026-12-08T14:30Z | that morning's opening bar |
| bar3 | 2026-12-08T14:35Z | the signal bar |

A **17.7-hour span**, most of it a closed market, with bar1's range set by the closing cross rather than continuous trading.

New input **"Require 3-Bar Pattern Within Session"**, **default ON** (correct):

```
sessionStamp     = time("D")
patternInSession = not requireInSession or (sessionStamp == sessionStamp[1] and sessionStamp == sessionStamp[2])
```

`time("D")` is identical for every bar of one session, so comparing it against its own two previous values *is* the "all three bars in one session" test. Setting the input OFF restores the defect.

> ⚠️ **Unlike the early-close fix, this one changes signal generation.** On the 28-session AMD/MU window it removes exactly one trade per AMD feed — net P&L moves $0.13 and no profit factor changes — but any configuration validated before it should be re-run. Check your tuned config's existing forward events for straddles too: if any straddle, that count is overstated.

```bash
node analysis/qa/check-session-straddle.mjs
```

### 2026-12-01 — optional auction-bar volume baseline (all three versions)

New input **"Exclude Session Last Bar From Vol SMA"**, **default OFF** so existing behaviour is reproduced bar for bar.

The closing-auction bar is roughly 10× a typical 5m bar and stays inside a 20-bar SMA for the first 100 minutes of the *next* session, inflating the volume baseline and suppressing morning signals. Measured on AMD/MU 5m over Nov 2026: median auction bar 4.19M vs 409k for a normal bar on one feed (**10.2×**) but only **4.5×** on another — so the same **Min Volume Multiple** is a materially stricter gate on one feed than the other, which biases any cross-feed comparison.

> ⚠️ If you turn this on, **re-derive Min Volume Multiple per data feed** and re-run the full validation gates (holdout, friction stress, rolling, breadth, forward). Enabling it with the old multiple changes the signal rate without re-validation.

## Reading the chart

Same role colors across all versions — only the title / labels / table change. So you can stack two versions on the same chart and instantly tell them apart.

- **Orange** — EMA (50)
- **Blue** — VWAP
- **Purple** — HTF EMA
- **Red line** (during trade) — active stop
- **Green line** (during trade) — target
- **White line** (during trade) — entry / avg price
- **Yellow line** (v3 only) — ATR trailing stop, once armed
- **Green/red tint** — currently in long / short
- **Green/red triangles** — entry signal bar
- **Labels** — show version, price, SL, TP, R:R
- **Top-right table** — live state of every filter (UP/DN/OK/low) so you can see at a glance why a signal did or did not fire

## Backtest workflow

1. Open TradingView → your symbol + timeframe.
2. Pine Editor → paste `v1.pine` → Save → "Add to chart".
3. Open the **Strategy Tester** panel → screenshot or copy the Overview stats (Net Profit, % Profitable, Profit Factor, Max DD, Avg Trade, # of Trades).
4. Repeat for `v2.pine` and `v3.pine` on the same symbol/timeframe.
5. Drop the numbers back in chat — I'll propose `v4` based on what's actually weak.

### Stats to send back

Per version, this is what I need to tune the next iteration:

```
Symbol / TF:
Date range:
Net Profit:
% Profitable:
Profit Factor:
Max Drawdown:
Avg Trade:
# of Trades:
Largest Losing Trade:
Avg Bars in Winning Trades / Losing Trades:
```

## Ideas for future versions

Already on deck — pick the direction once we see v1/v2/v3 results:

- **v4 Volatility-Regime** — run v2 logic in low-ATR regimes, v3 in high-ATR regimes (auto-switch).
- **v5 Multi-Target** — scale out 50% at 1R, ride the rest with trail.
- **v6 Time-of-Day** — bucket signals by hour, mute the worst-performing buckets.
- **v7 Bar-Pattern-Only** — drop EMA/VWAP/HTF filters to isolate the raw 3-bar edge.

## File layout

```
strategies/thor-3bar-reversal/
  v1.pine    — Baseline (original v3.3, visual upgrades)
  v2.pine    — Selective (stricter signal, better R:R)
  v3.pine    — Trend-Strength (slope-gated, adaptive target, trailing)
  README.md  — this file
```
