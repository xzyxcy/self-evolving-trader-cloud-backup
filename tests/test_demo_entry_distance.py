import pytest
from sim import engine
from web.binance_executor import ExecutorConfig,BinanceExecutor,RiskBlocked
from unittest.mock import Mock

def test_xau_stop_rejected_before_local_fill():
    cfg=ExecutorConfig(mode="demo",symbol="XAUUSDT",min_stop_distance_pct=.005)
    old=engine.Order("limit","buy",3600,3570,3640,3660)
    state=engine.EpisodeState(pending=old)
    decision=engine.BarDecision("place_stop","buy",3646.55,3645.4,3649,3650)
    engine._apply_decision(decision,state,atr=.3,entry_guard=cfg.stop_distance_error)
    assert decision.action=="hold" and "0.50%" in decision.reason and state.pending is old
    ex=BinanceExecutor(cfg)
    try:
        with pytest.raises(RiskBlocked,match="0.50%"):
            ex.quantity_for_risk(3646.55,3645.4,10000)
    finally:
        ex.close()

def test_valid_xau_stop_still_accepted():
    cfg=ExecutorConfig(min_stop_distance_pct=.005)
    state=engine.EpisodeState()
    decision=engine.BarDecision("place_limit","sell",3640,3660,3610,3580)
    engine._apply_decision(decision,state,atr=4,entry_guard=cfg.stop_distance_error)
    assert state.pending and state.pending.sl==3660
