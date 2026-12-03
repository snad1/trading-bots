#!/usr/bin/env python3
"""Tests for the more-coins change (docs/PREREG_crypto_more_coins.md): symbol config parsing,
combined-stream routing, the correlation cap, the per-coin report block and state compatibility.

Every test writes only into a temporary directory (CRYPTO_PAPER_DIR); nothing touches the live
service's events/state/data.

Run:  python -m unittest discover -s tests -v
"""
import contextlib
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, BASE)
import paper as PP                                   # noqa: E402

FIXTURE_STATE = os.environ.get('CRYPTO_PAPER_STATE_SAMPLE') or os.path.join(HERE, 'fixtures',
                                                                            'paper_snapshot_20261203.json')

import warnings                                      # noqa: E402
warnings.simplefilter('ignore')


def load_app(tmp, symbols='BTCUSDT,ETHUSDT'):
    """Import app.py with its home pointed at `tmp` and the given symbol config."""
    env = {'CRYPTO_PAPER_DIR': tmp, 'CRYPTO_PAPER_SYMBOLS': symbols}
    with mock.patch.dict(os.environ, env):
        import app
        return importlib.reload(app)


class TmpHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='cp-test-')
        os.makedirs(os.path.join(self.tmp, 'data'), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def events(self, app):
        if not os.path.exists(app.EVENTS):
            return []
        return [json.loads(x) for x in open(app.EVENTS) if x.strip()]


class ConfigParsing(TmpHome):
    def test_btc_eth_config_runs_every_instance(self):
        app = load_app(self.tmp)
        self.assertEqual(app.SYMBOLS, ('BTCUSDT', 'ETHUSDT'))
        for s in app.SYMBOLS:
            self.assertEqual([x['key'] for x in app.SYMBOL_SPECS[s]], list(PP.INSTANCES_ORDER))

    def test_built_in_default_adds_only_the_passing_coins_and_arms(self):
        app = load_app(self.tmp)
        got = app.parse_symbols(app.DEFAULT_SYMBOLS)
        self.assertEqual(list(got), ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT'])
        for s in ('SOLUSDT', 'XRPUSDT'):
            self.assertEqual([x['key'] for x in got[s]], ['cfd_v07A', 'cfd_v07B'])
        with mock.patch.dict(os.environ, {'CRYPTO_PAPER_DIR': self.tmp}):
            os.environ.pop('CRYPTO_PAPER_SYMBOLS', None)
            app = importlib.reload(app)
        self.assertEqual(app.SYMBOLS, ('BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT'))

    def test_new_coin_with_explicit_arms(self):
        got = load_app(self.tmp).parse_symbols('BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07C+cfd_v07A, xrpusdt')
        self.assertEqual(list(got), ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT'])
        self.assertEqual([x['key'] for x in got['SOLUSDT']], ['cfd_v07A', 'cfd_v07C'])
        self.assertEqual([x['key'] for x in got['XRPUSDT']], list(PP.NEW_COIN_KEYS))

    def test_legacy_symbols_always_present(self):
        got = load_app(self.tmp).parse_symbols('SOLUSDT:cfd_v07A')
        self.assertEqual(set(got), {'SOLUSDT', 'BTCUSDT', 'ETHUSDT'})
        self.assertEqual(len(got['BTCUSDT']), len(PP.INSTANCES))

    def test_rejects_bad_config(self):
        app = load_app(self.tmp)
        for bad in ('FOOUSDT', 'SOLUSDT:cfd', 'SOLUSDT:cfd_v07Z', 'BTCUSDT:cfd_v07A'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    app.parse_symbols(bad)

    def test_env_config_builds_one_combined_stream_and_temp_paths(self):
        app = load_app(self.tmp, 'BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A,DOGEUSDT:cfd_v07B')
        self.assertEqual(app.SYMBOLS, ('BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'DOGEUSDT'))
        url = app.WS_URLS[0]
        self.assertTrue(url.startswith('wss://stream.binance.com:9443/stream?streams='))
        streams = url.split('streams=')[1].split('/')
        self.assertEqual(streams, ['btcusdt@kline_1m', 'ethusdt@kline_1m', 'solusdt@kline_1m',
                                   'dogeusdt@kline_1m'])
        self.assertEqual(app.EVENTS, os.path.join(self.tmp, 'events.jsonl'))
        self.assertEqual(app.STATE, os.path.join(self.tmp, 'state.json'))

    def test_price_decimals(self):
        self.assertEqual(PP.px_decimals('BTCUSDT'), 2)
        self.assertEqual(PP.px_decimals('ETHUSDT'), 2)
        self.assertGreaterEqual(PP.px_decimals('DOGEUSDT'), 6)
        self.assertEqual(PP.buf_min('BTCUSDT'), PP.BUF_MIN)
        self.assertEqual(PP.buf_min('SOLUSDT'), 0.0)


class Routing(TmpHome):
    class FakeBook:
        def __init__(self):
            self.bars = []

        def ingest(self, ts, o, h, l, c, src='ws'):
            self.bars.append((ts, o, h, l, c, src))
            return True

    @staticmethod
    def kmsg(sym, t_ms, closed=True, combined=True):
        k = dict(t=t_ms, s=sym, o='1.0', h='2.0', l='0.5', c='1.5', x=closed)
        body = dict(e='kline', s=sym, k=k)
        return dict(stream=f'{sym.lower()}@kline_1m', data=body) if combined else body

    def test_each_closed_bar_goes_to_its_own_book(self):
        app = load_app(self.tmp, 'BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A')
        books = {s: self.FakeBook() for s in app.SYMBOLS}
        t = 1764720000000
        self.assertEqual(app.route_msg(self.kmsg('SOLUSDT', t), books), 'SOLUSDT')
        self.assertEqual(app.route_msg(self.kmsg('BTCUSDT', t), books), 'BTCUSDT')
        self.assertEqual(app.route_msg(self.kmsg('ETHUSDT', t, combined=False), books), 'ETHUSDT')
        self.assertEqual(len(books['SOLUSDT'].bars), 1)
        self.assertEqual(len(books['BTCUSDT'].bars), 1)
        self.assertEqual(len(books['ETHUSDT'].bars), 1)
        self.assertEqual(books['SOLUSDT'].bars[0][0], pd.Timestamp(t, unit='ms', tz='UTC'))

    def test_open_bars_unknown_symbols_and_control_frames_are_not_ingested(self):
        app = load_app(self.tmp, 'BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A')
        books = {s: self.FakeBook() for s in app.SYMBOLS}
        self.assertEqual(app.route_msg(self.kmsg('SOLUSDT', 1, closed=False), books), 'SOLUSDT')
        self.assertEqual(app.route_msg(self.kmsg('ADAUSDT', 1), books), 'ADAUSDT')
        self.assertIsNone(app.route_msg({'result': None, 'id': 1}, books))
        self.assertTrue(all(not b.bars for b in books.values()))


class CorrelationCap(TmpHome):
    SYMS = 'BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A+cfd_v07B,XRPUSDT:cfd_v07A'

    def state(self, app, opens):
        """opens = {(sym, key): d or (d, pending)}"""
        st = {}
        for sym, specs in app.SYMBOL_SPECS.items():
            st[sym] = {}
            for spec in specs:
                d = app.new_inst()
                d.update(spec)
                st[sym][spec['key']] = d
        for (sym, key), d in opens.items():
            st[sym][key]['pos'] = dict(d=d, entry=None if sym == 'ETHUSDT' else 100.0)
        return st

    def test_same_direction_is_blocked_opposite_allowed(self):
        app = load_app(self.tmp, self.SYMS)
        st = self.state(app, {('BTCUSDT', 'cfd_v07A'): 1})
        self.assertIn('long already open', app.corr_block(st, 'SOLUSDT', 'cfd_v07A', 1))
        self.assertIsNone(app.corr_block(st, 'SOLUSDT', 'cfd_v07A', -1))

    def test_cap_of_two_per_arm_counts_pending(self):
        app = load_app(self.tmp, self.SYMS)
        st = self.state(app, {('BTCUSDT', 'cfd_v07A'): 1, ('ETHUSDT', 'cfd_v07A'): -1})
        for d in (1, -1):
            self.assertIn('>= 2', app.corr_block(st, 'SOLUSDT', 'cfd_v07A', d))

    def test_other_arms_and_unconfigured_symbols_do_not_count(self):
        app = load_app(self.tmp, self.SYMS)
        st = self.state(app, {('BTCUSDT', 'cfd_v07B'): 1, ('ETHUSDT', 'cfd_v07B'): -1})
        self.assertIsNone(app.corr_block(st, 'SOLUSDT', 'cfd_v07A', 1))
        st['LTCUSDT'] = {'cfd_v07A': dict(pos=dict(d=1))}
        self.assertIsNone(app.corr_block(st, 'SOLUSDT', 'cfd_v07A', 1))

    def test_btc_and_eth_are_never_blocked(self):
        app = load_app(self.tmp, self.SYMS)
        st = self.state(app, {('SOLUSDT', 'cfd_v07A'): 1, ('XRPUSDT', 'cfd_v07A'): -1})
        self.assertIsNone(app.corr_block(st, 'BTCUSDT', 'cfd_v07A', 1))
        self.assertIsNone(app.corr_block(st, 'ETHUSDT', 'cfd_v07A', -1))

    def _scan(self, app, st, d=1):
        """Drive Book.scan through one crafted confirmation on SOLUSDT (detection stubbed)."""
        bk = app.Book('SOLUSDT', st)
        idx = pd.date_range('2026-12-01', periods=6000, freq='1min', tz='UTC')
        bk.m1 = pd.DataFrame(dict(o=1.0, h=1.0, l=1.0, c=1.0), index=idx)
        m15_close = pd.Timestamp('2026-12-03 12:00', tz='UTC')
        ts = m15_close.tz_localize(None).to_datetime64().astype('datetime64[ns]')
        bclose = np.array([ts - np.timedelta64(15, 'm'), ts], dtype='datetime64[ns]')
        P = dict(bclose=bclose, l=np.array([1.0, 1.0]), h=np.array([1.0, 1.0]))
        BE = [dict(ts=bclose[0], exp=ts + np.timedelta64(1, 'D'), d=d, kind='engulf', zone=60.0,
                   zkind='swing', body_x=2.5)]
        e = dict(ts=ts, d=d, type='OBC', kind='engulf', t_ev=0, sl=60.0 if d == 1 else 70.0,
                 gate_min=0.5, bar_hi=66.0, bar_lo=64.0, r3=[])
        with mock.patch.object(PP, 'prepare_scenario', return_value=(P, [], BE, None, [e])):
            bk.scan('cfd_v07A', m15_close)
        return st['SOLUSDT']['cfd_v07A']

    def test_scan_logs_a_capped_signal_and_does_not_consume_the_bias(self):
        app = load_app(self.tmp, self.SYMS)
        st = self.state(app, {('BTCUSDT', 'cfd_v07A'): 1})
        s = self._scan(app, st, d=1)
        self.assertIsNone(s['pos'])
        self.assertEqual(s['consumed'], [])
        self.assertEqual(s['used'], [])
        ev = [r for r in self.events(app) if r['type'] == 'skipped']
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0]['reason'].startswith('corr_cap:'))
        self.assertEqual(ev[0]['instance'], 'SOLUSDT_cfd_v07A')
        self.assertEqual(app.FUN['counts']['SOLUSDT_cfd_v07A'].get('corr_cap'), 1)

    def test_scan_takes_the_signal_when_the_cap_allows(self):
        app = load_app(self.tmp, self.SYMS)
        st = self.state(app, {('BTCUSDT', 'cfd_v07A'): 1})
        s = self._scan(app, st, d=-1)
        self.assertIsNotNone(s['pos'])
        self.assertEqual(s['pos']['d'], -1)
        self.assertEqual([r['type'] for r in self.events(app)], ['signal'])


class StateCompat(TmpHome):
    def setUp(self):
        super().setUp()
        if not os.path.exists(FIXTURE_STATE):
            self.skipTest(f'no state sample at {FIXTURE_STATE}')
        shutil.copy(FIXTURE_STATE, os.path.join(self.tmp, 'state.json'))
        self.orig = json.load(open(FIXTURE_STATE))

    def test_existing_state_loads_unchanged(self):
        app = load_app(self.tmp)
        st = app.load_state()
        self.assertEqual(st, self.orig)

    def test_built_in_default_keeps_btc_eth_state_byte_for_byte(self):
        with mock.patch.dict(os.environ, {'CRYPTO_PAPER_DIR': self.tmp}):
            os.environ.pop('CRYPTO_PAPER_SYMBOLS', None)
            import app
            app = importlib.reload(app)
            st = app.load_state()
            app.save_state(st)
        saved = json.load(open(os.path.join(self.tmp, 'state.json')))
        for sym in ('BTCUSDT', 'ETHUSDT'):
            self.assertEqual(json.dumps(saved[sym], sort_keys=True), json.dumps(self.orig[sym], sort_keys=True))
        self.assertEqual(sorted(saved), ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT'])

    def test_adding_coins_leaves_btc_eth_untouched_and_round_trips(self):
        app = load_app(self.tmp, 'BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A+cfd_v07C')
        st = app.load_state()
        for sym in ('BTCUSDT', 'ETHUSDT'):
            self.assertEqual(st[sym], self.orig[sym])
        self.assertEqual(sorted(st['SOLUSDT']), ['cfd_v07A', 'cfd_v07C'])
        self.assertEqual(st['SOLUSDT']['cfd_v07A']['balance'], app.START_BAL)
        self.assertIsNone(st['SOLUSDT']['cfd_v07A']['pos'])
        app.save_state(st)
        again = app.load_state()
        for sym in ('BTCUSDT', 'ETHUSDT'):
            self.assertEqual(again[sym], self.orig[sym])
        self.assertEqual(again['SOLUSDT'], st['SOLUSDT'])

    def test_open_and_pending_positions_survive_a_restart(self):
        st0 = json.loads(json.dumps(self.orig))
        st0['BTCUSDT']['cfd_v07A']['pos'] = dict(sig_ts='2026-12-03T12:00:00+00:00', d=1, entry=53000.0, sl=52700.0,
                                                 tp=53900.0, risk_dist=300.0, risk_usd=49.5, comm_px=0.0,
                                                 fill_ts='2026-12-03T12:00:00+00:00', how='market', day='2026-12-03',
                                                 entry_type='OBC', confirmation='engulf', scen='cfd', arm='A',
                                                 gate_min=42.0, bias_reason='x')
        st0['ETHUSDT']['cfd_v07B']['pos'] = dict(sig_ts='2026-12-03T12:00:00+00:00', d=-1, entry=None, sl=1700.0,
                                                 stop_level=1600.0, stop_expiry='2026-12-03T12:45:00+00:00',
                                                 gate_min=18.0, day='2026-12-03', entry_type='OBR',
                                                 confirmation='wick', scen='cfd', arm='B', bias_reason='y')
        json.dump(st0, open(os.path.join(self.tmp, 'state.json'), 'w'))
        app = load_app(self.tmp, 'BTCUSDT,ETHUSDT,SOLUSDT')
        st = app.load_state()
        self.assertEqual(st['BTCUSDT'], st0['BTCUSDT'])
        self.assertEqual(st['ETHUSDT'], st0['ETHUSDT'])
        self.assertIn('long already open', app.corr_block(st, 'SOLUSDT', 'cfd_v07A', 1))
        self.assertIn('short already open', app.corr_block(st, 'SOLUSDT', 'cfd_v07B', -1))


class ReportPerCoin(TmpHome):
    @staticmethod
    def ev(inst, typ, ts, **kw):
        sym = inst.split('_')[0] if inst else None
        r = dict(ts_utc=ts, instance=inst, type=typ, symbol=sym, cost_model='cfd' if inst and 'cfd' in inst else None)
        r.update(kw)
        return r

    def write(self, rows):
        p = os.path.join(self.tmp, 'events.jsonl')
        with open(p, 'w') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')
        return p

    def legacy_rows(self):
        return [self.ev('BTCUSDT_cfd_v07A', 'closed', '2026-12-01T10:00:00+00:00', result_R=3.0, balance=10150.0,
                        side='long', entry_type='OBC', confirmation='engulf'),
                self.ev('ETHUSDT_cfd', 'closed', '2026-12-02T10:00:00+00:00', result_R=-1.0, balance=9950.0,
                        side='short', entry_type='OBR', confirmation='wick')]

    def coin_rows(self):
        return [self.ev(None, 'backfill_start', '2026-12-03T00:00:00+00:00'),
                self.ev('SOLUSDT_cfd_v07A', 'closed', '2026-11-20T10:00:00+00:00', result_R=-1.0, balance=9950.0,
                        cost_model='cfd'),
                self.ev(None, 'backfill_done', '2026-12-03T00:01:00+00:00'),
                self.ev('SOLUSDT_cfd_v07A', 'closed', '2026-12-03T10:00:00+00:00', result_R=3.0, balance=10100.0,
                        cost_model='cfd'),
                self.ev('XRPUSDT_cfd_v07A', 'closed', '2026-11-21T10:00:00+00:00', result_R=-1.0, balance=9950.0,
                        cost_model='cfd', source='backfill'),
                self.ev('XRPUSDT_cfd_v07A', 'skipped', '2026-12-03T11:00:00+00:00', cost_model='cfd',
                        reason='corr_cap: long already open/pending on cfd_v07A (SOLUSDT)')]

    def run_report(self, path, *args):
        import report
        importlib.reload(report)
        buf = io.StringIO()
        with mock.patch.object(sys, 'argv', ['report.py', path, *args]), contextlib.redirect_stdout(buf):
            report.main()
        return buf.getvalue()

    def test_per_coin_block_and_total(self):
        out = self.run_report(self.write(self.legacy_rows() + self.coin_rows()))
        block = out.split('per coin')[1]
        lines = {tuple(x.split()[:2]): x.split() for x in block.splitlines() if x[:3] in ('BTC', 'ETH', 'SOL', 'XRP',
                                                                                              'TOT')}
        self.assertEqual(lines[('SOLUSDT', 'live')][2], '1')
        self.assertEqual(lines[('SOLUSDT', 'backfill')][2], '1')
        self.assertEqual(lines[('XRPUSDT', 'backfill')][2], '1')
        self.assertEqual(lines[('TOTAL', 'live')][2], '3')
        self.assertEqual(lines[('TOTAL', 'live')][4], '5.00')
        self.assertIn('XRPUSDT_cfd_v07A=1', block)

    def test_btc_eth_sections_unchanged_by_new_coins(self):
        legacy_only = self.run_report(self.write(self.legacy_rows()))
        mixed = self.run_report(self.write(self.legacy_rows() + self.coin_rows()))
        head = lambda s: s.split('\nper coin')[0].split('\n', 2)[2]      # drop the log-path line
        self.assertEqual(head(legacy_only), head(mixed))
        self.assertNotIn('SOLUSDT', head(mixed))

    def test_symbol_filter_still_reports_a_new_coin(self):
        out = self.run_report(self.write(self.legacy_rows() + self.coin_rows()), '--symbol', 'SOLUSDT')
        self.assertIn('SOLUSDT  cfd', out)
        self.assertNotIn('BTCUSDT  cfd', out)


if __name__ == '__main__':
    unittest.main(verbosity=2)
