#!/usr/bin/env python3
"""More-coins backtest for docs/PREREG_crypto_more_coins.md.

Runs paper.replay() (the live bot's own replay path) per symbol x arm on the preregistered
windows, applies the preregistered acceptance rule, and writes a markdown + JSON result.

Usage:  python research/more_coins_backtest.py --cache $TMPDIR/cp-klines --out ../docs
Data:   Binance spot 1m klines (public REST), cached as <cache>/<SYM>_m1.pkl.
"""
import argparse
import json
import os
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, BASE)
import paper as PP                                  # noqa: E402

BASELINE = ('BTCUSDT', 'ETHUSDT')
CANDIDATES = ('SOLUSDT', 'XRPUSDT', 'BNBUSDT', 'DOGEUSDT', 'AVAXUSDT', 'LINKUSDT', 'ADAUSDT',
              'LTCUSDT', 'DOTUSDT', 'TRXUSDT')
ARMS = {'T': ('taker', 'A'), 'A': ('cfd', 'A'), 'B': ('cfd', 'B'), 'C': ('cfd', 'C')}
END = pd.Timestamp('2026-12-03 00:00', tz='UTC')
W180 = END - pd.Timedelta(days=180)
W30 = END - pd.Timedelta(days=30)
WARM = pd.Timedelta(days=17)
MIN_N, MARGIN_R, DD_FLOOR_R, DD_MULT = 15, 0.10, 12.0, 1.5
MAX_OPEN_PER_ARM = 2
SENS_FRAC = 0.0019                                   # ETH ratio, reported only
PRICE_0312 = {'SOLUSDT': 68.02, 'XRPUSDT': 0.8664, 'BNBUSDT': 516.98, 'DOGEUSDT': 0.05563,
              'AVAXUSDT': 6.224, 'LINKUSDT': 8.587, 'ADAUSDT': 0.1391, 'LTCUSDT': 40.09,
              'DOTUSDT': 0.641, 'TRXUSDT': 0.283}

import warnings                                      # noqa: E402
warnings.simplefilter('ignore')


