# smc: gold/FX MT5 demo bot

`smc_bot.py` runs live as `/opt/mt5/bot/smc_bot.py` (`smc-bot.service`, Windows Python 3.10 under Wine) on
the IC Markets DEMO terminal it shares with `crypto-ic-bot`. Instances: v0.3 `XAUUSD_M10` / `XAUUSD_M15`
(limit orders, `Bot.place`) and v0.5 `XAUUSD_V5_M15`, `EURUSD_V5_M15`, `GBPUSD_V5_M15` (market orders,
`Bot.place_v5`). Summary: `wine python.exe report.py [days]`.

## Min lot on DEMO

Every trade is sized at 0.5% of the balance. On a ~$1.5k account that often rounds below the broker's
`volume_min` (0.01) for gold, and the bot used to skip the trade (`lot 0.0 < min 0.01`).

Now, on a DEMO account only (`account_info().trade_mode` checked at the order, both sizing sites, every
instance), the bot places `volume_min` (rounded up to `volume_step`) when the real risk of that lot is at
most 2% of the balance. Real risk = stop distance x contract size x lots, cross-checked with
`tick_value / tick_size`, the larger taken. Above the cap the trade is skipped with
`...; min lot would risk X% > cap 2.00%`. Any non-demo account skips exactly as before.

- Env: `SMC_MIN_LOT_ON_DEMO=0` turns it off, `SMC_MAX_MINLOT_RISK_PCT` sets the cap (default 2.0).
- The start heartbeat shows `min_lot_on_demo=True max_minlot_risk=2.00%`.
- `order_placed`, `filled` and `closed` events of such trades carry `min_lot_upsized=true`,
  `intended_risk_pct` and `actual_risk_pct`; the `order_placed` reason ends with `MIN-LOT DEMO upsize`.
- `risk_usd` of an upsized trade is the risk actually taken, so `result_R` stays P&L over real risk:
  R statistics are unaffected. P&L in $ is larger than the 0.5% plan for these trades (up to 4x).
- `report.py` keeps them in every total and also lists them on their own, with intended vs actual risk
  and each instance's totals without them.

Same rule as `crypto-ic/bot.py` (`min_lot_upsize`), copied rather than imported: the two bots deploy to
separate directories.

## Tests

From a scratch clone, never `/opt` (fake `MetaTrader5` module, no broker):

```
uv venv --python 3.10 venv && VIRTUAL_ENV=venv uv pip install -r requirements-dev.txt
venv/bin/python -m pytest -q tests
```
