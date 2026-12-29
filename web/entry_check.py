"""Admission for new Binance exposure. Exit and recovery do not depend on quotes here."""
import math
import statistics
import json
import time
from pathlib import Path
from dataclasses import asdict
from sim import config as C
from sim.entry_policy import reject
from sim.engine import ExecutionCosts

def closed(frame, seconds, now):
    """Require 20 consecutive valid bars ending exactly at the last close."""
    data=frame.tail(20)
    if len(data)!=20 or seconds<=0:
        raise ValueError("history")
    end=int(now)//seconds*seconds
    for i,row in enumerate(data.itertuples()):
        if float(row.time)!=end-(20-i)*seconds:
            raise ValueError("stale")
        if not all(math.isfinite(x) and x>0 for x in
                   (row.open,row.high,row.low,row.close,row.ema20,row.atr)):
            raise ValueError("price")
        if not row.low<=min(row.open,row.close)<=max(row.open,row.close)<=row.high:
            raise ValueError("bar")
    return data

def slip_bps(symbol, folder):
    # Only adverse slippage from prior, confirmed market entries. Limit entries
    # have price protection. Never infer a fill from the trigger candle.
    samples=[]
    for path in sorted(folder.glob('live_*.json'),key=lambda f:f.stat().st_mtime,reverse=True)[:60]:
        try:
            e=json.loads(path.read_bytes())
            if e.get('symbol')!=symbol:
                continue
            for step in e['steps']:
                pos=step.get('position') or {}
                if (step.get('decision') or {}).get('action')!='filled' or pos.get('entry_kind')!='stop':
                    continue
                plan=step['extra']['planned_entry']
                price=step['extra']['filled_at']
                if plan>0 and price>0 and pos.get('venue_qty'):
                    samples.append(max(0.,(price/plan-1)*(1 if pos['side']=='buy' else -1)*10000))
        except (ValueError,KeyError,OSError,TypeError):
            continue
    return (statistics.median(samples) if len(samples)>=5 else 0.),len(samples)

def estimate(ex,side,kind,seconds,folder,now):
    sym=ex.symbol
    def read(path,signed=False):
        row=ex._request("GET","/fapi/v1/"+path,{"symbol":sym},signed=signed)
        if row.get("symbol")!=sym:
            raise ValueError("symbol")
        if not signed and not -5<=now-float(row["time"])/1000<=90:
            raise ValueError("stale quote")
        return row
    cached=getattr(ex,'_entry_fee_cache',None)
    if not cached or cached[:2]!=(sym,ex.config.mode) or not 0<=now-cached[2]<900:
        rate=read("commissionRate",True)
        fee=float(rate["takerCommissionRate"])*10000
        maker=float(rate["makerCommissionRate"])*10000
        if not (0<=fee<=100 and -100<=maker<=100):
            raise ValueError("rate")
        cached=ex._entry_fee_cache=(sym,ex.config.mode,now,fee,maker)
    fee,maker=cached[3:]
    book=read("ticker/bookTicker")
    bid,ask=float(book["bidPrice"]),float(book["askPrice"])
    if not 0<bid<=ask or not math.isfinite(ask):
        raise ValueError("book")
    premium=read("premiumIndex")
    rate=float(premium['lastFundingRate'])
    until=float(premium['nextFundingTime'])/1000-now
    if not 0<until<=86400 or not math.isfinite(rate):
        raise ValueError("funding")
    # The latest published rate is a proxy for one upcoming payment, not a guarantee.
    funding=max(0.,rate*(1 if side=='buy' else -1))*10000 if until<=seconds*C.MAX_BARS else 0.
    spread=20000*(ask-bid)/(ask+bid)
    slip,count=slip_bps(sym,folder) if kind=='stop' else (0.,0)
    # A protected limit cannot slip beyond its limit. Use taker fees on both
    # legs since a marketable limit need not be a maker.
    total=2*fee+spread+slip+funding
    return dict(taker=fee,maker=maker,spread=spread,slippage=slip,samples=count,
                funding=funding,total=total,bid=bid,ask=ask)

def screen(e,side,kind,entry,stop,tp1,tp2,cycle,atr,*,sending=False,stamp=None):
    from .live import LIVE_EP_DIR
    a=e.execution_adapter
    if not a.enabled or a.config.mode not in ('demo','live'):
        return ""
    try:
        if (getattr(e,"error","") or e.source!='binance' or e._feed.backend!='binance_fapi'
                or a.executor.symbol!=e.symbol or cycle not in C.CYCLES):
            return "合约行情或决策周期不可用"
        now=time.time()
        m=closed(e.m15,e.tf_sec,now)
        h=closed(e.h1,C.TF_SECONDS[e.high_interval],now)
        if stamp is not None and int(stamp)!=int(m.time.iloc[-1]):
            return "信号已不是最新收盘线"
        if not math.isfinite(atr) or atr<=0:
            return "信号 ATR 无效"
        if C.GUARD_REQUIRE_HTF_EMA and (float(h.close.iloc[-1])-float(h.ema20.iloc[-1]))*(1 if side=='buy' else -1)<0:
            return "大周期方向已改变"
        error=a.config.stop_distance_error(entry,stop)
        if error:return error
    except Exception:
        return "主图或大周期行情缺失、过期或异常"
    try:
        b=estimate(a.executor,side,kind,e.tf_sec,LIVE_EP_DIR,now)
        if int(time.time())//e.tf_sec!=int(now)//e.tf_sec:
            return "费用复核跨越收盘，需重新分析"
    except Exception:
        return "费率、盘口或资金费缺失或过期"
    if e.ai and isinstance(e.ai.last_trace,dict):
        e.ai.last_trace['entry_cost_bps']=dict(b)
    low,high=float(m.low.min()),float(m.high.max())
    def check(p):
        return reject(side,p,stop,tp1,tp2,max(atr,float(m.atr.iloc[-1])),cycle,low,high,b['total'],
                      minimum=max(3.,C.MIN_TP1_ATR),cap=C.GUARD_MAX_EST_COST_R)
    error=check(entry)
    if not error and sending and (kind=='stop' or a.config.mode=='live'):
        # Market execution may already be worse than planned at the trigger.
        px=b['ask'] if side=='buy' else b['bid']
        error=check(px) or a.config.stop_distance_error(px,stop)
    if not error:
        e._entry_cost=b
    return error