def fetch(sym, cache):
    p = os.path.join(cache, f'{sym}_m1.pkl')
    t0, t1 = W180 - WARM, END
    if os.path.exists(p):
        df = pd.read_pickle(p)
        if df.index[0] <= t0 + pd.Timedelta(minutes=1) and df.index[-1] >= t1 - pd.Timedelta(minutes=2):
            return df
    import urllib.request
    import urllib.parse
    rows, start, end = [], int(t0.value // 10**6), int(t1.value // 10**6) - 60000
    while start <= end:
        q = urllib.parse.urlencode(dict(symbol=sym, interval='1m', limit=1000, startTime=start, endTime=end))
        for attempt in range(4):
            try:
                with urllib.request.urlopen(f'https://api.binance.com/api/v3/klines?{q}', timeout=30) as r:
                    batch = json.loads(r.read())
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(3 + 5 * attempt)
        if not batch:
            break
        rows += batch
        start = int(batch[-1][0]) + 60000
        time.sleep(0.15)
    df = pd.DataFrame([(pd.Timestamp(int(r[0]), unit='ms', tz='UTC'), float(r[1]), float(r[2]), float(r[3]),
                        float(r[4])) for r in rows], columns=['ts', 'o', 'h', 'l', 'c']).set_index('ts')
    df = df[~df.index.duplicated()].sort_index()
    df = df[df.index < t1]
    df.to_pickle(p)
    return df


def stats(tr):
    """Closed-trade stats in R, ordered by exit time (max drawdown on that curve)."""
    if tr is None or not len(tr):
        return dict(n=0, win=0.0, totR=0.0, expR=0.0, pf=0.0, maxddR=0.0, tpm=0.0)
    tr = tr.sort_values('exit_ts')
    r = tr['R'].values.astype(float)
    cum = np.cumsum(r)
    dd = float(np.min(cum - np.maximum.accumulate(np.r_[0.0, cum])[1:])) if len(r) else 0.0
    dd = min(dd, 0.0)
    loss = -r[r <= 0].sum()
    return dict(n=int(len(r)), win=float((r > 0).mean()), totR=float(r.sum()), expR=float(r.mean()),
                pf=float(r[r > 0].sum() / loss) if loss > 0 else float('inf'), maxddR=dd, tpm=0.0)


def run(df, sym, arm, start, end=END):
    scen, kind = ARMS[arm]
    tr = PP.replay(df, sym, scen, start_ts=np.datetime64(start.tz_localize(None)),
                   end_ts=np.datetime64(end.tz_localize(None)), arm=kind)
    if len(tr):
        tr = tr[tr['exit_ts'] < np.datetime64(end.tz_localize(None))]
    return tr


def accept(st, base, base_dd):
    checks = dict(n=st['n'] >= MIN_N, exp_pos=st['expR'] >= 0.0,
                  vs_base=st['expR'] >= base['expR'] - MARGIN_R,
                  dd=st['maxddR'] >= -max(DD_FLOOR_R, DD_MULT * abs(base_dd)))
    return all(checks.values()), checks


def portfolio(trades_by_arm):
    """Pooled replay with the correlation guard: per arm at most MAX_OPEN_PER_ARM open and one per
    direction; BTC/ETH are never blocked but count toward the cap."""
    out = {}
    for arm, tr in trades_by_arm.items():
        if not len(tr):
            out[arm] = dict(kept=0, skipped=0, totR=0.0, expR=0.0)
            continue
        tr = tr.sort_values('fill_ts')
        open_, kept, skipped = [], [], 0
        for _, r in tr.iterrows():
            open_ = [o for o in open_ if o['exit_ts'] > r['fill_ts']]
            if r['symbol'] not in BASELINE:
                if len(open_) >= MAX_OPEN_PER_ARM or any(o['d'] == r['d'] for o in open_):
                    skipped += 1
                    continue
            open_.append(r)
            kept.append(float(r['R']))
        out[arm] = dict(kept=len(kept), skipped=skipped, totR=float(sum(kept)),
                        expR=float(np.mean(kept)) if kept else 0.0)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cache', default=os.path.join(os.environ.get('TMPDIR', '/tmp'), 'cp-klines'))
    ap.add_argument('--out', default=os.path.join(os.path.dirname(BASE), 'docs'))
    ap.add_argument('--symbols', nargs='*')
    a = ap.parse_args()
    os.makedirs(a.cache, exist_ok=True)
    syms = a.symbols or list(BASELINE + CANDIDATES)
    res, pooled = {}, {arm: [] for arm in ARMS}
    for sym in syms:
        t0 = time.time()
        df = fetch(sym, a.cache)
        res[sym] = {}
        for arm in ARMS:
            tr = run(df, sym, arm, W180)
            st = stats(tr)
            st['tpm'] = st['n'] / (180 / 30.44)
            st30 = stats(tr[tr['signal_ts'] >= np.datetime64(W30.tz_localize(None))] if len(tr) else tr)
            res[sym][arm] = dict(w180=st, w30=st30)
            if len(tr):
                pooled[arm].append(tr.assign(symbol=sym))
        if sym in CANDIDATES:
            keep = dict(PP.SPREAD_PX)
            try:
                PP.SPREAD_PX[sym] = SENS_FRAC * PRICE_0312[sym]
                for arm in ('A', 'B', 'C'):
                    res[sym][arm]['sens'] = stats(run(df, sym, arm, W180))
            finally:
                PP.SPREAD_PX.clear()
                PP.SPREAD_PX.update(keep)
        print(f'{sym}: {len(df)} bars {df.index[0]} .. {df.index[-1]} '
              + ' '.join(f"{arm}={res[sym][arm]['w180']['n']}/{res[sym][arm]['w180']['expR']:+.3f}" for arm in ARMS)
              + f' ({time.time() - t0:.0f}s)', flush=True)

    base = {}
    for arm in ARMS:
        parts = [p for p in pooled[arm] if p['symbol'].iloc[0] in BASELINE]
        base[arm] = stats(pd.concat(parts) if parts else None)
        base[arm]['tpm'] = base[arm]['n'] / (180 / 30.44)
        base[arm]['dd_worst'] = min(res[s][arm]['w180']['maxddR'] for s in BASELINE if s in res)
    verdict = {}
    for sym in syms:
        if sym in BASELINE:
            continue
        verdict[sym] = {}
        for arm in ARMS:
            ok, checks = accept(res[sym][arm]['w180'], base[arm], base[arm]['dd_worst'])
            verdict[sym][arm] = dict(passed=ok, checks=checks)

    passing = {s: [arm for arm in ARMS if verdict[s][arm]['passed']] for s in verdict}
    added = {s: v for s, v in passing.items() if v}
    pf_all = {arm: pd.concat(pooled[arm]) if pooled[arm] else pd.DataFrame() for arm in ARMS}
    pf_add = {arm: pd.concat([p for p in pooled[arm] if p['symbol'].iloc[0] in BASELINE
                              or arm in added.get(p['symbol'].iloc[0], [])])
              if pooled[arm] else pd.DataFrame() for arm in ARMS}
    port = dict(all_candidates=portfolio(pf_all), added_only=portfolio(pf_add))
    out = dict(windows=dict(w180=[str(W180), str(END)], w30=[str(W30), str(END)]),
               results=res, baseline=base, verdict=verdict, added=added, portfolio=port)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, 'RESULTS_crypto_more_coins.json'), 'w') as f:
        json.dump(out, f, indent=1, default=float)
    write_md(out, os.path.join(a.out, 'RESULTS_crypto_more_coins.md'))
    print(json.dumps(added))


