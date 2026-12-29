"""USD-M Demo only. A touch is not a fill. Never relax a limit or submit from here."""
from decimal import Decimal, InvalidOperation
import time

import httpx
from . import binance_feed, primary_quotes


def _positive(value):
    n = Decimal(str(value))
    if not n.is_finite() or n <= 0:
        raise ValueError("invalid level")
    return n


def check(data, side, price, quantity, now):
    """Return an empty reason only when visible opposing depth covers the whole order."""
    if side not in ("buy","sell"):
        raise ValueError("side")
    px = _positive(price)
    need = _positive(quantity) if quantity is not None else None
    if not isinstance(data, dict) or int(data["lastUpdateId"]) <= 0:
        raise ValueError("no depth")
    if not all(-.5 <= now - float(data[k])/1000 <= 2.5 for k in ("E","T")):
        return "Demo 盘口已过期，等待新报价"
    def levels(name):
        items = data[name]
        if not isinstance(items, list) or not 1 <= len(items) <= 20:
            raise ValueError("missing depth")
        levels = [(_positive(p), _positive(q)) for p,q in items]
        for (p,_),(n,_) in zip(levels,levels[1:]):
            if (n >= p if name=="bids" else n <= p):
                raise ValueError("unordered depth")
        return levels
    bids,asks = levels("bids"),levels("asks")
    if bids[0][0] >= asks[0][0]:
        raise ValueError("crossed book")
    available = sum((q for p,q in asks if p <= px),Decimal(0)) if side=="buy" else sum(
        (q for p,q in bids if p >= px),Decimal(0))
    if not available:
        return "Demo 卖价高于买入限价" if side=="buy" else "Demo 买价低于卖出限价"
    if need is not None and available < need:
        return f"Demo 限价内可见数量 {available:f}，不足 {need:f}"
    return ""


def reason(symbol, side, price, quantity=None):
    """Credential-free read of the actual execution venue. No fallback to signals or spot."""
    started = time.monotonic()
    try:
        res = binance_feed._client.get(primary_quotes.DEMO+"/fapi/v1/depth",
            params={"symbol":symbol,"limit":20},timeout=1.25)
        if res.status_code != 200:
            return "Demo 盘口暂不可用"
        row = res.json()
        if (time.monotonic()-started > 1.25 or not isinstance(row,dict) or
                row.get("symbol",symbol)!=symbol or row.get("s",symbol)!=symbol):
            return "Demo 盘口暂不可用"
        return check(row,side,price,quantity,time.time())
    except (httpx.HTTPError, KeyError, ValueError, TypeError, InvalidOperation, OverflowError):
        return "Demo 盘口暂不可用"


def expires(order, interval):
    from sim import config as C
    n = C.max_pending_bars_for(interval)
    if not order.placed_time or n <= 0:
        return 0
    # placed_time is the OPEN time of the signal candle, order starts on its close.
    return int(order.placed_time) + (n+1)*C.TF_SECONDS[interval]


def probe(e, order):
    """Cheap first pass before the engine models an intrabar or bar-close execution."""
    a = getattr(e, 'execution_adapter', None)
    if (order.kind != 'limit' or not a or not a.enabled or
            getattr(getattr(a,'config',None),'mode',None) != 'demo' or e.source != 'binance'):
        return True
    until=expires(order,e.interval)
    if not until or time.time() >= until or e.paused or e.switch_req or e.error:
        return False
    if time.monotonic() < getattr(order,'_probe_after',0):
        return False
    why = reason(e.symbol,order.side,order.entry,getattr(order,'_probe_qty',None))
    order._probe_after = time.monotonic() + (3 if '不可用' in why else 1.5)
    order._wait_reason = why
    return not why and not e.paused and not e.switch_req and not e.error and time.time()<until
