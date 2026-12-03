"""Min-lot upsizing on the DEMO account (crypto-ic/bot.py), with a fake MetaTrader5 module.

Covers: demo vs real account, actual min-lot risk below/above MAX_MINLOT_RISK_PCT, rounding of
volume_min to volume_step, the flags in the event log and order metadata, and report.py.
Nothing here imports the real MetaTrader5 package or touches /opt.
"""
import contextlib
import importlib
import io
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEMO, REAL = 0, 2


class FakeMT5(types.ModuleType):
    ACCOUNT_TRADE_MODE_DEMO = DEMO
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    ORDER_TIME_GTC = 0
    TRADE_RETCODE_DONE, TRADE_RETCODE_PLACED = 10009, 10008
    DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT, DEAL_ENTRY_OUT_BY = 0, 1, 3
    DEAL_REASON_SL, DEAL_REASON_TP = 4, 5
    POSITION_TYPE_BUY = 0
    SYMBOL_TRADE_MODE_FULL = 4
    TIMEFRAME_M15, TIMEFRAME_H1 = 15, 16385

    def __init__(self):
        super().__init__('MetaTrader5')
        self.sent = []
        self.mode = DEMO
        self.balance = 1500.0
        self.si = types.SimpleNamespace(name='BTCUSD', digits=2, point=0.01, volume_min=0.01, volume_step=0.01,
                                        volume_max=100.0, trade_contract_size=1.0, trade_tick_value=0.01,
                                        trade_tick_size=0.01, filling_mode=2, trade_mode=4, spread=500)
        self.tick = types.SimpleNamespace(ask=54005.0, bid=54000.0, time=0)

    def account_info(self):
        return types.SimpleNamespace(login=53158615, server='ICMarketsSC-Demo', balance=self.balance,
                                     equity=self.balance, trade_mode=self.mode, leverage=500)

    def symbol_info(self, sym):
        return self.si

    def symbol_info_tick(self, sym):
        return self.tick

    def terminal_info(self):
        return types.SimpleNamespace(trade_allowed=True, connected=True)

    def order_check(self, req):
        return types.SimpleNamespace(retcode=0, comment='ok', margin=1.0, margin_free=1000.0)

    def order_send(self, req):
        self.sent.append(dict(req))
        price = req.get('price', 0.0)
        return types.SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, price=price, order=777, deal=888, comment='')

    def positions_get(self, symbol=None):
        return []

    def last_error(self):
        return (0, 'ok')


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = FakeMT5()
    monkeypatch.setitem(sys.modules, 'MetaTrader5', fake)
    monkeypatch.setenv('CRYPTO_IC_EVENTS', str(tmp_path / 'events.jsonl'))
    monkeypatch.setenv('CRYPTO_IC_STATE', str(tmp_path / 'state.json'))
    monkeypatch.delenv('CRYPTO_IC_MIN_LOT_ON_DEMO', raising=False)
    monkeypatch.delenv('CRYPTO_IC_MAX_MINLOT_RISK_PCT', raising=False)
    sys.modules.pop('bot', None)
    bot = importlib.import_module('bot')
    monkeypatch.setattr(bot, 'FUNNEL_FILE', str(tmp_path / 'funnel_live.json'))
    return bot, fake, tmp_path


def events(tmp_path):
    p = tmp_path / 'events.jsonl'
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def place(bot, fake, d, sl):
    """Drive Bot.place() for one signal; returns the new events."""
    b = bot.Bot(dry=False)
    base = dict(side='long' if d == 1 else 'short', entry_type='OBC', confirmation='engulf',
                bias_reason='test', setup_key='k1', bias_key='b1')
    ch = dict(sl=sl, spr=5.0)
    b.place(base, d, ch, sig_close=54000.0)
    return b


# ---------------- the pure decision ----------------
def si(**kw):
    s = dict(volume_min=0.01, volume_step=0.01, trade_contract_size=1.0, trade_tick_value=0.01,
             trade_tick_size=0.01)
    s.update(kw)
    return types.SimpleNamespace(**s)