def fmt(st):
    return (f"{st['n']:3d} | {100 * st['win']:3.0f} | {st['totR']:+7.2f} | {st['expR']:+.3f} | "
            f"{min(st['pf'], 99):5.2f} | {st['maxddR']:6.2f} | {st['tpm']:4.1f}")


def write_md(o, path):
    L = ['# RESULTS: crypto paper bot, more coins', '',
         'Prereg: `docs/PREREG_crypto_more_coins.md` (commit 61da02e, clarification dd50d6e).',
         f"W180 = {o['windows']['w180'][0]} .. {o['windows']['w180'][1]}. Generated by "
         '`crypto-paper/research/more_coins_backtest.py`.', '',
         'Arms: T = taker v0.6, A = cfd v0.7A control, B = cfd R2 stop entry, C = cfd R3 filter.', '',
         '## Baselines (BTC, ETH, pooled), W180', '',
         '| symbol | arm | n | win% | totR | expR | PF | maxDD R | tr/mo | W30 n | W30 expR |',
         '|---|---|---|---|---|---|---|---|---|---|---|']
    for sym in BASELINE:
        for arm in ARMS:
            r = o['results'][sym][arm]
            L.append(f"| {sym} | {arm} | {fmt(r['w180'])} | {r['w30']['n']} | {r['w30']['expR']:+.3f} |")
    for arm in ARMS:
        b = o['baseline'][arm]
        L.append(f"| BTC+ETH | {arm} | {fmt(b)} | | |")
    L += ['', '## Candidates, W180, against the prereg rule', '',
          'Checks: n >= 15; expR >= 0; expR >= baseline expR - 0.10; maxDD within max(12R, 1.5 x worst '
          'BTC/ETH maxDD). Sens = expR at the 0.19% spread (does not decide).', '',
          '| symbol | arm | n | win% | totR | expR | PF | maxDD R | tr/mo | W30 n | W30 expR | sens n | sens expR '
          '| result | failed checks |',
          '|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|']
    for sym, v in o['verdict'].items():
        for arm in ARMS:
            r = o['results'][sym][arm]
            s = r.get('sens')
            failed = ', '.join(k for k, ok in v[arm]['checks'].items() if not ok)
            L.append(f"| {sym} | {arm} | {fmt(r['w180'])} | {r['w30']['n']} | {r['w30']['expR']:+.3f} | "
                     f"{s['n'] if s else ''} | {('%+.3f' % s['expR']) if s else ''} | "
                     f"{'PASS' if v[arm]['passed'] else 'fail'} | {failed} |")
    L += ['', '## Decision', '']
    if o['added']:
        for s, arms in o['added'].items():
            L.append(f"- {s}: added with arm(s) {', '.join(arms)}")
    else:
        L.append('- no candidate passed; no coin is added')
    L += ['', '## Pooled portfolio with the correlation guard (information only)', '',
          '| set | arm | trades kept | skipped by guard | totR | expR |', '|---|---|---|---|---|---|']
    for name, p in o['portfolio'].items():
        for arm, x in p.items():
            L.append(f"| {name} | {arm} | {x['kept']} | {x['skipped']} | {x['totR']:+.2f} | {x['expR']:+.3f} |")
    with open(path, 'w') as f:
        f.write('\n'.join(L) + '\n')


if __name__ == '__main__':
    main()
