"""Explicit, one-use confirmation for replacing a credential pair."""
from contextlib import ExitStack
from decimal import Decimal
import hashlib
import json
import math
import secrets
import time

from web import trading_config as cfg
from web.binance_executor import BinanceExecutor, ExecutorConfig, _ACCOUNT_LOCK

# Protected by _ACCOUNT_LOCK. Never retain the submitted credentials.
_pending = {}


class Blocked(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Blocked(message)


def positions(ex):
    return [r for r in ex.all_positions() if Decimal(r["positionAmt"]) != 0]


def verify(ex, adapter, runner):
    """Trace the current net position back to this episode's opening fill."""
    bad = f"{ex.symbol} 无法确认持仓完全属于本项目，已拦截"
    tag = adapter._tag(runner.episode_id)
    pos = runner.state.position
    side = {"buy": "BUY", "sell": "SELL"}[pos.side]
    rows = [r for r in positions(ex) if r["symbol"] == ex.symbol]
    require(len(rows) == 1 and rows[0].get("positionSide") == "BOTH", bad)
    amount = Decimal(rows[0]["positionAmt"])
    require((amount > 0) == (side == "BUY"), bad)
    marker = next((s["extra"] for s in getattr(getattr(runner,"ep",None),"steps",[])
                   if (s.get("extra") or {}).get("venue_order_id")), None)
    cid = "set-open-" + tag
    if marker and marker.get("venue_client_id"):
        import re
        require(ex.config.mode=="demo" and marker["venue_kind"]=="limit"
                and re.fullmatch(cid+r"-[0-9a-f]{12}",marker["venue_client_id"]),bad)
        cid=marker["venue_client_id"]
    if marker and marker["venue_kind"] == "stop":
        parent = ex._request("GET","/fapi/v1/algoOrder",{"clientAlgoId":cid},signed=True)
        require(parent.get("symbol")==ex.symbol and parent.get("clientAlgoId")==cid
                and str(parent.get("actualOrderId"))==marker["venue_order_id"],bad)
        opening = ex._request("GET","/fapi/v1/order",{"symbol":ex.symbol,"orderId":marker["venue_order_id"]},signed=True)
    else:
        opening = ex.query_order(cid)
        require(opening["clientOrderId"]==cid,bad)
    require(opening["side"]==side and opening["symbol"]==ex.symbol,bad)
    if marker:
        require(str(opening["orderId"])==marker["venue_order_id"] and Decimal(opening["executedQty"])>0
                and opening["status"] in ("FILLED","CANCELED","EXPIRED","EXPIRED_IN_MATCH"),bad)
    else:
        require(opening["status"]=="FILLED",bad)
    fills = ex._request("GET", "/fapi/v1/userTrades",
                        {"symbol":ex.symbol, "limit":1000}, signed=True)
    fills = sorted(fills, key=lambda t:int(t["id"]))
    start = next((i for i,t in enumerate(fills) if t["orderId"] == opening["orderId"]), None)
    require(start is not None, bad)
    opened = reduced = Decimal(0)
    partial = set()
    for trade in fills[start:]:
        qty = Decimal(trade["qty"])
        if trade["orderId"] == opening["orderId"]:
            require(trade["side"] == side, bad)
            opened += qty
        else:
            require(pos.half_closed and trade["side"] != side, bad)
            partial.add(trade["orderId"])
            reduced += qty
    require(len(partial) == int(bool(pos.half_closed)), bad)
    for order_id in partial:
        order = ex._request("GET", "/fapi/v1/order",
                            {"symbol":ex.symbol, "orderId":order_id}, signed=True)
        require(order["clientOrderId"].startswith("set-tp1-") and order["reduceOnly"] is True, bad)
    require(opened == Decimal(opening["executedQty"]) and opened-reduced == abs(amount)
            and Decimal(adapter.quantity) in (opened, abs(amount)), bad)
    return (opening["orderId"], str(abs(amount)), rows[0]["updateTime"], tag)


def stops(ex, tag):
    rows = ex._request("GET", "/fapi/v1/openAlgoOrders", {"symbol":ex.symbol}, signed=True)
    return [r["algoId"] for r in rows if r["symbol"] == ex.symbol and
            (r["clientAlgoId"] == "set-sl-" + tag or r["clientAlgoId"].startswith("set-sl-" + tag + "-"))]


def close_exchange(engine, proof):
    a = engine.execution_adapter
    ex = a.executor
    require(verify(ex,a,engine.runner) == proof, "交易所持仓已变化，请重新确认")
    _, qty, _, tag = proof
    ids = stops(ex,tag)
    order = ex.place_order(side="SELL" if engine.runner.state.position.side=="buy" else "BUY",
                           type="MARKET", reduceOnly="true", quantity=qty,
                           newClientOrderId="set-key-close-"+tag)
    require(order.get("status")=="FILLED" and Decimal(order["executedQty"])==Decimal(qty)
            and not any(r["symbol"]==ex.symbol for r in positions(ex)),
            "未确认完全成交，请核对原账户")
    price = float(order["avgPrice"])
    require(math.isfinite(price) and price>0, "未取得有效成交价")
    for algo_id in ids:
        if algo_id in stops(ex,tag):
            ex._request("DELETE","/fapi/v1/algoOrder",{"algoId":algo_id},signed=True)
    require(not stops(ex,tag), "原保护单未确认撤销")
    a.quantity = ""
    a.exchange_position = None
    return price


def plan(engines, old, target, mode):
    items, owned = [], {}
    accounts = {}
    for mid,e in engines.items():
        a, r = e.execution_adapter, e.runner
        require(e.m15 is not None and not e.switch_req and not e._save_failed,
                "市场正在初始化、切换或等待存档，请稍后再试")
        ex = a.executor
        if ex:
            require(a.enabled and ex.config.mode == old["mode"] and ex.symbol == e.symbol
                    and ex.config.api_key == old[old["mode"]]["api_key"], "执行账户未同步")
            accounts[ex.config.mode] = ex
        pos = r.state.position if r and not r.done else None
        pending = r.state.pending if r and not r.done else None
        require(not a.quantity or (pos and ex), "本地与交易所状态不一致，请先对账")
        if not pos and not pending:
            continue
        require(r.ep is not None, "策略局未就绪")
        proof = None
        label = "本地模拟"
        if pos:
            require(e.price and math.isfinite(e.price) and e.price>0, "缺少有效行情")
            if ex:
                require(a.quantity and e.symbol not in owned, "执行数量缺失或同品种归属不明")
                proof = verify(ex,a,r)
                owned[e.symbol] = proof
                label = "币安实盘" if old["mode"]=="live" else "币安模拟盘"
            else:
                require(not a.enabled and not (e.source=="binance" and old.get(old["mode"],{}).get("api_key")),
                        "执行器未就绪，请先核对交易所仓位")
        action = ("平多" if pos.side=="buy" else "平空") if pos else "取消项目待触发单"
        detail = (f" 数量 {proof[1]}" if proof else "") + (f" 开仓价 {pos.entry}" if pos else "")
        text = f"{label} · {e.symbol} {e.interval} · {action}{detail}"
        items.append((mid,r.episode_id,text,proof,repr(pos),repr(pending)))
    for ex in accounts.values():
        require(all(r["symbol"] in owned for r in positions(ex)),
                "原账户存在未归属项目的仓位，保留原配置，不处理这些仓位")
    for row in positions(target):
        symbol = row["symbol"]
        require(mode==old["mode"] and symbol in owned, "新账户已有其他持仓，未执行平仓或换 Key")
        oid, _, _, tag = owned[symbol]
        same = target._request("GET","/fapi/v1/order",
                               {"symbol":symbol,"origClientOrderId":"set-open-"+tag},signed=True)
        require(same["orderId"] == oid, "新账户持仓归属不符")
    return items


def challenge(body, old, items, token, live_ack):
    now = time.monotonic()
    fingerprint = hashlib.sha256(json.dumps([body,old,items],sort_keys=True).encode()).digest()
    live = old["mode"]=="live" and any(x[3] for x in items)
    if token is not None:
        require(isinstance(token,str), "确认无效")
        expires, prior = _pending.pop(token,(0,None))
        require(now<expires and prior==fingerprint, "确认已失效或持仓已变化，请重新保存")
        require(not live or live_ack is True, "需要单独确认实盘平仓")
        return
    if not items:
        return
    _pending.clear()
    token = secrets.token_urlsafe(32)
    _pending[token] = (now+90, fingerprint)
    return dict(ok=False,close_preview=[x[2] for x in items],close_token=token,real_close=live)


def settle(e,proof):
    r = e.runner
    e._activate_context()
    price = None
    if r.state.position:
        price = close_exchange(e,proof) if proof else float(e.price)
    r._finish("更换密钥平仓" if price else "更换密钥撤单", exit_px=price)
    e._intrabar_fill = e._order_window = None
    e._decision_requested = False
    e._save_active()
    e._finalize(r)


def rotate(manager, engine, body, token=None, live_ack=False):
    mode = body["mode"]
    started = False
    try:
        require(body[mode]["api_key"] and body[mode]["api_secret"],"必须提供完整的新密钥")
        require(mode!="live" or body["confirm_live"],"切换实盘需要确认风险")
        with ExitStack() as stack:
            target = BinanceExecutor(ExecutorConfig(mode=mode,base_url=cfg._ENDPOINTS[mode],**body[mode]))
            stack.callback(target.close)
            target.validate_connection()
            def lock(obj):
                require(obj.acquire(blocking=False),"策略正在处理行情或订单，请稍后再试")
                stack.callback(obj.release)
            if manager:
                lock(manager.lock)
            engines = dict(manager.engines) if manager else {"single":engine}
            require(engines, "没有运行中的市场")
            lock(next(iter(engines.values()))._context_lock)
            for e in engines.values():
                lock(e._market_lock)
            lock(_ACCOUNT_LOCK)
            for e in engines.values():
                lock(e.lock)
            old = cfg.load()
            require(old.get(mode) != body[mode] or old["mode"] != mode, "与当前密钥相同，未执行平仓或变更")
            from . import demo_reverse, demo_resting
            require(not any(demo_resting.busy(e) for e in engines.values()), "请先暂停并确认预挂单已撤销或成交")
            require(not any(demo_reverse.busy(e) for e in engines.values()), "反向委托正在处理中，请稍后更换密钥")
            items = plan(engines,old,target,mode)
            preview = challenge(body,old,items,token,live_ack)
            if preview:
                return preview
            try:
                for mid,_,_,proof,_,_ in sorted(items,key=lambda x:x[3] is None):
                    started = True
                    settle(engines[mid],proof)
                require(not positions(target), "新账户仍有持仓")
                for e in engines.values():
                    if e.execution_adapter.executor:
                        require(not positions(e.execution_adapter.executor),"原账户仍有持仓")
                try:
                    status = cfg.update(body,confirm_live=body["confirm_live"])
                    for e in engines.values():
                        require(e.apply_trading_config().get("ok"),"绑定新账户失败")
                        require(e.source!="binance" or e.execution_adapter.enabled,"新执行器未启用")
                except Exception:
                    cfg.save(old)
                    for e in engines.values():
                        e.apply_trading_config()
                    raise
                _pending.clear()
                return {"ok":True,"trading_config":status,"processed":len(items)}
            except Exception:
                if started:
                    for e in engines.values():
                        e.paused = True
                    if manager:
                        manager._save()
                raise
    except Exception as exc:
        if started:
            return {"ok":False,"error":"操作未完成，可能部分成交。请核对原账户成交、保护单及策略状态，勿重复提交。"}
        return {"ok":False,"error":str(exc) if isinstance(exc,Blocked) else "密钥验证或账户核对失败，未执行平仓，请检查权限及连接"}
