from types import SimpleNamespace as N
from unittest.mock import Mock
import math,sqlite3
import pandas as pd
import pytest
from sim import engine as E
from sim.entry_policy import reject
from sim.market_facts import check_entry_guardrails
from web import entry_check as M, live, demo_fills,asset_summary
from web.binance_executor import ExecutorConfig,UnfilledLimit,ExecutionAdapter

now=1704067200
def frame(tf):
    return pd.DataFrame([dict(time=i,open=100,close=100,high=104,low=96,ema20=100,atr=1)
            for i in range(now//tf*tf-20*tf,now//tf*tf,tf)])
def setup(monkeypatch,tmp_path,mode='demo'):
    cfg=ExecutorConfig(mode=mode,symbol='BTCUSDT')
    calls=[]
    def get(method,path,params,signed=False):
        assert method=='GET'
        calls.append(path)
        if 'commission' in path:
            assert signed
            return dict(symbol='BTCUSDT',takerCommissionRate='0.0004',makerCommissionRate='0.0002')
        return dict(symbol='BTCUSDT',time=now*1000,bidPrice=99.99,askPrice=100.01,
                    lastFundingRate=.0001,nextFundingTime=(now+3000)*1000)
    ex=N(symbol=cfg.symbol,config=cfg,_request=get)
    e=N(source='binance',symbol=cfg.symbol,ai=N(last_trace={}),m15=frame(900),h1=frame(3600),
        high_interval='1h',tf_sec=900,_feed=N(backend='binance_fapi'),
        execution_adapter=N(enabled=True,config=cfg,executor=ex))
    monkeypatch.setattr(M.time,'time',lambda:now)
    monkeypatch.setattr(live,'LIVE_EP_DIR',tmp_path)
    return e,calls
def screen(e):
    return M.screen(e,'buy','limit',100,97,103,106,'震荡区间',1)
@pytest.mark.parametrize('mode',['demo','live'])
def test_precheck_uses_per_account_fees_and_funding(monkeypatch,tmp_path,mode):
    e,calls=setup(monkeypatch,tmp_path,mode)
    assert screen(e)=='' and e._entry_cost['total']==pytest.approx(11)
    assert not M.screen(e,'sell','limit',100,103,97,94,'震荡区间',1)
    assert e._entry_cost['funding']==0 and e._entry_cost['total']==pytest.approx(10)
    assert sum('commission' in x for x in calls)==1
@pytest.mark.parametrize('column',['time','atr','ema20','close'])
@pytest.mark.parametrize('tf',['m15','h1'])
def test_bad_history_blocks_entries(monkeypatch,tmp_path,column,tf):
    e,calls=setup(monkeypatch,tmp_path)
    x=getattr(e,tf)
    x.loc[x.index[-1],column]=0
    assert screen(e) and not calls
def test_feed_fallback(monkeypatch,tmp_path):
    e,calls=setup(monkeypatch,tmp_path)
    e._feed.backend='binance_spot_proxy'
    assert screen(e) and not calls
def test_missing_quote(monkeypatch,tmp_path):
    e,_=setup(monkeypatch,tmp_path)
    e.execution_adapter.executor._request=Mock(side_effect=TimeoutError)
    assert '费率' in screen(e)
def test_guard_missing_facts():
    for f in ({},{'valid':True,'htf_available':False}):
        assert check_entry_guardrails('place_limit','buy',100,97,'震荡区间',f)
def test_retry_too_close_keeps_previous():
    old=E.Order('limit','buy',99,96,102,104)
    state=E.EpisodeState(pending=old)
    decision=E.BarDecision('place_limit','buy',100,97.5,102.7,105)
    E._apply_decision(decision,state,atr=1,entry_guard=lambda *_:'')
    assert decision.action=='hold' and state.pending is old and 'ATR' in decision.reason
@pytest.mark.parametrize('d',[1,-1])
def test_range_and_cost_boundaries(d):
    def test(cycle,px,cost):
        return reject('buy' if d==1 else 'sell',100,100-d*3,100+d*px,100+d*8,1,cycle,96,104,cost)
    assert not test('震荡区间',4,45)
    assert '成本' in test('震荡区间',4,45.01)
    assert '盈利空间' in test('震荡区间',4.1,8)
    assert not test('上涨通道',4.1,8)
    assert 'ATR' in test('上涨通道',2.9,8)
def test_short_cost_and_range():
    assert '成本' in reject('sell',10000,10050,9945,9890,17.4,'下跌通道',9960,10018,8)
    assert '盈利空间' in reject('sell',10000,10050,9945,9890,17.4,'震荡区间',9960,10018,0)
def test_execution_check_before_submit(monkeypatch,tmp_path):
    e,_=setup(monkeypatch,tmp_path)
    x=e.execution_adapter.executor
    x.preflight=Mock(return_value={'equity':5000,'daily_realized_pnl':0})
    x.set_leverage=Mock()
    x.place_order=Mock()
    e._review_entry=lambda *a,**kw:'过期'
    a=ExecutionAdapter.__new__(ExecutionAdapter)
    import threading
    a._lock=threading.RLock()
    a.config=e.execution_adapter.config
    a._require=lambda:x
    a.trade_allowed=True
    a.before_entry=lambda p,px:live.LiveEngine._before_entry(e,p,px)
    a._record=Mock()
    with pytest.raises(UnfilledLimit):
        a.open_position(dict(entry=100,sl=97,tp1=103,tp2=106,side='buy',entry_kind='stop',
                             signal_cycle='震荡区间',signal_atr=1),'example')
    x.set_leverage.assert_not_called()
    x.place_order.assert_not_called()
def test_protection_not_screened():
    a=ExecutionAdapter.__new__(ExecutionAdapter)
    a.enabled=True
    a.before_entry=Mock(side_effect=AssertionError)
    a.close_position=Mock(return_value={})
    a._record=Mock()
    a.last_action='x'
    p=dict(side='buy',entry=100,sl=97)
    a.reconcile(p,p,False,True,'id')
    a.close_position.assert_called_once()
    a.before_entry.assert_not_called()
def test_verified_net(monkeypatch,tmp_path):
    e,_=setup(monkeypatch,tmp_path)
    a=e.execution_adapter
    a._tag=lambda _: 'tag'
    owner=demo_fills.owner_for('demo',a.config.api_key)
    monkeypatch.setattr(demo_fills,'DB',tmp_path/'fills.db')
    monkeypatch.setattr(asset_summary,'DB',tmp_path/'income.db')
    with sqlite3.connect(demo_fills.DB)as c:
        c.executescript("""create table jobs(owner,symbol,ref,client,algo);
        create table fills(owner,symbol,order_id,trade_id,kind,side,qty,price,pnl,fee,asset,ts);""")
        c.execute("insert into jobs values(?,'BTCUSDT',1,'set-open-tag',0)",(owner,))
        for i,k,side,px,pnl in [(1,'开仓','BUY',100,0),(2,'平仓','SELL',103,3)]:
            c.execute("insert into fills values(?,'BTCUSDT',?,?,?,?,'1',?,?,0.05,'USDT',?)",(owner,i,i,k,side,px,pnl,i))
    with sqlite3.connect(asset_summary.DB)as c:
        c.executescript('create table income(owner,symbol,asset,kind,ts,amount);create table coverage(owner,start,end);')
        c.execute("insert into coverage values(?,0,3)",('demo:'+owner,))
        c.execute("insert into income values(?,'BTCUSDT','USDT','FUNDING_FEE',1,-0.2)",('demo:'+owner,))
    p=E.Position('buy',100,97,103,106,venue_qty=1,initial_risk=3)
    r=N(episode_id='e',ep=N(steps=[{}],gross_R=1),costs=E.ExecutionCosts(commission=4),
        state=E.EpisodeState(position=p),_reviews=[])
    M.settled_cost(e,r)
    assert r.ep.net_R==pytest.approx(.9)
    assert r.ep.steps[-1]['extra']['settlement_basis']=='receipts'
