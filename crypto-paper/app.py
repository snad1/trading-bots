#!/usr/bin/env python3
"""24/7 crypto PAPER-TRADING forward test of the FROZEN v0.6 M15 rules (Binance spot data).

Data   : wss://stream.binance.com:9443 combined kline stream (btcusdt/ethusdt @ kline_1m),
         plus a REST watchdog (api.binance.com /api/v3/klines, every 20 s) that re-feeds any
         missing closed 1m bar.  A silent websocket can therefore never freeze the book
         (the retired fstream /ws path delivered zero messages with no error -- lesson 22 area).
Bars   : M15 and H1 are built from CLOSED 1m bars only.
Rules  : engine.py / engine_v05.py / engine_v06.py copied byte-identical; the 24/7 switches
         (no session window, no flat-at-noon, UTC daily stop) live in paper.py.
Arms   : v0.7 runs three paper variants in parallel on top of the frozen detection
         (paper.INSTANCES).  A = the unchanged v0.6 rules; B = R2 stop entry one spread beyond
         the confirmation bar's extreme, live 3 M15 bars; C = R3 thrust-not-climax leg filter.
         Each instance has its own $10k balance, daily stop and state.
Paper  : entry at the next 1m open, SL checked before TP inside a bar, one position per
         instance, 0.5% risk of a $10,000 balance, 2 losses / 3 trades per UTC day.
Cost   : independent paper accounts per symbol -- 'taker' (0.05% fee + 0.01% slippage per
         side) and 'cfd' (BTC $7 / ETH $3 spread, no commission).  The v0.7 arms run on cfd;
         A also runs on taker for the v0.6 instances, which stay the live record.
"""
import asyncio, json, os, signal, sys, time, traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import paper as PP                                    # noqa: E402

NY = ZoneInfo('America/New_York')
GHANA = ZoneInfo('Africa/Accra')
UTC = timezone.utc

# Symbols and the instances each one runs.  BTC/ETH always run every PP.INSTANCES entry (the live
# record).  New coins run only the arms that passed docs/PREREG_crypto_more_coins.md.
# Override with CRYPTO_PAPER_SYMBOLS="BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A+cfd_v07C"; set it to
# "BTCUSDT,ETHUSDT" to run the old two-coin bot.  Default = the coins/arms that passed
# (docs/RESULTS_crypto_more_coins.md).
DEFAULT_SYMBOLS = 'BTCUSDT,ETHUSDT,SOLUSDT:cfd_v07A+cfd_v07B,XRPUSDT:cfd_v07A+cfd_v07B'


def parse_symbols(text):
    """'SYM[:key+key],...' -> {SYM: tuple of PP.INSTANCES specs}.  Raises ValueError on an unknown
    symbol/key or a legacy symbol given a reduced arm list."""
    by_key = {s['key']: s for s in PP.INSTANCES}
    out = {}
    for part in (p.strip() for p in (text or '').split(',')):
        if not part:
            continue
        sym, _, keys = part.partition(':')
        sym = sym.strip().upper()
        if sym not in PP.SPREAD_PX:
            raise ValueError(f'{sym}: no cfd spread in paper.SPREAD_PX')
        if sym in PP.LEGACY_SYMBOLS:
            if keys:
                raise ValueError(f'{sym} is the live record and always runs every instance')
            out[sym] = tuple(PP.INSTANCES)
            continue
        names = [k.strip() for k in keys.split('+') if k.strip()] if keys else list(PP.NEW_COIN_KEYS)
        bad = [k for k in names if k not in by_key or k not in PP.NEW_COIN_KEYS]
        if bad:
            raise ValueError(f'{sym}: unknown or legacy-only instance key(s) {bad}')
        out[sym] = tuple(by_key[k] for k in PP.INSTANCES_ORDER if k in names)
    for sym in PP.LEGACY_SYMBOLS:
        out.setdefault(sym, tuple(PP.INSTANCES))
    return out


def stream_urls(symbols):
    streams = '/'.join(f'{s.lower()}@kline_1m' for s in symbols)
    return [
        f'wss://stream.binance.com:9443/stream?streams={streams}',   # verified live 2026-11-20
        f'wss://stream.binance.com:443/stream?streams={streams}',
        'wss://stream.binance.com:9443/market/ws',                   # documented URL; 404 on spot -> probed fallback
    ]


SYMBOL_SPECS = parse_symbols(os.environ.get('CRYPTO_PAPER_SYMBOLS') or DEFAULT_SYMBOLS)
SYMBOLS = tuple(SYMBOL_SPECS)
STREAMS = '/'.join(f'{s.lower()}@kline_1m' for s in SYMBOLS)
WS_URLS = stream_urls(SYMBOLS)
REST = 'https://api.binance.com/api/v3/klines'

