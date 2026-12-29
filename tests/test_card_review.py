"""All inputs here are invented, with no account, exchange or model connection."""
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from copy import deepcopy

import pandas as pd
import pytest

from sim import config as C, paired_cards as P, data as D
from web import card_review as R, demo_fills


OWNER = 'a'*64
CYCLE = "震荡区间"
SYMBOL = "BTCUSDT"


@pytest.fixture()
def lab(tmp_path,monkeypatch):
    monkeypatch.setattr(C,"BASE_TF_LABEL","M15")
    monkeypatch.setattr(C,"BASE_TF_SEC",900)
    monkeypatch.setattr(C,"CARDS_PER_SIDE",6)
    monkeypatch.setattr(C,"TRAIN_END",2**63-1)
    monkeypatch.setattr(C,"ROOT",tmp_path)
    db = tmp_path/"receipts.sqlite"
    with closing(sqlite3.connect(db)) as con:
        demo_fills._init(con)
    return tmp_path, db


def scenario(lab,n=1,win=1,full=True,change=None,recorded=False):
    root,db = lab
    t = 1704067200 - 86400*n
    eid = f"live_m4_{n:04d}"
    key = eid+"_b120"
    def bars(dt):
        bs = [dict(t=t-dt*i,o=100.,h=100.6,l=99.6,c=100.1,ema20=100.) for i in range(100,0,-1)]
        bs[-19]["h"],bs[-18]["l"]=106.,94.
        return bs
    main, high = bars(900), bars(3600)
    def raw(bs):
        return ";".join(f"100,{b['h']},{b['l']},100.1,100,{n+10}" for b in bs[-20:])
    def frame(bs):
        return pd.DataFrame(bs).rename(columns=dict(h="high",l="low",c="close",o="open"))
    df=frame(main)
    df["atr"]=D._atr(df,14)
    atr=df.atr.iloc[-1]
    d=dict(action="place_limit",side="buy",entry=100.,sl=96.,tp1=105.,tp2=108.)
    cf=dict(action_R=win,hold_R=0.,delta_R=win,bars=2)
    tr=dict(user="【当前持仓/挂单状态】\n空仓，无挂单。\n当前 ATR≈%.2f"%atr,raw_output=json.dumps(d))
    steps=[dict(bar_index=120,t=t-900,bar=[100.,100.6,99.6,100.1],decision=dict(d,cycle=CYCLE),
                extra=dict(trace=tr,applied=True,counterfactual=deepcopy(cf))),
           dict(bar_index=121,t=t,decision=dict(action="filled"),position=dict(side="buy",entry=100.,venue_qty=1.)),
           dict(bar_index=122,t=t+900,decision=dict(action="auto_exit"))]
    ep=dict(episode_id=eid,symbol=SYMBOL,meta=dict(source="binance_live",interval="15m",chart=dict(m15=main,h1=high)),
            real_time_start=t-7200,cycle=CYCLE,steps=steps,result_R=win,outcome="tp" if win>0 else "sl",
            cost_R=0.,net_R=win,gross_R=win,cost_bps=dict(commission=4.,spread=0.,slippage=0.))
    c=dict(card_id=key,fmt=4,source="binance",symbol=SYMBOL,interval="15m",cycle=CYCLE,
           decision=d,counterfactual=cf,result=dict(R=win,outcome=ep["outcome"]),market_context={},
           bars=raw(main),h1_bars=raw(high),meta=dict(episode=eid,bar_index=120,real_time_start=t-7200,
                                                    decision_time=t,end_time=t+1800))
    if recorded:
        c["pa_facts"]=tr["market_facts"]=R.compute_market_facts(df,frame(high[-20:]))
    if change:
        change(c,ep)
    path=root/"knowledge/cards"/(CYCLE+".jsonl")
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("a",encoding="utf8") as f:
        f.write(json.dumps(c)+"\n")
    archive=root/"episodes_live"/(eid+".json")
    archive.parent.mkdir(exist_ok=True)
    archive.write_text(json.dumps(ep))
    tag="set-open-"+hashlib.sha1(eid.encode()).hexdigest()[:10]
    with closing(sqlite3.connect(db)) as con,con:
        con.execute("INSERT INTO jobs(owner,symbol,ref,client,kind,algo) VALUES(?,?,?,?,?,0)",
                    (OWNER,SYMBOL,str(n),tag,"开仓"))
        for i,(kind,side,q,pnl) in enumerate([("开仓","BUY",1,0),("部分止盈","SELL",.4,win),
                                               ("平仓","SELL",.6,win)]):
            if not full and i==2:break
            con.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (OWNER,SYMBOL,str(n*10+i),str(n+i*1000),kind,side,"100",str(q),str(pnl),".02","USDT",(t+50+i*600)*1000))
    return path,archive,key


