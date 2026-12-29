"""Durable exchange-side reversals, exclusively for the Binance Demo futures account."""
import json
import math
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from sim import config as C
from sim.engine import BarDecision, Order, Position, ZonePlan, _snap
from . import demo_fills, live_checkpoint
from .execution_price import price as confirmed_price
from .binance_executor import _ACCOUNT_LOCK, BinanceAPIError, RiskBlocked

TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}


def bound(e):
    a = getattr(e, "execution_adapter", None)
    return bool(a and a.enabled and a.config.mode == "demo"
                and a.config.base_url.rstrip("/") == "https://demo-fapi.binance.com"
                and e.source == "binance")


def enabled(e):
    return getattr(e,"reverse_close",True) and bound(e) and getattr(e._feed,"backend","") != "binance_spot_proxy"


def path(e):
    active = getattr(e, "_checkpoint_path", None)
    return active.with_name(active.name + ".reversal") if active else None


def busy(e):
    dest = path(e)
    return bool(dest and dest.exists())


def signal(e):
    r = getattr(e, "runner", None)
    if not r or r.done or not r.state.position or not r.ep or not r.ep.steps:
        return None
    s = r.ep.steps[-1]
    req = ((s.get("extra") or {}).get("trace") or {}).get("demo_reverse")
    if req and int(s["t"])+e.tf_sec <= getattr(e,"reverse_since",0):
        return None
    if req and req["side"] != r.state.position.side:
        return req, int(s["t"])
    return None


def pending_recovery(e):
    return busy(e) or (enabled(e) and signal(e))


def request_cancel(e):
    # A separate marker also works while a network request is in flight.
    path(e).with_suffix(".cancel").touch()


def save(e, j, stage):
    j["stage"] = stage
    live_checkpoint.write(path(e), j)


def retire(e, j, message):
    e.execution_adapter._record(message)
    path(e).unlink()
    path(e).with_suffix(".cancel").unlink(missing_ok=True)


def verify_identity(row, key, value):
    if row.get(key) != value:
        raise RiskBlocked("币安委托身份校验失败")


def tagged_order(ex, j):
    cid = j["entry_id"]
    if j["kind"] == "limit":
        order = ex.query_order(cid)
        verify_identity(order, "clientOrderId", cid)
    else:
        params = {"algoId":j["algo_id"]} if j.get("algo_id") else {"clientAlgoId":cid}
        parent = ex._request("GET", "/fapi/v1/algoOrder", params, signed=True)
        verify_identity(parent, "clientAlgoId", cid)
        verify_identity(parent, "symbol", ex.symbol)
        child = parent.get("actualOrderId")
        if not child or str(child) == "0":
            st = parent["algoStatus"]
            if st in ("FINISHED","TRIGGERED"):
                raise RiskBlocked("条件单已触发，等待交易所子单编号")
            return {"status":st, "executedQty":"0", "orderId":None}
        order = ex._request("GET", "/fapi/v1/order", {"symbol":ex.symbol,"orderId":child}, signed=True)
        if str(order.get("orderId")) != str(child):
            raise RiskBlocked("条件单子单编号不一致")
    verify_identity(order, "symbol", ex.symbol)
    verify_identity(order, "side", j["side"].upper())
    return order


def cancel(ex, j, order):
    if order.get("orderId"):
        ex._request("DELETE","/fapi/v1/order",{"symbol":ex.symbol,"orderId":order["orderId"]},signed=True)
    else:
        ex._request("DELETE","/fapi/v1/algoOrder",{"clientAlgoId":j["entry_id"]},signed=True)


def close_old(e, j, a, ex):
    from .key_rotation import verify
    if not a.quantity:
        a.on_restore(e.runner.state.position,e.runner.episode_id)
    _, quantity, _, tag = verify(ex,a,e.runner)
    j.update(old_qty=quantity, old_tag=tag, close_id="set-close-r-"+tag)
    save(e,j,"close_sent")
    ex.place_order(type="MARKET", side=j["side"].upper(), quantity=quantity,
                   reduceOnly="true",newClientOrderId=j["close_id"])