HOME = os.environ.get('CRYPTO_PAPER_DIR') or BASE        # events/state/data; tests and dry runs point it elsewhere
EVENTS = os.path.join(HOME, 'events.jsonl')
STATE = os.path.join(HOME, 'state.json')
DATA = os.path.join(HOME, 'data')

MAX_OPEN_PER_ARM = 2        # correlation guard for new coins (prereg); BTC/ETH are never blocked
WARM_BARS = 46000           # 1m bars kept in memory (~32 days) -> 3000 M15 + 600 H1 + slack
RISK_PCT = 0.005
START_BAL = 10000.0
HEARTBEAT_MIN = 30
REST_POLL_S = 20
STALE_S = 180
CATCHUP_MAX_M15 = 96        # scan at most 1 day of missed M15 bars at boot
BOOT_FILL_DAYS = 3
NEW_COIN_WARM_DAYS = 32     # = WARM_BARS; detection needs the same history BTC/ETH run on


def now():
    return datetime.now(UTC)


def to_utc(x):
    if isinstance(x, (int, np.integer)):
        return pd.Timestamp(int(x), unit='ms', tz='UTC')     # epoch ms from the kline stream
    t = pd.Timestamp(x)
    return t.tz_localize('UTC') if t.tzinfo is None else t.tz_convert('UTC')


def n64(x):
    """naive UTC datetime64[ns] -- the type the frozen engine uses for bar times."""
    t = pd.Timestamp(x)
    if t.tzinfo is not None:
        t = t.tz_convert('UTC').tz_localize(None)
    return t.to_datetime64().astype('datetime64[ns]')


def ev_line(instance, typ, at=None, **kw):
    t = at or now()
    if not isinstance(t, datetime):
        t = pd.Timestamp(t).tz_convert('UTC').to_pydatetime() if pd.Timestamp(t).tzinfo else \
            pd.Timestamp(t).tz_localize('UTC').to_pydatetime()
    rec = dict(ts_utc=t.isoformat(), ts_ny=t.astimezone(NY).isoformat(), ts_ghana=t.astimezone(GHANA).isoformat(),
               instance=instance, type=typ, symbol=None, side=None, entry=None, sl=None, tp=None, rr=None,
               risk_usd=None, result_R=None, pnl_usd=None, balance=None, reason=None,
               entry_type=None, confirmation=None, bias_reason=None)
    rec.update(kw)
    with open(EVENTS, 'a') as f:
        f.write(json.dumps(rec, default=str) + '\n')


# ---------------- live funnel (diagnostics only: counters, never read by any decision) ----------------
FUNNEL_FILE = os.path.join(DATA, 'funnel_live.json')
FUNNEL_EVERY_H = 4                      # emit at 00,04,08,12,16,20 UTC
FUNNEL_KEYS = ('m15_bars', 'bias_bars', 'zone_bars', 'tap_bars', 'events', 'busy', 'day_stop', 'bias', 'r3_reject', 'signal', 'gate', 'no_trigger',
               'no_m1', 'filled', 'closed')
FUN = {'counts': {}, 'since': None, 'last_emit': None}


def fun(inst, key, n=1):
    try:
        c = FUN['counts'].setdefault(inst, {})
        c[key] = c.get(key, 0) + n
    except Exception:
        pass


def fun_ctx(inst, P, S, BE, ts):
    """context counters at the bar closing at ts: active H1 bias? any live zone? zone tapped this bar?"""
    try:
        j = int(np.searchsorted(P['bclose'], ts))
        if j >= len(P['bclose']) or P['bclose'][j] != ts:
            return
        i = -1
        for k, e in enumerate(BE):
            if e['ts'] <= ts:
                i = k
        if i >= 0 and ts < BE[i]['exp']:
            fun(inst, 'bias_bars')
        live = [s for s in S if s['ta'] < j <= s['ta'] + PP.V.LIFE and (s['inval'] is None or j < s['inval'])]
        if live:
            fun(inst, 'zone_bars')
        if any((P['l'][j] <= s['hi']) if s['d'] == 1 else (P['h'][j] >= s['lo']) for s in live):
            fun(inst, 'tap_bars')
    except Exception:
        pass


def fun_load():
    try:
        FUN.update(json.load(open(FUNNEL_FILE)))
    except Exception:
        pass
    b = pd.Timestamp.now(tz='UTC').floor(f'{FUNNEL_EVERY_H}h').isoformat()
    FUN['since'] = FUN.get('since') or now().isoformat(timespec='seconds')
    FUN['last_emit'] = FUN.get('last_emit') or b


def fun_save():
    try:
        tmp = FUNNEL_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(FUN, f)
        os.replace(tmp, FUNNEL_FILE)
    except Exception as e:
        log(f'funnel persist failed: {e}')


