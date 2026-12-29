"""Synthetic OHLCV and mock HTTP. No private keys, orders or model calls."""
from collections import deque
from copy import deepcopy
from types import SimpleNamespace as N
from threading import RLock
from unittest.mock import Mock
import time
import numpy as np
import pandas as pd
import pytest
from web import primary_quotes as Q, binance_feed as F, live, demo_reverse as rev
from web.binance_executor import ExecutionAdapter,ExecutorConfig,UnfilledLimit,RiskBlocked

NOW=1800000020
SY="BTCUSDT"


def data(n=24,step=900,end=NOW):
    end=end//step*step
    return [[i*1000,'99','102','98','100','5',(i+step)*1000-1,'500',10,'3','300',0]
            for i in range(end-n*step,end+1,step)]


def history(n=24,end=NOW):
    return F.add_indicators(F.decode_klines(data(n,end=end)[:-1],n)[0],"15m")


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    monkeypatch.setattr(Q,'time',N(time=lambda:NOW,sleep=lambda _:None))
    monkeypatch.setattr(F,'time',N(time=lambda:NOW,sleep=lambda _:None))
    monkeypatch.setattr(Q,'_confirmed',{})


def test_only_public_futures_for_analysis(monkeypatch):
    monkeypatch.setenv("BINANCE_FEED_BACKEND","spot_proxy")
    monkeypatch.setenv("BINANCE_PUBLIC_BASE_URL","https://demo-fapi.binance.com")
    get=Mock(return_value=N(status_code=200,json=lambda:data()))
    monkeypatch.setattr(F._client,'get',get)
    feed=live._BinancePerpFeed()
    bars,current=feed.klines(SY,"15m",24)
    assert len(bars)==24 and current["time"]==NOW-20
    assert get.call_count==2
    feed.klines(SY,"15m",24)
    assert get.call_count==3
    for call in get.call_args_list:
        assert call.args[0]=="https://fapi.binance.com/fapi/v1/klines"
        assert set(call.kwargs)=={"params"}
    assert not any("APIKEY" in k.upper() for k in F._client.headers)


@pytest.mark.parametrize("case",["unstable","stale","duplicate","invalid","gap","future","misaligned","nan"])
def test_bad_candle_never_accepted(monkeypatch,case):
    a=data();b=deepcopy(a)
    if case=="unstable":b[-2][4]="100.1"
    if case=="stale":a.pop()
    if case=="duplicate":a[-3]=a[-2]
    if case=="invalid":a[-2][4]=b[-2][4]="112"
    if case=="gap":a.pop(-5)
    if case=="future":a[-1][0]+=900000
    if case=="misaligned":a[-3][6]-=1
    if case=="nan":a[-2][5]=b[-2][5]="nan"
    monkeypatch.setattr(F,'_get',Mock(side_effect=[a,b]))
    with pytest.raises(F.FeedUnavailable):F.klines(SY,'15m',24)
    assert not Q._confirmed


def test_wait_for_final_new_candle(monkeypatch):
    now=[NOW-20]
    def wait(seconds):now[0]+=seconds
    clock=N(time=lambda:now[0],sleep=wait)
    monkeypatch.setattr(F,"time",clock)
    monkeypatch.setattr(Q,"time",clock)
    monkeypatch.setattr(F,"_get",Mock(return_value=data()))
    F.klines(SY,'15m',24)
    assert now[0]>=NOW-17.65


def test_revisions_recompute_and_never_double_queue(monkeypatch):
    old=history(50,end=NOW-900)
    new=history(51)
    new.loc[49,"close"]=101.
    latest=new.drop(columns=["atr","ema20"])
    def get(symbol,tf,limit):
        if tf=="1h":return F.decode_klines(data(step=3600),24)
        return latest.tail(limit),dict(time=NOW-20,close=100)
    e=N(_feed=N(klines=get),symbol=SY,source="binance",lock=RLock(),interval='15m',
        high_interval="1h",tf_sec=900,queue=deque(),m15=old,_check_labels=Mock())
    live.LiveEngine._poll_market(e,1)
    assert list(e.queue)==[50] and e.m15.close.iloc[49]==101.
    assert e.m15.ema20.iloc[-1]>100 and len(e.m15)==51
    latest.loc[50,"close"]=99.
    live.LiveEngine._poll_market(e,10)
    assert e.m15.close.iloc[-1]==99. and list(e.queue)==[50]
    assert e.m15.ema20.iloc[-1]<100
    live.LiveEngine._poll_market(e,10)
    assert e.m15.time.is_unique and list(e.queue)==[50]


def test_history_rebase_replaces_entire_prior_tape():
    old=history(64,end=NOW-900)
    old["close"]=55.
    new=history(65)
    merged=Q.rebase(old,new.tail(20),"15m",lambda t,n:new.head(n))
    assert len(merged)==65 and all(merged.close==100.) and old.close.iloc[0]==55.
    with pytest.raises(ValueError):Q.rebase(old,new.tail(20),"15m",lambda t,n:new.head(n-1))
    with pytest.raises(ValueError):Q.rebase(old,new.iloc[:-3],"15m",None)


def client(change=None):
    p=dict(symbol=SY,bidPrice="100",askPrice="100.01",time=NOW*1000)
    d=dict(p,**(change or {}))
    return N(get=Mock(side_effect=[N(status_code=200,json=lambda:p),N(status_code=200,json=lambda:d)]))


