"""Crypto (Binance spot) adapters for the FROZEN v0.6 M15 rules.

Signal logic is engine.py / engine_v05.py / engine_v06.py, copied byte-identical from
/Users/snad/Documents/SMC-Mentorship/backtest.  This module only adds the venue adapters
that the crypto port needed before (see backtest/crypto/run_crypto.py):

  * Binance klines -> m1 frame with a synthetic ask (spread cost),
  * 24/7 switches: no session window, no flat-at-noon, UTC daily stop,
  * a numpy port of engine.simulate (SL checked before TP inside a bar, gap fills at the open),
  * two cost scenarios run on the same signals:
      - 'taker' : 0.05% taker fee + 0.01% slippage per side  (Binance-like, 0.12% round trip)
      - 'cfd'   : tight CFD spread, no commission (BTC $7, ETH $3, i.e. IC-Markets-like)

Frozen v0.6 parameters (PREREG_v06.md): M15 entries, H1 bias (life 24 H1 bars), K=2.0,
SL beyond the OB body, TP 3R, confirmations engulf | star | wick, cost gate SL >= 6 x costs,
daily stop 2 losses / 3 trades, one position at a time.
"""
import os, sys
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import engine as E            # noqa: E402
import engine_v05 as V        # noqa: E402
import engine_v06 as V6       # noqa: E402

# ---------------- frozen v0.6 config ----------------
TF = 15
K = 2.0
SLMODE = 'ob'
CONFS = ('engulf', 'star', 'wick')
RR = V.RR                     # 3.0
GATE_X = V.GATE_X             # 6.0
BUF_MIN = V.BUF_MIN           # 0.30 (gold-scaled frozen constant, kept for parity)
DAILY_MAX_TRADES = 3
DAILY_MAX_LOSSES = 2
MODE247 = True

# ---------------- cost scenarios ----------------
TAKER_FEE = 0.0005            # per side
SLIP = 0.0001                 # per side
SPREAD_PX = {'BTCUSDT': 7.0, 'ETHUSDT': 3.0,
             # docs/PREREG_crypto_more_coins.md: 0.10% of the 2026-12-03 price, 2 significant figures
             'SOLUSDT': 0.068, 'XRPUSDT': 0.00087, 'BNBUSDT': 0.52, 'DOGEUSDT': 0.000056,
             'AVAXUSDT': 0.0062, 'LINKUSDT': 0.0086, 'ADAUSDT': 0.00014, 'LTCUSDT': 0.040,
             'DOTUSDT': 0.00064, 'TRXUSDT': 0.00028}
# The frozen 0.30 SL-buffer floor is a gold price constant; it never binds on BTC/ETH (2 x spread is
# larger) and would exceed the whole price of a sub-$1 coin, so new coins use 2 x spread alone.
BUF_MIN_PX = {'BTCUSDT': BUF_MIN, 'ETHUSDT': BUF_MIN}
LEGACY_SYMBOLS = ('BTCUSDT', 'ETHUSDT')


def buf_min(symbol):
    return BUF_MIN_PX.get(symbol, 0.0)


def px_decimals(symbol):
    """Decimals for logged prices: 2 for BTC/ETH (unchanged), enough for sub-dollar coins."""
    sp = SPREAD_PX.get(symbol)
    if symbol in LEGACY_SYMBOLS or sp is None:
        return 2
    return max(2, min(8, int(np.ceil(-np.log10(sp))) + 2))

SCEN = {
    # comm_frac = round-trip commission+slippage as a fraction of price; spread_px = absolute ask-bid
    'taker': dict(comm_frac=2 * (TAKER_FEE + SLIP), spread_px=0.0),
    'cfd':   dict(comm_frac=0.0, spread_px=None),          # None -> SPREAD_PX[symbol]
}
SCENARIOS = ('taker', 'cfd')


def scen_params(scen, symbol):
    p = SCEN[scen]
    return p['comm_frac'], (SPREAD_PX[symbol] if p['spread_px'] is None else p['spread_px'])