def fun_line(c):
    if not c.get('m15_bars'):
        return 'no M15 bars scanned (feed/warm-up)'
    s = f"{c['m15_bars']} M15 bars, {c.get('events', 0)} confirmation(s)"
    s += f", bias {c.get('bias_bars', 0)}/{c['m15_bars']} bars, zone live {c.get('zone_bars', 0)}, tapped {c.get('tap_bars', 0)}"
    rej = [(k, c.get(k, 0)) for k in ('busy', 'day_stop', 'bias', 'r3_reject', 'corr_cap', 'gate', 'no_trigger', 'no_m1')
           if c.get(k)]
    names = dict(busy='busy (position open)', day_stop='daily stop', bias='no H1 bias', r3_reject='R3 filter',
                 corr_cap='correlation cap', gate='cost gate', no_trigger='R2 stop not triggered', no_m1='no entry bar')
    if rej:
        s += ', ' + ', '.join(f'{n} {names[k]}' for k, n in rej)
    if c.get('signal') or c.get('filled') or c.get('closed'):
        s += f", signal={c.get('signal', 0)} filled={c.get('filled', 0)} closed={c.get('closed', 0)}"
    elif not c.get('events'):
        s += ' -> no setup confirmed'
    else:
        s += ' -> no trade'
    return s


def fun_emit_due():
    """one 'funnel' event per instance every FUNNEL_EVERY_H hours (UTC), counts since the previous one."""
    b = pd.Timestamp.now(tz='UTC').floor(f'{FUNNEL_EVERY_H}h')
    if FUN['last_emit'] and b <= pd.Timestamp(FUN['last_emit']):
        return
    since = FUN['since']
    for sym in SYMBOLS:
        keys = FUNNEL_KEYS if sym in PP.LEGACY_SYMBOLS else FUNNEL_KEYS + ('corr_cap',)
        for spec in SYMBOL_SPECS[sym]:
            inst = f"{sym}_{spec['key']}"
            c = FUN['counts'].get(inst, {})
            full = {k: int(c.get(k, 0)) for k in keys}
            ev_line(inst, 'funnel', symbol=sym, cost_model=spec['scen'], live=True, funnel=full,
                    period_start=since, period_end=b.isoformat(),
                    reason=(f'live funnel {pd.Timestamp(since):%m-%d %H:%M}-{b:%H:%M}Z: {fun_line(full)} | '
                            + ' '.join(f'{k}={v}' for k, v in full.items())))
    FUN.update(counts={}, since=b.isoformat(), last_emit=b.isoformat())
    fun_save()


def log(msg):
    print(f'{now():%Y-%m-%d %H:%M:%S} {msg}', flush=True)


# ---------------- REST ----------------
def rest_klines(symbol, start_ms=None, end_ms=None, limit=1000):
    import urllib.request, urllib.parse
    q = dict(symbol=symbol, interval='1m', limit=limit)
    if start_ms is not None:
        q['startTime'] = int(start_ms)
    if end_ms is not None:
        q['endTime'] = int(end_ms)
    url = f'{REST}?{urllib.parse.urlencode(q)}'
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return json.loads(r.read())
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 + 3 * attempt)


