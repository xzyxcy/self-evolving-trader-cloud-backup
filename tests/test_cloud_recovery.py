"""Regression coverage for rejected Demo entries and delayed USD-M data. No external calls."""
import dataclasses
import threading
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace as N
from unittest.mock import Mock
import pytest
from web import binance_feed as F, primary_quotes as Q, live, binance_executor as E
from microstructure import storage
from sim import engine as S

SY = 'BTCUSDT'

def setup(code=-5021, mode='demo'):
    cfg=E.ExecutorConfig(mode=mode,symbol=SY)
    a=E.ExecutionAdapter(cfg)
    a.enabled=True
    ex=a.executor=Mock(config=cfg,symbol=SY)
    ex.place_order.side_effect=E.BinanceAPIError('test',code=code)
    ex.all_positions.return_value=[dict(symbol='ETHUSDT',positionAmt='0.01')]
    ex.open_orders.return_value=[]
    ex._request.return_value=[]
    return a,ex

def submit(a, **options):
    opts=dict(limit='49720.0',side='BUY',quantity='0.01')
    opts.update(options)
    return a._market_fill('set-open-abc',**opts)

def test_structured_code():
    x=E.BinanceExecutor.__new__(E.BinanceExecutor)
    x.config=E.ExecutorConfig(mode='demo',symbol=SY)
    x._client=Mock()
    x._client.request.return_value=N(status_code=400,json=lambda:dict(code=-5021,msg='FOK expired'))
    with pytest.raises(E.BinanceAPIError) as e:
        x._request('POST','/fapi/v1/order')
    assert e.value.code==-5021
    assert x._client.request.call_count==1

@pytest.mark.parametrize('code',[-5021,'-5021'])
def test_no_fill_when_flat_only(code):
    a,x=setup(code)
    with pytest.raises(E.UnfilledLimit,match='-5021'):
        submit(a)
    assert x.place_order.call_count==1 and x.place_order.call_args.kwargs['timeInForce']=='FOK'
    assert x.all_positions.call_count==2
    x._request.assert_called_once_with('GET','/fapi/v1/openAlgoOrders',{'symbol':SY},signed=True)
    x.query_order.assert_not_called()
    x.place_algo_order.assert_not_called()

@pytest.mark.parametrize('case',['has_position','appears','missing_amount','malformed','orders','algos',
                                 'no_reply','wrong_env','wrong_symbol','malformed_orders','nan'])
def test_must_not_unlock_uncertain_account(case):
    a,x=setup()
    with_pos=[dict(symbol=SY,positionAmt='-0.005')]
    if case=='has_position': x.all_positions.return_value=with_pos
    if case=='appears': x.all_positions.side_effect=[[],with_pos]
    if case=='missing_amount':x.all_positions.return_value=[dict(symbol=SY)]
    if case=='malformed':x.all_positions.return_value={}
    if case=='nan':x.all_positions.return_value=[dict(symbol=SY,positionAmt="NaN")]
    if case=='orders':x.open_orders.return_value=[{}]
    if case=='malformed_orders':x.open_orders.return_value=None
    if case=='algos':x._request.return_value=[{}]
    if case=='no_reply':x._request.side_effect=TimeoutError
    if case=='wrong_env':x.config=E.ExecutorConfig(mode='live',symbol=SY)
    if case=='wrong_symbol':x.symbol='ETHUSDT'
    with pytest.raises(E.RiskBlocked): submit(a)
    assert x.place_order.call_count==1
    x.cancel_all.assert_not_called()

@pytest.mark.parametrize('case',['market','live','other','text','reduce'])
def test_no_generic_recovery(case):
    a,x=setup(-2019 if case=='other' else -5021,'live' if case=='live' else 'demo')
    if case=='text':x.place_order.side_effect=E.BinanceAPIError('some -5021 text')
    with pytest.raises(E.BinanceAPIError):
        submit(a,**({'reduceOnly':'true'} if case=='reduce' else {'limit':None}if case=='market'else {}))
    x.all_positions.assert_not_called()
    assert x.place_order.call_count==1