# ---------------- v0.7 parallel arms (pre-registered, not tuned) ----------------
# A = control: the frozen v0.6 rules, unchanged (this file's detection is untouched).
# B = R2 stop-entry: same setup/confirmation, but instead of a market fill at the confirmation
#     close the entry is a stop one spread beyond the confirmation bar's extreme (high for a
#     long, low for a short), valid for exactly 3 entry-TF (M15) bars; untriggered -> cancel.
# C = R3 thrust-not-climax: arm A entries, but only when the leg that broke structure
#     (a) started within k=1.5 x ATR20 of EMA20 (not already extended),
#     (b) contains no single bar wider than 3 x ATR20,
#     (c) is not a micro-channel of >= 10 consecutive same-direction bars.
R2_VALID_BARS = 3                     # entry-TF (M15) bars the stop entry stays live
R3_K, R3_MAX_BAR_X, R3_CH_MAX = 1.5, 3.0, 10
R3_LEG_CAP = 60                       # safety cap on the leg length, M15 bars
ARM_KIND = {'A': 'control', 'B': 'stop', 'C': 'thrust'}

# the paper matrix: the v0.6 instances ('taker', 'cfd' -- the live record) stay untouched;
# the new arms each get their own balance/state/log stream.  B and C run on cfd only.
INSTANCES = ([dict(key=sc, scen=sc, arm=None) for sc in SCENARIOS]
             + [dict(key=f'cfd_v07{a}', scen='cfd', arm=a) for a in ('A', 'B', 'C')])
INSTANCES_ORDER = tuple(s['key'] for s in INSTANCES)
# new coins never get the legacy 'cfd' instance: it runs the same rules as cfd_v07A
NEW_COIN_KEYS = ('taker', 'cfd_v07A', 'cfd_v07B', 'cfd_v07C')


def arm_accept(arm, e):
    """Setup filter for arm C (R3).  Returns (ok, reason).  A and B accept everything."""
    if ARM_KIND.get(arm or 'A', 'control') != 'thrust':
        return True, ''
    bad = list(e.get('r3') or [])
    return (not bad), ', '.join(bad)


def _ema(x, n=20):
    return pd.Series(x).ewm(span=n, adjust=False).mean().values


def _leg_origins(P):
    """(t_ev, d, setup type) -> bar index where the leg that broke structure started.
    OBR legs start at the MSS protected extreme, OBC legs at the impulse extreme (both are
    engine_v05.structure()'s ext_bar, i.e. already causal)."""
    out = {}
    for ev in P['bos']:
        out[(int(ev['t']), int(ev['d']), 'OBC')] = int(ev['ext_bar'])
    for ev in P['mss']:
        out[(int(ev['t']), int(ev['d']), 'OBR')] = int(ev['ext_bar'])
    return out


def leg_reject(P, t_ev, d, ext_bar, ema20, atr20):
    """R3 filter on the leg ext_bar..t_ev (closed bars only).  Returns rejection reasons."""
    b, a = int(t_ev), int(min(ext_bar, t_ev))
    if b - a > R3_LEG_CAP:
        a = b - R3_LEG_CAP
    a = max(a, 0)
    out = []
    h, l, o, c = P['h'][a:b + 1], P['l'][a:b + 1], P['o'][a:b + 1], P['c'][a:b + 1]
    origin = float(l[0]) if d == 1 else float(h[0])          # where the leg started
    e0, a0 = float(ema20[a]), float(atr20[a])
    if not (np.isfinite(e0) and np.isfinite(a0)) or a0 <= 0:
        out.append('no_atr20')
    elif abs(origin - e0) > R3_K * a0:
        out.append(f'extended {abs(origin - e0) / a0:.2f}ATR')
    at = np.asarray(atr20[a:b + 1], dtype=float)
    rng = h - l
    ok = np.isfinite(at) & (at > 0)
    if ok.any():
        w = float(np.max(rng[ok] / at[ok]))
        if w > R3_MAX_BAR_X:
            out.append(f'climax {w:.1f}xATR')
    dirs = np.sign(c - o)
    run = best = 1
    for i in range(1, len(dirs)):
        run = run + 1 if (dirs[i] != 0 and dirs[i] == dirs[i - 1]) else 1
        best = max(best, run)
    if best >= R3_CH_MAX:
        out.append(f'channel {best}bars')
    return out