def apply_cost(e):
    b=getattr(e,'_entry_cost',None)
    if b and e.runner:
        # Spread/slippage are already included in the realized execution prices.
        e.runner.costs=ExecutionCosts(commission=b['taker'])
        if e.runner.ep:
            e.runner.ep.cost_bps=asdict(e.runner.costs)


def settled_cost(e,r):
    # Never alter account records. Only trust complete, matched USDT receipts.
    import sqlite3
    from contextlib import closing
    from decimal import Decimal
    from . import demo_fills,asset_summary
    a=getattr(e,'execution_adapter',None)
    if not a or not a.enabled or r.ep.gross_R is None or not r.state.position:
        return
    p=r.state.position
    if not p.venue_qty or not p.initial_risk or not r.ep.steps:
        return
    meta=r.ep.steps[-1].setdefault('extra',{})
    meta['settlement_basis']='estimated_commission_only'
    r.ep.cost_bps=asdict(r.costs)
    try:
        cfg=a.config
        owner=demo_fills.owner_for(cfg.mode,cfg.api_key)
        tag='set-open-'+a._tag(r.episode_id)
        tag=next((s['extra']['venue_client_id'] for s in r.ep.steps
                  if (s.get('extra') or {}).get('venue_client_id','').startswith(tag+'-')),tag)
        with closing(sqlite3.connect(demo_fills.DB.as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
            rows=db.execute("""SELECT ts,kind,side,qty,price,pnl,fee,asset FROM fills
                WHERE owner=? AND symbol=? AND ts>=(SELECT min(f.ts) FROM fills f JOIN jobs j
                    ON f.owner=j.owner AND f.symbol=j.symbol AND f.order_id=j.ref
                    WHERE f.owner=? AND f.symbol=? AND j.client=? AND j.algo=0 AND f.kind='开仓')
                ORDER BY ts,length(trade_id),trade_id""",(owner,e.symbol,owner,e.symbol,tag)).fetchall()
        qty=Decimal(str(p.venue_qty))
        if not rows or any(x[-1]!='USDT' or (x[2]==p.side.upper())!=(x[1]=='开仓') for x in rows):
            return
        if any(sum(Decimal(x[3]) for x in rows if (x[1]=='开仓')==opened)!=qty for opened in (True,False)):
            return
        entry=sum(Decimal(x[3])*Decimal(x[4]) for x in rows if x[1]=='开仓')/qty
        if not math.isclose(float(entry),p.entry,rel_tol=1e-7):
            return
        fees=sum(Decimal(x[6]) for x in rows)
        profit=sum(Decimal(x[5]) for x in rows)
        wallet=cfg.mode+':'+demo_fills.account(cfg.api_key)
        start,end=rows[0][0],rows[-1][0]
        with closing(sqlite3.connect(asset_summary.DB.as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
            span=db.execute('SELECT start,end FROM coverage WHERE owner=?',(wallet,)).fetchone()
            complete=bool(span and span[0]<=start and span[1]>=end)
            funding=sum((Decimal(x[0]) for x in db.execute("""SELECT amount FROM income WHERE
                   owner=? AND symbol=? AND asset='USDT' AND kind='FUNDING_FEE' AND ts BETWEEN ? AND ?""",
                   (wallet,e.symbol,start,end))),Decimal(0))
        unit=float(qty)*p.initial_risk
        net=float(profit-fees+funding)/unit
        if not math.isfinite(net):
            return
        r.ep.gross_R=float(profit)/unit
        r.ep.cost_R=float(fees-funding)/unit
        r.ep.result_R=r.ep.net_R=net
        meta.update(settlement_basis='receipts' if complete else 'receipts_funding_pending',
                    commission=float(fees),funding=float(funding))
        if r._reviews:
            cf=r._reviews[-1][1].get("extra",{}).get("counterfactual")
            if cf:
                cf.update(action_R=net,delta_R=net-cf['hold_R'])
                if 'delayed_R' in cf:cf['timing_delta_R']=net-cf['delayed_R']
    except Exception:
        # Lagged/absent receipts cannot block exits, checkpointing or reconciliation.
        return