def confirm_close(e,j,a,ex):
    from .key_rotation import stops
    order=ex.query_order(j["close_id"])
    verify_identity(order,"clientOrderId",j["close_id"])
    verify_identity(order,"symbol",ex.symbol)
    if order["status"]!="FILLED" or Decimal(order["executedQty"])!=Decimal(j["old_qty"]):
        raise RiskBlocked("反向平仓尚未全成，保留原保护单并等待核实")
    if ex.position_amount():
        raise RiskBlocked("币安尚未确认空仓")
    price=confirmed_price(ex, order, j["side"].upper())
    if not math.isfinite(price) or price<=0:
        raise RiskBlocked("等待原仓实际平仓均价")
    for algo in stops(ex,j["old_tag"]):
        ex._request("DELETE","/fapi/v1/algoOrder",{"algoId":algo},signed=True)
    if stops(ex,j["old_tag"]):
        raise RiskBlocked("原保护单尚未撤销")
    a.sync_confirmed_demo_flat()
    j["exit"]=price
    save(e,j,"archive")


def archive(e,j):
    r=e.runner
    if r:
        if r.episode_id != j["old"]:
            raise RiskBlocked("反向交接时原策略局不一致")
        if not r.done:
            r._finish_auto_exit(len(e.m15)-1,e.m15.iloc[-1],j["exit"],"AI反向平仓",intrabar=True)
            e._save_active()
        e._finalize(r)
    if j["blocked"]:
        retire(e,j,"原仓已平；反向单拦截："+j["blocked"])
    else:
        j["new"]=e._next_id()
        j["entry_id"]="set-open-"+e.execution_adapter._tag(j["new"])
        save(e,j,"prepare")


def create_pending(e,j):
    if e.runner and e.runner.episode_id==j["new"]:
        return
    if e.runner:
        raise RiskBlocked("已有其他策略局，禁止覆盖")
    df=e.m15
    i=len(df)-1
    e._prepare_ai(df,i)
    r=e.runner
    if r.episode_id!=j["new"]:
        raise RiskBlocked("反向新局编号发生变化")
    if 'fee_bps' in j:
        from sim.engine import ExecutionCosts
        r.costs=ExecutionCosts(commission=j['fee_bps'])
    r.plan=ZonePlan(j["cycle"],max(j["tp1"],j["sl"]),min(j["tp1"],j["sl"]),"Demo 反向信号")
    r.active=r.engaged=True
    r._make_ep(i,int(df.time.iloc[i]),j["atr"])
    r.ep.steps.append(r._zone_event(int(df.time.iloc[i])))
    e.ai.plan_cycle=r.plan.cycle
    e.ai.plan_upper,e.ai.plan_lower=r.plan.upper,r.plan.lower
    r.state.pending=Order(j["kind"],j["side"],j["entry"],j["sl"],j["tp1"],j["tp2"],i,j["t"])
    e.queue.clear()
    e._save_active()


def finish_pending(e,j,message):
    if e.runner:
        if e.runner.episode_id!=j["new"]:
            raise RiskBlocked("待结束的反向局不匹配")
        e.runner.state.pending=None
        e.runner._finish(message)
        e._save_active()
    retire(e,j,message)


