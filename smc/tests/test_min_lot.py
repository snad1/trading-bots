"""Min-lot upsizing on the DEMO account (smc/smc_bot.py), with a fake MetaTrader5 module.

Covers both sizing sites (v0.3 Bot.place and v0.5 Bot.place_v5), gold and FX: demo vs real account,
real min-lot risk below/above MAX_MINLOT_RISK_PCT, volume_step rounding, the tick-value cross-check,
the flags in events and order metadata, and report.py. Nothing here imports the real MetaTrader5
package or touches /opt.
"""
import contextlib
import importlib
import io
import json
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEMO, REAL = 0, 2
GOLD = dict(name='XAUUSD', digits=2, point=0.01, volume_min=0.01, volume_step=0.01, volume_max=100.0,
            trade_contract_size=100.0, trade_tick_value=1.0, trade_tick_size=0.01, expiration_mode=0)
EURUSD = dict(name='EURUSD', digits=5, point=0.00001, volume_min=0.01, volume_step=0.01, volume_max=100.0,
              trade_contract_size=100000.0, trade_tick_value=1.0, trade_tick_size=0.00001, expiration_mode=0)


class FakeMT5(types.ModuleType):
    ACCOUNT_TRADE_MODE_DEMO = DEMO
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_SLTP, TRADE_ACTION_REMOVE = 1, 5, 6, 8
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT = 0, 1, 2, 3
    ORDER_TIME_GTC, ORDER_TIME_SPECIFIED = 0, 2
    TRADE_RETCODE_DONE, TRADE_RETCODE_PLACED = 10009, 10008
    DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT, DEAL_ENTRY_OUT_BY = 0, 1, 3
    DEAL_REASON_SL, DEAL_REASON_TP = 4, 5
    POSITION_TYPE_BUY = 0
    TIMEFRAME_M1, TIMEFRAME_M15, TIMEFRAME_H1 = 1, 15, 16385

    def __init__(self):
        super().__init__('MetaTrader5')
        self.sent = []
        self.mode = DEMO
        self.balance = 1500.0
        self.use(GOLD, ask=2000.15, bid=2000.0)

    def use(self, spec, ask, bid):
        self.si = types.SimpleNamespace(**spec)
        self.tick = types.SimpleNamespace(ask=ask, bid=bid, time=0)

    def account_info(self):
        return types.SimpleNamespace(login=53158615, server='ICMarketsSC-Demo', balance=self.balance,
                                     equity=self.balance, trade_mode=self.mode)

    def symbol_info(self, sym):
        return self.si

    def symbol_info_tick(self, sym):
        return self.tick

    def order_check(self, req):
        return types.SimpleNamespace(retcode=0, comment='ok')

    def order_send(self, req):
        self.sent.append(dict(req))
        return types.SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, price=req.get('price', 0.0),
                                     order=777, deal=888, comment='')

    def positions_get(self, symbol=None):
        return []

    def orders_get(self, symbol=None):
        return []

    def last_error(self):
        return (0, 'ok')


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = FakeMT5()
    monkeypatch.setitem(sys.modules, 'MetaTrader5', fake)
    for key in ('SMC_MIN_LOT_ON_DEMO', 'SMC_MAX_MINLOT_RISK_PCT'):
        monkeypatch.delenv(key, raising=False)
    sys.modules.pop('smc_bot', None)
    bot = importlib.import_module('smc_bot')
    monkeypatch.setattr(bot, 'STATE', str(tmp_path / 'state.json'))
    b = bot.Bot(dry=False, events=str(tmp_path / 'events.jsonl'))
    b.offset_h = 2
    return bot, b, fake, tmp_path


def events(tmp_path):
    p = tmp_path / 'events.jsonl'
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def place_v03(b, sl_dist, d=-1):
    """Drive the v0.3 sizing site (Bot.place) with a gold limit order SL dist above/below the entry."""
    entry = 2001.0 if d == -1 else 1999.0
    p = dict(entry=entry, sl=entry - d * sl_dist, tp=entry + d * 2 * sl_dist, risk=sl_dist, rr=2,
             expiry=np.datetime64('2026-12-01T15:00:00'))
    b.place('XAUUSD_M15', dict(symbol='XAUUSD', magic=990315), d, p, dict(symbol='XAUUSD', side='short' if d == -1 else 'long'))


