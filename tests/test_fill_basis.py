import pytest
from types import SimpleNamespace as NS
from web import fill_basis as b
from web.asset_summary import current_realized
from sim.engine import Position, _final_R

def test_nvda():
    p=Position("sell",140.35,141.10,139.32,138.88)
    b.update_entry(p,139.5537129,6.41)
    assert p.tp1==pytest.approx(138.5237129)
    b.partial(p,139.68,3.2)
    assert p.realized_R*p.initial_risk*6.41==pytest.approx(-.40411872)
    assert _final_R(p,139,p.initial_risk,"TP2")*p.initial_risk*6.41==pytest.approx(-.40411872+.5537129*3.21)

def test_long():
    p=Position("buy",100,95,110,115)
    b.update_entry(p,101,5)
    b.update_entry(p,101,5)
    b.partial(p,112,2)
    assert p.tp1==111 and p.tp2==116
    assert _final_R(p,100,6,"SL")*30==pytest.approx(19)

def test_trades():
    rows=[dict(order_id=3,kind="部分止盈",side="BUY",qty="2",price="90",pnl="20"),
          dict(order_id=2,kind="开仓",side="SELL",qty="2",price="101",pnl="0"),
          dict(order_id=2,kind="开仓",side="SELL",qty="2",price="99",pnl="0"),
          dict(order_id=1,kind="平仓",side="BUY",qty="4",price="80",pnl="80")]
    p=dict(quantity=2,side="short",entry=100)
    assert current_realized(p,rows)==20
    assert current_realized(p,rows[1:]) is None
    assert current_realized(dict(p,side="long"),rows) is None

@pytest.mark.parametrize("side,price",[("buy",99),("sell",101)])
def test_quote(side,price):
    ex=NS(symbol="ETHUSDT",_request=lambda *a:dict(symbol="ETHUSDT",bidPrice="99",askPrice="101"))
    assert b.book(ex,side)==price

@pytest.mark.parametrize("sl,expected",[(96,96),(94,95),(105,95),(None,95)])
def test_review(monkeypatch,sl,expected):
    from unittest.mock import Mock
    import time
    monkeypatch.setattr(b.C,"MIN_TP1_ATR",3)
    p=Position("buy",100,95,110,115,initial_risk=5,venue_qty=1)
    r=NS(episode_id="sample",done=False,state=NS(position=p),ep=NS(steps=[]))
    a=Mock(enabled=True,config=NS(mode="demo"))
    a.executor._filters.return_value={"PRICE_FILTER":{"tickSize":"0.1"}}
    monkeypatch.setattr(b,"book",lambda *_:102)
    task=dict(id="sample",half=False,start=time.monotonic()-80)
    if sl:task["answer"]=dict(sl=sl,tp1=107,tp2=118)
    e=NS(execution_adapter=a,source="binance",runner=r,paused=False,_fill_review=task,
         m15=NS(atr=NS(iloc=[1])),_save_active=Mock())
    b.review(e)
    b.review(e)
    assert p.sl==expected and p.venue_review
    a.update_stop.assert_not_called()
    assert a._demo_stop.call_count==int(expected==96)
    if expected==96:
        assert p.venue_sl==95
        assert a._demo_stop.call_args.kwargs=={"restore":True}
    assert p.tp1==(107 if expected==96 else 110)

def test_spread_only_does_not_stop():
    from sim.engine import _exit_hit
    p=Position("sell",100,105,95,90,initial_risk=5,venue_qty=1)
    bar=dict(high=106,low=106,close=106,venue_mark=101)
    assert not _exit_hit(p,bar,0,use_ticks=False)[0]
    bar["venue_mark"]=106
    assert _exit_hit(p,bar,0,use_ticks=False)[0]