@pytest.mark.parametrize("side",["buy","sell"])
def test_exact_cap_and_no_auth(side):
    x=client(dict(bidPrice="100.10",askPrice="100.11"))
    assert Q.check_gap(x,SY,side,1)==NOW
    assert [a.args[0] for a in x.get.call_args_list]==[
        host+"/fapi/v1/ticker/bookTicker" for host in (Q.PUBLIC,Q.DEMO)]
    assert all(a.kwargs=={"params":{"symbol":SY},"timeout":3}for a in x.get.call_args_list)
    with pytest.raises(ValueError):Q.check_gap(client(dict(askPrice="100.111")),SY,side,1)
    with pytest.raises(ValueError):Q.check_gap(client(dict(askPrice="100.09")),SY,side,.2)


@pytest.mark.parametrize("edit",[dict(symbol='ETHUSDT'),dict(time=0),dict(time=(NOW-6)*1000),
    dict(time=(NOW+2)*1000),dict(bidPrice='0'),dict(bidPrice='nan'),dict(askPrice='Infinity'),
    dict(bidPrice='101'),dict(askPrice='101')])
def test_bad_quotes(edit):
    with pytest.raises(ValueError):Q.check_gap(client(edit),SY,'sell',2)


@pytest.mark.parametrize("side,trigger",[("buy",100.01),("sell",100)])
def test_reverse_stop_already_crossed(side,trigger):
    with pytest.raises(ValueError):Q.check_gap(client(),SY,side,1,reverse_stop=trigger)


def adapter(monkeypatch,quotes):
    a=ExecutionAdapter.__new__(ExecutionAdapter)
    a.config=ExecutorConfig(mode="demo",symbol=SY)
    a.enabled=a.trade_allowed=True
    a._lock=RLock()
    a._record=Mock()
    a.executor=Mock(config=a.config,symbol=SY)
    a.executor.preflight.return_value={"equity":5000,"daily_realized_pnl":0}
    a.executor._filters.return_value={"PRICE_FILTER":{"tickSize":"0.1"}}
    a.executor.open_orders.return_value=[]
    a.executor._request.return_value=[]
    a.executor.quantity_for_risk.return_value='1'
    monkeypatch.setattr(F,'_client',quotes)
    return a


@pytest.mark.parametrize('kind',['stop','limit'])
def test_fresh_opens_fail_closed_and_never_send(monkeypatch,kind):
    a=adapter(monkeypatch,client(dict(askPrice=105)))
    with pytest.raises(UnfilledLimit,match="价差"):
        a.open_position(dict(side='buy',entry=100,sl=97,entry_kind=kind,signal_atr=1),"ep")
    a.executor.place_order.assert_not_called()
    a.executor.place_algo_order.assert_not_called()
    a.executor.set_leverage.assert_not_called()


@pytest.mark.parametrize('kind',['stop','limit'])
def test_reverse_blocked_after_flat(monkeypatch,tmp_path,kind):
    a=adapter(monkeypatch,client(dict(askPrice=105)))
    e=N(_checkpoint_path=tmp_path/'active',paused=False,_review_entry=lambda *a,**kw:'',
        _entry_cost={'taker':4},execution_adapter=a)
    monkeypatch.setattr(rev,"enabled",lambda x:True)
    finish=Mock()
    monkeypatch.setattr(rev,"finish_pending",finish)
    j=dict(side="buy",entry=101.,sl=98.,tp1=105.,tp2=110.,kind=kind,cycle="上涨通道",
           atr=1.,expires=time.time()+3000,t=NOW-920)
    rev.submit(e,j,a,a.executor)
    assert "价差" in finish.call_args.args[2]
    a.executor.place_order.assert_not_called()
    a.executor.place_algo_order.assert_not_called()


def test_missing_public_feed_does_not_impact_closing(monkeypatch):
    x=N(get=Mock(side_effect=TimeoutError))
    a=adapter(monkeypatch,x)
    with pytest.raises(RiskBlocked,match="价差"):a.check_entry_gap('buy',1)
    a.close_position=Mock(return_value={})
    a.last_action='test'
    a.reconcile(dict(side='buy',entry=100,sl=98),dict(side='buy',entry=100,sl=98),False,True,'ep')
    a.close_position.assert_called_once()
    assert x.get.call_count==1


@pytest.mark.parametrize("index,value",[(4,"103"),(5,"nan"),(5,"-1")])
def test_invalid_forming_not_used_for_triggers(monkeypatch,index,value):
    k=data()
    k[-1][index]=value
    monkeypatch.setattr(F,'_get',Mock(return_value=k))
    with pytest.raises(F.FeedUnavailable):F.klines(SY,'15m',24)


def test_stale_snapshots_only_available_for_historical_replay(monkeypatch,tmp_path):
    from microstructure import context,storage
    monkeypatch.setenv("TRADER_SNAPSHOT_DB",str(tmp_path/'market.db'))
    k=('binance',SY,'15m')
    payload={'profile':{'text':'historical'}}
    storage.save(*k,100000,payload)
    assert 'profile' in context.at_close(*k,113000,900)
    assert not context.at_close(*k,113000,900,required_origin='fapi.binance.com')
    storage.save(*k,110000,dict(profile={'text':'new'},analysis_source='fapi.binance.com'))
    assert context.at_close(*k,113000,900,required_origin='fapi.binance.com')['profile']['text']=='new'
    feed=live.LiveEngine(symbol=SY,settings_path=None,heat_cache=tmp_path/'depth.jsonl',source='binance')
    assert feed.heat.cache_path.name=='depth_fapi.jsonl'


def test_recheck_quotes_after_slow_leverage_call(monkeypatch):
    a=adapter(monkeypatch,client())
    a.check_entry_gap=Mock(side_effect=[time.time()-10,RiskBlocked('[入场价差复核] slow')])
    with pytest.raises(UnfilledLimit,match='slow'):
        a.open_position(dict(side='buy',entry=100,sl=97,entry_kind='limit',signal_atr=1),"ep")
    assert a.check_entry_gap.call_count==2
    a.executor.place_order.assert_not_called()
    a.executor.place_algo_order.assert_not_called()