def place_v05(b, fake, inst, sl_dist, d=-1, comm=0.07):
    """Drive the v0.5 sizing site (Bot.place_v5): market order, SL sl_dist from the current quote."""
    price = fake.tick.ask if d == 1 else fake.tick.bid
    ch = dict(sl=price - d * sl_dist, spr=fake.tick.ask - fake.tick.bid)
    base = dict(symbol=fake.si.name, side='long' if d == 1 else 'short', setup_key='k1', bias_key='b1')
    b.place_v5(inst, dict(symbol=fake.si.name, magic=990515, comm=comm), ch, base)


def si(**kw):
    s = dict(volume_min=0.01, volume_step=0.01, trade_contract_size=100.0, trade_tick_value=1.0,
             trade_tick_size=0.01)
    s.update(kw)
    return types.SimpleNamespace(**s)


def acct(mode):
    return types.SimpleNamespace(trade_mode=mode)


# ---------------- the pure decision ----------------
def test_real_account_never_upsizes(env):
    bot = env[0]
    lots, info = bot.min_lot_upsize(acct(REAL), si(), stop_dist=10.0, balance=1500.0, intended_usd=7.5)
    assert lots is None and info['why'] == 'not_demo'


def test_switch_off_keeps_the_old_skip(env):
    bot = env[0]
    lots, info = bot.min_lot_upsize(acct(DEMO), si(), 10.0, 1500.0, 7.5, enabled=False)
    assert lots is None and info['why'] == 'disabled'


def test_demo_below_cap_upsizes_with_risk_figures(env):
    bot = env[0]
    lots, info = bot.min_lot_upsize(acct(DEMO), si(), stop_dist=10.0, balance=1500.0, intended_usd=7.5)
    assert lots == 0.01
    assert info['min_lot_upsized'] is True
    assert info['intended_risk_pct'] == pytest.approx(0.5, abs=1e-3)
    assert info['actual_risk_pct'] == pytest.approx(100 * 10.0 / 1500.0, abs=1e-3)


def test_demo_above_cap_is_skipped(env):
    bot = env[0]
    lots, info = bot.min_lot_upsize(acct(DEMO), si(), stop_dist=31.0, balance=1500.0, intended_usd=7.5)
    assert lots is None and info['why'] == 'over_cap'
    assert info['actual_risk_pct'] > 2.0


def test_cap_boundary_is_inclusive_and_configurable(env):
    bot = env[0]
    assert bot.min_lot_upsize(acct(DEMO), si(), 30.0, 1500.0, 7.5)[0] == 0.01          # exactly 2.00%
    assert bot.min_lot_upsize(acct(DEMO), si(), 30.0, 1500.0, 7.5, cap_pct=1.0)[0] is None


def test_cap_comes_from_the_environment(monkeypatch, env):
    monkeypatch.setenv('SMC_MAX_MINLOT_RISK_PCT', '1.0')
    monkeypatch.setenv('SMC_MIN_LOT_ON_DEMO', '0')
    sys.modules.pop('smc_bot', None)
    bot = importlib.import_module('smc_bot')
    assert bot.MAX_MINLOT_RISK_PCT == 1.0 and bot.MIN_LOT_ON_DEMO is False


@pytest.mark.parametrize(('vmin', 'step', 'want'), [(0.01, 0.01, 0.01), (0.015, 0.01, 0.02),
                                                    (0.1, 0.1, 0.1), (0.05, 0.02, 0.06), (1.0, 1.0, 1.0)])
def test_volume_min_is_rounded_up_to_the_step(env, vmin, step, want):
    bot = env[0]
    lots, _ = bot.min_lot_upsize(acct(DEMO), si(volume_min=vmin, volume_step=step), 1.0, 1e6, 1.0)
    assert lots == pytest.approx(want)


def test_tick_value_cross_check_uses_the_larger_risk(env):
    bot = env[0]
    _, info = bot.min_lot_upsize(acct(DEMO), si(trade_tick_value=2.0), 10.0, 1500.0, 7.5)
    assert info['actual_risk_usd'] == pytest.approx(20.0)                # tick-based 2x contract-based
    _, info = bot.min_lot_upsize(acct(DEMO), si(trade_tick_value=0.1), 10.0, 1500.0, 7.5)
    assert info['actual_risk_usd'] == pytest.approx(10.0)                # contract-based wins


# ---------------- v0.3 sizing site: Bot.place ----------------
def test_v03_demo_places_min_lot_and_flags_it(env):
    _, b, fake, tmp = env
    place_v03(b, sl_dist=10.0)                                           # 0.5% -> 0.0075 lot
    assert len(fake.sent) == 1 and fake.sent[0]['volume'] == 0.01
    ev = [e for e in events(tmp) if e['type'] == 'order_placed']
    assert len(ev) == 1
    assert ev[0]['min_lot_upsized'] is True
    assert ev[0]['intended_risk_pct'] == pytest.approx(0.5, abs=1e-3)
    assert ev[0]['actual_risk_pct'] == pytest.approx(100 * 10.0 / 1500.0, abs=1e-3)
    assert ev[0]['risk_usd'] == pytest.approx(10.0)                      # R is P/L over the risk taken
    assert 'MIN-LOT DEMO upsize' in ev[0]['reason']
    meta = b.st['orders']['777']
    assert meta['min_lot_upsized'] is True and meta['lots'] == 0.01 and meta['risk_usd'] == pytest.approx(10.0)


