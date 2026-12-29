"""Ordinary exchange-resident LIMIT entries, exclusively on USD-M Demo.

The AI worker owns strategy state. A separate per-market monitor owns the
durable order handoff, so it can protect fills while any model call blocks.
Never infer a fill from a candle and never replay a possibly accepted POST.
"""
import dataclasses
import json
import logging
import math
import secrets
import threading
import time
from decimal import Decimal as D, ROUND_DOWN, ROUND_UP

from sim.engine import BarDecision, Order, Position, _snap
from . import demo_fills, demo_liquidity, demo_reverse, entry_check, fill_basis, live_checkpoint
from .binance_executor import BinanceAPIError, RiskBlocked, _ACCOUNT_LOCK
from .execution_price import price as confirmed_price

LOG = logging.getLogger(__name__)
DEMO = "https://demo-fapi.binance.com"
END = {"CANCELED","EXPIRED","EXPIRED_IN_MATCH","REJECTED","FILLED"}
REJECT = {-1013,-1100,-1102,-1106,-1111,-1114,-1115,-1116,-1130,-2019,-2021,
          -4003,-4014,-4164,-5021}


def init(e):
    e._rest_lock = threading.RLock()
    e._rest_wake = threading.Event()
    e._rest_view = {}
    e._rest_signal = {}
    e._rest_due = 0.


def monitoring(e):
    return any(t.name=="demo-limit-"+e.instance_id and t.is_alive()
               for t in getattr(e,"_threads",()))


def path(e):
    p = getattr(e, "_checkpoint_path", None)
    return p.with_suffix(".resting") if p else None


def busy(e):
    p = path(e)
    return bool(p and p.exists())


def manages(e, order):
    a = getattr(e, "execution_adapter", None)
    return bool(order and order.kind == "limit" and hasattr(e, "_rest_lock") and
                a and a.enabled and getattr(a.config,"mode",None) == "demo" and e.source == "binance")


def require(ok, message):
    if not ok:
        raise RiskBlocked(message)


def account(e, j=None):
    a = e.execution_adapter
    x = a.executor
    require(demo_reverse.bound(e) and x and x.config.mode=="demo" and
            x.config.base_url.rstrip("/")==DEMO and a.config.symbol==x.symbol==e.symbol and
            a.config.api_key==x.config.api_key and a.config.api_key,
            "Demo 环境、账户或品种不匹配")
    owner = demo_fills.owner_for("demo",x.config.api_key)
    if j is not None:
        require(j["symbol"]==e.symbol and j["owner"]==owner and j["interval"]==e.interval
                and j["client"].startswith("set-open-"+a._tag(j["ep"])+"-")
                and j["stage"]=="entry_sent" and j["side"] in ("buy","sell"),
                "Demo 预挂单归属不符，禁止操作")
    return a,x,owner


def save(e,j,**changes):
    j.update(changes)
    live_checkpoint.write(path(e),j)


def view(e,j,label,note):
    e._rest_signal=dict(j["signal"],sl=j["sl"])
    e._rest_view = dict(venue_state=label,execution_note=note,venue_quantity=j["qty"],
                        venue_executed=j.get("filled","0"),venue_expires=j["expires"],
                        venue_price=j["entry"],venue_order_id=j.get("oid",""),venue_side=j["side"])


def request(e, emergency=False):
    # Durable even if the user resumes before the next poll.
    with e._rest_lock:
        if not busy(e):
            return False
        j=json.loads(path(e).read_bytes())
        save(e,j,cancel=True,emergency=emergency or j.get("emergency",False))
        e._rest_due=0
        e._rest_wake.set()
        return True


def verified(row,j):
    qty=D(j["qty"])
    n=D(str(row["executedQty"]))
    status=row["status"]
    require(row["symbol"]==j["symbol"] and row["clientOrderId"]==j["client"]
            and row["side"]==j["side"].upper() and row["type"]=="LIMIT"
            and row.get("positionSide","BOTH")=="BOTH" and row.get("reduceOnly",False) in (False,"false")
            and D(row["origQty"])==qty and D(row["price"])==D(j["px"])
            and int(row["orderId"])>0 and str(row["orderId"])==j.get("oid",str(row["orderId"]))
            and n.is_finite() and D(j.get("filled","0"))<=n<=qty
            and status in END|{"NEW","PARTIALLY_FILLED"}
            and (status!="FILLED" or n==qty) and (status!="NEW" or n==0)
            and (status!="PARTIALLY_FILLED" or 0<n<qty),
            "委托身份、方向或累计成交量不符，冻结本品种核对")
    return n


