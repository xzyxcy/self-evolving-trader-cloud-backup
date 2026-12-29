"""Offline tests for Demo USD-M entries. Network, AI and orders are all fixtures."""
import dataclasses
from copy import deepcopy
from collections import deque
from types import SimpleNamespace as N
from unittest.mock import Mock
import threading
import time
import httpx
import pandas as pd
import pytest
from web import demo_liquidity as L, binance_executor as E, live, fill_basis
from sim import engine as S,config as C

SY='BTCUSDT'
def depth():
    return dict(E=int(time.time()*1000),T=int(time.time()*1000)-20,lastUpdateId=3,
                bids=[['99.9','0.1'],['99.8','0.2'],['99.6','4']],
                asks=[['100.1','0.1'],['100.2','0.2'],['101','4']])

@pytest.mark.parametrize('side,px,qty,ok',[
    ('buy',100,'0.1',False),('buy','100.1','.1',True),('buy','100.1','.2',False),
    ('buy','100.2','.3',True),('buy',100.2,'.30000001',False),
    ('sell','100','.1',False),('sell','99.9','.1',True),('sell','99.9','.2',False),
    ('sell','99.8','.3',True),('sell','99.8','.30000001',False)])
def test_match_opposite_levels_only(side,px,qty,ok):
    assert (not L.check(depth(),side,px,qty,time.time()))==ok

@pytest.mark.parametrize('case',['stale','future','symbol','empty','cross','reverse','duplicate',
                                  'nan','inf','negative','badtime','timeout','429','malformed'])
def test_unusable_depth_never_authorizes(monkeypatch,case):
    d=depth()
    if case=='stale': d['T']-=4000
    if case=='future':d['E']+=4000
    if case=='symbol':d['symbol']='ETHUSDT'
    if case=='empty':d['asks']=[]
    if case=='cross':d['bids'][0][0]='101'
    if case=='reverse':d['asks'].reverse()
    if case=='duplicate':d['asks'][0][0]='100.2'
    if case=='nan':d['asks'][0][0]='NaN'
    if case=='inf':d['asks'][1][1]='Infinity'
    if case=='negative':d['asks'][1][1]='-0.02'
    if case=='badtime':d.pop('E')
    if case=='malformed':d['bids']=[['99']]
    getter=Mock(return_value=N(status_code=429 if case=='429'else 200,json=lambda:d))
    if case=='timeout':getter.side_effect=httpx.ReadTimeout('timeout')
    monkeypatch.setattr(L.binance_feed._client,'get',getter)
    assert L.reason(SY,'buy',100.2,'.3')
    getter.assert_called_once_with('https://demo-fapi.binance.com/fapi/v1/depth',
                                    params={'symbol':SY,'limit':20},timeout=1.25)

def new_engine(monkeypatch):
    C.set_timeframe('15m')
    cfg=E.ExecutorConfig(mode='demo',symbol=SY)
    a=E.ExecutionAdapter(cfg)
    a.enabled=True
    x=a.executor=Mock(config=cfg,symbol=SY)
    a.check_entry_gap=Mock(side_effect=lambda *_:time.time())
    x._filters.return_value={'PRICE_FILTER':{'tickSize':'0.1'}}
    x.preflight.return_value=dict(equity=2000,daily_realized_pnl=0)
    x.quantity_for_risk.return_value='.3'
    x.place_order.return_value=dict(status='FILLED',avgPrice='100.12',executedQty='0.3',side='BUY',symbol=SY)
    x.position_snapshot.return_value=None
    a._demo_stop=Mock()
    e=live.LiveEngine.__new__(live.LiveEngine)
    e.execution_adapter=a;e.lock=threading.RLock()
    e.symbol=SY;e.source='binance';e.interval='15m';e.tf_sec=900;e.paused=False;e.ai_busy=False
    e.switch_req=None;e.error='';e.queue=deque()
    t=int(time.time())//900*900
    e._order_window=e._intrabar_fill=None
    e._save_active=Mock();e._notify_step_events=Mock()
    e.price=100.15
    e.m15=pd.DataFrame([dict(time=t-900,open=102,high=103,low=101,close=102,atr=1)])
    e.forming=dict(time=t,open=101.,high=101.,low=100.,close=100.15)
    r=e.runner=S.EpisodeRunner(Mock(),'fixture',use_ticks=False)
    r.active=True;r.engaged=True;r.plan=S.ZonePlan('震荡区间',110,90)
    r._make_ep(0,t-900,1)
    r.await_exchange=lambda:True
    r.pending_gate=lambda o:L.probe(e,o)
    r.state.pending=S.Order('limit','buy',100.25,98,105,108,placed_bar=0,placed_time=t-900,
                            signal_atr=1.,signal_cycle='震荡区间')
    return e,r,a,x