def audit(lab):
    root,db=lab
    result=R.audit(root,OWNER,db)
    path=root/"knowledge/paired"/P.sha(OWNER)/"approved.json"
    return result,path,P.read_snapshot(path,OWNER)


def query(doc):
    t=int(time.time())+2
    return P.Query(OWNER,SYMBOL,"15m",CYCLE,"open",t,t-900,"live_m4_9988",doc["rows"][0]["card"]["pa_facts"],{})


def test_pair_from_two_pass_review(lab):
    path,archive,key=scenario(lab)
    scenario(lab,2,-1,recorded=True)
    old=[f.read_bytes() for f in (path,archive)]
    result,out,doc=audit(lab)
    assert result["approved"]==2 and result["rebuilt"]==1,result
    assert all(r["review"]["at_ns"]<r["second"]["at_ns"] for r in doc["rows"])
    assert [f.read_bytes() for f in (path,archive)]==old
    before=out.read_bytes()
    audit(lab)
    assert before==out.read_bytes()
    text,report=P.select(lab[0],query(doc))
    assert report["n"]==1 and text.count(" 正例 ")==text.count(" 反例 ")==1
    out.with_name("revoked.json").write_text(json.dumps([key]))
    assert not P.select(lab[0],query(doc))[0]
    assert audit(lab)[0]["reasons"]["revoked_or_expired"]==1


@pytest.mark.parametrize("issue",["other_market","source_mismatch","no_settled_trade","result_mismatch",
    "unproven_action","missing_ai_trace","action_mismatch","credit_mismatch","entry_basis_mismatch",
    "risk_rules","bar_gap","bar_mismatch","unfilled_or_replaced","time_mismatch","neutral_or_weak"])
def test_rejected_card(lab,issue):
    def change(c,e):
        s=e["steps"][0]
        if issue=="other_market":c["source"]="binance_spot"
        if issue=="source_mismatch":c["symbol"]="ETHUSDT"
        if issue=="no_settled_trade":e["result_R"]=None
        if issue=="result_mismatch":e["net_R"]=-3
        if issue=="unproven_action":s["extra"]["applied"]=False
        if issue=="missing_ai_trace":s["extra"]["trace"]={}
        if issue=="action_mismatch":c["decision"]["entry"]=5.
        if issue=="credit_mismatch":c["counterfactual"]["delta_R"]=-3
        if issue=="entry_basis_mismatch":e["steps"][1]["position"]["entry"]=99.
        if issue=="risk_rules":c["decision"]["tp1"]=s["decision"]["tp1"]=101.
        if issue=="bar_gap":e["meta"]["chart"]["h1"][-1]["t"]+=3600
        if issue=="bar_mismatch":c["bars"]=c["bars"].replace("99.6","96")
        if issue=="unfilled_or_replaced":e["steps"][1]["decision"]["action"]="cancel"
        if issue=="time_mismatch":c["meta"]["decision_time"]+=900
    scenario(lab,win=.01 if issue=="neutral_or_weak" else 1,change=change)
    assert audit(lab)[0]["reasons"]=={issue:1}


def test_late_close_and_account_binding(lab):
    scenario(lab,full=False)
    assert audit(lab)[0]["reasons"]=={"await_receipts":1}
    root,db=lab
    with closing(sqlite3.connect(db)) as conn,conn:
        conn.execute("UPDATE fills SET qty='1' WHERE kind='部分止盈'")
    assert audit(lab)[0]["approved"]==1
    assert R.audit(root,'b'*64,db)["approved"]==0
    with pytest.raises(P.Rejected):
        R.audit(root,'live:'+OWNER,db)


