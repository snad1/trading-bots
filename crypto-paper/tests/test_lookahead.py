#!/usr/bin/env python3
"""Lookahead / causality tests for the v0.7 paper arms (A control, B R2 stop-entry, C R3 filter).

The invariant: a decision taken at time T must be a function of bars that closed at or before T.
Two independent ways of testing it, on real Binance 1m data:

  1. truncation  -- run the engine on the full series and on the series cut at T; every trade that
                    both close before T must be identical.
  2. perturbation -- corrupt every 1m bar after T (scale + noise, o/h/l/c kept consistent) and
                    assert every trade that closes before T is unchanged.  This is the version that
                    catches a filter/stop-trigger reading a future bar (e.g. an ATR20 or a leg
                    extreme taken from tomorrow).

Plus arm-specific invariants: A is untouched by the wrapper (relaxing the R3 thresholds turns C
into A), B's fills sit one spread beyond the confirmation extreme and inside the 3-bar window,
and C only takes legs that really pass (a), (b), (c).

Run:  /opt/crypto-paper/venv/bin/python -m unittest discover -s tests -v
"""
import os
import sys
import unittest

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, BASE)
import paper as PP                                   # noqa: E402

SYM = 'BTCUSDT'
SCEN = 'cfd'
NBARS = None         # use the whole 1m cache (~32 days) so every arm has a sample
FUT = 6000           # bars kept after the cutoff as "the future" (~4 days)
ARMS = ('A', 'B', 'C')

import warnings                                                      # noqa: E402
warnings.simplefilter('ignore')      # pandas 3.1 tz deprecation noise from engine.py internals


def wilder_atr(h, l, c, n=20):
    """Independent Wilder ATR20 (same maths as engine.atr, separate code)."""
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    a = np.full(len(tr), np.nan)
    if len(tr) >= n:
        a[n - 1] = tr[:n].mean()
        for i in range(n, len(tr)):
            a[i] = (a[i - 1] * (n - 1) + tr[i]) / n
    return a


def load(sym=SYM, n=NBARS):
    p = os.path.join(BASE, 'data', f'{sym}_m1.pkl')
    if not os.path.exists(p):
        raise unittest.SkipTest(f'no 1m cache at {p}')
    df = pd.read_pickle(p)
    df.index = pd.to_datetime(df.index, utc=True)
    df = df.sort_index()[['o', 'h', 'l', 'c']]
    if n:
        df = df.tail(n)
    if len(df) < 20000:
        raise unittest.SkipTest(f'only {len(df)} m1 bars available')
    return df


def perturb_after(df, cut):
    """"the future": every bar from `cut` on is scaled and noised, keeping o<=h, l<=o/c<=h."""
    out = df.copy()
    fut = out.index >= cut
    rng = np.random.default_rng(7)
    m = 1.10 + 0.20 * rng.random(int(fut.sum()))          # uniform +10% .. +30%
    h = out.loc[fut, 'h'].values * m
    l = out.loc[fut, 'l'].values / m
    c = np.sqrt(h * l) * (1 + 0.02 * rng.standard_normal(int(fut.sum())))
    o = np.sqrt(h * l) * (1 + 0.02 * rng.standard_normal(int(fut.sum())))
    out.loc[fut, 'h'] = np.maximum.reduce([h, l, c, o])
    out.loc[fut, 'l'] = np.minimum.reduce([h, l, c, o])
    out.loc[fut, 'c'] = c
    out.loc[fut, 'o'] = o
    assert (out.h >= out[['o', 'c']].max(axis=1) - 1e-9).all()
    assert (out.l <= out[['o', 'c']].min(axis=1) + 1e-9).all()
    return out


def sig(df):
    """Decision signature of a trade list -- everything that a decision fixes."""
    return [(str(r['signal_ts']), str(r['fill_ts']), r['d'], round(float(r['entry']), 6),
             round(float(r['sl']), 6), round(float(r['tp']), 6), round(float(r['R']), 6))
            for _, r in df.iterrows()]