def to_frame(rows):
    out = [(pd.Timestamp(int(r[0]), unit='ms', tz='UTC'), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
           for r in rows]
    return pd.DataFrame(out, columns=['ts', 'o', 'h', 'l', 'c']).set_index('ts')


def fetch_range(symbol, t_from, t_to):
    """all closed 1m bars with frm < open < to, paged."""
    rows = []
    start = int(pd.Timestamp(t_from).value // 10**6) + 60000
    end = int(pd.Timestamp(t_to).value // 10**6) - 60000
    while start <= end:
        batch = rest_klines(symbol, start, end, 1000)
        if not batch:
            break
        rows += batch
        start = int(batch[-1][0]) + 60000
        if len(batch) < 1000:
            break
    return rows


# ---------------- state ----------------
def new_inst():
    return dict(balance=START_BAL, day=None, day_trades=0, day_losses=0, pos=None,
                last_m15_close=None, used=[], consumed=[])


def load_state():
    """Every instance in PP.INSTANCES gets its own balance/pos/day counters.  The v0.6 keys
    ('taker','cfd') are the live record and are loaded as-is; the v0.7 arm keys start from a
    fresh state if they are not in the file yet."""
    st = json.load(open(STATE)) if os.path.exists(STATE) else {}
    for s in SYMBOLS:
        st.setdefault(s, {})
        for spec in SYMBOL_SPECS[s]:
            d = new_inst()
            d.update(spec)
            d.update(st[s].get(spec['key']) or {})
            d.update(scen=spec['scen'], arm=spec['arm'])
            st[s][spec['key']] = d
    return st


def corr_block(st, sym, key, d):
    """Correlation guard (docs/PREREG_crypto_more_coins.md).  For a NEW coin's signal on instance
    `key` in direction d: blocked when MAX_OPEN_PER_ARM positions (open or pending) already exist on
    that key across all symbols, or one already exists in the same direction.  BTC/ETH are never
    blocked.  Returns the reason string, or None when the signal may proceed."""
    if sym in PP.LEGACY_SYMBOLS:
        return None
    busy = []
    for other, insts in st.items():
        if other == sym or other not in SYMBOL_SPECS or not isinstance(insts, dict):
            continue
        pos = (insts.get(key) or {}).get('pos') if isinstance(insts.get(key), dict) else None
        if pos:
            busy.append((other, int(pos.get('d', 0))))
    if len(busy) >= MAX_OPEN_PER_ARM:
        return f'corr_cap: {len(busy)} open/pending on {key} ({", ".join(s for s, _ in busy)}) >= {MAX_OPEN_PER_ARM}'
    same = [s for s, dd in busy if dd == d]
    if same:
        return f'corr_cap: {"long" if d == 1 else "short"} already open/pending on {key} ({", ".join(same)})'
    return None


def save_state(st):
    tmp = STATE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(st, f, indent=1, default=str)
    os.replace(tmp, STATE)


# ---------------- engine ----------------
class Book:
    def __init__(self, sym, st, specs=None):
        self.sym = sym
        self.st = st
        self.specs = tuple(specs or SYMBOL_SPECS.get(sym) or PP.INSTANCES)
        self.dp = PP.px_decimals(sym)          # 2 for BTC/ETH, as before
        p = os.path.join(DATA, f'{sym}_m1.pkl')
        if os.path.exists(p):
            df = pd.read_pickle(p)
            df.index = pd.to_datetime(df.index, utc=True)
            self.m1 = df.sort_index().tail(WARM_BARS)[['o', 'h', 'l', 'c']]
        else:
            self.m1 = pd.DataFrame(columns=['o', 'h', 'l', 'c'])
        self.last_bar = self.m1.index[-1] if len(self.m1) else None
        self._det = {}          # (scen) -> prepare_scenario result, valid for one M15 close

    # ---- feed ----
    def ingest(self, bar_ts, o, h, l, c, src='ws'):
        bar_ts = to_utc(bar_ts)
        if self.last_bar is not None and bar_ts <= self.last_bar:
            return False
        if self.last_bar is not None and bar_ts - self.last_bar > pd.Timedelta(minutes=1):
            gap = int((bar_ts - self.last_bar).total_seconds() // 60) - 1
            self.fill_gap(self.last_bar, bar_ts)
            ev_line(f'{self.sym}_feed', 'skipped', symbol=self.sym,
                    reason=f'missing {gap} m1 bars before {bar_ts} refilled from REST (src={src})')
            self.last_bar = bar_ts - pd.Timedelta(minutes=1)
        self.m1.loc[bar_ts] = [o, h, l, c]
        if len(self.m1) > WARM_BARS:
            self.m1 = self.m1.iloc[-WARM_BARS:]
        self.last_bar = bar_ts
        self._det = {}          # the frame changed: drop the per-M15 detection cache
        for spec in self.specs:
            self.manage(spec['key'], bar_ts, o, h, l, c)
        if (int(bar_ts.value // 10**9) + 60) % 900 == 0:      # this bar closed an M15 period
            self.on_m15_close(bar_ts + pd.Timedelta(minutes=1))
        return True

    def fill_gap(self, frm, to):
        try:
            for r in fetch_range(self.sym, frm, to):
                t = pd.Timestamp(int(r[0]), unit='ms', tz='UTC')
                if frm < t < to:
                    self.m1.loc[t] = [float(r[1]), float(r[2]), float(r[3]), float(r[4])]
            self.m1 = self.m1[~self.m1.index.duplicated()].sort_index().tail(WARM_BARS)
        except Exception as e:
            ev_line(f'{self.sym}_feed', 'error', symbol=self.sym, reason=f'gap fill failed: {e}')

    def refresh(self):
        """pull every closed 1m bar we are missing (last BOOT_FILL_DAYS only) through ingest()."""
        if self.last_bar is None:
            return
        now_floor = pd.Timestamp.now(tz='UTC').floor('min')
        cutoff = now_floor - pd.Timedelta(days=BOOT_FILL_DAYS)
        start = max(self.last_bar + pd.Timedelta(minutes=1), cutoff)
        if start >= now_floor:
            return
        rows = fetch_range(self.sym, start - pd.Timedelta(minutes=1), now_floor)
        n = 0
        for r in rows:
            t = pd.Timestamp(int(r[0]), unit='ms', tz='UTC')
            if t >= now_floor:
                continue
            if self.ingest(t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), src='rest-boot'):
                n += 1
        log(f'{self.sym}: refreshed {n} m1 bars')

    # ---- execution ----
    def blank_day(self, s, d):
        if s['day'] != d:
            s['day'], s['day_trades'], s['day_losses'] = d, 0, 0

    def _fill(self, s, inst, pos, fill, bar_ts, scen, comm_frac, note, how='market'):
        """Shared fill/gate/TP bookkeeping for both entry types (market open, R2 stop)."""
        d = pos['d']
        risk = d * (fill - pos['sl'])
        if risk <= 0:
            s['pos'] = None
            fun(f'{self.sym}_{inst}', 'gate')
            ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, cost_model=scen,
                    entry_type=pos['entry_type'], confirmation=pos['confirmation'],
                    reason=f'invalid risk {risk:.{self.dp}f} at fill')
            return False
        if risk < pos['gate_min']:
            s['pos'] = None
            fun(f'{self.sym}_{inst}', 'gate')
            ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, side='long' if d == 1 else 'short',
                    entry=round(float(fill), self.dp), sl=round(float(pos['sl']), self.dp), rr=PP.RR, cost_model=scen,
                    entry_type=pos['entry_type'], confirmation=pos['confirmation'],
                    bias_reason=pos['bias_reason'],
                    reason=f'cost_gate: SL {risk:.{self.dp}f} < {pos["gate_min"]:.{self.dp}f}')
            return False
        pos.update(entry=float(fill), tp=float(fill + d * PP.RR * risk), risk_dist=float(risk),
                   risk_usd=float(RISK_PCT * s['balance']), comm_px=float(comm_frac * fill),
                   fill_ts=bar_ts.isoformat(), how=how)
        fun(f'{self.sym}_{inst}', 'filled')
        ev_line(f'{self.sym}_{inst}', 'filled', at=bar_ts, symbol=self.sym,
                side='long' if d == 1 else 'short', entry=round(pos['entry'], self.dp),
                sl=round(pos['sl'], self.dp), tp=round(pos['tp'], self.dp), rr=PP.RR,
                risk_usd=round(pos['risk_usd'], 2), balance=round(s['balance'], 2), cost_model=scen,
                entry_type=pos['entry_type'], confirmation=pos['confirmation'],
                bias_reason=pos['bias_reason'], reason=note)
        return True

    def manage(self, inst, bar_ts, o, h, l, c):
        s = self.st[self.sym][inst]
        scen = s['scen']
        comm_frac, sp = PP.scen_params(scen, self.sym)
        pos = s.get('pos')
        if not pos:
            return
        d = pos['d']
        if pos.get('entry') is None:
            if pos.get('stop_level') is not None:            # arm B: R2 stop entry
                if bar_ts >= to_utc(pos['stop_expiry']):
                    fun(f'{self.sym}_{inst}', 'no_trigger')
                    ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, cost_model=scen,
                            entry_type=pos['entry_type'], confirmation=pos['confirmation'],
                            reason=(f'r2_stop_not_triggered: stop {pos["stop_level"]:.{self.dp}f} live '
                                    f'{PP.R2_VALID_BARS} M15 bars to {pos["stop_expiry"]}'))
                    s['pos'] = None
                    return
                trig = float(pos['stop_level'])
                if not ((d == 1 and h >= trig) or (d == -1 and l <= trig)):
                    return
                fill = (max(trig, o) + sp) if d == 1 else (min(trig, o) - sp)
                if not self._fill(s, inst, pos, fill, bar_ts, scen, comm_frac,
                                  f'R2 stop entry triggered at {trig:.{self.dp}f} (bar open {o:.{self.dp}f}), spread {sp}',
                                  how='stop'):
                    return
                pos = s['pos']
            else:                                            # arm A/C: market fill at the 1m open
                if bar_ts > to_utc(pos['sig_ts']):
                    fun(f'{self.sym}_{inst}', 'no_m1')
                    ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, cost_model=scen,
                            entry_type=pos['entry_type'], confirmation=pos['confirmation'],
                            reason=f'entry bar {pos["sig_ts"]} never arrived')
                    s['pos'] = None
                    return
                fill = o + sp if d == 1 else o
                if not self._fill(s, inst, pos, fill, bar_ts, scen, comm_frac,
                                  f'paper fill 1m open, spread {sp}'):
                    return
                pos = s['pos']
        entry, sl, tp = pos['entry'], pos['sl'], pos['tp']
        # a stop entry filled inside this bar: same-bar exits hit the level itself, not the open
        plain = pos.get('how') == 'stop' and pos.get('fill_ts') == bar_ts.isoformat()
        ex = how = None
        if d == 1:                                          # long: exits at the bid
            if l <= sl:
                ex, how = (sl if plain else min(sl, o)), 'SL'
            elif h >= tp:
                ex, how = (tp if plain else max(tp, o)), 'TP'
        else:                                               # short: exits at the ask
            if h + sp >= sl:
                ex, how = (sl if plain else max(sl, o + sp)), 'SL'
            elif l + sp <= tp:
                ex, how = (tp if plain else min(tp, o + sp)), 'TP'
        if how is None:
            return
        r = ((ex - entry) * d - pos['comm_px']) / pos['risk_dist']
        pnl = r * pos['risk_usd']
        s['balance'] = float(s['balance'] + pnl)
        self.blank_day(s, pos['day'])
        s['day_trades'] += 1
        s['day_losses'] += int(r < 0)
        s['pos'] = None
        fun(f'{self.sym}_{inst}', 'closed')
        ev_line(f'{self.sym}_{inst}', 'closed', at=bar_ts, symbol=self.sym,
                side='long' if d == 1 else 'short', entry=round(entry, self.dp), sl=round(sl, self.dp),
                tp=round(tp, self.dp),
                rr=PP.RR, risk_usd=round(pos['risk_usd'], 2), result_R=round(r, 4), pnl_usd=round(pnl, 2),
                balance=round(s['balance'], 2), cost_model=scen, entry_type=pos['entry_type'],
                confirmation=pos['confirmation'], bias_reason=pos['bias_reason'],
                reason=(f'{how} exit={ex:.{self.dp}f} entry_ts={pos["fill_ts"]} exit_ts={bar_ts} '
                        f'day={s["day_trades"]}t/{s["day_losses"]}l'))

    def on_m15_close(self, m15_close):
        m15_close = to_utc(m15_close)
        for spec in self.specs:
            inst = spec['key']
            s = self.st[self.sym][inst]
            self.blank_day(s, (m15_close - pd.Timedelta(minutes=PP.TF)).strftime('%Y-%m-%d'))
            if s['last_m15_close'] is not None and m15_close <= pd.Timestamp(s['last_m15_close']):
                continue
            self.scan(inst, m15_close)
            s['last_m15_close'] = m15_close.isoformat()

    def scan(self, inst, m15_close):
        if len(self.m1) < 5000:
            return
        s = self.st[self.sym][inst]
        scen, arm = s['scen'], s.get('arm')
        fun(f'{self.sym}_{inst}', 'm15_bars')
        try:
            got = self._det.get(scen)          # A/B/C share the frozen detection for one cost model
            if got is None:
                got = PP.prepare_scenario(self.m1[['o', 'h', 'l', 'c']], self.sym, scen)
                self._det[scen] = got
            P, S, BE, M, evs = got
        except Exception as e:
            ev_line(f'{self.sym}_{inst}', 'error', symbol=self.sym, cost_model=scen,
                    reason=f'detection failed: {type(e).__name__} {e}')
            return
        bts = np.array([e['ts'] for e in BE], dtype='datetime64[ns]') if BE else np.array([], dtype='datetime64[ns]')
        fun_ctx(f'{self.sym}_{inst}', P, S, BE, n64(m15_close))
        consumed = set(n64(x) for x in s['consumed'])
        used = set(s['used'])
        dkey = (m15_close - pd.Timedelta(minutes=PP.TF)).strftime('%Y-%m-%d')
        m15_naive = to_utc(m15_close).tz_localize(None)      # engine bar times are naive UTC
        for e in evs:
            if pd.Timestamp(e['ts']) != m15_naive:
                continue
            key = f"{e['type']}|{pd.Timestamp(P['bclose'][e['t_ev']])}|{e['d']}"
            if key in used:
                continue
            fun(f'{self.sym}_{inst}', 'events')
            if s['pos'] is not None:
                fun(f'{self.sym}_{inst}', 'busy')
                continue
            self.blank_day(s, dkey)
            if s['day_trades'] >= PP.DAILY_MAX_TRADES or s['day_losses'] >= PP.DAILY_MAX_LOSSES:
                fun(f'{self.sym}_{inst}', 'day_stop')
                ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, cost_model=scen,
                        entry_type=e['type'], confirmation=e['kind'],
                        reason=f'daily_stop {s["day_trades"]}t/{s["day_losses"]}l on {dkey}')
                continue
            bi = PP.bias_ok(BE, bts, e['ts'], e['d'], P['bclose'][e['t_ev']], consumed)
            if bi is None:
                fun(f'{self.sym}_{inst}', 'bias')
                continue
            ok, why = PP.arm_accept(arm, e)
            if not ok:                                       # arm C: R3 thrust-not-climax filter
                fun(f'{self.sym}_{inst}', 'r3_reject')
                used.add(key)
                ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, cost_model=scen,
                        side='long' if e['d'] == 1 else 'short',
                        entry_type=e['type'], confirmation=e['kind'],
                        reason=f'r3_filter: {why}')
                continue
            capped = corr_block(self.st, self.sym, inst, int(e['d']))
            if capped:
                fun(f'{self.sym}_{inst}', 'corr_cap')
                ev_line(f'{self.sym}_{inst}', 'skipped', symbol=self.sym, cost_model=scen,
                        side='long' if e['d'] == 1 else 'short', sl=round(float(e['sl']), self.dp),
                        entry_type=e['type'], confirmation=e['kind'],
                        bias_reason=PP.bias_reason(BE[bi]), reason=capped)
                continue
            used.add(key)
            consumed.add(n64(BE[bi]['ts']))
            pos = dict(sig_ts=to_utc(e['ts']).isoformat(), d=int(e['d']), entry=None,
                       sl=float(e['sl']), tp=None, gate_min=float(e['gate_min']), day=dkey,
                       entry_type=e['type'], confirmation=e['kind'], scen=scen, arm=arm,
                       bias_reason=PP.bias_reason(BE[bi]))
            extra = ''
            if PP.ARM_KIND.get(arm or 'A') == 'stop':        # arm B: R2 stop entry, 3 M15 bars live
                lvl = float(e['bar_hi'] if e['d'] == 1 else e['bar_lo'])
                pos['stop_level'] = lvl
                pos['stop_expiry'] = (to_utc(m15_close) + pd.Timedelta(
                    minutes=PP.R2_VALID_BARS * PP.TF)).isoformat()
                extra = (f' | R2 stop {lvl:.{self.dp}f} ({PP.R2_VALID_BARS} x M15, '
                         f'to {pos["stop_expiry"]})')
            s['pos'] = pos
            fun(f'{self.sym}_{inst}', 'signal')
            ev_line(f'{self.sym}_{inst}', 'signal', at=m15_close, symbol=self.sym,
                    side='long' if e['d'] == 1 else 'short', sl=round(float(e['sl']), self.dp), rr=PP.RR,
                    cost_model=scen, entry_type=e['type'], confirmation=e['kind'],
                    bias_reason=s['pos']['bias_reason'],
                    reason=(f'M15 {e["type"]} {e["kind"]} confirmed at {m15_close}, '
                            f'gate {e["gate_min"]:.{self.dp}f}{extra}'))
        cut = m15_naive - pd.Timedelta(days=2)
        s['consumed'] = sorted(str(pd.Timestamp(x)) for x in consumed if pd.Timestamp(x) > cut)[-200:]
        s['used'] = list(used)[-400:]

    def catch_up(self):
        """scan M15 closes that were missed while the service was down (bounded)."""
        if self.last_bar is None:
            return
        newest = self.last_bar.floor('15min')               # last fully closed M15
        for spec in self.specs:
            s = self.st[self.sym][spec['key']]
            if s['last_m15_close'] is None:
                s['last_m15_close'] = (newest - pd.Timedelta(minutes=15)).isoformat()
        start = max(pd.Timestamp(self.st[self.sym][spec['key']]['last_m15_close'])
                    for spec in self.specs)
        missed = int((newest - start).total_seconds() // 900)
        if missed > CATCHUP_MAX_M15:
            log(f'{self.sym}: {missed} missed M15 bars > cap {CATCHUP_MAX_M15}, skipping to newest')
            for spec in self.specs:
                self.st[self.sym][spec['key']]['last_m15_close'] = (newest - pd.Timedelta(minutes=15)).isoformat()
            return
        if missed > 0:
            log(f'{self.sym}: catching up {missed} M15 bars')
        t = start + pd.Timedelta(minutes=15)
        while t <= newest:
            for spec in self.specs:
                s = self.st[self.sym][spec['key']]
                if pd.Timestamp(s['last_m15_close']) < t:
                    self.scan(spec['key'], t)
                    self.st[self.sym][spec['key']]['last_m15_close'] = t.isoformat()
            t += pd.Timedelta(minutes=15)


# ---------------- feeds ----------------
def route_msg(msg, books):
    """Route one combined-stream kline message to its Book.  Returns the symbol for any kline
    message (closed or not), None for non-kline frames; only closed bars of a known symbol are
    ingested."""
    k = (msg.get('data') or msg).get('k')
    if not k:
        return None
    if k.get('x') and k['s'] in books:
        books[k['s']].ingest(pd.Timestamp(int(k['t']), unit='ms', tz='UTC'), float(k['o']), float(k['h']),
                             float(k['l']), float(k['c']), src='ws')
    return k['s']


async def ws_feed(books, status):
    import websockets
    while True:
        for url in WS_URLS:
            try:
                async with websockets.connect(url, ping_interval=20, close_timeout=5, open_timeout=15) as ws:
                    t0 = time.time()
                    got = 0
                    while time.time() - t0 < 25:                     # verify data actually arrives
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=25))
                        if route_msg(msg, books) is None:
                            continue
                        got += 1
                        if got >= 2 and time.time() - t0 > 5:
                            break
                    if got == 0:
                        raise RuntimeError('no kline messages in 25 s')
                    status.update(url=url, ws_ok=True, last_ws=now().isoformat())
                    ev_line(None, 'reconnected', reason=f'websocket {url} verified ({got} msgs in {time.time()-t0:.0f}s)')
                    log(f'ws connected {url}')
                    while True:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=120))
                        if (msg.get('data') or msg).get('k'):
                            status['last_ws'] = now().isoformat()
                        route_msg(msg, books)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                status['ws_ok'] = False
                ev_line(None, 'disconnected', reason=f'{url}: {type(e).__name__} {e}')
                log(f'ws {url} failed: {type(e).__name__} {e}')
        await asyncio.sleep(10)