def submit(e,j,a,ex):
    if not enabled(e) or e.paused or time.time()+605>=j["expires"] or path(e).with_suffix(".cancel").exists():
        finish_pending(e,j,"原仓已平，取消反向委托")
        return
    try:
        if ex.open_orders() or ex._request("GET","/fapi/v1/openAlgoOrders",{"symbol":ex.symbol},signed=True):
            raise RiskBlocked("该品种已有其他委托")
        equity=ex.preflight()["equity"]
        tick=Decimal(ex._filters()["PRICE_FILTER"]["tickSize"])
        price=Decimal(str(j["entry"]))
        round_up=(j["side"]=="buy")== (j["kind"]=="stop")
        price=(price/tick).to_integral_value(rounding=ROUND_UP if round_up else ROUND_DOWN)*tick
        # Quantize the stop towards the entry, never increase initial risk.
        stop=Decimal(str(j["sl"]))
        stop=(stop/tick).to_integral_value(rounding=ROUND_UP if j["side"]=="buy" else ROUND_DOWN)*tick
        entry=float(price)
        direction=1 if j["side"]=="buy" else -1
        if direction*(entry-float(stop))<=0 or direction*(j["tp1"]-entry)<C.MIN_TP1_ATR*j["atr"]:
            raise RiskBlocked("价格精度调整后止损或第一目标未通过校验")
        reason=e._review_entry(j["side"],j["kind"],entry,float(stop),j["tp1"],j["tp2"],
                               j["cycle"],j["atr"],stamp=j["t"])
        if reason:
            raise RiskBlocked(reason)
        j['fee_bps']=e._entry_cost["taker"]
        qty=ex.quantity_for_risk(entry,float(stop),equity,atr=j["atr"])
        gate={"reverse_stop":entry if j["kind"]=="stop" else None}
        checked=a.check_entry_gap(j["side"],j["atr"],**gate)
        ex.set_leverage()
        if isinstance(checked,(int,float)) and not 0<=time.time()-checked<=1:
            a.check_entry_gap(j["side"],j["atr"],**gate)
    except RiskBlocked as exc:
        finish_pending(e,j,"原仓已平，新仓风控拦截："+str(exc))
        return
    j.update(entry=entry,sl=float(stop),qty=qty,sent_at=time.time())
    create_pending(e,j)
    save(e,j,"entry_sent")
    try:
        if j["kind"]=="limit":
            ex.place_order(side=j["side"].upper(),type="LIMIT",timeInForce="GTD",goodTillDate=int(j["expires"])*1000,price=format(price,"f"),
                           quantity=qty,newClientOrderId=j["entry_id"])
        else:
            reply=ex.place_algo_order(side=j["side"].upper(),type="STOP_MARKET",workingType="CONTRACT_PRICE",
                                triggerPrice=format(price,"f"),timeInForce="GTD",goodTillDate=int(j["expires"])*1000,quantity=qty,clientAlgoId=j["entry_id"])
            if isinstance(reply,dict) and reply.get("algoId"):
                j["algo_id"]=reply["algoId"]
                save(e,j,"entry_sent")
    except BinanceAPIError as exc:
        # Explicit parameter/filter rejections are terminal. Unknown execution
        # status is recovered exclusively by querying the persisted client ID.
        if any(("："+code+" ") in str(exc) for code in ("-1013","-1100","-1102","-1106","-1111","-1114","-1115","-1116","-1130","-2021","-2019","-4164","-4003","-4014")):
            finish_pending(e,j,"反向单被币安拒绝："+str(exc))
            return
        raise
    a._record("币安 Demo 已提交反向"+("限价单" if j["kind"]=="limit" else "突破条件单"))


