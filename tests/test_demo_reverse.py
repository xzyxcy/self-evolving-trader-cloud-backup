from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import Mock
import time
import pytest
from web import demo_reverse as rev, key_rotation
from web.binance_executor import RiskBlocked
from test_intrabar_settlement import env, _open_position


@pytest.fixture
def setup(env,monkeypatch,tmp_path):
    e,_,rows,_,decide=env
    _open_position(e,rows,decide)
    e._checkpoint_path=tmp_path/".active_m1.json.gz"
    a=Mock()
    a.enabled=True
    a.config=NS(mode="demo",base_url="https://demo-fapi.binance.com",api_key="offline")
    a.quantity="2"
    monkeypatch.setattr(rev,"bound",lambda eng: eng.execution_adapter.config.mode=="demo")
    a._tag=lambda eid: eid[-4:]
    e.execution_adapter=a
    # This fixture uses a synthetic spot tape and an offline mocked exchange.
    e._review_entry=Mock(return_value="")
    e._entry_cost={"taker":4.0}
    monkeypatch.setattr(rev,"enabled",lambda eng: eng.execution_adapter.config.mode=="demo")
    monkeypatch.setattr(key_rotation,"verify",lambda *args:(10,"2",123,"old"))
    monkeypatch.setattr(key_rotation,"stops",lambda *args:[])
    # Keep finalized episodes and generated cards in the test fixture only.
    ex=a.executor
    ex.symbol=e.symbol
    ex.position_amount.return_value=0
    ex.query_order.return_value=dict(clientOrderId="set-close-r-old",symbol=e.symbol,status="FILLED",
                                     executedQty="2",avgPrice="100")
    ex.preflight.return_value={"equity":1000}
    ex._filters.return_value={"PRICE_FILTER":{"tickSize":"0.1"}}
    ex.quantity_for_risk.return_value="1"
    ex.open_orders.return_value=[]
    ex._request.return_value=[]
    e.runner.ep.steps[-1]["extra"]["trace"]={"demo_reverse":dict(kind="limit",side="sell",entry=105.,
                  sl=110.,tp1=95.,tp2=90.,atr=1.,cycle="震荡区间",blocked="")}
    e.runner.ep.steps[-1]["t"]=int(time.time())-901
    return e,a,ex


@pytest.mark.parametrize("kind",["limit","stop"])
def test_exchange_entry_only_after_flat_and_adopt_confirmed_fill(setup,kind):
    e,a,ex=setup
    e.runner.ep.steps[-1]["extra"]["trace"]["demo_reverse"]["kind"]=kind
    rev.step(e)
    assert ex.place_order.call_count==1 and ex.place_order.call_args.kwargs["reduceOnly"]=="true"
    ex.position_amount.return_value=1
    with pytest.raises(RiskBlocked): rev.step(e)
    assert ex.place_order.call_count==1
    ex.position_amount.return_value=0
    rev.step(e);rev.step(e);rev.step(e)
    cid="set-open-"+a._tag(e.runner.episode_id)
    if kind=="limit":
        assert ex.place_order.call_args.kwargs["newClientOrderId"]==cid
    else:
        assert ex.place_algo_order.call_args.kwargs["clientAlgoId"]==cid
    fill=dict(status="FILLED",clientOrderId=cid,symbol=e.symbol,side="SELL",orderId=77,
              executedQty="1",avgPrice="105")
    if kind=="stop":
        ex._request.side_effect=lambda m,path,params,signed: (dict(clientAlgoId=cid,symbol=e.symbol,actualOrderId=77)
            if path.endswith("algoOrder") else fill)
    else:
        ex.query_order.return_value=fill
    a._demo_position.return_value={"markPrice":"105"}
    rev.step(e)
    assert not rev.busy(e) and e.runner.state.position.side=="sell"
    assert e.runner.state.position.entry==105 and e.runner.state.pending is None
    a._demo_stop.assert_called_once()
    a.open_position.assert_not_called()


def test_blocked_entry_still_flattens(setup):
    e,a,ex=setup
    e.runner.ep.steps[-1]["extra"]["trace"]["demo_reverse"]["blocked"]="不足 3 ATR"
    rev.step(e);rev.step(e);rev.step(e)
    assert not rev.busy(e)
    assert ex.place_order.call_count==1
    ex.place_algo_order.assert_not_called()


def test_live_never_closes_and_unknown_ack_never_resubmits(setup):
    e,a,ex=setup
    a.config.mode="live"
    assert rev.step(e) is None
    ex.place_order.assert_not_called()
    a.config.mode="demo"
    ex.place_order.side_effect=TimeoutError
    with pytest.raises(TimeoutError): rev.step(e)
    ex.query_order.side_effect=TimeoutError
    with pytest.raises(TimeoutError): rev.step(e)
    assert ex.place_order.call_count==1
    ex.place_algo_order.assert_not_called()


