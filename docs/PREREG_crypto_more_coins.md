# PREREG: crypto paper bot, more coins (same rules, more chances)

Written 2026-12-03, BEFORE any backtest of a new coin was run. Committed on its own so the commit
hash proves the order. Nothing below may be changed after the results are seen; any later change
goes into a new, dated section and is reported as a deviation.

## Question

Do the frozen rules that the crypto paper bot runs on BTCUSDT and ETHUSDT behave on other liquid
Binance coins roughly as they do on BTC and ETH? Only coins that pass the rule below are added to
the paper bot. This widens the sample (more chances for the same rules); it does not change the
rules and it is not a search for a better rule.

## Candidates (fixed list, Binance spot USDT pairs)

SOLUSDT, XRPUSDT, BNBUSDT, DOGEUSDT, AVAXUSDT, LINKUSDT, ADAUSDT, LTCUSDT, DOTUSDT, TRXUSDT.

All ten are listed on Binance spot with 1m klines on the public REST endpoint the bot already
uses. 24h quote volume on 2026-12-03 ranged from about 10M USDT (DOT) to 484M USDT (SOL). No
candidate is dropped or added after results.

## Arms (identical to the live instances, no tuning)

Same code path as the live bot: `paper.replay()` on top of the byte-identical `engine.py`,
`engine_v05.py`, `engine_v06.py`. Same parameters: M15 entries, H1 volume-candle bias K=2.0 (life
24 H1 bars), OBR/OBC/BB zones, confirmations engulf/star/wick, SL beyond the OB body, TP 3R, cost
gate SL >= 6 x round-trip cost, 2 losses / 3 trades per UTC day, one position at a time per
instance.

| arm id | live instance key | cost model | entry |
|---|---|---|---|
| T  | `taker`    | taker | v0.6 rules (= arm A) |
| A  | `cfd_v07A` | cfd   | v0.6 rules, control |
| B  | `cfd_v07B` | cfd   | R2 stop entry, one spread beyond the confirmation bar, live 3 M15 bars |
| C  | `cfd_v07C` | cfd   | R3 thrust-not-climax leg filter (k 1.5, 3 x ATR20, channel 10) |

The legacy `cfd` instance runs the same rules as `cfd_v07A`; it is not duplicated for new coins.

## Costs (identical model)

- taker: 0.05% fee + 0.01% slippage per side (0.12% round trip), no spread. Same for every coin.
- cfd: a fixed absolute spread per symbol, no commission, exactly like BTC $7 and ETH $3 today.
  The two live spreads are 0.013% (BTC) and 0.19% (ETH) of the 2026-12-03 price. New coins get
  0.10% of their 2026-12-03 last price, rounded to 2 significant figures, fixed for the whole test:

| symbol | price 2026-12-03 | cfd spread |
|---|---|---|
| SOLUSDT  | 68.02    | 0.068 |
| XRPUSDT  | 0.8664   | 0.00087 |
| BNBUSDT  | 516.98   | 0.52 |
| DOGEUSDT | 0.05563  | 0.000056 |
| AVAXUSDT | 6.224    | 0.0062 |
| LINKUSDT | 8.587    | 0.0086 |
| ADAUSDT  | 0.1391   | 0.00014 |
| LTCUSDT  | 40.09    | 0.040 |
| DOTUSDT  | 0.641    | 0.00064 |
| TRXUSDT  | 0.283    | 0.00028 |

- SL buffer: the frozen code uses `max(2 x spread, BUF_MIN)` with BUF_MIN = 0.30 in price units, a
  gold constant. On BTC and ETH it never binds (2 x spread is 14 and 6). On a coin priced under $1
  it would be a stop wider than the price itself. For new coins BUF_MIN is 0, so the buffer is
  2 x spread, which is what it already is on BTC and ETH. BTC and ETH keep 0.30 (no change).
- Sensitivity (reported, does not decide): cfd spread at 0.19% of price (the ETH ratio).

## Data and windows

- Binance spot 1m klines from `api.binance.com/api/v3/klines`, cached under `$TMPDIR`.
- Primary window W180: signals from 2026-06-06 00:00 UTC to 2026-12-03 00:00 UTC (180 days),
  with 17 days of warm-up bars before it (the same warm-up `backfill.py` uses).
- Secondary window W30: 2026-11-03 00:00 to 2026-12-03 00:00 UTC, the window `backfill.py` uses
  for the live BTC/ETH record. Reported only; too few trades to decide anything.
- Baseline: BTCUSDT and ETHUSDT run through the same script, same windows, same code.
- Trades still open at the end of the window are dropped (as in `replay()`).

## Acceptance rule (per coin, per arm, on W180, fixed now)

A (coin, arm) pair PASSES only if all four hold:

1. at least 15 closed trades;
2. expectancy >= 0.00R per trade;
3. expectancy >= baseline expectancy - 0.10R, where baseline = BTC and ETH trades pooled for the
   same arm and window;
4. max drawdown of the closed-trade R curve (trades ordered by exit time) is no deeper than
   max(12R, 1.5 x the deeper of the BTC and ETH max drawdowns for that arm).

A coin is ADDED if at least one of its arms passes, and it runs only its passing arms. A coin with
no passing arm is not added. 15 trades at a 3R target gives a standard error near 0.4R per trade,
so a pass means "not clearly worse than BTC/ETH", never "has an edge". No model has passed
validation; this test does not change that.

## Correlation guard (live bot, fixed now)

All ten candidates move with BTC, so all are treated as BTC-correlated. Per arm (instance key),
across all symbols:

- at most 2 open or pending paper positions at once (MAX_OPEN_PER_ARM = 2), and
- at most 1 open or pending position per direction (long / short).

BTC and ETH are never blocked by the guard, so their record keeps its meaning; their open
positions do count toward the cap that a new coin sees. A new-coin signal blocked by the guard is
logged as `type=skipped`, `reason=corr_cap: ...` and does not consume the setup's bias. The
backtest reports a pooled portfolio replay with this guard applied, for information only.

## Clarification 2026-12-03, still before any new-coin result was seen

The SL buffer line above says BUF_MIN "never binds" on BTC and ETH. That holds for the cfd arms
only. On the taker arm the spread is 0, so the 0.30 floor does bind there: 0.0006% of the BTC price
and 0.019% of the ETH price. The rule for new coins is unchanged (BUF_MIN 0 on every arm, so the
taker-arm buffer of a new coin is 0); this note only corrects the description of BTC/ETH.

## What gets reported

Per coin per arm: trades, win %, total R, expectancy R, profit factor, max drawdown R, trades per
month, PASS/FAIL against the four checks; the same for the BTC/ETH baselines; W30 and the 0.19%
sensitivity as extra columns; the pooled portfolio with the guard. The goal is 100+ paper trades
that match the backtest, so the report also gives the expected trades per month after adding.