def monitor(e,j,a,ex):
    try:
        order=tagged_order(ex,j)
    except BinanceAPIError as exc:
        if "拒绝请求：-2013 " in str(exc) and time.time()-j.get("sent_at",0)<30:
            return  # Demo may acknowledge the parent before its query index is populated.
        raise
    filled=Decimal(order["executedQty"])
    cancelled=path(e).with_suffix(".cancel").exists()
    if order["status"] not in TERMINAL:
        if filled or cancelled or e.paused or time.time()>=j["expires"]:
            cancel(ex,j,order)
        return
    if not filled:
        finish_pending(e,j,"反向挂单已撤销或过期")
        return
    row=a._demo_position(j["side"],filled)
    if not row:
        # A previously armed protective stop may have filled before the
        # durable strategy checkpoint. Never recreate a flat exchange position.
        if not ex.position_amount() and a.demo_flat_without_orders(j["new"]):
            finish_pending(e,j,"币安已确认反向仓平仓")
            return
        raise RiskBlocked("反向单成交量与交易所仓位不一致，暂停接管")
    a._episode_tag=a._tag(j["new"])
    a._side=j["side"]
    a.quantity=str(filled)
    direction=1 if j["side"]=="buy" else -1
    # If the stop has already been crossed during disconnection, flatten the
    # proven quantity instead of posting an immediately-triggering stop.
    # Protection takes priority if a terminal fill is missing its average.
    provisional=float(row.get("entryPrice") or order.get("avgPrice") or 0)
    if cancelled or direction*(float(row["markPrice"])-j["sl"])<=0 or (provisional>0 and direction*(provisional-j["sl"])<=0):
        save(e,j,"emergency_sent")
        ex.place_order(side="SELL" if direction==1 else "BUY",type="MARKET",reduceOnly="true",
                       quantity=str(filled),newClientOrderId="set-close-x-"+a._episode_tag)
        return
    a._demo_stop(j["sl"],a._episode_tag,str(filled))
    price=confirmed_price(ex, order, j["side"].upper())
    if not math.isfinite(price) or price<=0 or direction*(price-j["sl"])<=0:
        raise RiskBlocked("反向仓成交均价异常，保留保护单等待对账")
    if e.runner and e.runner.episode_id==j["new"] and e.runner.state.position is not None:
        retire(e,j,"反向仓位与保护单已恢复")
        return
    create_pending(e,j)
    r=e.runner
    r.state.pending=None
    r.state.risk=abs(price-j["sl"])
    from .fill_basis import update_entry
    r.state.position=Position(j["side"],j["entry"],j["sl"],j["tp1"],j["tp2"],initial_risk=r.state.risk,
                              signal_atr=j["atr"],signal_cycle=j["cycle"],entry_kind=j["kind"])
    update_entry(r.state.position,price,float(filled))
    t=int(order.get("updateTime") or time.time()*1000)//1000
    e.queue.clear()
    bar=dict(time=t,open=price,close=price,high=price,low=price)
    r.ep.steps.append(_snap(len(e.m15)-1,bar,r.state,BarDecision("filled",reason="币安反向单已成交"),
                            dict(filled_at=price, venue_order_id=str(order["orderId"]),venue_kind=j["kind"])))
    fm=e.forming or {}
    e._intrabar_fill=dict(time=int(fm.get("time",t)),baseline=dict(fm),bar=None)
    e._save_active()
    retire(e,j,"反向仓位已接管，币安保护止损已确认")


def step(e):
    dest=path(e)
    if not dest or (not busy(e) and (not enabled(e) or e.paused or not signal(e))):
        return None
    with _ACCOUNT_LOCK:
        a=e.execution_adapter
        if not bound(e):
            raise RiskBlocked("Demo 反向交接中，等待原账户恢复")
        ex=a.executor
        owner=demo_fills.owner_for("demo",a.config.api_key)
        if not dest.exists():
            proposal,t=signal(e)
            if time.time()>t+2*e.tf_sec:
                return None
            j=dict(proposal,t=t,old=e.runner.episode_id,symbol=e.symbol,owner=owner,
                   expires=t+(1+C.max_pending_bars_for(e.interval))*e.tf_sec)
            save(e,j,"closing")
        j=json.loads(dest.read_text())
        if (j["symbol"],j["owner"])!=(e.symbol,owner):
            raise RiskBlocked("反向交易账户或品种已变化")
        stage=j["stage"]
        if stage in ("closing","close_sent") and e.runner is None:
            raise RiskBlocked("无法恢复原持仓局，等待核对")
        if stage=="closing":
            if not enabled(e) or time.time()>j["t"]+2*e.tf_sec or (e.paused and not path(e).with_suffix(".cancel").exists()):
                trace=e.runner.ep.steps[-1]["extra"]["trace"]
                trace.pop("demo_reverse",None)
                e._save_active()
                retire(e,j,"未提交的反向平仓信号已过期或暂停")
                return 0
            close_old(e,j,a,ex)
        elif stage=="close_sent":
            confirm_close(e,j,a,ex)
        elif stage=="archive":
            archive(e,j)
        elif stage=="prepare":
            submit(e,j,a,ex)
        elif stage=="entry_sent":
            monitor(e,j,a,ex)
        elif stage=="emergency_sent":
            row=ex.query_order("set-close-x-"+a._tag(j["new"]))
            if row["status"]!="FILLED" or ex.position_amount():
                raise RiskBlocked("反向仓紧急平仓尚未确认")
            a.sync_confirmed_demo_flat()
            finish_pending(e,j,"反向单成交后已紧急平仓")
        else:
            raise RiskBlocked("未知反向委托状态")
        return 2 if stage=="entry_sent" and dest.exists() else 0
