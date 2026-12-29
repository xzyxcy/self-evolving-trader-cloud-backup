"""Separate 12/25 decision engine. Only closed bars, public context and model I/O.

No execution client, order routing, telemetry, shared episode writes or card training.
One serial worker owns the frozen package's timeframe and history provider.
"""
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
import gzip
import hashlib
import json
import logging
import queue
import sqlite3
import threading
import time
from . import shadow_history as history
from .live_checkpoint import write, FIELDS, _AI_MEMORY_FIELDS

ROOT=Path(__file__).resolve().parents[1]/"data"/"shadow1225"
Q=queue.Queue(maxsize=24)
LOCK=threading.Lock()
WORKER=None
TASKS={}
VIEWS={}
LOG=logging.getLogger(__name__)
RATE=0.0004

def _key(symbol, interval, owner):
    return hashlib.sha256((symbol+"|"+interval+"|"+owner).encode()).hexdigest()[:32]

def _blank():
    return dict(trades=0,wins=0,net=0.0,gross=0.0)

def _add(stats, entry, exit, side):
    # Same 100 USDT notional and fee schedule for both sides, no funding.
    gross=100*(exit/entry-1)*(1 if side=="buy" else -1)
    net=gross-100*RATE*(1+exit/entry)
    stats['net']+=net
    stats['gross']+=gross
    stats['trades']+=1
    stats['wins']+=int(net>0)
    return net

def primary(rows):
    """Group by flat-to-flat runs, ignoring carry-in exits and incomplete quantities."""
    result=_blank()
    current=None
    for oid,kind,side,price,qty in rows:
        price,qty=Decimal(price),Decimal(qty)
        if kind=="开仓":
            if not current or current[0]!=oid:
                current=[oid,side,Decimal(0),Decimal(0),Decimal(0),Decimal(0)]
            if current[1]!=side or current[4]:
                current=None
                continue
            current[2]+=qty
            current[3]+=qty*price
        elif current:
            if side==current[1] or qty+current[4]>current[2]:
                current=None
                continue
            current[4]+=qty
            current[5]+=qty*price
            if current[4]==current[2]:
                _add(result,float(current[3]/current[2]),float(current[5]/current[4]),
                     "buy" if current[1]=="BUY" else "sell")
                current=None
    return result

def _state(d):
    from author1225.engine import Order, Position, EpisodeState
    return EpisodeState(Order(**d["pending"]) if d["pending"] else None,
                        Position(**d["position"]) if d["position"] else None,d["risk"])

def snapshot(r):
    # No prompts, secrets or transport handles in the durable checkpoints.
    ep=asdict(r.ep) if r.ep else None
    index={id(s):i for i,s in enumerate(r.ep.steps)} if ep else {}
    if ep:
        for s in ep["steps"]:
            (s.get("extra") or {}).pop("trace",None)
    return dict(fields={k:getattr(r,k) for k in FIELDS},plan=asdict(r.plan),state=asdict(r.state),
        ep=ep,zones=sorted(r.reviewed_zones),
        reviews=[[n,index[id(s)],asdict(b),asdict(a)] for n,s,b,a in r._reviews],
        ai={k:getattr(r.decider,k) for k in ("around_time","last_cycle","usage",*_AI_MEMORY_FIELDS)
            if hasattr(r.decider,k)})

def restore(r,z):
    from author1225.engine import Episode, ZonePlan
    for k in FIELDS:
        setattr(r,k,z["fields"][k])
    r.plan=ZonePlan(**z["plan"])
    r.state=_state(z["state"])
    r.ep=Episode(**z["ep"]) if z["ep"] else None
    r.reviewed_zones=set(z["zones"])
    r._reviews=[(n,r.ep.steps[i],_state(b),_state(a)) for n,i,b,a in z["reviews"]]
    for k in ("around_time","last_cycle","usage",*_AI_MEMORY_FIELDS):
        if k in z["ai"]:
            setattr(r.decider,k,z["ai"][k])

def _make(symbol,interval,around,context,flow,eid):
    from author1225 import ai_decider, cards, engine
    provider=cards.make_provider()
    def scoped(cycle, around_time=None, market_context=None, *, mode=None, pa_facts=None):
        ctx=dict(market_context or {},source="binance",symbol=symbol,interval=interval)
        return provider(cycle,around_time,ctx,mode=mode,pa_facts=pa_facts)
    ai=ai_decider.AIDecider(card_provider=scoped,around_time=around)
    ai.market_provider=lambda frame:context
    ai.flow_enabled=lambda:flow
    ai.stream_sink=lambda *args:None
    return engine.EpisodeRunner(ai,eid,use_ticks=False)