def acct(mode):
    return types.SimpleNamespace(trade_mode=mode)


def test_real_account_never_upsizes(env):
    bot, _, _ = env
    lots, info = bot.min_lot_upsize(acct(REAL), si(), stop_dist=1000.0, balance=1500.0, intended_usd=7.5)
    assert lots is None and info['why'] == 'not_demo'


def test_switch_off_keeps_the_old_skip(env):
    bot, _, _ = env
    lots, info = bot.min_lot_upsize(acct(DEMO), si(), 1000.0, 1500.0, 7.5, enabled=False)
    assert lots is None and info['why'] == 'disabled'


def test_demo_below_cap_upsizes_with_risk_figures(env):
    bot, _, _ = env
    lots, info = bot.min_lot_upsize(acct(DEMO), si(), stop_dist=1549.54, balance=1504.0, intended_usd=7.52)
    assert lots == 0.01
    assert info['min_lot_upsized'] is True
    assert info['intended_risk_pct'] == pytest.approx(0.5, abs=1e-3)
    assert info['actual_risk_pct'] == pytest.approx(100 * 15.4954 / 1504.0, abs=1e-3)


def test_demo_above_cap_is_skipped(env):
    bot, _, _ = env
    lots, info = bot.min_lot_upsize(acct(DEMO), si(), stop_dist=3100.0, balance=1500.0, intended_usd=7.5)
    assert lots is None and info['why'] == 'over_cap'
    assert info['actual_risk_pct'] > 2.0


def test_cap_boundary_is_inclusive_and_configurable(env):
    bot, _, _ = env
    assert bot.min_lot_upsize(acct(DEMO), si(), 3000.0, 1500.0, 7.5)[0] == 0.01          # exactly 2.00%
    assert bot.min_lot_upsize(acct(DEMO), si(), 3000.0, 1500.0, 7.5, cap_pct=1.0)[0] is None


@pytest.mark.parametrize(('vmin', 'step', 'want'), [(0.01, 0.01, 0.01), (0.015, 0.01, 0.02),
                                                    (0.1, 0.1, 0.1), (0.05, 0.02, 0.06), (1.0, 1.0, 1.0)])
def test_volume_min_is_rounded_up_to_the_step(env, vmin, step, want):
    bot, _, _ = env
    lots, _ = bot.min_lot_upsize(acct(DEMO), si(volume_min=vmin, volume_step=step), 10.0, 1e6, 1.0)
    assert lots == pytest.approx(want)


def test_tick_value_cross_check_uses_the_larger_risk(env):
    bot, _, _ = env
    _, info = bot.min_lot_upsize(acct(DEMO), si(trade_tick_value=0.02), 1000.0, 1500.0, 7.5)
    assert info['actual_risk_usd'] == pytest.approx(20.0)


# ---------------- through Bot.place() ----------------
def test_place_on_demo_sends_min_lot_and_flags_it(env):
    bot, fake, tmp = env
    b = place(bot, fake, d=-1, sl=55549.54)              # short, SL 1549.54 above the bid
    assert len(fake.sent) == 1 and fake.sent[0]['volume'] == 0.01
    ev = [e for e in events(tmp) if e['type'] == 'order_placed']
    assert len(ev) == 1
    assert ev[0]['min_lot_upsized'] is True
    assert ev[0]['intended_risk_pct'] == pytest.approx(0.5, abs=1e-3)
    assert ev[0]['actual_risk_pct'] == pytest.approx(100 * 15.4954 / 1500.0, abs=1e-2)
    assert 'MIN-LOT DEMO upsize' in ev[0]['reason']
    meta = b.st['orders']['777']
    assert meta['min_lot_upsized'] is True and meta['lots'] == 0.01
    assert meta['risk_usd'] == pytest.approx(15.4954, abs=1e-3)       # R stays P/L over the risk taken


