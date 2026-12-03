#!/usr/bin/env python3
"""Backfill the crypto paper accounts with the last N days (default 30) of 1m data, applying
exactly the same logic / fills / costs as the live app (paper.replay).

--set legacy (default) : the v0.6 instances (BTCUSDT_taker, BTCUSDT_cfd, ...) -- the live record.
--set v07              : the six v0.7 arm instances (BTCUSDT_cfd_v07A/B/C, ETHUSDT_...).
--set all              : both.

Writes: data/{SYM}_m1.pkl, events.jsonl (filled+closed per trade, per instance) and merges the
touched instance keys into state.json so the live service can continue from them.  Instance keys
that are not in --set are left untouched in state.json.
"""
import argparse, json, os, sys
from datetime import datetime, timezone

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import paper as PP
from app import (SYMBOLS, SYMBOL_SPECS, DATA, EVENTS, STATE, START_BAL, RISK_PCT, ev_line, log, fetch_range,
                 to_frame, save_state, new_inst)


def pick(which, sym=None):
    specs = SYMBOL_SPECS.get(sym, PP.INSTANCES) if sym else PP.INSTANCES
    if which == 'legacy':
        return [s for s in specs if s['arm'] is None]
    if which == 'v07':
        return [s for s in specs if s['arm']]
    return list(specs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=30)
    ap.add_argument('--warm', type=int, default=17)
    ap.add_argument('--set', dest='which', choices=['legacy', 'v07', 'all'], default='legacy')
    ap.add_argument('--symbols', nargs='*', help='subset of the configured symbols (default: all)')
    args = ap.parse_args()
    symbols = [s for s in SYMBOLS if (not args.symbols or s in args.symbols) and pick(args.which, s)]
    specs = pick(args.which)

    os.makedirs(DATA, exist_ok=True)
    now_floor = pd.Timestamp.now(tz='UTC').floor('min')
    start = (now_floor - pd.Timedelta(days=args.days)).floor('D')
    fetch_from = start - pd.Timedelta(days=args.warm)
    log(f'backfill {args.which} {start} .. {now_floor} (warmup from {fetch_from})')

    ev_line(None, 'backfill_start', reason=f'{args.days}d from {start} to {now_floor} '
                                          f'set={args.which} instances={len(specs)} symbols={",".join(symbols)}',
            source='backfill')

    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    for sym in symbols:
        state.setdefault(sym, {})
    summary = []
    for sym in symbols:
        rows = fetch_range(sym, fetch_from - pd.Timedelta(minutes=1), now_floor)
        df = to_frame(rows)
        df = df[df.index < now_floor]
        df = df[~df.index.duplicated()].sort_index()
        df[['o', 'h', 'l', 'c']].tail(46000).to_pickle(os.path.join(DATA, f'{sym}_m1.pkl'))
        log(f'{sym}: {len(df)} m1 bars {df.index[0]} .. {df.index[-1]}')
        dp = PP.px_decimals(sym)
        for spec in pick(args.which, sym):
            scen, arm, key = spec['scen'], spec['arm'], spec['key']
            t0 = datetime.now(timezone.utc)
            tr = PP.replay(df, sym, scen, start_ts=np.datetime64(start.tz_localize(None)),
                           arm=arm or 'A')
            inst = f'{sym}_{key}'
            bal = START_BAL
            rows_out = []
            for _, r in tr.iterrows():
                risk_usd = RISK_PCT * bal
                pnl = float(r['R']) * risk_usd
                ev_line(inst, 'filled', at=pd.Timestamp(r['fill_ts']).tz_localize('UTC'), symbol=sym,
                        side=r['side'], entry=round(float(r['entry']), dp), sl=round(float(r['sl']), dp),
                        tp=round(float(r['tp']), dp), rr=round(float(r['rr']), 3), risk_usd=round(risk_usd, 2),
                        balance=round(bal, 2), cost_model=scen, entry_type=r['entry_type'],
                        confirmation=r['confirmation'], bias_reason=r['bias_reason'], source='backfill',
                        reason=(f'backfill paper fill (spread {PP.scen_params(scen, sym)[1]}, '
                                f'arm {arm or "v0.6"}'
                                + (f', R2 stop {float(r["trig"]):.{dp}f}' if arm == 'B' else '') + ')'))
                bal += pnl
                ev_line(inst, 'closed', at=pd.Timestamp(r['exit_ts']).tz_localize('UTC'), symbol=sym,
                        side=r['side'], entry=round(float(r['entry']), dp), sl=round(float(r['sl']), dp),
                        tp=round(float(r['tp']), dp), rr=round(float(r['rr']), 3), risk_usd=round(risk_usd, 2),
                        result_R=round(float(r['R']), 4), pnl_usd=round(pnl, 2), balance=round(bal, 2),
                        cost_model=scen, entry_type=r['entry_type'], confirmation=r['confirmation'],
                        bias_reason=r['bias_reason'], source='backfill',
                        reason=(f"{r['how']} exit={float(r['exit']):.{dp}f} signal_ts={r['signal_ts']} "
                                f"fill_ts={r['fill_ts']} exit_ts={r['exit_ts']} arm={arm or 'v0.6'}"))
                rows_out.append(dict(R=float(r['R']),
                                     secs=(pd.Timestamp(r['exit_ts']) - pd.Timestamp(r['fill_ts'])).total_seconds()))
            st = new_inst()
            st.update(scen=scen, arm=arm)
            st['balance'] = float(bal)
            st['last_m15_close'] = pd.Timestamp(df.index[-1]).floor('15min').tz_convert('UTC').isoformat()
            state[sym][key] = st
            n = len(tr)
            fun = tr.attrs.get('funnel') or {}
            log(f'  {inst}: funnel {fun}')
            ev_line(inst, 'funnel', symbol=sym, cost_model=scen, source='backfill',
                    reason='gate funnel ' + ' '.join(f'{k}={v}' for k, v in fun.items()))
            if n:
                R = tr['R'].values
                hold = np.median([x['secs'] for x in rows_out]) / 3600
                summary.append((arm or 'v0.6', sym, scen, n, float(R.sum()), float((R > 0).mean()),
                                float(R.mean()), float(hold), bal))
                log(f'  {inst}: {n} trades totR={R.sum():.2f} win={100*(R>0).mean():.0f}% '
                    f'expR={R.mean():.3f} median_hold={hold:.1f}h bal={bal:.0f} '
                    f'({(datetime.now(timezone.utc)-t0).total_seconds():.0f}s)')
            else:
                summary.append((arm or 'v0.6', sym, scen, 0, 0.0, np.nan, np.nan, np.nan, bal))
                log(f'  {inst}: 0 trades')

    save_state(state)
    ev_line(None, 'backfill_done', source='backfill', reason=f"set={args.which} trades: " +
            ', '.join(f'{a}.{s}.{c}={n}' for a, s, c, n, *_ in summary))
    print('\n--- backfill summary ---')
    print(f"{'arm':6} {'symbol':9} {'scen':6} {'n':>3} {'totR':>7} {'win%':>5} {'expR':>6} {'hold_h':>6} {'balance':>8}")
    for a, s, c, n, tr_, w, e, h, b in summary:
        print(f'{a:6} {s:9} {c:6} {n:3d} {tr_:7.2f} {100*w if n else 0:5.0f} {e if n else 0:6.3f} '
              f'{h if n else 0:6.1f} {b:8.0f}')
    print(f'events -> {EVENTS}')


if __name__ == '__main__':
    main()