# ---------------- 24/7 patches on the frozen engine ----------------
if MODE247:
    # engine_v05.scan() and engine.py.setups() both read these module globals
    E.in_window = (lambda tod, tf: True)
    E.in_arm_zone = (lambda tod, tf: True)


def with_cost(m1, spread_px):
    """Synthetic ask = trade price + spread.  With spread_px=0 this is the raw series."""
    m = m1.copy()
    s = pd.Series(spread_px, index=m.index, dtype='float64') if np.isscalar(spread_px) else spread_px
    for k in 'ohlc':
        m[k + 'a'] = m[k] + s
    return m[['o', 'h', 'l', 'c', 'oa', 'ha', 'la', 'ca']]


class M1x(E.M1):
    """engine.M1 with the 24/7 clock: UTC daily stop, no flat time, no midnight exit."""

    def __init__(self, m1):
        super().__init__(m1)
        n = len(self.ts)
        self.day = m1.index.tz_localize(None).normalize().values.astype('datetime64[D]')
        self.tod = np.zeros(n, int)
        self.next_flat = np.full(n, n)


def simulate(M, ts, d, fill, sl, tp, comm):
    """Port of engine.simulate(market=True) without the session exits: SL is checked before TP
    inside each 1m bar, a bar that opens beyond the level fills at the open (gap), and the
    position runs until SL/TP or the end of data."""
    i = np.searchsorted(M.ts, ts)
    n = len(M.ts)
    if i >= n:
        return None
    xo, xh, xl = (M.bo, M.bh, M.bl) if d == 1 else (M.ao, M.ah, M.al)
    j = None
    lo, W = i, 512
    while lo < n:
        hi = min(n, lo + W)
        if d == 1:
            hs, ht = xl[lo:hi] <= sl, xh[lo:hi] >= tp
        else:
            hs, ht = xh[lo:hi] >= sl, xl[lo:hi] <= tp
        hit = np.flatnonzero(hs | ht)
        if len(hit):
            j = lo + hit[0]
            isl = bool(hs[hit[0]])
            break
        lo = hi
        W *= 4
    if j is None:
        return None
    if isl:
        ex = (min(sl, xo[j]) if d == 1 else max(sl, xo[j])) if j > i else sl
        how = 'SL'
    else:
        ex = (max(tp, xo[j]) if d == 1 else min(tp, xo[j])) if j > i else tp
        how = 'TP'
    pnl = (ex - fill) * d - comm
    return dict(fill_ts=M.ts[i], exit_ts=M.ts[j], fill=fill, exit=ex, how=how,
                R=pnl / abs(fill - sl))


def bias_ok(BE, bts, ts, d, t_struct, consumed_ts):
    """engine_v05._bias_ok, with the consumed set keyed by bias-event timestamp (window rolls)."""
    i = np.searchsorted(bts, ts, side='right') - 1
    if i < 0:
        return None
    e = BE[i]
    if e['d'] != d or ts >= e['exp'] or e['ts'] in consumed_ts:
        return None
    j = i
    while j > 0 and BE[j - 1]['d'] == d and BE[j - 1]['ts'] not in consumed_ts \
            and BE[j - 1]['exp'] >= BE[j]['ts']:
        j -= 1
    if t_struct < BE[j]['ts']:
        return None
    return i


def bias_reason(e):
    return (f"bias={e['d']} {e['kind']} zone={e['zone']:.2f} zkind={e['zkind']} "
            f"bodyx={e['body_x']:.1f} bias_ts={pd.Timestamp(e['ts'])}")


