# crypto-paper: 24/7 paper forward test of the frozen v0.6 M15 rules + v0.7 parallel arms

BTCUSDT + ETHUSDT (the live record), plus SOLUSDT and XRPUSDT (added 2026-12, see "More coins"),
Binance **spot** data, no venue, no keys. Two paper accounts per BTC/ETH symbol for the original
v0.6 record (`taker` and `cfd`) so both cost models accumulate side by side, plus three v0.7 arms
on `cfd` that collect their own samples in parallel.

## What is frozen / what is venue-specific

| Frozen (engine_v06) | Venue adapter (paper.py) |
|---|---|
| M15 entries, K=2.0 volume-candle bias on **H1** (life 24 H1 bars) | synthetic ask = last price + spread |
| OBR / OBC / BB zones, SLQ arming, tap, 6-bar confirmation window | 24/7 switches: no session window, no flat-at-noon |
| confirmations engulf / star / wick (pin bar) | UTC daily stop instead of NY-day |
| SL beyond the OB body, TP 3R | numpy port of `engine.simulate`: entry at next 1m open, SL before TP in a bar |
| cost gate SL ≥ 6 × round-trip cost | taker 0.05% + 0.01% slippage per side; or a fixed spread per symbol (BTC $7, ETH $3, new coins 0.10% of the 2026-12-03 price) |
| 2 losses / 3 trades per day, one position at a time | 0.5% of a $10,000 paper balance, compounding |

`engine.py`, `engine_v05.py`, `engine_v06.py` are byte-identical copies of
`/Users/snad/Documents/SMC-Mentorship/backtest/*.py`. **The frozen detection is not modified** by
v0.7: the arms are a per-instance wrapper in `paper.py` / `app.py` around it.

## v0.7 parallel arms (pre-registered 2026-11-22, not tuned)

Same detection, same bias, same SL beyond the OB body, same TP 3R, same daily stop, same cost gate,
same cost model (`cfd` only for B and C). Each arm has its **own $10,000 balance, own state, own
daily counters** and logs to the same `events.jsonl` under its own `instance` name.

| arm | instances | difference from v0.6 |
|---|---|---|
| **A** control | `BTCUSDT_cfd_v07A`, `ETHUSDT_cfd_v07A` | none: the v0.6 rules replayed as a clean-slate control |
| **B** R2 stop-entry | `BTCUSDT_cfd_v07B`, `ETHUSDT_cfd_v07B` | instead of a market fill at the confirmation close, a stop entry one spread beyond the confirmation bar's extreme (high for a long, low for a short), live for **exactly 3 M15 bars**, then cancelled |
| **C** R3 thrust-not-climax | `BTCUSDT_cfd_v07C`, `ETHUSDT_cfd_v07C` | arm A entries, but only if the leg that broke structure (a) started within **k = 1.5 × ATR20** of EMA20, (b) has **no bar wider than 3 × ATR20**, (c) is **not a micro-channel of ≥ 10** consecutive same-direction bars (all M15, Wilder ATR20) |

The original v0.6 instances (`BTCUSDT_taker`, `BTCUSDT_cfd`, `ETHUSDT_taker`, `ETHUSDT_cfd`) keep
running untouched: they are the live record and were not re-backfilled.

Pre-registered read rules: **20 trades** per arm × symbol is the keep/stop check (does the arm have
any edge at all?), **60 trades** is a verdict. No parameter changes before that.

## More coins (2026-12, `docs/PREREG_crypto_more_coins.md`, `docs/RESULTS_crypto_more_coins.md`)

The same rules were backtested on ten more Binance coins over 180 days, with the acceptance rule
written and committed first. Passing (coin, arm) pairs run live; nothing else changed.

- Running: `SOLUSDT_cfd_v07A`, `SOLUSDT_cfd_v07B`, `XRPUSDT_cfd_v07A`, `XRPUSDT_cfd_v07B`.
- Config: `CRYPTO_PAPER_SYMBOLS` (default
  `BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A+cfd_v07B,XRPUSDT:cfd_v07A+cfd_v07B`). BTC and ETH always run
  every instance. `CRYPTO_PAPER_SYMBOLS=BTCUSDT,ETHUSDT` brings back the two-coin bot.