def test_v03_real_account_skips_exactly_as_before(env):
    _, b, fake, tmp = env
    fake.mode = REAL
    place_v03(b, sl_dist=10.0)
    assert fake.sent == []
    ev = events(tmp)
    assert [e['type'] for e in ev] == ['skipped']
    assert ev[0]['reason'] == 'lot 0.0 < min 0.01'
    assert 'min_lot_upsized' not in ev[0] and 'actual_risk_pct' not in ev[0]


def test_v03_demo_over_cap_skips_with_the_reason(env):
    _, b, fake, tmp = env
    place_v03(b, sl_dist=31.0)                                           # 0.01 lot -> $31 = 2.07%
    assert fake.sent == []
    ev = events(tmp)
    assert [e['type'] for e in ev] == ['skipped']
    assert ev[0]['reason'].startswith('lot 0.0 < min 0.01; min lot would risk 2.07% > cap 2.00%')
    assert ev[0]['actual_risk_pct'] == pytest.approx(2.067, abs=1e-3)


def test_v03_normal_sized_trade_is_not_flagged(env):
    _, b, fake, tmp = env
    place_v03(b, sl_dist=3.0)                                            # 7.5 / 300 -> 0.02 lot
    assert fake.sent[0]['volume'] == pytest.approx(0.02)
    ev = next(e for e in events(tmp) if e['type'] == 'order_placed')
    assert 'min_lot_upsized' not in ev and 'MIN-LOT' not in ev['reason']
    assert ev['risk_usd'] == pytest.approx(7.5)                          # unchanged: intended risk


# ---------------- v0.5 sizing site: Bot.place_v5 (gold and FX) ----------------
def test_v05_gold_demo_places_min_lot_and_flags_it(env):
    _, b, fake, tmp = env
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=12.0)
    assert len(fake.sent) == 1 and fake.sent[0]['volume'] == 0.01
    ev = next(e for e in events(tmp) if e['type'] == 'order_placed')
    assert ev['min_lot_upsized'] is True
    assert ev['actual_risk_pct'] == pytest.approx(100 * 12.0 / 1500.0, abs=1e-3)
    assert ev['risk_usd'] == pytest.approx(12.0)
    assert b.st['orders']['777']['min_lot_upsized'] is True


def test_v05_fx_demo_places_min_lot_and_flags_it(env):
    _, b, fake, tmp = env
    fake.use(EURUSD, ask=1.10002, bid=1.10000)
    place_v05(b, fake, 'EURUSD_V5_M15', sl_dist=0.0100, comm=0.00007)  # 100 pips: 0.01 lot = $10
    assert len(fake.sent) == 1 and fake.sent[0]['volume'] == 0.01
    ev = next(e for e in events(tmp) if e['type'] == 'order_placed')
    assert ev['min_lot_upsized'] is True
    assert ev['actual_risk_pct'] == pytest.approx(100 * 10.0 / 1500.0, abs=1e-2)


def test_v05_real_account_skips_exactly_as_before(env):
    _, b, fake, tmp = env
    fake.mode = REAL
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=12.0)
    assert fake.sent == []
    ev = events(tmp)
    assert [e['type'] for e in ev] == ['skipped']
    assert ev[0]['reason'] == 'lot 0.0 < min 0.01'
    assert 'min_lot_upsized' not in ev[0] and 'actual_risk_pct' not in ev[0]


def test_v05_demo_over_cap_skips_with_the_reason(env):
    _, b, fake, tmp = env
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=31.0)
    assert fake.sent == []
    ev = events(tmp)
    assert [e['type'] for e in ev] == ['skipped']
    assert 'min lot would risk 2.07% > cap 2.00%' in ev[0]['reason']


def test_v05_upsized_risk_usd_uses_the_larger_of_contract_and_tick(env):
    _, b, fake, tmp = env
    fake.si.trade_tick_value = 0.6                                       # tick-based $7.80, contract-based $13
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=13.0)
    ev = next(e for e in events(tmp) if e['type'] == 'order_placed')
    assert ev['min_lot_upsized'] is True and ev['lots'] == 0.01
    assert ev['risk_usd'] == pytest.approx(13.0)


