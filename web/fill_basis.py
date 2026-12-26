"""Binance-confirmed execution basis for exchange-backed strategy episodes."""
import dataclasses
import json
import math
import threading
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from sim import llm, config as C
from sim.engine import _final_R
from .execution_price import price as confirmed_price, AwaitingPrice
from .binance_executor import _ACCOUNT_LOCK, RiskBlocked


def active(e):
    a = getattr(e, "execution_adapter", None)
    return bool(a and a.enabled and a.config.mode in ("demo","live") and e.source == "binance")


def book(ex, side):
    row = ex._request("GET", "/fapi/v1/ticker/bookTicker", {"symbol":ex.symbol})
    value = float(row["bidPrice" if side=="buy" else "askPrice"])
    if not math.isfinite(value) or value<=0 or row.get("symbol")!=ex.symbol:
        raise RiskBlocked("交易所报价不可用")
    return value


def quote_bar(e, bar):
    p = e.runner.state.position
    if not active(e) or not p or not p.venue_qty:
        return bar
    # Public-feed extremes may have happened before the actual venue fill.
    # Sample the executable side once per poll, keeping full bars for the model.
    cached = getattr(e, "_venue_quote", None)
    key = (e.runner.episode_id,p.side)
    now = time.monotonic()
    if not cached or cached[0]!=key or now-cached[1]>=2:
        ex=e.execution_adapter.executor
        mark=None
        px = book(ex,p.side)
        # A thin book can cross the stop even when the protected mark has not.
        sign=1 if p.side=="buy" else -1
        if sign*(px-p.sl)<=0:
            row=ex._request("GET","/fapi/v1/premiumIndex",{"symbol":ex.symbol})
            mark=float(row["markPrice"])
            if not math.isfinite(mark) or mark<=0 or row.get("symbol")!=ex.symbol:
                raise RiskBlocked("标记价不可用")
        e._venue_quote = key, now, px, mark
    else:
        px,mark = cached[2:]
    return dict(time=int(bar["time"]),open=px,high=px,low=px,close=px,venue_mark=mark)


def update_entry(p, price, qty):
    if not all(math.isfinite(x) and x>0 for x in (price,qty)):
        raise RiskBlocked("币安成交均价或数量无效")
    if p.venue_qty:
        return
    direction = 1 if p.side=="buy" else -1
    if direction*(price-p.sl)<=0:
        raise RiskBlocked("实际入场价已越过保护止损")
    p.plan_entry = p.entry
    shift = price-p.entry
    p.entry, p.venue_qty = price,qty
    p.initial_risk = abs(price-p.sl)
    p.tp1 += shift
    p.tp2 += shift


def partial(p, price, qty):
    if not (0 < qty < p.venue_qty and math.isfinite(price) and price>0):
        raise RiskBlocked("减仓数量或均价不一致")
    p.half_closed=True
    p.exit_fraction=qty/p.venue_qty
    p.partial_price=price
    p.realized_R=(price-p.entry)*(1 if p.side=="buy" else -1)*p.exit_fraction/p.initial_risk


def record(e):
    r=e.runner
    p=r.state.position
    r.state.risk=p.initial_risk
    for step in r.ep.steps:
        if (step.get("decision") or {}).get("action")=="filled":
            step["extra"].update(filled_at=p.entry, planned_entry=p.plan_entry)
            if step.get("position"):
                step["position"].update(tp1=p.tp1,tp2=p.tp2,initial_risk=p.initial_risk)
        if step.get("position"):
            step["position"]["entry"]=p.entry
            if step["position"].get("half_closed"):
                step["position"].update(realized_R=p.realized_R,partial_price=p.partial_price)
    e._save_active()