async def rest_watchdog(books, status):
    """re-feed any closed 1m bar the websocket missed; carries the feed alone if WS is down."""
    while True:
        await asyncio.sleep(REST_POLL_S)
        for sym, bk in books.items():
            try:
                rows = await asyncio.get_running_loop().run_in_executor(None, rest_klines, sym, None, None, 5)
                now_floor = pd.Timestamp.now(tz='UTC').floor('min')
                for r in rows:
                    t = pd.Timestamp(int(r[0]), unit='ms', tz='UTC')
                    if t < now_floor:
                        bk.ingest(t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), src='rest')
                status['last_rest'] = now().isoformat()
            except Exception as e:
                ev_line(f'{sym}_feed', 'error', symbol=sym, reason=f'rest poll: {type(e).__name__} {e}')


async def heartbeat(books, status, startup_burst=2):
    """one line per instance; two extra heartbeats in the first two minutes prove liveness
    right after a deploy, then the regular 30-minute cadence."""
    n = 0
    while True:
        try:
            for sym, bk in books.items():
                for spec in bk.specs:
                    s = bk.st[sym][spec['key']]
                    bk.blank_day(s, now().strftime('%Y-%m-%d'))
                    pos = s.get('pos')
                    ev_line(f"{sym}_{spec['key']}", 'heartbeat', symbol=sym, cost_model=spec['scen'],
                            balance=round(s['balance'], 2),
                            reason=(f"last_m1={bk.last_bar} m15={s['last_m15_close']} bars={len(bk.m1)} "
                                    f"pos={'flat' if not pos else ('pending' if pos.get('entry') is None else 'open')} "
                                    f"day={s['day']} {s['day_trades']}t/{s['day_losses']}l "
                                    f"ws_ok={status.get('ws_ok')} url={status.get('url')} "
                                    f"last_ws={status.get('last_ws')} last_rest={status.get('last_rest')}"))
        except Exception as e:
            log(f'heartbeat failed: {e}')
        n += 1
        await asyncio.sleep(60 if n <= startup_burst else HEARTBEAT_MIN * 60)