def test_v05_normal_sized_trade_is_not_flagged(env):
    _, b, fake, tmp = env
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=2.0)                    # 7.5 / 200 -> 0.03 lot
    assert fake.sent[0]['volume'] == pytest.approx(0.03)
    ev = next(e for e in events(tmp) if e['type'] == 'order_placed')
    assert 'min_lot_upsized' not in ev and 'MIN-LOT' not in ev['reason']


# ---------------- fills / closes ----------------
def test_filled_and_closed_deals_carry_the_flag(env):
    _, b, fake, tmp = env
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=12.0)

    def deal(ticket, entry, typ, price, profit):
        return types.SimpleNamespace(magic=990515, ticket=ticket, position_id=777, order=777, symbol='XAUUSD',
                                     type=typ, entry=entry, price=price, volume=0.01, profit=profit,
                                     commission=0.0, swap=0.0, fee=0.0, reason=fake.DEAL_REASON_SL, comment='',
                                     time_msc=1764770000000 + ticket)
    fake.history_deals_get = lambda *a, **k: [deal(1, fake.DEAL_ENTRY_IN, fake.DEAL_TYPE_SELL, 2000.0, 0.0),
                                              deal(2, fake.DEAL_ENTRY_OUT, fake.DEAL_TYPE_BUY, 2012.0, -12.0)]
    b.scan_deals()
    ev = {e['type']: e for e in events(tmp) if e['type'] in ('filled', 'closed')}
    for t in ('filled', 'closed'):
        assert ev[t]['min_lot_upsized'] is True
        assert ev[t]['intended_risk_pct'] == pytest.approx(0.5, abs=1e-3)
        assert ev[t]['actual_risk_pct'] == pytest.approx(0.8, abs=1e-3)
    assert ev['closed']['result_R'] == pytest.approx(-1.0)


def test_unflagged_deals_carry_no_flag(env):
    _, b, fake, tmp = env
    place_v05(b, fake, 'XAUUSD_V5_M15', sl_dist=2.0)
    fake.history_deals_get = lambda *a, **k: [types.SimpleNamespace(
        magic=990515, ticket=1, position_id=777, order=777, symbol='XAUUSD', type=fake.DEAL_TYPE_SELL,
        entry=fake.DEAL_ENTRY_IN, price=2000.0, volume=0.03, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
        reason=0, comment='', time_msc=1)]
    b.scan_deals()
    filled = next(e for e in events(tmp) if e['type'] == 'filled')
    assert 'min_lot_upsized' not in filled


# ---------------- startup line ----------------
def test_start_heartbeat_shows_the_setting(env):
    _, b, _, tmp = env
    b.connect = lambda: None

    def stop():
        raise SystemExit('stop after start line')
    b.alive = stop
    with pytest.raises(SystemExit):
        b.run()
    start = next(e for e in events(tmp) if e['type'] == 'heartbeat')
    assert 'min_lot_on_demo=True max_minlot_risk=2.00%' in start['reason']


# ---------------- report ----------------
def test_report_lists_upsized_trades_and_keeps_them_in_totals(monkeypatch, env):
    rows = [dict(ts_utc='2026-12-01T10:00:00+00:00', instance='XAUUSD_V5_M15', type='closed', result_R=3.0,
                 pnl_usd=22.5, side='long', lots=0.02),
            dict(ts_utc='2026-12-03T15:00:00+00:00', instance='XAUUSD_V5_M15', type='closed', result_R=-1.0,
                 pnl_usd=-12.0, side='short', lots=0.01, min_lot_upsized=True,
                 intended_risk_pct=0.5, actual_risk_pct=0.8)]
    sys.modules.pop('report', None)
    report = importlib.import_module('report')
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        report.events_section(rows, 30)
    out = buf.getvalue()
    assert 'XAUUSD_V5_M15 [' in out and 'closed=2 ' in out and 'totalR=+2.00' in out
    assert 'min-lot upsized trades (demo only; included in the totals above): 1' in out
    assert 'risk intended 0.50% actual 0.80%' in out
    assert 'XAUUSD_V5_M15 without them: closed=1 win%=100 totalR=+3.00' in out


def test_report_without_upsized_trades_prints_no_block(env):
    sys.modules.pop('report', None)
    report = importlib.import_module('report')
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        report.events_section([dict(ts_utc='2026-12-01T10:00:00+00:00', instance='XAUUSD_V5_M15',
                                    type='closed', result_R=3.0, pnl_usd=22.5)], 30)
    assert 'min-lot upsized' not in buf.getvalue()