def restore(e):
    r=e.runner
    if not active(e) or not r or r.done or not r.state.position:
        return
    p=r.state.position
    if p.venue_qty or p.waiting_receipt:
        return
    from .key_rotation import verify
    a=e.execution_adapter
    ex=a.executor
    with _ACCOUNT_LOCK:
        order_id, remaining, _, _=verify(ex,a,r)
        row=a._demo_position(p.side,remaining)
        if not row:
            raise RiskBlocked("未确认原仓实际成交数量")
        trades=ex._request("GET","/fapi/v1/userTrades",{"symbol":e.symbol,"limit":1000},signed=True)
        opening=[t for t in trades if t["orderId"]==order_id]
        qty=sum(Decimal(t["qty"]) for t in opening)
        if not opening or qty<=0 or len({str(t['id']) for t in opening})!=len(opening):
            raise RiskBlocked("未确认唯一的原仓成交")
        price=float(sum(Decimal(t["qty"])*Decimal(t["price"]) for t in opening)/qty)
        if not math.isclose(price,float(row["entryPrice"]),rel_tol=1e-8,abs_tol=1e-7):
            raise RiskBlocked("交易所均价与逐笔还原不一致")
        corrected=dataclasses.replace(p)
        if p.half_closed and p.sl==p.entry:
            corrected.sl=p.entry+(-1 if p.side=="buy" else 1)*p.initial_risk
        update_entry(corrected,price,float(qty))
        if p.half_closed:
            legs=[t for t in trades if int(t["id"])>max(int(o["id"]) for o in opening)]
            reduced=sum(Decimal(t["qty"]) for t in legs)
            if reduced<=0 or qty-reduced!=Decimal(remaining):
                raise RiskBlocked("原仓减仓成交不完整")
            partial(corrected,float(sum(Decimal(t["qty"])*Decimal(t["price"]) for t in legs)/reduced),float(reduced))
            corrected.sl=p.sl
            corrected.realized_R=float(sum(Decimal(t["realizedPnl"]) for t in legs))/(corrected.initial_risk*corrected.venue_qty)
        r.state.position=corrected
        record(e)


def settle(e, receipts):
    if not isinstance(receipts,dict) or not receipts:
        return
    r=e.runner
    p=r.state.position
    if not p:
        return
    side=p.side.upper()
    closing="SELL" if side=="BUY" else "BUY"
    resolved=dict(receipts)
    for key in ("open","partial","close"):
        row=receipts.get(key)
        if row:
            resolved[key]=dict(row,avgPrice=confirmed_price(e.execution_adapter.executor,row,side if key=="open" else closing))
    _apply(e,resolved)


def defer(e, receipts):
    # Only the identifiers required by the read-only recovery are persisted.
    slim={}
    for k,v in receipts.items():
        if isinstance(v,dict):
            slim[k]={name:v[name] for name in ("orderId","clientOrderId","executedQty","side","symbol","avgPrice") if name in v}
        elif k=="venue_sl":
            slim[k]=v
    e.runner.state.position.waiting_receipt=slim
    e.execution_adapter._record("已成交，等待均价对账","仅查原订单，不重复提交")
    e._save_active()


def resume(e):
    r=getattr(e,"runner",None)
    if not r or not r.state.position or not active(e):
        return False
    p=r.state.position
    if p.waiting_receipt is not None:
        try:
            settle(e,p.waiting_receipt)
        except AwaitingPrice:
            return True
        e.execution_adapter._record("成交均价对账完成")
    return False


def _apply(e, receipts):
    r=e.runner
    p=r.state.position
    if not p or not isinstance(receipts,dict):
        return
    p.waiting_receipt=None
    if "open" in receipts:
        row=receipts["open"]
        update_entry(p,float(row["avgPrice"]),float(row["executedQty"]))
        e._venue_quote=None
    if not p.venue_qty:
        raise RiskBlocked("均价未确认，禁止按计划价结算")
    if "partial" in receipts:
        row=receipts["partial"]
        partial(p,float(row["avgPrice"]),float(row["executedQty"]))
        if receipts.get("venue_sl"):
            p.venue_sl=receipts["venue_sl"]
    if r.done:
        row=receipts.get("close")
        if row and float(row.get("avgPrice",0))>0:
            price=float(row["avgPrice"])
            r.ep.steps[-1]["extra"]["exit"]=price
            r.ep.gross_R=_final_R(p,price,r.state.risk,r.ep.outcome)
            r.ep.cost_R=r.costs.cost_R(p,price,r.state.risk)
            r.ep.result_R=r.ep.net_R=r.ep.gross_R-r.ep.cost_R
        else:
            r.ep.result_R=r.ep.net_R=r.ep.cost_R=r.ep.gross_R=None
    record(e)