def test_place_on_real_account_skips_exactly_as_before(env):
    bot, fake, tmp = env
    fake.mode = REAL
    place(bot, fake, d=-1, sl=55549.54)
    assert fake.sent == []
    ev = events(tmp)
    assert [e['type'] for e in ev] == ['skipped']
    assert ev[0]['reason'] == 'lot 0.00 < min 0.01 (risk $7.50 / SL 1549.54)'
    assert 'min_lot_upsized' not in ev[0] and 'actual_risk_pct' not in ev[0]


def test_place_on_demo_over_cap_skips_with_the_reason(env):
    bot, fake, tmp = env
    place(bot, fake, d=-1, sl=57100.0)                   # SL 3100 -> 2.07% at 0.01 lot
    assert fake.sent == []
    ev = events(tmp)
    assert ev[0]['type'] == 'skipped'
    assert 'min lot would risk 2.07% > cap 2.00%' in ev[0]['reason']
    assert ev[0]['actual_risk_pct'] == pytest.approx(2.067, abs=1e-3)


def test_normal_sized_trade_is_not_flagged(env):
    bot, fake, tmp = env
    place(bot, fake, d=-1, sl=54200.0)                   # SL 200 -> 0.03 lots, no upsizing
    assert fake.sent[0]['volume'] == pytest.approx(0.03)
    ev = [e for e in events(tmp) if e['type'] == 'order_placed'][0]
    assert 'min_lot_upsized' not in ev and 'MIN-LOT' not in ev['reason']


def test_closed_deal_carries_the_flag(env):
    bot, fake, tmp = env
    b = place(bot, fake, d=-1, sl=55549.54)
    deal = types.SimpleNamespace(magic=993515, ticket=1, position_id=777, order=777, symbol='BTCUSD',
                                 type=fake.DEAL_TYPE_BUY, entry=fake.DEAL_ENTRY_OUT, price=55549.54,
                                 volume=0.01, profit=-15.5, commission=0.0, swap=0.0, fee=0.0,
                                 reason=fake.DEAL_REASON_SL, comment='', time_msc=1764770000000)
    fake.history_deals_get = lambda *a, **k: [deal]
    b.scan_deals()
    closed = [e for e in events(tmp) if e['type'] == 'closed'][0]
    assert closed['min_lot_upsized'] is True
    assert closed['result_R'] == pytest.approx(-15.5 / 15.4954, abs=1e-3)


# ---------------- report ----------------
def test_report_lists_upsized_trades_and_keeps_them_in_r_totals(tmp_path, monkeypatch):
    rows = [dict(ts_utc='2026-12-01T10:00:00+00:00', instance='BTCUSD_V6_M15', type='closed', result_R=3.0,
                 pnl_usd=22.5, balance=1522.5, side='long', lots=0.02),
            dict(ts_utc='2026-12-03T15:00:00+00:00', instance='BTCUSD_V6_M15', type='closed', result_R=-1.0,
                 pnl_usd=-15.5, balance=1507.0, side='short', lots=0.01, min_lot_upsized=True,
                 intended_risk_pct=0.5, actual_risk_pct=1.03)]
    p = tmp_path / 'events.jsonl'
    p.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    sys.modules.pop('report', None)
    report = importlib.import_module('report')
    buf = io.StringIO()
    monkeypatch.setattr(sys, 'argv', ['report.py', str(p), '--json'])
    with contextlib.redirect_stdout(buf):
        report.main()
    out = buf.getvalue()
    assert 'trades 2 ' in out and 'total R +2.00' in out
    assert 'min-lot upsized trades (demo only; included in the R totals above): 1' in out
    assert 'risk intended 0.50% actual 1.03%' in out
    assert 'without them: trades 1   total R +3.00' in out
    js = json.loads(out[out.index('\n{') + 1:])
    assert js['min_lot']['n'] == 1 and js['min_lot']['rest_totR'] == pytest.approx(3.0)
