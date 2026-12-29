import dataclasses
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pandas as pd
import pytest
from sim import engine as E
from web import execution_price as P, fill_basis, live, demo_reverse, live_checkpoint, demo_fills, markets
from web.binance_executor import ExecutionAdapter, ExecutorConfig, UnfilledLimit, RiskBlocked

def example():
    ex=Mock(symbol="BTCUSDT")
    row=dict(symbol="BTCUSDT",side="SELL",executedQty=".0182",orderId=55,
             clientOrderId="set-open-test",status="FILLED")
    ex.query_order.return_value=row.copy()
    ex._request.return_value=[dict(symbol="BTCUSDT",side="SELL",id=i,orderId=55,price=px,qty=qty)
                              for i,(px,qty) in enumerate([("49021",".0100"),("49022.8",".0082")])]
    return ex,row

@pytest.mark.parametrize("raw",[None,"0","NaN","Infinity","invalid",""])
def test_price_repair(raw):
    ex,row=example()
    row["avgPrice"]=raw
    assert P.price(ex,row,"SELL")==pytest.approx((49021*.01+49022.8*.0082)/.0182)
    assert ex._request.call_args.args[0]=="GET"
    ex.place_order.assert_not_called()

@pytest.mark.parametrize("field,value",[("side","BUY"),("symbol","ETHUSDT"),("clientOrderId","other"),("orderId",66)])
def test_not_another_order(field,value):
    ex,row=example()
    ex.query_order.return_value[field]=value
    with pytest.raises(RiskBlocked):P.price(ex,row,"SELL")
    ex._request.assert_not_called()

def test_late_fill_resume_no_resubmit():
    ex,row=example()
    p=E.Position("sell",49060,49520,48400,47750)
    r=NS(state=NS(position=p),done=False,ep=NS(steps=[]))
    a=Mock(executor=ex,enabled=True,config=NS(mode="demo"))
    e=NS(runner=r,source="binance",execution_adapter=a,_save_active=Mock())
    missing=ex._request.return_value.pop()
    fill_basis.defer(e,{"open":row})
    assert fill_basis.resume(e) and not p.venue_qty
    ex._request.return_value.append(missing)
    assert not fill_basis.resume(e) and not p.waiting_receipt
    assert p.plan_entry==49060 and p.venue_qty==.0182 and p.entry<49022
    assert p.tp1==pytest.approx(p.entry-660)
    assert not fill_basis.resume(e)
    assert ex.query_order.call_count==2
    ex.place_order.assert_not_called()
    a.reconcile.assert_not_called()

def test_duplicate_trades_rejected():
    ex,row=example()
    ex._request.return_value[1]["id"]=0
    with pytest.raises(RiskBlocked): P.price(ex,row,"SELL")

def test_query_when_average_missing():
    ex,row=example()
    ex.query_order.return_value["avgPrice"]="49021.81923077"
    assert P.price(ex,row,"SELL")==49021.81923077
    ex._request.assert_not_called()

@pytest.mark.parametrize("age,keep",[(1,True),(5,True),(6,False),(13,False),(None,False)])
def test_old_pending_age(age,keep):
    df=pd.DataFrame([dict(time=i*900,open=100,high=102,low=99,close=101) for i in range(16)])
    order=E.Order("limit","sell",110,114,100,99)
    steps=[] if age is None else [dict(t=(15-age)*900,decision=dict(action="place_limit",side="sell",entry=110),extra={"applied":True})]
    r=NS(state=E.EpisodeState(pending=order),ep=NS(steps=steps))
    live_checkpoint.recover_pending(r,df,13500,"15m")
    assert bool(r.state.pending)==keep
    if keep: assert order.placed_time==(15-age)*900 and order.placed_bar==15-age
    else:assert r.ep.steps[-1]["extra"]["auto_expire"]

@pytest.mark.parametrize("side,price",[("sell","100.1"),("buy","100.0")])
def test_limit_no_market_chase(side,price,monkeypatch):
    monkeypatch.setattr(demo_fills,"submitted",Mock())
    a=ExecutionAdapter(ExecutorConfig(mode="demo",api_key="unused",api_secret="unused"))
    ex=Mock(symbol="BTCUSDT",config=a.config)
    a.executor=ex
    import time
    from web import binance_feed
    quote=Mock(return_value=NS(status_code=200,json=lambda:dict(symbol="BTCUSDT",time=time.time()*1000,
                                                               bidPrice='100',askPrice='100.01')))
    monkeypatch.setattr(binance_feed._client,'get',quote)
    ex._filters.return_value={"PRICE_FILTER":{"tickSize":"0.1"}}
    ex.quantity_for_risk.return_value="1"
    ex.preflight.return_value={"equity":1000,"daily_realized_pnl":0}
    ex.position_amount.return_value=0
    cid="set-open-"+a._tag("fixture")
    ex.query_order.return_value=dict(status="EXPIRED",executedQty="0",clientOrderId=cid,symbol="BTCUSDT",side=side.upper())
    # Supply a verified, executable order book; this case tests a subsequent venue race.
    from web import demo_liquidity
    monkeypatch.setattr(demo_liquidity,"reason",lambda *args:"")
    ex.place_order.return_value=ex.query_order.return_value
    with pytest.raises(UnfilledLimit):
        a.open_position(dict(signal_atr=1,entry_kind="limit",entry=100.04,side=side,sl=110 if side=="sell" else 90),"fixture")
    assert quote.call_count==2
    assert ex.place_order.call_count==1
    req=ex.place_order.call_args.kwargs
    assert (req["type"],req["timeInForce"],req["price"])==("LIMIT","FOK",price)
    ex.place_algo_order.assert_not_called()

