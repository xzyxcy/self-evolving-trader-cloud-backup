"""Offline, deterministic Demo exchange. No Binance network calls or model calls."""
import dataclasses
import json
import time
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock
from decimal import Decimal as D
import pytest
from test_demo_liquidity import new_engine
from sim import engine as S
from web import demo_resting as R, binance_executor as E, demo_fills, key_rotation


class Venue:
    def __init__(self,e,a,x):
        self.e=e
        self.a=a
        self.x=x
        self.orders={}
        self.algos=[]
        self.events=[]
        self.qty="0"
        self.avg='100.1'
        self.mark='101'
        self.race=None
        self.ignore_cancel=False
        self.lose_ack=False
        self.lose_stop=False
        self.lost_close=False
        self.bad_stop=False
        x.open_orders.return_value=[]
        x._request.side_effect=self.request
        x.query_order.side_effect=lambda k:dict(self.orders[k])
        x.place_order.side_effect=self.post
        x.positions.side_effect=self.rows
        x.all_positions.side_effect=self.rows
        x.position_amount.side_effect=lambda:abs(float(self.qty))
        x.place_algo_order.side_effect=self.stop
    def rows(self):
        return [] if D(self.qty)==0 else [dict(symbol=self.e.symbol,positionAmt=self.qty,
            positionSide='BOTH',entryPrice=self.avg,markPrice=self.mark,updateTime=1)]
    def post(self,**p):
        cid=p['newClientOrderId']
        assert cid not in self.orders and R.busy(self.e)
        journal=json.loads(R.path(self.e).read_bytes())
        assert cid in (journal["client"],journal.get("close_id"))
        self.events.append(p["type"])
        row=dict(clientOrderId=cid,orderId=len(self.orders)+101,symbol=self.e.symbol,
            side=p["side"],type=p["type"],origQty=p["quantity"],status="NEW",executedQty="0",
            price=p.get("price","0"),timeInForce=p.get("timeInForce"),goodTillDate=p.get("goodTillDate"))
        self.orders[cid]=row
        if p["type"]=="MARKET":
            assert p["reduceOnly"]=="true" and abs(D(self.qty))==D(p["quantity"])
            assert p["side"]==("SELL" if D(self.qty)>0 else "BUY")
            self.qty="0"
            row.update(status='FILLED',executedQty=p['quantity'],avgPrice=self.avg)
            if self.lost_close:raise E.BinanceAPIError("lost")
        elif self.lose_ack:raise E.BinanceAPIError("timeout")
        return dict(row)
    def fill(self,qty='.3',avg=None):
        row=self.last()
        assert row["type"]=="LIMIT"
        self.qty=str((1 if row["side"]=="BUY" else -1)*D(qty))
        self.avg=avg or ('100.1' if row["side"]=="BUY" else '100.4')
        row.update(status="FILLED" if D(qty)==D(row["origQty"]) else "PARTIALLY_FILLED",
                   executedQty=qty,avgPrice=self.avg,updateTime=int(time.time()*1000))
    def last(self):
        return list(self.orders.values())[-1]
    def stop(self,**p):
        self.events.append("STOP")
        if self.bad_stop:raise E.BinanceAPIError("no stop")
        assert p["type"]=="STOP_MARKET" and p["closePosition"]=="true"
        self.algos.append(dict(p,orderType=p["type"],algoStatus="NEW",algoId=682,symbol=self.e.symbol))
        if self.lose_stop:raise E.BinanceAPIError("unknown")
        return self.algos[-1]
    def request(self,method,path,params,signed=True):
        assert params['symbol']==self.e.symbol and signed
        if (method,path)==("GET","/fapi/v1/openAlgoOrders"):
            return list(self.algos)
        if (method,path)==("DELETE","/fapi/v1/algoOrder"):
            assert params['algoId']==682
            self.algos=[]
            return {}
        assert (method,path)==("DELETE","/fapi/v1/order")
        self.events.append("CANCEL")
        row=self.last()
        assert str(row["orderId"])==str(params["orderId"])
        if self.race:
            self.fill(self.race)
            if row["status"]=="FILLED":raise E.BinanceAPIError('cancel lost',code=-2011)
        if not self.ignore_cancel:row["status"]="CANCELED"
        return dict(row)