def cancel(x,j):
    # Target one verified project order, never a symbol-wide cancellation.
    x._request("DELETE","/fapi/v1/order",dict(symbol=j["symbol"],orderId=j["oid"]),signed=True)


def admit(e,o):
    a,x,owner=account(e)
    require(not getattr(e,"started",False) or monitoring(e),"限价单保护线程尚未就绪")
    require(path(e) and path(e).parent.is_dir() and not busy(e) and not demo_reverse.busy(e)
            and a.trade_allowed and not a.quantity and e._feed.backend=="binance_fapi",
            "执行环境、持仓或委托状态不允许预挂")
    expiry=demo_liquidity.expires(o,e.interval)
    require(o.side in ("buy","sell") and expiry>time.time()+605 and o.signal_atr>0
            and int(o.placed_time)==int(e.m15.time.iloc[-1]),"信号过旧或距原到期时间不足，放弃预挂")
    require(x.open_orders()==[] and x._request("GET","/fapi/v1/openAlgoOrders",
            {"symbol":e.symbol},signed=True)==[], "已有其他委托，保留原单")
    checks=x.preflight()
    tick=D(x._filters()["PRICE_FILTER"]["tickSize"])
    buy=o.side=="buy"
    def quant(value,up):
        return (D(str(value))/tick).to_integral_value(rounding=ROUND_UP if up else ROUND_DOWN)*tick
    px=quant(o.entry,not buy)
    entry,stop=float(px),float(quant(o.sl,buy))
    sign=1 if buy else -1
    require(all(math.isfinite(p) and p>0 for p in (entry,stop,o.tp1,o.tp2,o.signal_atr))
            and sign*(entry-stop)>0 and sign*(o.tp1-entry)>=3*o.signal_atr,
            "按交易精度调整后止损或目标无效")
    why=e._review_entry(o.side,"limit",entry,stop,o.tp1,o.tp2,o.signal_cycle,
                        o.signal_atr,stamp=o.placed_time,sending=True)
    require(not why,why)
    qty=x.quantity_for_risk(entry,stop,checks["equity"],atr=o.signal_atr)
    require(D(qty).is_finite() and D(qty)>0,"委托量无效")
    a.check_entry_gap(o.side,o.signal_atr)
    x.set_leverage()
    entry_check.apply_cost(e)
    e._save_active()
    ep=e.runner.episode_id
    cid="set-open-"+a._tag(ep)+"-"+secrets.token_hex(6)
    j=dict(stage="entry_sent",symbol=e.symbol,interval=e.interval,owner=owner,ep=ep,client=cid,
           side=o.side,qty=qty,signal=dataclasses.asdict(o),px=format(px,"f"),entry=entry,sl=stop,
           expires=int(expiry),sent_at=time.time(),filled="0")
    # Perform the final comparison after leverage and checkpoint I/O.
    checked=a.check_entry_gap(o.side,o.signal_atr)
    require(checked is not None and 0<=time.time()-checked<=1 and not e.paused and not e.error
            and not e.switch_req and not e._stop_event.is_set() and not e.queue
            and e.runner.state.pending is o and not e.runner.done and not e.runner.state.position
            and int(time.time())//e.tf_sec*e.tf_sec==int(o.placed_time)+e.tf_sec
            and expiry>time.time()+605,"报价过期、信号失效或已暂停")
    with e.lock:
        require(not e.switch_req and not e.paused and not e._stop_event.is_set(),"暂停或切换中")
        save(e,j)
    view(e,j,"待确认","已提交预挂请求，等币安回执")
    e._rest_wake.set()
    try:
        reply=x.place_order(side=o.side.upper(),type="LIMIT",timeInForce="GTD",
            goodTillDate=int(expiry)*1000,quantity=qty,price=j["px"],newClientOrderId=cid,
            newOrderRespType="ACK")
    except BinanceAPIError as exc:
        if str(exc.code) in {str(k) for k in REJECT}:
            save(e,j,zero="Demo 拒绝限价委托 "+str(exc.code))
            return j
        raise
    if (isinstance(reply,dict) and reply.get("clientOrderId")==cid and
            reply.get("symbol")==e.symbol and reply.get("orderId")):
        save(e,j,oid=str(reply["orderId"]))
    return j


