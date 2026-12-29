"""No exchange and no real model. Exercise the author's unmodified runner."""
import asyncio
import gzip
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pandas as pd
import pytest

from author1225 import ai_decider, engine, data
from sim import config
from web import live, shadow, shadow_history as history

@pytest.fixture
def example(tmp_path,monkeypatch):
    monkeypatch.setattr(shadow,"ROOT",tmp_path)
    monkeypatch.setattr(data,"H1_PROVIDER",None)
    from web.binance_executor import BinanceExecutor
    monkeypatch.setattr(BinanceExecutor,"_request",Mock(side_effect=AssertionError("exchange access")))
    monkeypatch.setattr(ai_decider.AIDecider,"_chat",Mock(side_effect=AssertionError("unexpected model call")))
    plan=Mock(return_value=engine.ZonePlan("震荡区间",102,98,"fixture"))
    dec=Mock(return_value=engine.BarDecision("place_limit","buy",98,94,103,108,reason="test"))
    monkeypatch.setattr(ai_decider.AIDecider,"plan",plan)
    monkeypatch.setattr(ai_decider.AIDecider,"decide",dec)
    df=pd.DataFrame([dict(time=i*900,open=100,high=102,low=99,close=100,atr=1,ema20=100,tick_volume=10) for i in range(230)])
    def step(n):
        return shadow.process(("BTCUSDT","15m",df.iloc[:n],df,{},False,"fixture",1798200000))
    return df,step,plan,dec


def test_full_lifecycle_and_rollover(example,tmp_path):
    df,step,plan,dec=example
    step(200);step(201)
    df.loc[201,"low"]=97
    step(202);step(203)
    df.loc[203,"high"]=112
    expected=step(204)
    assert step(204)==expected
    assert expected["stats"]["trades"]==1 and dec.call_count==1 and plan.call_count==2
    records=history.query(tmp_path,"fixture")["rows"][::-1]
    assert len(records)==6
    assert records[-1]["kind"]=="plan" and records[-2]["kind"]=="settled"
    assert records[-1]["episode"]!=records[-2]["episode"]
    details=[history.query(tmp_path,"fixture",row_id=x["id"]) for x in records]
    assert details[1]["after"]["pending"]["entry"]==98
    assert details[2]["before"]["pending"] and details[2]["after"]["position"]["entry"]==98
    assert details[3]["calls"]==[] and details[3]["trace"]=={}
    assert details[4]["trade"]["net"]==expected["stats"]["net"]
    assert details[4]["exit"]["gross_R"]>0
    assert all(d["higher"]["time"]+3600<=d["close"] for d in details)
    assert not history.query(tmp_path,"other",row_id=records[0]["id"])
    step(207)
    assert history.query(tmp_path,"fixture",row_id=7)["gap"]
    assert len(history.query(tmp_path,"fixture",episode=records[0]["episode"])["rows"])==5


def test_both_attempts_and_guard(example,tmp_path,monkeypatch):
    df,step,_,_=example
    step(200)
    def decide(ai,frame,state):
        ai._chat("system","first",100,"decide")
        ai._chat("system","retry",100,"decide")
        ai.last_trace=dict(cards_text="positive & negative",reasoning="INTERNAL_TEST",
                           raw_output="buy",guardrail_blocked=["direction"],market_context={"apiKey":"secret_test"})
        return engine.BarDecision("hold",reason="blocked")
    monkeypatch.setattr(ai_decider.AIDecider,"decide",decide)
    monkeypatch.setattr(ai_decider.AIDecider,"_chat",Mock(side_effect=[("bad",{}),("buy",{"total_tokens":5})]))
    step(201)
    d=history.query(tmp_path,"fixture",row_id=2)
    assert [x['raw_output'] for x in d["calls"]]==["bad","buy"]
    assert d['trace']['cards_text']=="positive & negative" and d["risk"]["blocked"]==["direction"]
    assert d['action']=="hold" and d['trace']['raw_output']=="buy"
    assert "secret_test" not in str(d) and "INTERNAL_TEST" not in str(d)
    assert "secret_test" not in history.clean("Bearer secret_test")


def test_after_commit_before_checkpoint_retry(example,tmp_path,monkeypatch):
    _,step,plan,dec=example
    step(200)
    with monkeypatch.context() as m:
        m.setattr(shadow,"write",Mock(side_effect=OSError("simulated write failure")))
        with pytest.raises(OSError):step(201)
    assert step(201)['pending']['entry']==98
    assert len(history.query(tmp_path,'fixture')['rows'])==2 and dec.call_count==1
    assert json.load(gzip.open(tmp_path/'fixture.json.gz'))['cursor']==200*900


def test_failure_not_a_fill_and_retry(example,tmp_path):
    _,step,plan,dec=example
    step(200)
    dec.side_effect=RuntimeError("secret_msg")
    with pytest.raises(RuntimeError):step(201)
    d=history.query(tmp_path,"fixture",row_id=2)
    assert d["kind"]=="error" and d["error"]=="RuntimeError" and "secret_msg" not in str(d)
    dec.side_effect=None
    assert step(201)["pending"]
    assert len(history.query(tmp_path,"fixture")["rows"])==3


def test_legacy_annotated_and_scoped(tmp_path):
    z=dict(cursor=10,runner=None,public=dict(close=20,recent=[dict(t=17,outcome='止损',entry=5)]))
    for _ in range(3):history.prepare(tmp_path,"user",z,None,None)
    assert len(history.query(tmp_path,"user")["rows"])==1
    assert history.query(tmp_path,"user",row_id=1)["kind"]=="legacy"
    assert history.query(tmp_path,"other")["rows"]==[]


def test_http_authorization_and_pagination(example,tmp_path,monkeypatch):
    monkeypatch.setattr(config,'MULTI_MARKET_ENABLED',False)
    monkeypatch.setattr(live,'saved_market',lambda: ('BTCUSDT','15m','binance'))
    spec=importlib.util.spec_from_file_location("shadow_test",Path(live.__file__).with_name('server.py'))
    server=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    server.engine._shadow_owner=lambda:"owner1"
    k=shadow._key('BTCUSDT','15m',"owner1")
    history.prepare(tmp_path,k,None,None,None)
    history.commit(tmp_path,k,[dict(close=i,episode=str(i),action="hold",kind="bar",title="test")for i in range(30)],None)
    async def run():
        url='/api/strategy-history?symbol=BTCUSDT&interval=15m'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url="http://test")as c:
            first=await c.get(url)
            assert first.headers['cache-control']=='no-store'
            assert first.json()['more'] and len(first.json()['rows'])==25
            assert len((await c.get(url+'&before=6')).json()['rows'])==5
            assert (await c.get(url+'&row_id=4')).json()['close']==3
            assert (await c.post(url)).status_code==405
            assert (await c.get(url.replace('BTC','ETH'))).status_code==409
            server.engine._shadow_owner=lambda:"owner2"
            assert (await c.get(url+'&row_id=4')).status_code==404
            server.engine._shadow_owner=lambda:None
            assert (await c.get(url)).status_code==409
    asyncio.run(run())