def test_partial_reverse_fill_cancels_remainder_before_adoption(setup):
    e,a,ex=setup
    for _ in range(4): rev.step(e)
    cid="set-open-"+a._tag(e.runner.episode_id)
    ex.query_order.return_value=dict(status="PARTIALLY_FILLED",clientOrderId=cid,symbol=e.symbol,side="SELL",
                                     orderId=88,executedQty=".4",avgPrice="105")
    rev.step(e)
    ex._request.assert_called_with("DELETE","/fapi/v1/order",{"symbol":e.symbol,"orderId":88},signed=True)
    ex.query_order.return_value["status"]="CANCELED"
    a._demo_position.return_value={"markPrice":"105"}
    rev.step(e)
    assert a.quantity=="0.4" and e.runner.state.position.side=="sell"

@pytest.mark.parametrize("overrides,blocked", [
    ({},False),({"sl":0},True),({"tp1":104},True),({"side":"buy"},None),
])
def test_structured_ai_signal_and_strict_tp1(overrides,blocked,monkeypatch):
    import json
    from sim import ai_decider, engine
    from test_cloud_upgrades_1225 import _make_df, _trend_bars
    df=_make_df(_trend_bars(35),atr=1)
    ai=ai_decider.AIDecider()
    ai.demo_reversal=lambda:True
    monkeypatch.setattr(ai_decider.C,"MIN_TP1_ATR",3)
    monkeypatch.setattr(ai_decider.D,"h1_closed_before",lambda *args:df)
    guard=Mock(return_value=[])
    monkeypatch.setattr(ai_decider,"check_entry_guardrails",guard)
    reply=dict(action="place_limit",side="sell",entry=105,sl=110,tp1=100,tp2=95)
    reply.update(overrides)
    monkeypatch.setattr(ai,"_chat",Mock(return_value=(json.dumps(reply),{})))
    decision=ai.decide(df,engine.EpisodeState(position=engine.Position("buy",100,95,105,110),risk=5))
    assert decision.action=="hold"
    signal=ai.last_trace.get("demo_reverse")
    if blocked is None:
        assert signal is None
    else:
        assert bool(signal["blocked"])==blocked
        if not blocked:
            guard.assert_called_once()

def test_real_environment_never_eligible():
    e=NS(source="binance",_feed=NS(backend="binance"),
         execution_adapter=NS(enabled=True,config=NS(mode="live",base_url="https://fapi.binance.com")))
    assert not rev.enabled(e)
    e.execution_adapter.config.mode="demo"
    assert not rev.enabled(e)

def test_rejection_by_account_risk_leaves_account_flat(setup):
    e,a,ex=setup
    ex.preflight.side_effect=RiskBlocked("账户限额")
    for _ in range(4): rev.step(e)
    assert not rev.busy(e) and ex.place_order.call_count==1
    ex.place_algo_order.assert_not_called()

def test_restored_checkpoint_queries_existing_venue_order_after_long_gap(setup,monkeypatch):
    from web import live_checkpoint
    e,a,ex=setup
    for _ in range(4): rev.step(e)
    ident=e.runner.episode_id
    fresh=e.m15.copy()
    fresh["time"]+=int(e.tf_sec)*(len(fresh)+100)
    live_checkpoint.restore(e,e._checkpoint_path,fresh)
    assert e.runner.episode_id==ident and rev.pending_recovery(e)
    ex.query_order.return_value=dict(status="NEW",clientOrderId="set-open-"+a._tag(ident),
                     symbol=e.symbol,side="SELL",orderId=99,executedQty="0")
    count=ex.place_order.call_count
    rev.step(e)
    assert ex.place_order.call_count==count and e.runner.state.position is None

def test_demo_cancel_string_success_and_delayed_parent(setup):
    import httpx
    from web.binance_executor import BinanceAPIError,BinanceExecutor,ExecutorConfig
    cli=BinanceExecutor(ExecutorConfig(mode="demo"))
    cli._client.close()
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json={"code":"200","msg":"success"})),base_url=cli.config.base_url) as http:
        cli._client=http
        assert cli._request("DELETE","/fapi/v1/algoOrder")["code"]=="200"
    e,a,ex=setup
    e.runner.ep.steps[-1]["extra"]["trace"]["demo_reverse"]["kind"]="stop"
    ex.place_algo_order.return_value={"algoId":101}
    for _ in range(4):rev.step(e)
    ex._request.side_effect=BinanceAPIError("币安 Demo 拒绝请求：-2013 Order does not exist.")
    rev.step(e)
    ex._request.assert_called_with("GET","/fapi/v1/algoOrder",{"algoId":101},signed=True)
    assert rev.busy(e) and ex.place_algo_order.call_count==1

def test_price_review_refusal_after_confirmed_close(setup):
    e,a,ex=setup
    e._review_entry.return_value="stale"
    for i in range(4): rev.step(e)
    assert ex.place_order.call_count==1 and ex.place_order.call_args.kwargs['reduceOnly']=='true'
    ex.place_algo_order.assert_not_called()
    ex.set_leverage.assert_not_called()
    assert not rev.busy(e)