def test_rejected_demo_rolls_back_without_pausing(monkeypatch):
    monkeypatch.setattr(E.demo_liquidity,"reason",lambda *args:"")
    a,x=setup()
    x.preflight.return_value=dict(equity=1000,daily_realized_pnl=0)
    x._filters.return_value={'PRICE_FILTER':{'tickSize':'0.1'}}
    x.quantity_for_risk.return_value='0.01'
    a.check_entry_gap=Mock(return_value=None)
    eng=live.LiveEngine.__new__(live.LiveEngine)
    eng.lock=threading.RLock()
    eng.symbol=SY
    eng.paused=False
    eng._save_active=Mock()
    eng.source='binance'
    eng.execution_adapter=a
    p=S.Position('buy',49720,49200,50350,51000,entry_kind='limit',signal_atr=160)
    ep=N(steps=[{'position':dataclasses.asdict(p),'extra':{'filled_at':49720}}])
    r=eng.runner=N(episode_id='mock123',state=S.EpisodeState(position=p),ep=ep,_finish=Mock())
    assert eng._sync_execution(None,p,False,False,'mock123') is False
    assert not eng.paused and r.state.position is None and r.state.pending is None
    assert r.state.risk==0 and ep.steps[-1]['extra']['no_fill']
    assert ep.steps[-1]['decision']['action']=='cancel' and 'filled_at' not in ep.steps[-1]['extra']
    assert not a.last_error and '-5021' in a.last_action
    eng._save_active.assert_called_once()
    r._finish.assert_called_once()
    assert x.place_order.call_count==1
    x.place_algo_order.assert_not_called()

@pytest.fixture
def data(monkeypatch):
    t=[1800000002.]
    def sleep(d):t[0]+=d
    clock=N(time=lambda:t[0],sleep=sleep)
    monkeypatch.setattr(Q,'time',clock)
    monkeypatch.setattr(F,'time',clock)
    monkeypatch.setattr(Q,'_confirmed',{})
    def bars(tf,behind=0):
        sec=Q.C.TF_SECONDS[tf]
        end=int(t[0])//sec*sec-behind*sec
        return [[j*1000,'10','11','9','10','5',(j+sec)*1000-1,'50',3,'2','20',0]
            for j in range(end-8*sec,end+1,sec)]
    return t,bars

@pytest.mark.parametrize('interval',['1m','15m','1h'])
def test_recover_when_next_bar_arrives_late(monkeypatch,data,interval):
    t,bars=data
    old,new=bars(interval,1),bars(interval)
    fetch=Mock(side_effect=[old,old,new,old,new])
    monkeypatch.setattr(F,'_get',fetch)
    closed,forming=F.klines(SY,interval,8)
    assert len(closed)==8 and forming['time']==1800000000
    assert closed.time.iloc[-1]==1800000000-Q.C.TF_SECONDS[interval]
    assert fetch.call_count==5 and t[0]<1800000015
    assert all(call.args[0]=='/fapi/v1/klines' for call in fetch.call_args_list)

def test_exhaust_wait_no_stale_data(monkeypatch,data):
    t,bars=data
    fetch=Mock(return_value=bars('1m',1))
    monkeypatch.setattr(F,'_get',fetch)
    with pytest.raises(F.FeedVerification,match='自动重试'):F.klines(SY,'1m',8)
    assert not Q._confirmed and fetch.call_count==5 and t[0]<1800000015

def test_no_retry_structural_gap(monkeypatch,data):
    t,bars=data
    fetch=Mock(return_value=bars('15m',2))
    monkeypatch.setattr(F,'_get',fetch)
    with pytest.raises(F.FeedVerification,match='缺口'):F.klines(SY,'15m',8)
    assert fetch.call_count==1 and not Q._confirmed

def test_network_still_flagged(monkeypatch,data):
    monkeypatch.setattr(F,'_get',Mock(side_effect=F.FeedUnavailable('network')))
    with pytest.raises(F.FeedUnavailable) as error:F.klines(SY,'1m',8)
    assert not isinstance(error.value,F.FeedVerification)

@pytest.mark.parametrize('code',[sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_BUSY,sqlite3.SQLITE_FULL])
def test_snapshot_write_retry(monkeypatch,code):
    db=Mock()
    e=sqlite3.OperationalError('synthetic')
    e.sqlite_errorcode=code
    db.execute.side_effect=[e,None]
    @contextmanager
    def connect(**kw):yield db
    monkeypatch.setattr(storage,'_connect',connect)
    monkeypatch.setattr(storage,'time',N(sleep=Mock()))
    args=('binance',SY,'15m',1234,{'x':True})
    if code==sqlite3.SQLITE_FULL:
        with pytest.raises(sqlite3.OperationalError):storage.save(*args)
        assert db.execute.call_count==1
    else:
        storage.save(*args)
        assert db.execute.call_count==2 and db.execute.call_args_list[0]==db.execute.call_args_list[1]