def process(job):
    from author1225 import config as C, data as D
    symbol,interval,frame,higher,context,flow,key,start=job
    C.set_timeframe(interval)
    def high(close,n=None):
        eligible=higher[higher.time+C.HIGH_TF_SEC<=close]
        return (eligible.tail(n) if n else eligible).reset_index(drop=True)
    D.H1_PROVIDER=high
    path=ROOT/(key+".json.gz")
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    stamp=int(frame.time.iloc[-1])
    z=json.loads(gzip.decompress(path.read_bytes())) if path.exists() else None
    z=history.prepare(ROOT,key,z,path,write)
    if z and stamp<=z["cursor"]:
        return z["public"]
    # No backdated AI calls after outages. Keep the old series archived and mark the gap.
    gap=bool(z and stamp-z["cursor"]!=C.BASE_TF_SEC)
    if gap:
        write(ROOT/(key+"-"+str(z["cursor"])+".json.gz"),z)
    if gap or not z:
        z=dict(cursor=0,runner=None,length=C.WARMUP_BARS-1,
               public=dict(since=start,bars=0,calls=0,stats=_blank(),recent=[],gap=gap))
    view=z["public"]
    count=z["length"]+1
    if len(frame)<count:
        raise ValueError("shadow frame too short")
    frame=frame.tail(count).reset_index(drop=True)
    r=_make(symbol,interval,stamp,context,flow,"shadow_"+str(stamp))
    if z["runner"]:
        restore(r,z["runner"])
    before=r.decider.usage.get("calls",0)
    records=[]
    def advance(runner, bars, begin, interrupted=False):
        try:
            history.record(runner,bars,higher,symbol,interval,C.BASE_TF_SEC,C.HIGH_TF_SEC,
                           begin=begin,gap=interrupted,records=records)
        except Exception:
            history.commit(ROOT,key,[e for e in records if e["kind"]=="error"],None)
            raise
    advance(r,frame,not z["runner"],gap)
    view["calls"]+=r.decider.usage.get("calls",0)-before
    view["bars"]+=1
    pos=r.state.position
    pending=r.state.pending
    view.update(close=stamp+C.BASE_TF_SEC,phase=r.phase,skip=r.skip_left,
                position=None if not pos or r.done else dict(side=pos.side,entry=pos.entry,sl=pos.sl,tp1=pos.tp1,tp2=pos.tp2),
                pending=None if not pending or r.done else dict(side=pending.side,entry=pending.entry))
    last=r.ep.steps[-1] if r.ep and r.ep.steps else {}
    last_dec=last.get("decision") or {}
    action=last_dec.get("action") if last.get("t")==stamp else None
    view["action"]=action or r.phase
    view["cycle"]=last_dec.get("cycle") or r.plan.cycle
    view["reason"]=str((last_dec.get("reason") if action else None) or r.plan.reason or "")[:260]
    if r.done and pos and r.ep.gross_R is not None:
        # The author's gross R includes the actually simulated TP1 fraction.
        price=pos.entry+r.ep.gross_R*r.state.risk*(1 if pos.side=="buy" else -1)
        net=_add(view["stats"],pos.entry,price,pos.side)
        view["recent"]=(view["recent"]+[dict(t=view["close"],side=pos.side,entry=pos.entry,
                          exit=price,outcome=r.ep.outcome,net=net)])[-20:]
        records[-1]["trade"]=dict(view["recent"][-1])
        records[-1]["trade"]["fee_per_side"]=RATE
    if r.done:
        count=C.WARMUP_BARS
        r=_make(symbol,interval,stamp,context,flow,"shadow_"+str(stamp))
        advance(r,frame.tail(count).reset_index(drop=True),True)
        view["calls"]+=r.decider.usage.get("calls",0)
    z.update(runner=snapshot(r),cursor=stamp,length=count)
    history.commit(ROOT,key,records,z)
    write(path,z)
    return view

def _worker():
    while True:
        job=Q.get()
        key=job[-2]
        try:
            view=process(job)
            with LOCK:
                VIEWS[key]=view
        except Exception as err:
            LOG.warning("Author shadow %s %s failed (%s)",job[0],job[1],type(err).__name__)
            with LOCK:
                VIEWS[key]=dict(VIEWS.get(key,{}),error="影子策略计算失败，稍后重试")
                TASKS[key]=(0,time.monotonic()+90)
        finally:
            from author1225 import data as D
            D.H1_PROVIDER=None
            Q.task_done()
            del job

def due(symbol,interval,owner,stamp):
    with LOCK:
        prev,retry=TASKS.get(_key(symbol,interval,owner),(0,0))
        return stamp>prev and time.monotonic()>=retry


def offer(symbol,interval,frame,higher,context,flow,owner):
    global WORKER
    key=_key(symbol,interval,owner)
    stamp=int(frame.time.iloc[-1])
    with LOCK:
        prev,retry=TASKS.get(key,(0,0))
        if prev>=stamp or retry>time.monotonic():
            return
        if WORKER is None or not WORKER.is_alive():
            WORKER=threading.Thread(target=_worker,daemon=True,name="author-shadow")
            WORKER.start()
        Q.put_nowait((symbol,interval,frame.tail(400).copy(),higher.copy(),context,flow,key,int(time.time())))
        TASKS[key]=(stamp,0)

def report(symbol,interval,owner,db):
    key=_key(symbol,interval,owner)
    with LOCK:
        view=dict(VIEWS.get(key,{}))
    if view.get("since") and db.is_file():
        try:
            from contextlib import closing
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=1)) as c:
                rows=c.execute("""SELECT order_id,kind,side,price,qty FROM fills
                    WHERE owner=? AND symbol=? AND ts>=? AND ts<?
                    ORDER BY ts,length(trade_id),trade_id""",
                    (owner,symbol,view["since"]*1000,view["close"]*1000))
                view["main"]=primary(rows)
        except (sqlite3.Error,ValueError,ArithmeticError):
            view["main_error"]=True
    return view