async def main():
    os.makedirs(DATA, exist_ok=True)
    fun_load()
    st = load_state()
    books = {}
    for sym in SYMBOLS:
        bk = Book(sym, st)
        log(f'{sym}: {len(bk.m1)} m1 bars, last={bk.last_bar}')
        if len(bk.m1) < 5000:
            # a coin with no cache (first start after adding it) gets the full detection window
            days = BOOT_FILL_DAYS if sym in PP.LEGACY_SYMBOLS else NEW_COIN_WARM_DAYS
            t0 = pd.Timestamp.now(tz='UTC').floor('min') - pd.Timedelta(days=days)
            df = to_frame(fetch_range(sym, t0 - pd.Timedelta(minutes=1), pd.Timestamp.now(tz='UTC').floor('min')))
            bk.m1 = df[['o', 'h', 'l', 'c']].tail(WARM_BARS)
            bk.last_bar = bk.m1.index[-1] if len(bk.m1) else None
            bk.m1.to_pickle(os.path.join(DATA, f'{sym}_m1.pkl'))
            log(f'{sym}: warm start with {len(bk.m1)} bars')
        books[sym] = bk
        bk.refresh()
        bk.catch_up()
    save_state(st)

    status = dict(url=None, ws_ok=False)
    tasks = [asyncio.create_task(ws_feed(books, status)),
             asyncio.create_task(rest_watchdog(books, status)),
             asyncio.create_task(heartbeat(books, status))]

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    last_save = time.time()
    while not stop.is_set():
        await asyncio.sleep(5)
        if time.time() - last_save > 30:
            save_state(st)
            for sym, bk in books.items():
                try:
                    bk.m1.tail(WARM_BARS).to_pickle(os.path.join(DATA, f'{sym}_m1.pkl'))
                except Exception as e:
                    log(f'{sym} persist failed: {e}')
            fun_save()
            last_save = time.time()
        try:
            fun_emit_due()                                   # diagnostics only
        except Exception as e:
            log(f'funnel emit failed: {e}')
        for sym, bk in books.items():
            if bk.last_bar is None:
                continue
            age = (now() - (bk.last_bar + pd.Timedelta(minutes=1)).to_pydatetime()).total_seconds()
            if age > STALE_S and int(time.time()) % 300 < 6:
                ev_line(f'{sym}_feed', 'error', symbol=sym,
                        reason=f'stale feed: last 1m bar {bk.last_bar} ({age:.0f}s old, ws_ok={status.get("ws_ok")})')
    save_state(st)
    fun_save()
    for t in tasks:
        t.cancel()
    log('stopped')


if __name__ == '__main__':
    while True:
        try:
            asyncio.run(main())
            break
        except Exception as e:
            log(f'FATAL, restarting in 15s: {type(e).__name__} {e}')
            traceback.print_exc()
            time.sleep(15)