@pytest.fixture
def env(monkeypatch,tmp_path):
    e,r,a,x=new_engine(monkeypatch)
    cfg=dataclasses.replace(a.config,api_key='fake-demo-only',api_secret='not-real')
    a.config=x.config=cfg
    a._demo_stop=E.ExecutionAdapter._demo_stop.__get__(a)
    e._checkpoint_path=tmp_path/'.active_m4.json.gz'
    R.init(e)
    e._restoring=False
    e._stop_event=threading.Event()
    e._worker_wakeup=threading.Event()
    e._notify_fill=Mock()
    e._review_entry=Mock(return_value="")
    e._entry_cost=dict(taker=4.)
    r.pending_gate=lambda o:not R.manages(e,o)
    e.forming['low']=101
    monkeypatch.setattr(demo_fills,"submitted",Mock())
    return e,r,Venue(e,a,x)


def tick(e):
    e._rest_due=0
    return R.sync(e)


def post(e,r,v):
    assert not R.sync(e),getattr(e,"_rest_fault",None)
    assert v.events==["LIMIT"] and R.busy(e) and r.state.pending and not r.state.position


@pytest.mark.parametrize('sym',['BTCUSDT','ETHUSDT','XAUUSDT','NVDAUSDT','QQQUSDT'])
@pytest.mark.parametrize('side',['buy','sell'])
def test_all_markets_rest_before_touch(env,sym,side):
    e,r,v=env
    e.symbol=v.x.symbol=sym
    v.a.config=v.x.config=dataclasses.replace(v.a.config,symbol=sym)
    o=r.state.pending
    if side=='sell':
        o.side,o.sl,o.tp1,o.tp2='sell',103.08,96,92
        e.forming.update(high=99,low=97)
    assert not S._fill_pending(o,e.forming)
    post(e,r,v)
    sent=v.x.place_order.call_args.kwargs
    assert sent['price']==('100.2' if side=='buy' else '100.3') and sent["timeInForce"]=="GTD"
    assert sent["goodTillDate"]==(o.placed_time+7*900)*1000
    assert sent["side"]==side.upper() and len(sent['newClientOrderId'])<=36
    assert "fake-demo-only" not in R.path(e).read_text()
    assert e._view_pos_pend(r.state)[1]["venue_state"]=="已挂单"
    e.forming.update(low=60,high=155)
    assert not e._check_live_execution(e.m15)
    assert not tick(e) and not r.state.position and len(v.orders)==1
    v.fill()
    assert tick(e) and v.events==['LIMIT','STOP'] and not R.busy(e)
    assert v.algos[0]["side"]==('SELL' if side=='buy' else 'BUY')
    assert r.state.position.venue_qty==.3 and r.state.position.entry==float(v.avg)
    assert r.state.position.tp1==pytest.approx(o.tp1+float(v.avg)-float(sent['price']))
    assert e._notify_fill.call_count==1
    assert not tick(e) and len(v.orders)==1


@pytest.mark.parametrize('mode',['paper','live','signal'])
def test_never_other_environment(env,mode):
    e,r,v=env
    v.a.config=v.x.config=dataclasses.replace(v.a.config,mode=mode)
    assert not R.sync(e) and not v.events and not R.busy(e)
    v.x.preflight.assert_not_called()


@pytest.mark.parametrize('case',['fees','gap','risk','algo','open','stale','error','account','endpoint','paused','symbol','bad_qty','sl','timestamp','disk'])
def test_block_before_post(env,case):
    e,r,v=env
    if case=='fees':e._review_entry.return_value='0.15R'
    if case=='gap':v.a.check_entry_gap.side_effect=E.RiskBlocked('gap')
    if case=='risk':v.x.preflight.side_effect=E.RiskBlocked('risk')
    if case=='algo':v.algos.append({'algoId':'someone_else'})
    if case=='open':v.x.open_orders.return_value=[{}]
    if case=='stale':r.state.pending.placed_time-=900
    if case=='timestamp':v.a.check_entry_gap.side_effect=lambda *_:time.time()-3
    if case=='error':e.error='down'
    if case=='account':v.x.config=dataclasses.replace(v.x.config,api_key='another')
    if case=='endpoint':v.x.config=dataclasses.replace(v.x.config,base_url='https://fapi.binance.com')
    if case=='paused':e.paused=True
    if case=='symbol':v.x.symbol='XXX'
    if case=='bad_qty':v.x.quantity_for_risk.return_value='NaN'
    if case=='sl':r.state.pending.sl=101
    if case=='disk':e._save_active.side_effect=OSError()
    assert R.sync(e)
    assert not v.events and not r.state.position and not R.busy(e)
    v.x.cancel_all.assert_not_called()


