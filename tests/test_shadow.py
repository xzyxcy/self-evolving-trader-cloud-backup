from unittest.mock import Mock
import pandas as pd
import pytest
from web import shadow
from author1225 import config as C, engine, ai_decider, data
from sim import config as active

def test_paper_trade_ignores_carry_and_open():
    rows=[(8,"平仓","SELL",120,1),(9,"开仓","SELL",101,1),(9,"开仓","SELL",99,1),
          (10,"部分止盈","BUY",95,1),(11,"平仓","BUY",85,1),(12,"开仓","BUY",209,1)]
    stats=shadow.primary(rows)
    assert stats["trades"]==stats["wins"]==1
    assert stats["gross"]==pytest.approx(10)
    assert stats["net"]==pytest.approx(10-.076)
    assert shadow.primary(rows[:4])["trades"]==0

def test_author_frozen_defaults():
    assert C is not active and C.SKIP_IN_POSITION_AI and not C.ALLOW_REVERSE_EXIT
    assert C.MIN_TP1_ATR==3 and not hasattr(engine.EpisodeRunner,"_skip_breakout")
    assert shadow._key("BTCUSDT","15m","1")!=shadow._key("ETHUSDT","15m","1")
    assert shadow._key("BTCUSDT","15m","1")!=shadow._key("BTCUSDT","15m","2")

def test_shadow_independent_persist_and_dedupe(tmp_path,monkeypatch):
    from web.binance_executor import BinanceExecutor
    monkeypatch.setattr(shadow,"ROOT",tmp_path)
    monkeypatch.setattr(data,"H1_PROVIDER",None)
    touched=Mock(side_effect=AssertionError("no venue I/O"))
    monkeypatch.setattr(BinanceExecutor,"_request",touched)
    plan=Mock(return_value=engine.ZonePlan("震荡区间",102,98,"fixture"))
    decision=Mock(return_value=engine.BarDecision("place_limit","buy",98,94,103,108,reason="sample"))
    monkeypatch.setattr(ai_decider.AIDecider,"plan",plan)
    monkeypatch.setattr(ai_decider.AIDecider,"decide",decision)
    df=pd.DataFrame([dict(time=i*900,open=100,high=102,low=99,close=100,atr=1,ema20=100,tick_volume=10) for i in range(220)])
    def bar(n):
        return shadow.process(("BTCUSDT","15m",df.iloc[:n],df,{},False,"fixture",1798200000))
    assert bar(200)["bars"]==1
    assert bar(200)["bars"]==1 and plan.call_count==1
    assert bar(201)["pending"]["entry"]==98
    df.loc[201,"low"]=97
    assert bar(202)["position"]["entry"]==98
    assert bar(203)["position"] and decision.call_count==1
    df.loc[203,"high"]=112
    df.loc[203,"low"]=100
    v=bar(204)
    assert v["stats"]["trades"]==1 and v["stats"]["wins"]==1
    assert bar(204)["stats"]==v["stats"]
    assert bar(207)["gap"] and bar(207)["bars"]==1
    touched.assert_not_called()
    assert list(tmp_path.glob("fixture-*.json.gz"))

def test_shadow_no_future_and_model_isolation(tmp_path,monkeypatch):
    from sim import data as feed
    prev=feed.H1_PROVIDER
    monkeypatch.setattr(data,"H1_PROVIDER",None)
    monkeypatch.setattr(shadow,"ROOT",tmp_path)
    df=pd.DataFrame([dict(time=i*900,open=100,high=102,low=99,close=100,atr=1,ema20=100,tick_volume=10) for i in range(220)])
    def plan(self,frame):
        high=data.h1_closed_before(int(frame.time.iloc[-1])+900)
        assert high.time.iloc[-1]+3600<=200*900
        assert len(frame)==200 and not self.stream_factory
        return engine.ZonePlan("震荡区间",102,98,"fixture",skip=3)
    monkeypatch.setattr(ai_decider.AIDecider,"plan",plan)
    x=shadow.process(("BTCUSDT","15m",df.iloc[:200],df,{},False,"fixture",1798200000))
    assert x["skip"]==3 and feed.H1_PROVIDER is prev
