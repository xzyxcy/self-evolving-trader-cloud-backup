"""实时模拟局的本地检查点。只序列化数据，不保存客户端、回调或凭据。"""
import gzip
import json
import os
import re
from dataclasses import asdict

import pandas as pd

from sim.engine import Episode, EpisodeState, ExecutionCosts, Order, Position, ZonePlan



FIELDS = ('episode_id', 'done', 'skip_events', 'skip_count', 'skip_left', 'active',
          'i0', 'step', 'rezone_count', 'engaged', 'atr', 'upper_band', 'lower_band', '_bars')


def write(path, data):
    raw = json.dumps(data, ensure_ascii=False, default=lambda x: x.item()).encode('utf-8')
    if path.suffix == '.gz':
        raw = gzip.compress(raw, compresslevel=1)
    tmp = path.with_suffix(path.suffix + '.tmp')
    with tmp.open('wb') as f:
        if path.name.startswith('.'):
            os.chmod(tmp, 0o600)
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


_AI_MEMORY_FIELDS = (
    'plan_cycle', 'plan_upper', 'plan_lower', 'plan_reason',
    'cycle_streak', 'prev_was_range', 'prev_action', 'prev_reason',
    'last_model', 'models_used',
)


def snapshot(engine):
    r = engine.runner
    end = engine.queue[0] if engine.queue else len(engine.m15)
    # 只保存已消费的主图，未处理的收盘线重启后从行情源重新取。
    frame = engine.m15.iloc[:end]
    indices = {id(step): n for n, step in enumerate(r.ep.steps)} if r.ep else {}
    ai_data = {k: getattr(engine.ai, k) for k in ('around_time', 'last_cycle', 'usage')}
    for k in _AI_MEMORY_FIELDS:
        if hasattr(engine.ai, k):
            ai_data[k] = getattr(engine.ai, k)
    ep_data = asdict(r.ep) if r.ep else None
    return dict(version=1, analysis_source="fapi.binance.com" if engine.source=="binance" else engine.source, market=[engine.source, engine.symbol, engine.interval],
                frame=frame.to_dict('list'), cursor=int(frame.time.iloc[-1]),
                order_window=engine._order_window,
                intrabar_fill=getattr(engine, '_intrabar_fill', None),
                reviewed_zones=sorted(r.reviewed_zones),
                last_action=engine._last_action_time,
                ai=ai_data,
                runner={k: getattr(r, k) for k in FIELDS}, costs=asdict(r.costs),
                plan=asdict(r.plan), state=asdict(r.state), ep=ep_data,
                reviews=[[offset, indices[id(step)], asdict(before), asdict(after)]
                         for offset, step, before, after in r._reviews])


def _state(d):
    return EpisodeState(Order(**d['pending']) if d['pending'] else None,
                        Position(**d['position']) if d['position'] else None, d['risk'])


def recover_pending(r, frame, cursor, interval):
    """Recover creation from the applied decision, never refresh an old order's TTL."""
    from sim import config as C
    from sim.engine import _snap, BarDecision
    o = r.state.pending
    limit = C.max_pending_bars_for(interval)
    if not o or r.state.position or not limit or not r.ep:
        return
    times = frame.time
    stamp = o.placed_time
    if stamp is None:
        for step in reversed(r.ep.steps):
            dec = step.get("decision") or {}
            if dec.get("action") in ("cancel", "filled") and step.get("extra",{}).get("applied",True):
                break
            if dec.get("action") != "place_"+o.kind or not (step.get("extra") or {}).get("applied"):
                continue
            if dec.get("side") == o.side and dec.get("entry")==o.entry:
                stamp = step.get("t")
            break
        if stamp is None and o.placed_bar is not None and 0 <= o.placed_bar < len(times):
            stamp = int(times.iloc[o.placed_bar])
    if stamp is not None and stamp in times.values:
        idx = int(times.searchsorted(stamp))
        if len(times)-1-idx < limit:
            o.placed_bar, o.placed_time = idx, int(stamp)
            return
    r.state.pending = None
    r.ep.steps.append(_snap(len(frame)-1,frame.iloc[-1],r.state,
        BarDecision("cancel",reason="恢复时撤销超期或创建时间不可验证的本地挂单"),
        extra={"auto_expire":True,"applied":True,"restored":True,"expired_order":asdict(o)}))