def test_replace_never_overlaps(env):
    e,r,v=env
    post(e,r,v)
    old=v.last()["clientOrderId"]
    r.state.pending=dataclasses.replace(r.state.pending,entry=99.6)
    assert not R.sync(e)
    assert v.events==['LIMIT','CANCEL','LIMIT']
    assert v.orders[old]['status']=='CANCELED' and v.last()["clientOrderId"]!=old
    assert v.last()['price']=='99.6'
    assert not tick(e) and len(v.orders)==2


@pytest.mark.parametrize('why',['pause','deadline','AI','external','done','stop_instead','GTD'])
def test_cancel_and_no_resubmit(env,why):
    e,r,v=env
    post(e,r,v)
    if why=='pause':e.toggle_pause();e.toggle_pause()
    if why=='deadline':
        j=json.loads(R.path(e).read_bytes())
        R.save(e,j,expires=1)
    if why=='AI':r.state.pending=None
    if why=='external':v.last()["status"]="CANCELED"
    if why=='done':r.done=True
    if why=='stop_instead':r.state.pending.kind='stop'
    if why=='GTD':v.last()['timeInForce']='GTC'
    tick(e)
    assert not R.busy(e) and not r.state.position
    assert bool(r.state.pending)==(why=='stop_instead')
    assert v.events==(['LIMIT'] if why=='external' else ['LIMIT','CANCEL'])
    tick(e)
    assert len(v.orders)==1


@pytest.mark.parametrize('change',[True,False])
@pytest.mark.parametrize('qty',['.1','.3'])
def test_cancel_fill_race(env,change,qty):
    e,r,v=env
    post(e,r,v)
    r.state.pending=dataclasses.replace(r.state.pending,entry=99.) if change else None
    v.race=qty
    assert tick(e)
    assert r.state.position.venue_qty==float(qty) and not r.state.pending
    assert v.events==['LIMIT','CANCEL','STOP'] and len(v.orders)==1
    assert r.ep.steps[-1]['extra']['venue_order_id']=='101'


def test_partial_second_fill_during_cancel(env):
    e,r,v=env
    post(e,r,v)
    v.fill('.05')
    v.race='.18'
    assert tick(e) and r.state.position.venue_qty==.18
    assert D(v.a.quantity)==D('.18') and r.ep.steps[-1]['extra']['partial_entry']
    assert v.events==['LIMIT','CANCEL','STOP']


def test_partial_cancel_pending_is_protected(env):
    e,r,v=env
    post(e,r,v)
    v.fill('.1')
    v.ignore_cancel=True
    assert tick(e) and R.busy(e) and not r.state.position and len(v.algos)==1
    assert R.public(e)['venue_state']=='部分成交'
    v.ignore_cancel=False
    v.race='.25'
    assert tick(e) and not R.busy(e) and r.state.position.venue_qty==.25
    assert v.events.count('STOP')==1


def test_uncertain_cancel_no_replacement_until_confirmed(env):
    e,r,v=env
    post(e,r,v)
    r.state.pending.entry=99
    v.ignore_cancel=True
    assert tick(e) and len(v.orders)==1
    v.ignore_cancel=False
    tick(e)
    assert len(v.orders)==2 and v.last()['price']=='99'


def test_lost_order_ack_restart_recover_only_by_id(env):
    e,r,v=env
    v.lose_ack=True
    assert R.sync(e) and R.busy(e)
    R.init(e)
    v.fill()
    assert tick(e) and not R.busy(e) and r.state.position.entry==100.1
    assert v.events==["LIMIT","STOP"] and demo_fills.submitted.call_count==1