def review(e):
    r=e.runner
    if not active(e) or not r or r.done or not r.state.position or e.paused or e.execution_adapter.config.mode!="demo":
        return
    p=r.state.position
    # Upgrade earlier short-response failures once, never repeat a completed review.
    retry_short=p.venue_review=="复核超时或无有效结果，采用成交均价修正后的目标"
    if not p.venue_qty or p.waiting_receipt or (p.reviewed_basis and not retry_short):
        return
    task=getattr(e,"_fill_review",None)
    if not task or task["id"]!=r.episode_id or task["half"]!=p.half_closed:
        task={"id":r.episode_id,"half":p.half_closed,"start":time.monotonic()}
        e._fill_review=task
        context=dict(symbol=e.symbol,interval=e.interval,position=dataclasses.asdict(p),
                     remaining=p.venue_qty*(1-p.exit_fraction),
                     minimum_tp1_distance=max(p.initial_risk,C.MIN_TP1_ATR*float(e.m15.atr.iloc[-1])),
                     atr=float(e.m15.atr.iloc[-1]),
                     bars=e.m15[["open","high","low","close"]].tail(12).values.tolist())
        def ask():
            try:
                raw,usage=llm.chat("根据币安实际成交均价 entry 和当前仓位复核止损止盈，plan_entry 仅为原计划。"
                    "止损只能维持或收紧，止盈在盈利方向。已部分平仓则保留第一目标。禁止开仓、反手或直接平仓。理由不超过80字。"
                    '只输出 JSON {"sl":数字,"tp1":数字,"tp2":数字,"reason":"理由"}。',
                    json.dumps(context,ensure_ascii=False),max_tokens=4096,retries=1)
                task["usage"]=usage
                task["answer"]=json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
                if not isinstance(task["answer"],dict):
                    raise ValueError()
            except Exception as exc:
                task["error"]=type(exc).__name__
        threading.Thread(target=ask,daemon=True,name="fill-review").start()
        return
    if "answer" not in task and "error" not in task and time.monotonic()-task["start"]<65:
        return
    if task.get("usage"):
        e.ai._acc(task.pop("usage"))
    result=task.get("answer")
    p.reviewed_basis=True
    p.venue_review="保留原保护与成交均价目标，复核失败："+task.get("error","超时或输出无效")
    if isinstance(result,dict):
        try:
            a=e.execution_adapter
            ex=a.executor
            sign=1 if p.side=="buy" else -1
            tick=Decimal(ex._filters()["PRICE_FILTER"]["tickSize"])
            def rounded(key):
                amount=Decimal(str(result[key]))
                if not amount.is_finite() or amount<=0:
                    raise ValueError()
                return float((amount/tick).to_integral_value(rounding=ROUND_CEILING if sign==1 else ROUND_FLOOR)*tick)
            sl=rounded("sl")
            target=p.tp1 if p.half_closed else rounded("tp1")
            last=rounded("tp2")
            quote=book(ex,p.side)
            minimum=max(p.initial_risk,C.MIN_TP1_ATR*float(e.m15.atr.iloc[-1]))
            if (sign*(target-p.entry)<minimum and not p.half_closed or sign*(last-target)<0
                    or sign*((last if p.half_closed else target)-quote)<=0):
                raise ValueError()
            if not p.half_closed and p.signal_cycle=="震荡区间":
                edge=float(e.m15.high.tail(20).max() if sign==1 else e.m15.low.tail(20).min())
                if not math.isfinite(edge) or sign*(target-edge)>0:
                    raise ValueError()
            if sign*(sl-p.sl)<0 or sign*(quote-sl)<=0 or (not p.half_closed and sign*(p.entry-sl)<=0):
                raise ValueError()
            if sign*(sl-p.sl)>0:
                remaining=Decimal(str(p.venue_qty))*(1-Decimal(str(p.exit_fraction)))
                remaining=round(remaining, 8)
                with _ACCOUNT_LOCK:
                    if not a._demo_position(p.side,remaining):
                        raise RiskBlocked("复核期间持仓变化")
                    # Binance disallows a second closePosition order on this side.
                    # Verify the hard stop in place. Never cancel it to tighten locally.
                    hard=p.venue_sl or p.sl
                    a._demo_stop(hard,a._tag(r.episode_id),restore=True)
                    p.venue_sl=hard
                    p.sl=sl
            p.tp1,p.tp2=target,last
            p.venue_review="成交后 AI 复核完成："+str(result.get("reason",""))[:180]
        except Exception as exc:
            p.venue_review="复核未通过，沿用原保护与成交价目标："+type(exc).__name__
    for step in reversed(r.ep.steps):
        if (step.get("decision") or {}).get("action")=="filled":
            step["extra"]["fill_review"]=dict(reason=p.venue_review,entry=p.entry,sl=p.sl,tp1=p.tp1,tp2=p.tp2)
            break
    record(e)
