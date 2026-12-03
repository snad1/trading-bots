#!/usr/bin/env python3
"""Summary of the 24/7 crypto paper forward test: the v0.6 instances (live record) and the three
v0.7 parallel arms.

Usage:  python report.py [/opt/crypto-paper/events.jsonl] [--symbol BTCUSDT] [--scen cfd]
                         [--arm v0.7B] [--json]

Reads the 'closed' events and reports, per ARM x symbol x cost model: trades, win rate, total R,
expectancy, profit factor, max drawdown, longest losing streak, trades/month, balance and $ P&L,
plus the trade mix (entry type / confirmation) per arm.  The gate funnel ('signal' / 'filled' /
'skipped -> cost_gate | daily_stop | r3_filter | r2_stop_not_triggered') is reported too, because
it is what decides each arm's sample.

Arm labels: 'v0.6' = the original instances (BTCUSDT_taker, BTCUSDT_cfd, ...), 'v0.7A' = control
(unchanged v0.6 rules), 'v0.7B' = R2 stop-entry, 'v0.7C' = R3 thrust-not-climax.
"""
import argparse, json, os, sys
from collections import Counter, defaultdict
from datetime import datetime

DEFAULT = '/opt/crypto-paper/events.jsonl'
ARMS = ('v0.6', 'v0.7A', 'v0.7B', 'v0.7C')
LEGACY_SYMBOLS = ('BTCUSDT', 'ETHUSDT')      # the sections above the per-coin block cover these only


def tag_sources(rows):
    """Mark each row r['_src'] = 'backfill' or 'live'.  Backfill rows carry source='backfill'
    (newer backfills) or sit between a backfill_start and a backfill_done marker (older ones)."""
    inside = False
    for r in rows:
        t = r.get('type')
        if t == 'backfill_start':
            inside = True
        r['_src'] = 'backfill' if (inside or r.get('source') == 'backfill') else 'live'
        if t == 'backfill_done':
            inside = False
    return rows


def load(path):
    rows, bad = [], 0
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                bad += 1
    return rows, bad


def arm_of(inst):
    """BTCUSDT_cfd_v07B -> 'v0.7B'; BTCUSDT_cfd -> 'v0.6'."""
    if not inst:
        return 'n/a'
    for a in ('A', 'B', 'C'):
        if inst.endswith(f'_v07{a}'):
            return f'v0.7{a}'
    return 'v0.6' if '_v07' not in inst else 'v0.7?'


def streaks(rs):
    best = cur = 0
    for r in rs:
        cur = cur + 1 if r < 0 else 0
        best = max(best, cur)
    return best