def test_nvda_partial_display():
    t=demo_fills.display_fill(dict(kind="部分止盈",pnl="-0.40411856",fee="0.111744",asset="USDT"))
    assert t["display_kind"]=="减仓亏损" and float(t["close_net"])==pytest.approx(-.51586256)
    p=E.Position("sell",140.35,141.10,139.32,138.88)
    fill_basis.update_entry(p,139.5537129,6.41)
    fill_basis.partial(p,139.68,3.2)
    msg=live._format_feishu_exit("NVDAUSDT","15m",p,"",p.tp1,None,half_exit=True)
    assert "139.68" in msg and "止盈提醒" not in msg and "-0.4041" in msg

def test_switches_saved_and_separate(tmp_path,monkeypatch):
    monkeypatch.setattr(live,"LIVE_EP_DIR",tmp_path/"test")
    f=tmp_path/"prefs.json"
    manager=markets.MarketManager(f,single_settings_path=None)
    assert manager.set_config({"early_wake":False})["ok"]
    assert manager.shared["reverse_close"] and manager.shared["author_shadow"]
    assert not manager.set_config({"early_wake":"true"})["ok"]
    assert manager.set_config({"reverse_close":False})["ok"]
    assert manager.set_config({"early_wake":True})["ok"]
    m=markets.MarketManager(f,single_settings_path=None)
    assert all(e.early_wake and not e.reverse_close for e in m.engines.values())
    assert m.shared["reverse_since"]>0

def test_close_off_ignores_queued_opportunity():
    e=NS(reverse_close=False,source="binance",_feed=NS(backend="binance"),
         execution_adapter=Mock(enabled=True,config=NS(mode="demo",base_url="https://demo-fapi.binance.com")))
    assert not demo_reverse.enabled(e)
    e.reverse_close=True
    assert demo_reverse.enabled(e)
    e.execution_adapter.config.mode="live"
    assert not demo_reverse.enabled(e)

def test_exclusive_reverse_prompt():
    from sim import prompt
    from test_cloud_upgrades_1225 import _make_df,_trend_bars
    df=_make_df(_trend_bars(35),atr=1)
    for opt in (True,False):
        system,_=prompt.build_decide_prompt(df,"持仓","上涨通道","",reverse_demo=opt,h1_df=df)
        assert ("当前为币安 Demo 反向策略" in system)==opt
        assert ("此提示只供观察" in system)!=opt

def test_confirmed_tp1_only_exits_at_limit_or_better(monkeypatch):
    ex=Mock(symbol="NVDAUSDT")
    a=ExecutionAdapter(ExecutorConfig(mode="demo",api_key="unused",api_secret="dummy"))
    a.executor=ex
    ex.positions.return_value=[dict(positionAmt="-6.41",positionSide="BOTH",entryPrice="139.55371295")]
    ex._filters.return_value={"PRICE_FILTER":{"tickSize":"0.01"}}
    ex.floor_quantity.return_value="3.2"
    pos=dict(side="sell",venue_qty=6.41,entry=139.55371295,tp1=138.5237)
    monkeypatch.setattr(fill_basis,"book",lambda *_:139.68)
    with pytest.raises(UnfilledLimit): a.partial_close(pos)
    ex.place_order.assert_not_called()
    monkeypatch.setattr(fill_basis,"book",lambda *_:138.51)
    from web import demo_liquidity
    monkeypatch.setattr(demo_liquidity,"reason",lambda *args:"")
    ex.place_order.return_value=dict(status="FILLED",executedQty="3.2",avgPrice="138.51")
    a.partial_close(pos)
    order=ex.place_order.call_args.kwargs
    assert order["reduceOnly"]=="true" and order["price"]=="138.52" and order["timeInForce"]=="FOK"
    assert order["type"]=="LIMIT" and order["side"]=="BUY"

def test_no_false_half_exit_on_unfilled(monkeypatch):
    e=live.LiveEngine.__new__(live.LiveEngine)
    import threading
    e.lock=threading.RLock()
    e._save_active=Mock()
    prev=E.Position("sell",100,105,95,90,venue_qty=1)
    p=dataclasses.replace(prev,half_closed=True,sl=100,realized_R=.5)
    e.runner=NS(state=NS(position=p),episode_id="x",ep=NS(steps=[{"position":dataclasses.asdict(p)}]))
    a=Mock(enabled=True)
    e.execution_adapter=a
    a.reconcile.side_effect=UnfilledLimit()
    assert e._sync_execution(prev,p,False,False,"x") is False
    assert e.runner.state.position==prev and e.runner.ep.steps[-1]["position"]["sl"]==105
    assert not e.runner.ep.steps[-1]["position"]["half_closed"]

def test_expiry_covers_downtime():
    df=pd.DataFrame([dict(time=i*900,open=100,high=112,low=99,close=101) for i in range(9)])
    order=E.Order("limit","sell",110,114,100,99,placed_bar=1,placed_time=900)
    r=NS(state=E.EpisodeState(pending=order),ep=NS(steps=[]))
    live_checkpoint.recover_pending(r,df,1800,"15m")
    assert r.state.pending is None and r.ep.steps[-1]["decision"]["action"]=="cancel"