def finish_flat(e,j,x):
    require(x.position_amount()==0,"等待确认平仓")
    from .key_rotation import stops
    tag=e.execution_adapter._tag(j["ep"])
    for oid in stops(x,tag):
        x._request("DELETE","/fapi/v1/algoOrder",{"algoId":oid},signed=True)
    require(not stops(x,tag) and x.position_amount()==0,"保护单清理待核对")
    save(e,j,flat=True)
    view(e,j,"已平仓","已核实该笔成交后的仓位已平")


def emergency(e,j,a,x):
    # Only after the opening order is terminal and the exact project exposure
    # has been verified. A lost response never authorizes a second close POST.
    if not j.get("close_id"):
        require(a._demo_position(j["side"],j["filled"]) is not None,"保护退出前仓位已变化")
        save(e,j,close_id="set-close-g-"+j["client"][9:])
        x.place_order(side="SELL" if j["side"]=="buy" else "BUY",type="MARKET",
                      reduceOnly="true",quantity=j["filled"],newClientOrderId=j["close_id"])
    c=x.query_order(j["close_id"])
    require(c["symbol"]==j["symbol"] and c["clientOrderId"]==j["close_id"]
            and c["side"]==("SELL" if j["side"]=="buy" else "BUY")
            and c["status"]=="FILLED" and D(c["executedQty"])==D(j["filled"]),
            "等待紧急减仓回执")
    finish_flat(e,j,x)