def restore(engine, path, fresh, *, official=False, forming=None):
    with gzip.open(path, 'rt', encoding='utf-8') as f:
        data = json.load(f)
    if data['version'] != 1 or data['market'] != [engine.source, engine.symbol, engine.interval]:
        raise ValueError('存档与当前数据源、品种或周期不匹配，已保留原存档')
    old = pd.DataFrame(data['frame'])
    cursor = data['cursor']
    ident = engine.instance_id
    prefix = 'live_' if ident == 'default' else f'live_{ident}_'
    episode_id = data['runner']['episode_id']
    valid_id = re.fullmatch(prefix + r'\d+', episode_id)
    if ident == 'm1':  # 首次从单市场迁入时可接续未完成的旧局
        valid_id = valid_id or re.fullmatch(r'live_\d+', episode_id)
    if int(old.time.iloc[-1]) != cursor or not valid_id:
        raise ValueError('模拟局存档校验失败')
    if not fresh.time.is_monotonic_increasing or not fresh.time.is_unique:
        raise ValueError('行情时间重复或乱序')
    if official:
        from . import primary_quotes, binance_feed
        new_frame = primary_quotes.rebase(old,fresh,engine.interval,
            lambda end,n:binance_feed.before(engine.symbol,engine.interval,end,n))
        fresh = binance_feed.add_indicators(new_frame,engine.interval)
        old = fresh.iloc[:len(old)].copy()
    newer = fresh[fresh.time > cursor]
    # While Binance owns a submitted reversal, recover it by its client ID
    # before replaying any bars. A long outage can exceed the feed lookback.
    from . import demo_reverse, demo_resting
    venue_recovery = False
    if demo_resting.busy(engine):
        journal=json.loads(demo_resting.path(engine).read_bytes())
        if (journal["symbol"]!=engine.symbol or journal["interval"]!=engine.interval
                or journal["ep"]!=episode_id or int(fresh.time.iloc[-1])<cursor
                or demo_reverse.busy(engine)):
            raise ValueError("预挂单与原策略局不匹配，保留订单记录")
        venue_recovery=True
    if demo_reverse.busy(engine):
        journal = json.loads(demo_reverse.path(engine).read_text())
        venue_recovery = (journal["symbol"] == engine.symbol and
                          episode_id in (journal["old"], journal.get("new")) and
                          journal["stage"] in ("close_sent","archive","prepare","entry_sent","emergency_sent") and
                          int(fresh.time.iloc[-1]) >= cursor)
    if not data['runner']['done'] and not venue_recovery:
        if int(fresh.time.iloc[-1]) < cursor or (cursor not in fresh.time.values and
                int(fresh.time.iloc[0]) != cursor + engine.tf_sec):
            raise ValueError('停机期间的行情未覆盖上次收盘，已保护原局，不能跳过缺失行情')
        if engine.source in ('binance', 'binance_spot') and any(
                int(t) != cursor + i * engine.tf_sec for i, t in enumerate(newer.time, 1)):
            raise ValueError('停机期间币安行情不连续，已保护原局')
    merged = pd.concat([old, newer], ignore_index=True)
    engine._prepare_ai(old, len(old) - 1)
    r = engine.runner
    for k in FIELDS:
        setattr(r, k, data['runner'][k])
    r.reviewed_zones = set(data.get('reviewed_zones', ()))  # 兼容旧存档
    r.state, r.plan = _state(data['state']), ZonePlan(**data['plan'])
    saved=ExecutionCosts(**data['costs'])
    if saved.commission or not r.costs.commission:
        r.costs=saved
    r.ep = Episode(**data['ep']) if data['ep'] else None
    if not venue_recovery and not r.done:
        # A venue order has its own GTD/recovery journal. A local intent which
        # aged out during downtime must never first match a historical high/low.
        recover_pending(r, merged if engine.source=="binance" else old, cursor, engine.interval)
    if r.ep and r.ep.episode_id != r.episode_id:
        raise ValueError('模拟局编号不一致')
    r._reviews = [(offset, r.ep.steps[n], _state(before), _state(after))
                  for offset, n, before, after in data['reviews']]
    for k in ('around_time', 'last_cycle', 'usage'):
        setattr(engine.ai, k, data['ai'][k])
    for k in _AI_MEMORY_FIELDS:
        if k in data['ai']:
            setattr(engine.ai, k, data['ai'][k])
    if r.ep:
        engine.ai.last_trace = next((s['extra']['trace'] for s in reversed(r.ep.steps)
                                     if (s.get('extra') or {}).get('trace')), None)
    engine._order_window, engine._last_action_time = data['order_window'], data['last_action']
    engine._intrabar_fill = data.get('intrabar_fill')
    if official and data.get("analysis_source")!="fapi.binance.com":
        # Keep a local intent's original expiry. Never import pre-cutover
        # highs/lows from the new venue as post-order touches.
        if r.state.pending and not r.state.position and not venue_recovery:
            if not forming or len(newer):
                raise ValueError("待触发单需使用同一收盘游标切换行情")
            engine._order_window=dict(time=forming["time"],baseline=dict(forming),bar=None)
        if not r.state.position:
            engine._intrabar_fill=None
    engine.queue.clear()
    engine.queue.extend(range(len(old), len(merged)))
    engine._offline_end = len(merged) - 1
    return merged