def test_duplicate_and_missing_input(lab):
    path,episode,_=scenario(lab)
    path.write_bytes(path.read_bytes()*2)
    assert audit(lab)[0]["reasons"]=={"duplicate":2}
    episode.unlink()
    assert audit(lab)[0]["reasons"]=={"missing_episode":2}


def test_review_integrity(lab):
    scenario(lab)
    result,out,doc=audit(lab)
    assert result["approved"]==1
    doc["rows"][0]["second"]["by"]="unverified"
    out.write_text(json.dumps(doc))
    with pytest.raises(P.Rejected):P.select(lab[0],query(doc))
    with pytest.raises(P.Rejected):audit(lab)


def test_no_promotion_when_second_pass_fails(lab,monkeypatch):
    scenario(lab)
    _,out,doc=audit(lab)
    before=out.read_bytes()
    def fail(*args):
        raise OSError("read failure")
    monkeypatch.setattr(R,"second",fail)
    with pytest.raises(OSError):audit(lab)
    assert before==out.read_bytes()


def test_hook_and_worker_coalescing(lab,monkeypatch):
    from web import live
    monkeypatch.setattr(live,"_AUTO_REVIEW",True)
    monkeypatch.setattr(R,"_jobs",{})
    launched=[]
    class Worker:
        def __init__(self,**kw):self.kw=kw
        def start(self):launched.append(self)
        def is_alive(self):return True
    monkeypatch.setattr(R.threading,"Thread",Worker)
    monkeypatch.setenv("SET_PAIRED_CARDS","0")
    live._schedule_card_review(OWNER)
    assert not launched
    monkeypatch.setenv("SET_PAIRED_CARDS","1")
    live._schedule_card_review(OWNER)
    live._schedule_card_review(OWNER,changed=True)
    assert len(launched)==1 and launched[0].kw["args"][2].is_set()



def test_worker_retries_new_cards_and_delayed_receipts(lab,monkeypatch):
    root,db=lab
    (root/"data").mkdir()
    db=db.rename(root/"data/demo_fills.sqlite3")
    lab=root,db
    scenario(lab)
    monkeypatch.setenv("SET_PAIRED_CARDS","1")
    passes=[]
    class Wake:
        def clear(self):pass
        def wait(self,seconds):
            assert seconds>0
            status=json.loads((root/"data/paired_audit"/(P.sha(OWNER)+".status.json")).read_bytes())
            assert status["ok"]
            passes.append(status["approved"])
            if len(passes)==1:scenario(lab,2,-1,full=False)
            elif len(passes)==2:
                with closing(sqlite3.connect(db)) as conn,conn:
                    t=1704067200-86400*2
                    conn.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (OWNER,SYMBOL,'22','2002',"平仓","SELL","100",".6","-1",".02","USDT",(t+1250)*1000))
            else:monkeypatch.setenv("SET_PAIRED_CARDS","0")
    R._run(root,OWNER,Wake())
    assert passes==[1,1,2]


def test_same_second_reviews_and_tampered_receipts(lab):
    scenario(lab)
    _,path,doc=audit(lab)
    r=doc["rows"][0]
    r["second"].update(at_ns=r["review"]["at_ns"],at=r["review"]["at"])
    assert P.evidence(r,query(doc),lab[0])=="time"
    with closing(sqlite3.connect(lab[1])) as db,db:
        db.execute("UPDATE fills SET side='BUY' WHERE kind='平仓'")
    assert audit(lab)[0]["reasons"]=={"ambiguous_receipts":1}


def test_malformed_source_preserves_last_publication(lab):
    path,_,_=scenario(lab)
    _,out,doc=audit(lab)
    before=out.read_bytes()
    path.write_text("{")
    with pytest.raises(P.Rejected):audit(lab)
    assert before==out.read_bytes()
    marker=lab[0]/"data"/"paired_audit"
    marker.mkdir(parents=True)
    (marker/'ENABLED').touch()
    (marker/(P.sha(OWNER)+".status.json")).write_text('{"ok":false}')
    with pytest.raises(P.Rejected):P.select(lab[0],query(doc))
