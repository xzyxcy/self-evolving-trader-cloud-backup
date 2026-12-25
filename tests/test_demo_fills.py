import pytest
from types import SimpleNamespace as NS
from unittest.mock import Mock
from web import demo_fills as d, binance_executor as be


@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setattr(d,"DB",tmp_path/"demo.sqlite3")
    monkeypatch.setattr(d,"last_error",False)
    keys={"api_key":"demo-fixture","api_secret":"never-store-secret"}
    monkeypatch.setattr(d.trading_config,"load",lambda:{"mode":"demo","demo":keys})
    ex=Mock()
    monkeypatch.setattr(be,"BinanceExecutor",Mock(return_value=ex))
    cfg=be.ExecutorConfig(mode="demo",**keys)
    params=dict(symbol="ETHUSDT",newClientOrderId="set-open-episode")
    order=dict(orderId=10,symbol="ETHUSDT",clientOrderId="set-open-episode",status="FILLED",executedQty="2")
    trade=dict(id=9007199254740993,orderId=10,symbol="ETHUSDT",qty="1",price="1350.002",
               side="BUY",realizedPnl="0.030",commission="0.01",commissionAsset="BNB",time=100000)
    trades=[trade,dict(trade,id=99,orderId=20),dict(trade,id=98,symbol="BTCUSDT")]
    algo=dict(algoId=77,clientAlgoId="set-sl-episode",symbol="ETHUSDT",algoStatus="NEW")
    def request(method,path,args,signed):
        assert method=="GET" and signed is True
        if path.endswith("/userTrades"):
            assert args["orderId"]=="10"
            return trades
        if path.endswith("/algoOrder"): return algo
        assert path.endswith("/order")
        return order
    ex._request.side_effect=request
    def refresh():
        with d.db() as c: c.execute("UPDATE jobs SET due=0")
        d.tick()
        return d.history("ETHUSDT")
    return NS(**locals())


def test_splits_retries_dedupe_and_key_isolation(client):
    a=client
    d.submitted(a.cfg,a.params,a.order)
    d.submitted(a.cfg,a.params,a.order)
    x=a.refresh()
    assert x["pending"]==1 and len(x["fills"])==1
    assert x["fills"][0]["trade_id"]=="9007199254740993"
    assert x["fills"][0]["asset"]=="BNB"
    a.trades.append(dict(a.trade,id=101,price="1351",time=100001))
    x=a.refresh()
    assert x["pending"]==0 and len(x["fills"])==2 and x["fills"][0]["price"]=="1351"
    assert not d.history("BTCUSDT")["fills"]
    a.keys["api_key"]="replacement"
    assert not d.history("ETHUSDT")["fills"]
    assert b"never-store-secret" not in d.DB.read_bytes()
    assert b"demo-fixture" not in d.DB.read_bytes()


def test_manual_ignored_and_live_job_isolated(client):
    a=client
    d.submitted(a.cfg,dict(a.params,newClientOrderId="manual"),a.order)
    live_cfg=be.ExecutorConfig(mode="live",base_url="https://fapi.binance.com",**a.keys)
    d.submitted(live_cfg,a.params,a.order)
    with d.db() as c:
        assert [tuple(r) for r in c.execute("SELECT owner,client FROM jobs")] == [
            (d.owner_for("live",a.keys["api_key"]),a.params["newClientOrderId"])]
    assert not a.refresh()["fills"]
    a.ex._request.assert_not_called()


def test_replaced_database_initializes_at_same_path(tmp_path,monkeypatch):
    path=tmp_path/"fills.sqlite3"
    monkeypatch.setattr(d,"DB",path)
    with d.db() as c:
        c.execute("INSERT INTO jobs(owner,symbol,algo,ref) VALUES('old','BTCUSDT',0,'1')")
    path.rename(tmp_path/"original.sqlite3")
    with d.db() as c:
        assert c.execute("SELECT count(*) FROM jobs").fetchone()[0]==0
        assert c.execute("SELECT count(*) FROM fills").fetchone()[0]==0
        assert c.execute("PRAGMA journal_mode").fetchone()[0]=="wal"


def test_stop_child(client):
    a=client
    d.submitted(a.cfg,dict(symbol="ETHUSDT",clientAlgoId="set-sl-episode"),a.algo,True)
    assert a.refresh()["pending"]==1
    a.algo.update(actualOrderId="10",algoStatus="FINISHED")
    a.order.update(executedQty="1",clientOrderId="child")
    x=a.refresh()
    assert x["pending"]==0 and x["fills"][0]["kind"]=="保护止损"


def test_cancelled_zero_and_mismatched_receipts(client):
    a=client
    d.submitted(a.cfg,a.params,a.order)
    a.order["clientOrderId"]="manual"
    x=a.refresh()
    assert x["warning"] and not x["fills"]
    a.order.update(clientOrderId="set-open-episode",executedQty="0",status="CANCELED")
    x=a.refresh()
    assert not x["pending"] and not x["fills"]


def test_partial_then_network_recovery(client):
    a=client
    d.submitted(a.cfg,a.params,a.order)
    a.ex._request.side_effect=TimeoutError()
    assert a.refresh()["warning"]
    a.ex._request.side_effect=a.request
    a.order.update(status="PARTIALLY_FILLED",executedQty="1")
    x=a.refresh()
    assert x["pending"]==1 and len(x["fills"])==1
    a.order["status"]="EXPIRED"
    assert not a.refresh()["pending"]


def test_receipt_to_history_api(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from web import server
    monkeypatch.setattr(d,'DB',tmp_path/'fills.sqlite3')
    monkeypatch.setattr(d,'last_error',False)
    keys=dict(api_key="dummy",api_secret="fake")
    monkeypatch.setattr(d.trading_config,"load",lambda:{"demo":keys,"mode":"demo"})
    e=server.manager.selected()[1] if server.manager else server.engine
    symbol=e.symbol
    row=dict(orderId=109,symbol=symbol,clientOrderId="set-close-123",status="FILLED",executedQty="2")
    trade=dict(id=101,orderId=109,symbol=symbol,qty="2",price="1200",side="SELL",
               realizedPnl="100",commission="0.03",commissionAsset="USDT",time=1000000000)
    calls=[]
    def fake(self,method,path,params,signed):
        calls.append((method,path))
        if path.endswith('userTrades'):return [trade]
        return row
    monkeypatch.setattr(be.BinanceExecutor,'_request',fake)
    ex=be.BinanceExecutor(be.ExecutorConfig(mode="demo",symbol=symbol,**keys))
    try:
        assert ex.place_order(newClientOrderId="set-close-123")==row
        d.tick()
        result=TestClient(server.app,client=("127.0.0.1",50000)).get('/api/trading/demo-fills').json()
        assert len(result["fills"])==1 and result['fills'][0]['pnl']=='100'
        assert [m for m,p in calls]==['POST','GET','GET']
    finally:
        ex.close()