def test_watch_protects_in_parallel_with_ai_and_no_feed(env):
    e,r,v=env
    post(e,r,v)
    e.error='行情异常'
    e.ai_busy=True
    e._rest_due=0
    v.fill()
    with e._context_lock:
        thread=threading.Thread(target=R.watch,args=(e,),daemon=True)
        thread.start()
        try:
            assert e._worker_wakeup.wait(3)
            assert len(v.algos)==1 and not r.state.position
        finally:
            e._stop_event.set()
            thread.join(3)
    assert tick(e) and r.state.position.venue_qty==.3 and len(v.algos)==1


def test_mismatch_or_ambiguous_never_reposts(env):
    e,r,v=env
    post(e,r,v)
    v.x.query_order.side_effect=E.BinanceAPIError('no data',code=-2013)
    for _ in range(4):assert tick(e)
    assert R.busy(e) and len(v.orders)==1 and not r.state.position


@pytest.mark.parametrize('field,value',[('clientOrderId','foreign'),('symbol','B'),('orderId',201),
        ('type','MARKET'),('side','SELL'),('origQty','.4'),('price','98'),('executedQty','-1'),
        ('status','?'),('reduceOnly',True),('positionSide','LONG')])
def test_identity_fail_closed(env,field,value):
    e,r,v=env
    post(e,r,v)
    v.last()[field]=value
    r.state.pending=None
    assert tick(e) and R.busy(e)
    assert v.events==['LIMIT'] and not r.state.position


@pytest.mark.parametrize('mode',['account','env','symbol'])
def test_recovery_pinned(env,mode):
    e,r,v=env
    post(e,r,v)
    if mode=='env':v.x.config=dataclasses.replace(v.x.config,mode='live')
    if mode=='account':v.a.config=v.x.config=dataclasses.replace(v.x.config,api_key='else')
    if mode=='symbol':e.symbol='ETHUSDT'
    assert tick(e) and v.events==['LIMIT'] and R.busy(e)


def test_lost_stop_ack_verified_no_repost(env):
    e,r,v=env
    post(e,r,v)
    v.lose_stop=True
    v.fill()
    assert tick(e) and r.state.position and len(v.algos)==1


@pytest.mark.parametrize('mode',['stop_failed','breached','emergency','lost_close'])
def test_guard_exit_only_confirmed_partial(env,mode):
    e,r,v=env
    post(e,r,v)
    v.fill('.127')
    if mode=='stop_failed':v.bad_stop=True
    if mode in ('breached','lost_close'):v.mark='97'
    if mode=='emergency':assert e.emergency_stop()['ok']
    if mode=='lost_close':v.lost_close=True
    tick(e)
    if R.busy(e):tick(e)
    assert v.events.count('MARKET')==1 and not R.busy(e) and r.done and not v.algos
    assert v.last()['origQty']=='0.127' and v.qty=='0'


def test_mismatched_position_never_flatten(env):
    e,r,v=env
    post(e,r,v)
    v.fill()
    v.qty='.31'
    v.mark='96'
    assert tick(e) and v.events==['LIMIT'] and R.busy(e) and not r.state.position


def test_confirmed_price_delayed_still_protected(env):
    e,r,v=env
    post(e,r,v)
    v.fill()
    v.last()["avgPrice"]="0"
    assert tick(e) and v.algos and not r.state.position
    v.last()["avgPrice"]="100.1"
    assert tick(e) and r.state.position.entry==100.1 and len(v.algos)==1


def test_rejection_is_final_for_signal(env):
    e,r,v=env
    v.x.place_order.side_effect=E.BinanceAPIError("rejected",code=-2019)
    tick(e);tick(e)
    assert v.x.place_order.call_count==1 and not R.busy(e) and not r.state.pending


def test_checkpoint_failure_after_adopt_no_duplicate(env):
    e,r,v=env
    post(e,r,v)
    v.fill()
    e._save_active.side_effect=OSError("disk")
    assert tick(e) and R.busy(e)
    e._save_active.side_effect=None
    assert tick(e) and not R.busy(e) and len(r.ep.steps)==1 and v.events==['LIMIT','STOP']