- One combined websocket for all symbols; the REST watchdog polls each symbol.
- Correlation guard: per instance key, a new coin may not open when 2 positions (open or
  pending) already exist across symbols, or when one already exists in the same direction. BTC
  and ETH are never blocked but do count. Blocked signals log `type=skipped`,
  `reason=corr_cap: ...` and do not consume the bias.
- A new coin with no 1m cache warms up with 32 days from REST on first start, then trades only
  from that moment (no history is scanned as live).
- `CRYPTO_PAPER_DIR` moves events/state/data (used by tests and dry runs).

## Files

- `app.py`: the service loop: websocket + REST watchdog, M15 build, detection, paper execution.
  One detection pass per (symbol, cost model) per M15 close is shared by A/B/C.
- `paper.py`: crypto adapters + `replay()` (same logic, offline) + the arm config
  (`ARMS`/`INSTANCES`, `stop_fill`, `leg_reject`, spreads per symbol).
- `backfill.py`: populates the last 30 days (default) into `events.jsonl` + `state.json`;
  `--set legacy|v07|all`, `--symbols ...`, merges only the touched instance keys; its events carry
  `source=backfill`.
- `report.py`: summary by arm × symbol × cost model for BTC/ETH (unchanged), plus the mix, the
  gate funnel, and a per-coin block (every symbol, live and backfill apart, and the total).
- `research/more_coins_backtest.py`: the more-coins backtest (Binance REST klines, cached).
- `tests/test_lookahead.py`: truncation + future-perturbation causality tests for arms A/B/C and
  the R2/R3 invariants. `tests/test_more_coins.py`: config, routing, correlation guard, report,
  state compatibility (`venv/bin/python -m unittest discover -s tests -v`).
- `events.jsonl`: one JSON line per event, MT5-bot field names
  (`ts_utc, ts_ny, ts_ghana, instance, type, symbol, side, entry, sl, tp, rr, risk_usd, result_R,
  pnl_usd, balance, reason`) plus `entry_type, confirmation, bias_reason, cost_model`.
- `state.json`: per-instance balance, open position, daily counters, bookkeeping.
- `data/{SYM}_m1.pkl`: rolling 46 000 closed 1m bars (≈3 000 M15, ≈760 H1).

## Data source (verified 2026-11-20)

`wss://stream.binance.com:9443/market/ws` is **404 on spot** (that path is futures-only). The
working endpoint is the combined stream:

    wss://stream.binance.com:9443/stream?streams=btcusdt@kline_1m/ethusdt@kline_1m/solusdt@kline_1m/xrpusdt@kline_1m

`app.py` also tries `:443` and the documented `/market/ws`, verifies ≥2 messages before trusting a
connection, and independently re-feeds every closed 1m bar from
`api.binance.com/api/v3/klines` every 20 s, so a silent socket cannot freeze the book.

## Ops

    systemctl status crypto-paper          # Restart=always, 10 s backoff
    journalctl -u crypto-paper -n 50
    /opt/crypto-paper/venv/bin/python /opt/crypto-paper/report.py            # all arms
    /opt/crypto-paper/venv/bin/python /opt/crypto-paper/report.py --arm v0.7B
    /opt/crypto-paper/venv/bin/python /opt/crypto-paper/report.py --symbol SOLUSDT
    /opt/crypto-paper/venv/bin/python /opt/crypto-paper/backfill.py --set v07
    /opt/crypto-paper/venv/bin/python -m unittest discover -s /opt/crypto-paper/tests -v

Heartbeats: every 30 min per instance (`type=heartbeat`), plus two in the first two minutes after a
restart. `type=skipped` with `reason=cost_gate|daily_stop|r3_filter|r2_stop_not_triggered|corr_cap`
records each arm's gate funnel.

## Known limitation (measured, not a bug)

On Binance-like taker costs the frozen gate needs SL ≥ 6 × 0.12% = **0.72 % of price**; a typical
M15 OB stop is 0.3 to 0.6 %, so almost every BTC setup is gate-rejected (0 trades in the first
30-day backfill, 18 gate rejections). The `cfd` arm is the one with a usable sample. This is the
cost-starvation result predicted in `research/crypto_demo_options.md` §0 / lesson 22. It is also why
the v0.7 arms run on `cfd` only.