def stats(closed, span_days):
    rs = [float(r['result_R']) for r in closed]
    n = len(rs)
    if not n:
        return dict(n=0)
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    cum, peak, dd = 0.0, 0.0, 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    bal = [float(r['balance']) for r in closed if r.get('balance') is not None]
    return dict(n=n, win=len(wins) / n, totR=sum(rs), expR=sum(rs) / n,
                pf=(sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else float('inf'),
                maxddR=dd, streak=streaks(rs), tpm=n / (span_days / 30.44) if span_days else 0.0,
                bal=bal[-1] if bal else None, pnl=(bal[-1] - 10000.0) if bal else None,
                best=max(rs), worst=min(rs))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('path', nargs='?', default=DEFAULT)
    ap.add_argument('--symbol')
    ap.add_argument('--scen', choices=['taker', 'cfd'])
    ap.add_argument('--arm')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    if not os.path.exists(a.path):
        sys.exit(f'no log at {a.path}')

    rows, bad = load(a.path)
    tag_sources(rows)
    closed_all = [r for r in rows if r.get('type') == 'closed' and r.get('result_R') is not None]
    if a.scen:
        closed_all = [r for r in closed_all if r.get('cost_model') == a.scen]
    if a.arm:
        closed_all = [r for r in closed_all if arm_of(r.get('instance')) == a.arm]
    if a.symbol:
        closed_all = [r for r in closed_all if r.get('symbol') == a.symbol]
    core_sym = (lambda s: s == a.symbol) if a.symbol else (lambda s: s in LEGACY_SYMBOLS)
    closed = [r for r in closed_all if core_sym(r.get('symbol'))]
    if not closed and not closed_all:
        sys.exit('no closed trades yet')
    if not closed:
        print('\n(no closed BTC/ETH trades for this filter)')
        coin_block(rows, closed_all, a)
        return

    ts = sorted(pd_ts(r['ts_utc']) for r in closed)
    span = max((max(ts) - min(ts)).total_seconds() / 86400.0, 1.0)

    groups = defaultdict(list)
    for r in closed:
        groups[(arm_of(r.get('instance')), r.get('symbol'), r.get('cost_model') or 'n/a')].append(r)
    # instances that exist in the log but have no closed trade yet (e.g. gate-starved / filtered)
    seen = {(arm_of(r.get('instance')), r.get('symbol'), r.get('cost_model'))
            for r in rows if r.get('instance') and r.get('cost_model')}
    for k in seen - set(groups):
        if not core_sym(k[1]):
            continue
        if a.scen and k[2] != a.scen:
            continue
        if a.arm and k[0] != a.arm:
            continue
        groups[k] = []
    for k in groups:
        groups[k].sort(key=lambda r: pd_ts(r['ts_utc']))

    out = {}
    print('\n=== Crypto paper forward test - v0.6 live + v0.7 parallel arms '
          '(frozen M15, 24/7, Binance spot) ===')
    print(f'log {a.path}   closed trades {len(closed)}   period {min(ts):%Y-%m-%d %H:%M} .. {max(ts):%Y-%m-%d %H:%M}'
          f'  ({span:.1f} days){"   bad lines " + str(bad) if bad else ""}')
    print('arms: v0.6 = original instances | v0.7A = control (v0.6 rules) | '
          'v0.7B = R2 stop-entry | v0.7C = R3 thrust-not-climax')
    hdr = (f"{'arm':6} {'symbol':8} {'cost':6} {'n':>3} {'win%':>5} {'totR':>7} {'expR':>6} {'PF':>5} "
           f"{'maxDD_R':>7} {'Lstrk':>5} {'tr/mo':>6} {'balance':>9} {'pnl$':>9}")
    print('\n' + hdr)
    print('-' * len(hdr))
    order = sorted(groups, key=lambda k: (ARMS.index(k[0]) if k[0] in ARMS else 9, k[1] or '', k[2]))
    for k in order:
        arm, sym, cost = k
        if not groups[k]:
            print(f'{arm:6} {str(sym or ""):8} {cost:6}   0     0    0.00  0.000  0.00    0.00     0   0.00'
                  f'         0      0.00')
            out[f'{arm}_{sym}_{cost}'] = dict(n=0)
            continue
        st = stats(groups[k], span)
        out[f'{arm}_{sym}_{cost}'] = st
        print(f'{arm:6} {str(sym or ""):8} {cost:6} {st["n"]:3d} {100*st["win"]:5.0f} {st["totR"]:7.2f} '
              f'{st["expR"]:6.3f} {st["pf"]:5.2f} {st["maxddR"]:7.2f} {st["streak"]:5d} {st["tpm"]:6.2f} '
              f'{(st["bal"] or 0):9.0f} {(st["pnl"] or 0):9.2f}')

    print('\nby arm (both symbols, all cost models in the arm)')
    for arm in ARMS:
        g = [r for r in closed if arm_of(r.get('instance')) == arm]
        if not g:
            continue
        st = stats(g, span)
        out[f'{arm}_all'] = st
        print(f'{arm:6} {st["n"]:3d} trades  win {100*st["win"]:3.0f}%  totR {st["totR"]:7.2f}  '
              f'expR {st["expR"]:6.3f}  PF {st["pf"]:5.2f}  maxDD {st["maxddR"]:6.2f}R  '
              f'Lstrk {st["streak"]}  {st["tpm"]:5.2f}/mo  ${(st["pnl"] or 0):+.2f}')

    print('\nmix by arm')
    for arm in ARMS:
        g = [r for r in closed if arm_of(r.get('instance')) == arm]
        if not g:
            continue
        print(f'  {arm}:')
        for key, label in (('entry_type', 'entry type'), ('confirmation', 'confirmation'), ('side', 'side')):
            c = Counter(r.get(key) for r in g)
            print(f'    {label:13} ' + '  '.join(f'{k}={v}' for k, v in c.most_common()))

    print('\nfunnel (events since first trade)')
    fun = defaultdict(Counter)
    for r in rows:
        if r.get('type') in ('signal', 'filled', 'skipped', 'closed', 'funnel') and r.get('instance') \
                and (a.symbol or core_sym(r['instance'].split('_')[0])):
            reason = (r.get('reason') or '')
            tag = r['type'] if r['type'] != 'skipped' else 'skipped:' + reason.split(':')[0].split()[0]
            fun[r['instance']][tag] += 1
    for inst in sorted(fun, key=lambda i: (ARMS.index(arm_of(i)) if arm_of(i) in ARMS else 9, i)):
        print(f'  {inst:20} ' + '  '.join(f'{k}={v}' for k, v in sorted(fun[inst].items())))

    out.update(coin_block(rows, closed_all, a))
    if a.json:
        print('\n' + json.dumps(out, indent=1, default=float))


def coin_block(rows, closed_all, a):
    """Per-coin block (every symbol, BTC/ETH included) plus the all-coins total, each split into
    live and backfill trades.  Returns the stats for --json."""
    out = {}
    if not closed_all:
        return out
    ts = sorted(pd_ts(r['ts_utc']) for r in closed_all)
    span = max((max(ts) - min(ts)).total_seconds() / 86400.0, 1.0)
    syms = sorted({r.get('symbol') for r in closed_all if r.get('symbol')},
                  key=lambda s: (s not in LEGACY_SYMBOLS, s))
    print('\nper coin (all arms; live = traded by the running bot, backfill = replayed history)')
    hdr = (f"{'symbol':9} {'src':8} {'n':>3} {'win%':>5} {'totR':>7} {'expR':>6} {'PF':>5} "
           f"{'maxDD_R':>7} {'tr/mo':>6}  arms")
    print(hdr)
    print('-' * len(hdr))

    def line(label, src, g):
        st = stats(g, span)
        arms = Counter(arm_of(r.get('instance')) for r in g)
        print(f'{label:9} {src:8} {st["n"]:3d} {100*st["win"]:5.0f} {st["totR"]:7.2f} {st["expR"]:6.3f} '
              f'{min(st["pf"], 99.0):5.2f} {st["maxddR"]:7.2f} {st["tpm"]:6.2f}  '
              + ' '.join(f'{k}={v}' for k, v in sorted(arms.items())))
        return st

    for sym in syms:
        for src in ('live', 'backfill'):
            g = sorted((r for r in closed_all if r.get('symbol') == sym and r['_src'] == src),
                       key=lambda r: pd_ts(r['ts_utc']))
            if g:
                out[f'coin_{sym}_{src}'] = line(sym, src, g)
    for src in ('live', 'backfill'):
        g = sorted((r for r in closed_all if r['_src'] == src), key=lambda r: pd_ts(r['ts_utc']))
        if g:
            out[f'total_{src}'] = line('TOTAL', src, g)
    caps = Counter(r.get('instance') for r in rows
                   if r.get('type') == 'skipped' and str(r.get('reason') or '').startswith('corr_cap')
                   and (not a.symbol or r.get('symbol') == a.symbol))
    if caps:
        print('skipped by the correlation cap: ' + '  '.join(f'{k}={v}' for k, v in sorted(caps.items())))
    return out


def pd_ts(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00'))
    except Exception:
        return datetime.min


if __name__ == '__main__':
    main()
