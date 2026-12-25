from types import SimpleNamespace as NS
from threading import RLock, Lock
from unittest.mock import Mock
import pytest
from web import key_rotation as k

@pytest.fixture
def market(monkeypatch):
    old = {"mode":"live","live":{"api_key":"old","api_secret":"oldsec"}}
    body = {"mode":"demo","confirm_live":False,"demo":{"api_key":"new","api_secret":"newsec"}}
    monkeypatch.setattr(k.cfg,"load",lambda: old)
    update = Mock(return_value={"mode":"demo"})
    monkeypatch.setattr(k.cfg,"update",update)
    monkeypatch.setattr(k.cfg,"save",Mock())
    target=Mock()
    target.all_positions.return_value=[]
    monkeypatch.setattr(k,"BinanceExecutor",Mock(return_value=target))
    ex=Mock(symbol="ETHUSDT",config=NS(mode="live",api_key="old"))
    ex.all_positions.return_value=[dict(symbol="ETHUSDT",positionAmt="2",positionSide="BOTH",updateTime=42)]
    ex.query_order.return_value=dict(status="FILLED",side="BUY",symbol=ex.symbol,
        clientOrderId="set-open-tag",orderId=123,executedQty="2")
    fills=[dict(id=1,qty="2",side="BUY",orderId=123)]
    algos=[dict(symbol=ex.symbol,clientAlgoId="manual",algoId=42),
           dict(symbol=ex.symbol,clientAlgoId="set-sl-tag",algoId=77)]
    def request(method,url,args,signed):
        assert signed
        if url.endswith("/userTrades"): return fills
        if url.endswith("/openAlgoOrders"): return algos
        assert method=="DELETE" and args=={"algoId":77}
        algos.pop()
    ex._request.side_effect=request
    def fill(**params):
        assert params["reduceOnly"]=="true" and params["side"]=="SELL" and params["quantity"]=="2"
        ex.all_positions.return_value=[]
        return dict(status="FILLED",executedQty="2",avgPrice="1500")
    ex.place_order.side_effect=fill
    a=NS(executor=ex,enabled=True,quantity="2",_tag=lambda _: "tag")
    pos=NS(side="buy",entry=1490,half_closed=False)
    r=NS(state=NS(position=pos,pending=None),done=False,ep=object(),episode_id="id",_finish=Mock())
    e=NS(execution_adapter=a,runner=r,price=1499,symbol=ex.symbol,source="binance",interval="15m",
         _context_lock=RLock(),_market_lock=Lock(),lock=RLock(),m15=object(),switch_req=None,
         _save_failed=False,_save_active=Mock(),_finalize=Mock(),_activate_context=Mock(),apply_trading_config=lambda:{"ok":True})
    m=NS(lock=RLock(),engines={"m1":e},_save=Mock())
    return NS(**locals())

def test_preview_and_live_confirmation(market):
    d=market
    run=lambda *args:k.rotate(d.m,None,d.body,*args)
    preview=run()
    assert preview["real_close"] and len(preview["close_preview"])==1
    token=preview["close_token"]
    assert not run(token)["ok"] and not run(token,True)["ok"]
    d.ex.place_order.assert_not_called()
    d.update.assert_not_called()
    result=run(run()["close_token"],True)
    assert result["ok"] and result["processed"]==1
    d.ex.place_order.assert_called_once()
    d.ex.cancel_all.assert_not_called()
    assert len(d.algos)==1 and d.algos[0]["algoId"]==42
    d.r._finish.assert_called_once_with("更换密钥平仓",exit_px=1500)
    d.update.assert_called_once()

def test_manual_trade_blocked(market):
    d=market
    d.fills.append(dict(id=2,qty="1",side="BUY",orderId=94))
    assert "close_token" not in k.rotate(d.m,None,d.body)
    d.ex.place_order.assert_not_called()

def test_stale_preview(market):
    d=market
    token=k.rotate(d.m,None,d.body)["close_token"]
    d.r.episode_id="different"
    assert not k.rotate(d.m,None,d.body,token,True)["ok"]
    d.ex.place_order.assert_not_called()
    d.update.assert_not_called()

def test_partial_failure(market):
    d=market
    d.ex.place_order.side_effect=lambda **kw:{"status":"PARTIALLY_FILLED"}
    token=k.rotate(d.m,None,d.body)["close_token"]
    assert not k.rotate(d.m,None,d.body,token,True)["ok"]
    d.update.assert_not_called()
    assert d.e.paused and len(d.algos)==2

def test_invalid_new_key(market):
    d=market
    d.target.validate_connection.side_effect=RuntimeError("secret")
    result=k.rotate(d.m,None,d.body)
    assert not result["ok"] and "secret" not in result["error"]
    d.ex.place_order.assert_not_called()
    d.update.assert_not_called()

@pytest.mark.parametrize("pending",[False,True])
def test_local(market,pending):
    d=market
    d.e.source="binance_spot"
    d.a.executor=None
    d.a.quantity=""
    d.a.enabled=False
    if pending:
        d.r.state.position=None
        d.r.state.pending="order"
    p=k.rotate(d.m,None,d.body)
    assert not p["real_close"]
    d.r._finish.assert_not_called()
    assert k.rotate(d.m,None,d.body,p["close_token"])["ok"]
    assert d.r._finish.call_args.kwargs["exit_px"]==(None if pending else 1499)
    d.ex.place_order.assert_not_called()


def test_key_changed_between_preview_and_confirmation(market):
    d=market
    token=k.rotate(d.m,None,d.body)["close_token"]
    d.body["demo"]["api_key"]="other"
    assert not k.rotate(d.m,None,d.body,token,True)["ok"]
    d.ex.place_order.assert_not_called()

def test_preview_expired(market,monkeypatch):
    d=market
    token=k.rotate(d.m,None,d.body)["close_token"]
    monkeypatch.setattr(k,"time",NS(monotonic=lambda:float("inf")))
    assert not k.rotate(d.m,None,d.body,token,True)["ok"]
    d.ex.place_order.assert_not_called()

def test_new_account_must_be_flat(market):
    d=market
    d.target.all_positions.return_value=[{"symbol":"BTCUSDT","positionAmt":"1"}]
    result=k.rotate(d.m,None,d.body)
    assert not result["ok"] and "close_token" not in result
    d.ex.place_order.assert_not_called()

def test_new_live_requires_risk_ack(market):
    d=market
    result=k.rotate(d.m,None,{"mode":"live","live":d.body["demo"],"confirm_live":False})
    assert not result["ok"] and "close_token" not in result
    d.ex.place_order.assert_not_called()