def protect(e,j,a,x,row,terminal):
    qty=j["filled"]
    p=a._demo_position(j["side"],qty)
    if not p:
        if terminal and (j.get("protected") or j.get("close_id")) and not x.position_amount():
            finish_flat(e,j,x)
            return
        raise RiskBlocked("等待实际持仓与累计成交数量一致")
    tag=a._tag(j["ep"])
    a._side=j["side"]
    a._episode_tag=tag
    a.quantity=qty
    side=1 if j["side"]=="buy" else -1
    basis=float(p["entryPrice"])
    mark=float(p["markPrice"])
    require(all(math.isfinite(v) and v>0 for v in (basis,mark)), "等待有效均价和标记价")
    crossed=side*(mark-j["sl"])<=0 or side*(basis-j["sl"])<=0
    if terminal and (j.get("emergency") or j.get("close_id") or crossed):
        emergency(e,j,a,x)
        return
    try:
        a._demo_stop(j["sl"],tag,qty)
    except Exception:
        # Query open protectors before deciding a lost stop reply was a failure.
        try:
            a._demo_stop(j["sl"],tag,qty,restore=True)
        except Exception:
            save(e,j,failures=j.get("failures",0)+1)
            if terminal and j["failures"]>=2:
                emergency(e,j,a,x)
                return
            raise
    if not j.get("protected"):
        save(e,j,protected=True)
    if not terminal:
        view(e,j,"部分成交","已挂保护止损，仍在确认余单撤销")
        return
    price=confirmed_price(x,row,j["side"].upper())
    require(math.isclose(price,basis,rel_tol=1e-7,abs_tol=1e-7) and
            side*(price-j["entry"])<=1e-7 and side*(price-j["sl"])>0,
            "成交均价不一致，已保护，等待核对")
    save(e,j,price=price,fill_time=int(row["updateTime"])//1000,ready=True)
    view(e,j,"已成交","实际成交已核实，保护止损已确认")


def poll(e,j):
    a,x,_=account(e,j)
    e._rest_signal=dict(j["signal"],sl=j["sl"])
    if j.get("flat") or j.get("zero"):
        return
    if j.get("close_id"):
        emergency(e,j,a,x)
        return
    row=x.query_order(j["client"])
    n=verified(row,j)
    if not j.get("oid") or not j.get("registered"):
        demo_fills.submitted(a.config,dict(symbol=e.symbol,newClientOrderId=j["client"]),row)
        save(e,j,oid=str(row["orderId"]),registered=True)
    if n!=D(j["filled"]):
        save(e,j,filled=format(n,"f"))
    bad_expiry=(row.get("timeInForce")!="GTD" or
                int(row.get("goodTillDate") or 0)//1000!=j["expires"])
    if row["status"] not in END and (n or bad_expiry or e.paused or
            time.time()>=j["expires"] or j.get("cancel") or e.switch_req):
        save(e,j,cancel=True)
        view(e,j,"撤单确认中","已请求撤销剩余数量，等待最终成交核对")
        try:
            cancel(x,j)
        except BinanceAPIError:
            pass  # Cancel may have raced the final fill. Always re-read the same ID.
        try:
            row=x.query_order(j["client"])
            n=verified(row,j)
            if n!=D(j["filled"]):
                save(e,j,filled=format(n,"f"))
        except Exception:
            if D(j["filled"]):
                protect(e,j,a,x,row,False)
            raise
    terminal=row["status"] in END
    if n:
        protect(e,j,a,x,row,terminal)
    elif terminal:
        save(e,j,zero="Demo 限价单已撤销或到期，未成交")
    elif not j.get("cancel"):
        view(e,j,"已挂单","币安 Demo 已接收限价单，按原有效期等待成交")
        if not j.get("ack"):
            save(e,j,ack=True)
            a._record("Demo 限价单已挂到交易所")


def trouble(e,err):
    msg=str(err)[:140] if isinstance(err,RiskBlocked) else type(err).__name__
    if getattr(e,"_rest_fault","")!=msg:
        LOG.warning("%s Demo 限价委托复核中：%s",e.symbol,msg)
    e._rest_fault=msg
    e._rest_view=dict(e._rest_view,venue_state="核对中",execution_note="暂缓下一单，仅核对原委托："+msg)
    e.execution_adapter._record("Demo 限价委托复核中",msg)


def watch(e):
    """Independent of model inference, market data and the global AI lock."""
    while not e._stop_event.is_set():
        e._rest_wake.clear()
        try:
            with e._rest_lock:
                if busy(e) and time.monotonic()>=e._rest_due:
                    j=json.loads(path(e).read_bytes())
                    if not (j.get("zero") or j.get("flat")):
                        poll(e,j)
                        healthy(e)
                    e._rest_due=time.monotonic()+(3 if j.get("ready") else 1)
                    if j.get("ready") or j.get("zero") or j.get("flat"):
                        e._worker_wakeup.set()
        except Exception as exc:
            trouble(e,exc)
            e._rest_due=time.monotonic()+2
        e._rest_wake.wait(.4 if busy(e) else 2)


def healthy(e):
    if getattr(e,"_rest_fault",""):
        e._rest_fault=""
        e.execution_adapter._record("Demo 委托已核实")



def clear(e):
    path(e).unlink()
    e._rest_signal={}
    e._rest_view={}
    e._rest_due=0
    healthy(e)


def drop(e,reason):
    r=e.runner
    r.state.pending=None
    e._order_window=None
    if r.ep and not r.done:
        r.ep.steps.append(_snap(len(e.m15)-1,e.m15.iloc[-1],r.state,
            BarDecision("cancel",reason=reason),{"applied":True,"no_fill":True,
            "settled_at":int(time.time())}))
    e.execution_adapter._record(reason)
    e._save_active()


def adopt(e,j):
    r=e.runner
    a=e.execution_adapter
    if r.state.position:
        require(any((s.get("extra") or {}).get("venue_client_id")==j["client"]
                    for s in r.ep.steps), "已有其他持仓，禁止覆盖")
        e._save_active()
        clear(e)
        return
    o=Order(**j["signal"])
    p=Position(j["side"],j["entry"],j["sl"],o.tp1,o.tp2,entry_kind="limit",
               signal_atr=o.signal_atr,signal_cycle=o.signal_cycle)
    fill_basis.update_entry(p,j["price"],float(j["filled"]))
    t=j["fill_time"]
    fm=e.forming or {}
    stamp=int(fm.get("time",t//e.tf_sec*e.tf_sec))
    bar=dict(time=t//e.tf_sec*e.tf_sec,open=p.entry,high=p.entry,low=p.entry,close=p.entry)
    with e.lock:
        # An older empty-state decision can finish while the venue fills.
        # Its cancel/replace must never overwrite a confirmed trade.
        if r.done:
            r.done=False
            r.ep.outcome=""
        r.state.pending=None
        r.state.position=p
        r.state.risk=p.initial_risk
        r.active=r.engaged=True
        e._order_window=e._venue_quote=None
        e._intrabar_fill=dict(time=stamp,baseline=dict(fm),bar=None,filled_here=bar["time"]==stamp)
        while e.queue and int(e.m15.time.iloc[e.queue[0]])<bar["time"]:
            e.queue.popleft()
        partial=D(j["filled"])<D(j["qty"])
        note="Demo 部分成交，余单已撤；保护止损已确认" if partial else "Demo 限价单已成交，保护止损已确认"
        r.ep.steps.append(_snap(len(e.m15)-1,bar,r.state,BarDecision("filled",reason=note),
            dict(filled_at=p.entry,planned_entry=p.plan_entry,settled_at=t,intrabar=True,
                 venue_order_id=j["oid"],venue_client_id=j["client"],venue_kind="limit",
                 venue_qty=p.venue_qty,requested_qty=j["qty"],partial_entry=partial)))
        a._position_checked_at=0
        a._opening_client=j["client"]
        e._save_active()
        clear(e)
        a._record(note)
    e._notify_fill(None,o)


def same(j,o):
    return bool(o and dataclasses.asdict(o)==j["signal"])


def handle(e,j,refresh=False):
    """Return True to block strategy advancement until handoff is safe."""
    r=e.runner
    require(r and r.ep and j["ep"]==r.episode_id,"缺少原策略局，保留交易所委托核对")
    a,x,_=account(e,j)
    o=r.state.pending
    replacing=not same(j,o)
    if not r.state.position and (replacing or r.done or e.paused) and not j.get("cancel"):
        save(e,j,cancel=True)
        refresh=True
    if (refresh or j.get("ready") or time.monotonic()>=e._rest_due) and not (j.get("flat") or j.get("zero")):
        poll(e,j)
        e._rest_due=time.monotonic()+1
        healthy(e)
    if j.get("flat"):
        a.sync_confirmed_demo_flat()
        r.state.pending=None
        if not r.done:
            r._finish("Demo 成交后已确认平仓，按交易所成交账本结算")
        e._save_active()
        clear(e)
        a._record("Demo 已确认保护退出，停止本次开仓")
        return True
    if j.get("ready"):
        adopt(e,j)
        return True
    if j.get("zero"):
        require(not r.state.position,"本地持仓与零成交回报冲突")
        if not replacing or e.paused or r.done or j.get("emergency"):
            drop(e,j["zero"])
        else:
            e._save_active()
        clear(e)
        return False
    return bool(not j.get("ack") or j.get("cancel") or D(j["filled"]) or getattr(e,"_rest_fault",""))


def sync(e):
    """Only the strategy worker changes the runner. No account lock during AI or order polling."""
    if not hasattr(e,"_rest_lock"):
        return False
    try:
        if busy(e):
            with e._rest_lock:
                if handle(e,json.loads(path(e).read_bytes())):
                    return True
                if busy(e):
                    return False
        r=e.runner
        if (not r or r.done or r.state.position or not manages(e,r.state.pending)
                or demo_reverse.busy(e)):
            return False
        o=r.state.pending
        with _ACCOUNT_LOCK,e._rest_lock:
            if busy(e):
                return True
            if e.paused or e.switch_req or e.queue or e.error or e._stop_event.is_set():
                drop(e,"暂停、行情异常或信号过期，未提交预挂")
                return True
            try:
                j=admit(e,o)
            except Exception as exc:
                if busy(e):
                    raise
                reason=str(exc) if isinstance(exc,RiskBlocked) else type(exc).__name__
                drop(e,"Demo 预挂检查未通过："+reason)
                return True
            return handle(e,j,refresh=True)
    except Exception as exc:
        trouble(e,exc)
        e._rest_due=time.monotonic()+1
        return True


def public(e):
    """Nonblocking read for both dashboards; no trading calls."""
    info=getattr(e,"_rest_view",{})
    if not info:
        return {}
    v=dict(info)
    if v.get("venue_quantity"):
        v["execution_note"]+=(" · 已成交 "+v.get("venue_executed","0")+" / "+v["venue_quantity"])
    return v