def test_precheck_unmarketable_keeps_original_and_no_api_order(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    order=r.state.pending
    order.entry=100.
    monkeypatch.setattr(L.binance_feed._client,'get',Mock(return_value=N(status_code=200,json=depth)))
    assert not e._check_live_execution(e.m15)
    assert order is r.state.pending and not r.state.position and not r.ep.steps
    assert '卖价' in e._view_pos_pend(r.state)[1]['execution_note']
    x.preflight.assert_not_called();x.place_order.assert_not_called()
    e._notify_step_events.assert_not_called()

def test_late_depth_miss_then_fresh_fill_and_stop(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    orig=dataclasses.asdict(r.state.pending)
    checks=Mock(side_effect=['','可见数量不足','',''])
    monkeypatch.setattr(L,'reason',checks)
    assert e._check_live_execution(e.m15)
    assert checks.call_args.args==(SY,'buy','100.2','.3')
    assert dataclasses.asdict(r.state.pending)==orig and not r.state.position
    assert not r.done and not e.paused and not r.ep.steps and not a.last_error
    x.place_order.assert_not_called();a._demo_stop.assert_not_called()
    e._notify_step_events.assert_not_called()
    assert not e._check_live_execution(e.m15) and checks.call_count==2
    r.state.pending._probe_after=0
    assert e._check_live_execution(e.m15)
    assert checks.call_args_list[2].args[-1]=='.3'
    assert x.place_order.call_count==1 and a._demo_stop.call_count==1
    args=x.place_order.call_args.kwargs
    assert (args['type'],args['price'],args['timeInForce'],args['quantity'])==('LIMIT','100.2','FOK','.3')
    assert r.state.position.entry==100.12 and r.state.position.venue_qty==.3
    assert r.ep.steps[-1]['extra']['filled_at']==100.12
    assert e._notify_step_events.call_count==1

def test_official_untouched_no_probe(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    r.state.pending.entry=98.
    check=Mock()
    monkeypatch.setattr(L,'reason',check)
    assert not e._check_live_execution(e.m15)
    check.assert_not_called();x.place_order.assert_not_called()

def test_expiry_never_extended_even_with_touch(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    order=r.state.pending
    order.placed_time-=900*6
    check=Mock()
    monkeypatch.setattr(L,'reason',check)
    assert not e._check_live_execution(e.m15)
    r.decider.decide.return_value=S.BarDecision('hold')
    e.m15.loc[0,'low']=99
    frame=pd.concat([e.m15.assign(time=order.placed_time+i*900) for i in range(7)],ignore_index=True)
    r.feed(frame,6)
    assert not r.state.pending and not r.state.position
    assert any(s['extra'].get('auto_expire') for s in r.ep.steps)
    x.place_order.assert_not_called();check.assert_not_called()

def test_wait_gate_on_close_still_allows_ai_cancel(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    e.m15.loc[0,'low']=99
    r.decider.decide.return_value=S.BarDecision('cancel')
    monkeypatch.setattr(L,'reason',Mock(return_value='盘口未到'))
    r.feed(e.m15,0)
    assert r.decider.decide.call_count==1
    assert not r.state.pending and not r.state.position and r.ep.steps[-1]['decision']['action']=='cancel'
    x.place_order.assert_not_called()

@pytest.mark.parametrize('mode',['paper','live','signal'])
def test_non_demo_unchanged(monkeypatch,mode):
    e,r,a,x=new_engine(monkeypatch)
    a.config=N(mode=mode)
    chk=Mock()
    monkeypatch.setattr(L,'reason',chk)
    assert L.probe(e,r.state.pending)
    chk.assert_not_called()

def test_inflight_not_shown_as_position(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    assert r.fill_live_pending(0,e.forming)
    pos,pending,tentative=e._view_pos_pend(r.state)
    assert not pos and pending['confirming'] and not tentative

@pytest.mark.parametrize('proof',[None,'venue_qty','venue_order_id','planned_entry'])
def test_archived_reconciled_without_proof_not_a_fill(proof):
    raw=dict(t=123,decision=dict(action='filled'),position={},extra={'filled_at':49720,'settled_at':1798381094})
    if proof=='venue_qty':raw['position'][proof]=.01
    elif proof:raw['extra'][proof]=123
    episode=dict(meta=dict(exchange_reconciled=True),episode_id='old',steps=[raw])
    out=live.LiveEngine._summary(episode)['steps'][0]
    assert out['action']==('filled'if proof else 'unconfirmed')
    assert out['filled_at']==(49720 if proof else None)
    assert raw['decision']['action']=='filled'

def test_tp1_missing_depth_leaves_stop(monkeypatch):
    e,r,a,x=new_engine(monkeypatch)
    x.positions.return_value=[dict(positionAmt='0.3',positionSide='BOTH',entryPrice='100')]
    x.floor_quantity.return_value='0.15'
    monkeypatch.setattr(fill_basis,'book',lambda *_:106.)
    why=Mock(return_value='不足')
    monkeypatch.setattr(L,'reason',why)
    with pytest.raises(E.UnfilledLimit):a.partial_close(dict(side='buy',entry=100,venue_qty=.3,tp1=105))
    assert why.call_args.args==(SY,'sell','105','0.15')
    x.place_order.assert_not_called();x.cancel_all.assert_not_called()

@pytest.mark.parametrize('remains',[True,False])
def test_tp1_rejection_checks_size_and_protection(monkeypatch,remains):
    e,r,a,x=new_engine(monkeypatch)
    qty=dict(positionAmt='.3',positionSide='BOTH',entryPrice='100')
    x.positions.side_effect=[[qty],[qty] if remains else []]
    x.floor_quantity.return_value='0.15'
    x.place_order.side_effect=E.BinanceAPIError('FOK',code=-5021)
    a._episode_tag='tag';a._side='buy'
    monkeypatch.setattr(fill_basis,'book',lambda *_:106.)
    monkeypatch.setattr(L,'reason',lambda *_:'')
    with pytest.raises(E.UnfilledLimit if remains else E.RiskBlocked):
        a.partial_close(dict(side='buy',entry=100,venue_qty=.3,tp1=105,_prior_stop=98))
    assert x.place_order.call_count==1
    if remains:
        assert a._demo_stop.call_args.kwargs['restore'] and a._demo_stop.call_args.args[0]==98
    else:a._demo_stop.assert_not_called()