@pytest.mark.parametrize('case',["other_symbol","count","remaining","same","released","other_account"])
def test_reserved_exposure(env,monkeypatch,tmp_path,case):
    e,r,v=env
    root=tmp_path/'episodes_live'
    root.mkdir()
    monkeypatch.setattr(E,'__file__',str(tmp_path/'web'/'binance_executor.py'))
    e._checkpoint_path=root/'.active_m4.json.gz'
    post(e,r,v)
    cfg=dataclasses.replace(v.a.config,symbol=e.symbol if case=="same" else 'ETHUSDT',
        max_open_positions=1 if case=="count" else 12,max_position_usdt=100,
        max_total_position_usdt=129,api_key='other' if case=='other_account' else v.a.config.api_key)
    x=E.BinanceExecutor(cfg)
    try:
        x.exchange_info=lambda: {}
        x.ensure_one_way=lambda:None
        x.equity=lambda:10000.
        x.daily_realized_pnl=lambda:0
        x.all_positions=lambda:[]
        if case=='remaining':
            x.all_positions=lambda:[dict(symbol=e.symbol,markPrice='101',positionAmt='0.1')]
        if case=='released':
            r.state.pending=None
            tick(e)
        if case in ('other_account','released'):
            assert x.preflight()['open_positions']==0
        else:
            msg={'same':'限价委托','count':'同时持仓'}.get(case,'总名义仓位')
            with pytest.raises(E.RiskBlocked,match=msg):x.preflight()
    finally:
        x.close()


def test_worker_bar_decision_and_reprice_race(env):
    e,r,v=env
    intent=r.state.pending
    r.state.pending=None
    e.queue.append(0)
    e._offline_end=-1
    e._decision_requested=False
    e._save_failed=False
    def decide(*args,**kwargs):
        r.state.pending=intent
    r.feed=Mock(side_effect=decide)
    assert e._worker_step()==0
    assert v.events==['LIMIT'] and R.busy(e) and not r.state.position
    e.queue.append(0)
    def change(*args,**kwargs):
        v.fill()
        r.state.pending=dataclasses.replace(intent,entry=99)
    r.feed.side_effect=change
    e._worker_step()
    assert not R.busy(e) and r.state.position.entry==100.1
    assert v.events==['LIMIT','STOP'] and e._notify_fill.call_count==1
    assert v.x.place_order.call_count==1


def test_manual_approval_path(env):
    e,r,v=env
    intent=r.state.pending
    r.state.pending=None
    r.engaged=False
    e._last_action_time=None
    e.ai=Mock()
    def decide(*args,**kwargs):
        r.state.pending=intent
        return True
    r.commit_decision=Mock(side_effect=decide)
    e._decide_latest_close(e.m15)
    assert R.busy(e) and v.events==["LIMIT"] and not r.state.position


def test_repriced_partial_proven_for_key_rotation(env):
    e,r,v=env
    post(e,r,v)
    r.state.pending.entry=100.18
    tick(e)
    v.fill('.12','100.08')
    tick(e)
    assert r.state.position.venue_qty==.12
    v.x._request.side_effect=lambda *args,**kw:[dict(orderId=102,qty='0.12',side='BUY',id=15)]
    assert key_rotation.verify(v.x,v.a,r)[0]==102
    assert v.x.query_order.call_args.args[0]==v.last()['clientOrderId']


def test_old_fill_before_cancel_wins_even_when_episode_ended(env):
    e,r,v=env
    post(e,r,v)
    r.done=True
    r.ep.outcome='未成交超时'
    v.fill()
    assert tick(e) and r.state.position and not r.done and not r.ep.outcome
    assert v.events==['LIMIT','STOP']


def test_no_paper_fill_for_managed_order_on_bar_close(env):
    e,r,v=env
    post(e,r,v)
    e.m15.loc[0,'low']=99
    r.decider.decide.return_value=S.BarDecision('hold')
    r.feed(e.m15,0)
    assert r.decider.decide.call_count==1 and r.state.pending and not r.state.position
    assert all(step.get("decision",{}).get("action")!="filled" for step in r.ep.steps)
    assert not tick(e) and v.events==['LIMIT']


def test_real_service_requires_healthy_monitor(env):
    e,r,v=env
    e.started=True
    e._threads=[]
    assert R.sync(e) and not r.state.pending and not v.events
    assert not e.trading_status()["demo_limit_monitor"]