class Lookahead(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m1 = load()
        cls.cut = cls.m1.index[-FUT]
        cls.cut64 = cls.cut.tz_convert('UTC').tz_localize(None).to_datetime64().astype('datetime64[ns]')
        cls.trunc = cls.m1[cls.m1.index < cls.cut]
        cls.pert = perturb_after(cls.m1, cls.cut)

    # ---------- 1. detection is causal ----------
    def test_detection_causal(self):
        """prepare_scenario on truncated data must not change any event before the cutoff."""
        full = PP.prepare_scenario(self.m1, SYM, SCEN)[4]
        tr = PP.prepare_scenario(self.trunc, SYM, SCEN)[4]
        keep = lambda evs: [(str(e['ts']), e['d'], e['type'], e['kind'], round(e['sl'], 6),
                             round(e['bar_hi'], 6), round(e['bar_lo'], 6), e['leg_ext'], tuple(e['r3']))
                            for e in evs if np.datetime64(e['ts']) < self.cut64]
        self.assertEqual(keep(full), keep(tr))
        self.assertGreater(len(keep(tr)), 0, 'no events before the cutoff -- test would be vacuous')

    # ---------- 2. truncation ----------
    def test_truncation(self):
        for arm in ARMS:
            with self.subTest(arm=arm):
                a = PP.replay(self.m1, SYM, SCEN, arm=arm, end_ts=self.cut64)
                b = PP.replay(self.trunc, SYM, SCEN, arm=arm, end_ts=self.cut64)
                a = a[a['exit_ts'] < self.cut64] if len(a) else a
                b = b[b['exit_ts'] < self.cut64] if len(b) else b
                self.assertEqual(sig(a), sig(b), f'arm {arm}: truncating the future changed earlier trades')

    # ---------- 3. perturbation (the real lookahead test) ----------
    def test_perturbation(self):
        safe = np.timedelta64(60, 'm')
        for arm in ARMS:
            with self.subTest(arm=arm):
                a = PP.replay(self.m1, SYM, SCEN, arm=arm)
                b = PP.replay(self.pert, SYM, SCEN, arm=arm)
                lim = self.cut64 - safe              # 60 min > the 45 min R2 entry window
                if len(a):
                    a = a[(a['exit_ts'] < self.cut64) & (a['signal_ts'] <= lim)]
                if len(b):
                    b = b[(b['exit_ts'] < self.cut64) & (b['signal_ts'] <= lim)]
                self.assertEqual(sig(a), sig(b),
                                 f'arm {arm}: perturbing future bars changed earlier trades')
                if len(a) == 0:
                    self.assertEqual(len(b), 0)

    # ---------- 4. arm A is the frozen control ----------
    def test_arm_a_untouched(self):
        """With the R3 thresholds relaxed, arm C must reproduce arm A exactly: the wrapper may only
        add the pre-registered filter/trigger, never alter the frozen detection or the A path."""
        old = (PP.R3_K, PP.R3_MAX_BAR_X, PP.R3_CH_MAX)
        try:
            PP.R3_K, PP.R3_MAX_BAR_X, PP.R3_CH_MAX = 1e9, 1e9, 10 ** 9
            a = PP.replay(self.m1, SYM, SCEN, arm='A')
            c = PP.replay(self.m1, SYM, SCEN, arm='C')
        finally:
            PP.R3_K, PP.R3_MAX_BAR_X, PP.R3_CH_MAX = old
        self.assertEqual(sig(a), sig(c))
        # and with the real thresholds C is a strict subset of A's signals
        c2 = PP.replay(self.m1, SYM, SCEN, arm='C')
        self.assertLessEqual(len(c2), len(a))
        if len(c2):
            self.assertTrue(set(c2['signal_ts']).issubset(set(a['signal_ts'])))

    # ---------- 5. R3 filter really is the pre-registered one ----------
    def test_r3_filter_invariants(self):
        P, S, BE, M, evs = PP.prepare_scenario(self.m1, SYM, SCEN)
        ema20 = pd.Series(P['c']).ewm(span=20, adjust=False).mean().values
        atr20 = wilder_atr(P['h'], P['l'], P['c'], 20)
        c = PP.replay(self.m1, SYM, SCEN, arm='C')
        self.assertGreater(len(c), 0, 'arm C took no trade in this window -- vacuous')
        for _, r in c.iterrows():
            a, b, d = int(r['leg_ext']), int(r['t_ev']), int(r['d'])
            origin = P['l'][a] if d == 1 else P['h'][a]
            # (a) the leg started near the mean
            self.assertLessEqual(abs(origin - ema20[a]), 1.5 * atr20[a] + 1e-9,
                                 'C took a leg that started extended from EMA20')
            # (b) no climax bar in the leg
            for k in range(a, b + 1):
                self.assertLessEqual(P['h'][k] - P['l'][k], 3.0 * atr20[k] + 1e-9,
                                     f'C took a leg with a climax bar at {k}')
            # (c) no micro-channel of 10+ same-direction bars
            dirs = np.sign(P['c'][a:b + 1] - P['o'][a:b + 1])
            run = best = 1
            for i in range(1, len(dirs)):
                run = run + 1 if (dirs[i] != 0 and dirs[i] == dirs[i - 1]) else 1
                best = max(best, run)
            self.assertLess(best, 10, 'C took a micro-channel leg')
        # the reject path is exercised
        self.assertGreater(c.attrs['funnel'].get('r3_reject', 0), 0, 'R3 never rejected anything')

    # ---------- 6. R2 stop-entry mechanics ----------
    def test_r2_stop_mechanics(self):
        a = PP.replay(self.m1, SYM, SCEN, arm='A')
        b = PP.replay(self.m1, SYM, SCEN, arm='B')
        sp = PP.SPREAD_PX[SYM]
        self.assertLessEqual(len(b), len(a))
        for _, r in b.iterrows():
            d, trig = int(r['d']), float(r['trig'])
            # entry is one spread beyond the confirmation extreme, never worse than the bar open
            if d == 1:
                self.assertGreaterEqual(float(r['entry']), trig + sp - 1e-9)
            else:
                self.assertLessEqual(float(r['entry']), trig - sp + 1e-9)
            # the stop was live for exactly 3 M15 bars at most
            wait = (np.datetime64(r['fill_ts']) - np.datetime64(r['signal_ts'])) / np.timedelta64(1, 'm')
            self.assertGreaterEqual(wait, 0)
            self.assertLess(wait, PP.R2_VALID_BARS * PP.TF)
        self.assertGreater(b.attrs['funnel'].get('no_trigger', -1), 0,
                           'no stop entry ever expired -- the cancel path is untested')


if __name__ == '__main__':
    unittest.main(verbosity=2)