def prepare_scenario(m1w, symbol, scen):
    """Run the frozen detection over an m1 window for one cost scenario.
    Returns P, S, BE, M, events (confirmation candidates in run_config order)."""
    comm_frac, spread_px = scen_params(scen, symbol)
    m1 = with_cost(m1w, spread_px)
    P = V.prepare(m1, TF, N=2)
    if MODE247:
        P['day'] = P['idx'].tz_localize(None).normalize().values.astype('datetime64[D]')
        P['tod'] = np.zeros(len(P['c']), int)
    S = V.setups(P)
    BE = V6.bias_events(m1, K, bias_tf=60)
    M = M1x(m1)

    c, bc, spr = P['c'], P['bclose'], P['spr']
    ema20 = _ema(c)                            # M15 EMA20 for the R3 filter
    atr20 = E.atr(P['h'], P['l'], P['c'], 20)  # M15 ATR20, Wilder (causal)
    legs = _leg_origins(P)
    evs = []
    for si, s in enumerate(S):
        near = s['hi'] if s['d'] == 1 else s['lo']
        ext = legs.get((int(s['t_ev']), int(s['d']), s['type']), int(s['t_ev']))
        r3 = leg_reject(P, s['t_ev'], s['d'], ext, ema20, atr20)
        for j, kind, ext_px in s['confs']:
            if kind not in CONFS:
                continue
            buf = max(2 * spr[j], buf_min(symbol))
            sl = (s['lo'] - buf) if s['d'] == 1 else (s['hi'] + buf)
            evs.append(dict(si=si, j=j, ts=bc[j], d=s['d'], kind=kind, type=s['type'],
                            sl=float(sl), spr=float(spr[j]), atr=float(P['atr'][j]),
                            gate_min=GATE_X * (spr[j] + comm_frac * c[j]),
                            t_ev=s['t_ev'], ta=s['ta'], ob_lo=s['lo'], ob_hi=s['hi'],
                            bar_hi=float(P['h'][j]), bar_lo=float(P['l'][j]), leg_ext=ext, r3=r3,
                            _ord=(j, abs(c[j] - near), -s['ta'], si)))
    evs.sort(key=lambda e: e['_ord'])
    return P, S, BE, M, evs


def stop_fill(M, ts, d, trig, sp):
    """R2 stop entry.  trig = the confirmation bar's extreme (bid high for a long, bid low for a
    short); the paid price is one spread beyond it.  Live for R2_VALID_BARS entry-TF bars after
    the confirmation close.  Returns (bar index, fill price) or None."""
    i = np.searchsorted(M.ts, ts)
    n = len(M.ts)
    lim = ts + np.timedelta64(R2_VALID_BARS * TF, 'm')
    while i < n and M.ts[i] < lim:
        if (d == 1 and M.bh[i] >= trig) or (d == -1 and M.bl[i] <= trig):
            fill = (max(float(trig), float(M.bo[i])) + sp) if d == 1 else \
                   (min(float(trig), float(M.bo[i])) - sp)
            return i, fill
        i += 1
    return None


def simulate_after(M, k, d, fill, sl, tp, comm):
    """Exit walk from the fill bar k (same-bar exits use the level, not the open: the fill was
    intra-bar).  SL is checked before TP inside a bar, as in simulate()."""
    n = len(M.ts)
    if k >= n:
        return None
    xo, xh, xl = (M.bo, M.bh, M.bl) if d == 1 else (M.ao, M.ah, M.al)
    j = None
    lo, W = k, 512
    while lo < n:
        hi = min(n, lo + W)
        if d == 1:
            hs, ht = xl[lo:hi] <= sl, xh[lo:hi] >= tp
        else:
            hs, ht = xh[lo:hi] >= sl, xl[lo:hi] <= tp
        hit = np.flatnonzero(hs | ht)
        if len(hit):
            j = lo + hit[0]
            isl = bool(hs[hit[0]])
            break
        lo = hi
        W *= 4
    if j is None:
        return None
    if isl:
        how = 'SL'
        ex = sl if j == k else (min(sl, xo[j]) if d == 1 else max(sl, xo[j]))
    else:
        how = 'TP'
        ex = tp if j == k else (max(tp, xo[j]) if d == 1 else min(tp, xo[j]))
    pnl = (ex - fill) * d - comm
    return dict(fill_ts=M.ts[k], exit_ts=M.ts[j], fill=fill, exit=ex, how=how,
                R=pnl / abs(fill - sl))


# ---------------- offline replay (backfill) ----------------
def replay(m1w, symbol, scen, start_ts=None, end_ts=None, arm='A'):
    """Sequential replay of the frozen rules over a full m1 window = engine_v05.run_config
    with 24/7 exits.  `arm`: 'A' = the frozen v0.6 control (unchanged code path), 'B' = R2
    stop-entry, 'C' = R3 thrust-not-climax filter.  Returns a DataFrame of trades, in signal
    order."""
    P, S, BE, M, evs = prepare_scenario(m1w, symbol, scen)
    bts = np.array([e['ts'] for e in BE], dtype='datetime64[ns]') if BE else np.array([], dtype='datetime64[ns]')
    comm_frac, sp = scen_params(scen, symbol)
    kind = ARM_KIND.get(arm or 'A', 'control')
    busy = np.datetime64('1970-01-01')
    used, consumed = set(), set()
    daycnt, rows = {}, []
    fun = dict(events=0, before_start=0, bias=0, gate=0, day_stop=0, no_m1=0, no_exit=0, filled=0)
    if kind == 'thrust':
        fun['r3_reject'] = 0
    if kind == 'stop':
        fun['no_trigger'] = 0
    for e in evs:
        si, ts, d = e['si'], e['ts'], e['d']
        if si in used:
            continue
        if start_ts is not None and ts < start_ts:
            fun['before_start'] += 1
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        fun['events'] += 1
        if ts < busy:
            continue
        dkey = P['day'][e['j']]
        nt, nl = daycnt.get(dkey, (0, 0))
        if nt >= DAILY_MAX_TRADES or nl >= DAILY_MAX_LOSSES:
            fun['day_stop'] += 1
            continue
        bi = bias_ok(BE, bts, ts, d, P['bclose'][e['t_ev']], consumed)
        if bi is None:
            fun['bias'] += 1
            continue
        if kind == 'thrust' and e.get('r3'):
            fun['r3_reject'] += 1
            used.add(si)
            continue
        trig = float('nan')
        if kind == 'stop':
            got = stop_fill(M, ts, d, e['bar_hi'] if d == 1 else e['bar_lo'], sp)
            if got is None:                                  # 3 M15 bars elapsed, cancel
                fun['no_trigger'] += 1
                used.add(si)
                consumed.add(BE[bi]['ts'])
                busy = ts + np.timedelta64(R2_VALID_BARS * TF, 'm')
                continue
            k, fill = got
            risk = d * (fill - e['sl'])
            if risk <= 0 or risk < e['gate_min']:
                fun['gate'] += 1
                used.add(si)
                consumed.add(BE[bi]['ts'])
                busy = ts + np.timedelta64(R2_VALID_BARS * TF, 'm')
                continue
            tp = fill + d * RR * risk
            r = simulate_after(M, k, d, fill, e['sl'], tp, comm_frac * fill)
            if r is None:
                fun['no_exit'] += 1
                continue
            fill_ts = M.ts[k]
            trig = float(e['bar_hi'] if d == 1 else e['bar_lo'])
        else:
            i = np.searchsorted(M.ts, ts)
            if i >= len(M.ts) or M.ts[i] != ts:
                fun['no_m1'] += 1
                continue
            fill = float(M.ao[i] if d == 1 else M.bo[i])
            risk = d * (fill - e['sl'])
            if risk <= 0 or risk < e['gate_min']:
                fun['gate'] += 1
                continue
            tp = fill + d * RR * risk
            r = simulate(M, ts, d, fill, e['sl'], tp, comm_frac * fill)
            if r is None:
                fun['no_exit'] += 1
                continue
            fill_ts = M.ts[i]
        fun['filled'] += 1
        busy = r['exit_ts']
        nt += 1
        nl += r['R'] < 0
        daycnt[dkey] = (nt, nl)
        used.add(si)
        consumed.add(BE[bi]['ts'])
        rows.append(dict(instance=f'{symbol}_{scen}', symbol=symbol, scenario=scen, arm=arm,
                         signal_ts=ts, fill_ts=fill_ts, exit_ts=r['exit_ts'], d=d,
                         side='long' if d == 1 else 'short',
                         entry_type=e['type'], confirmation=e['kind'], entry=fill, sl=e['sl'], tp=tp,
                         risk=risk, rr=(tp - fill) * d / risk, R=r['R'], how=r['how'],
                         exit=r['exit'], trig=trig, r3=','.join(e.get('r3') or []),
                         t_ev=int(e['t_ev']), leg_ext=int(e['leg_ext']),
                         bias_reason=bias_reason(BE[bi])))
    df = pd.DataFrame(rows)
    df.attrs['funnel'] = fun
    return df
