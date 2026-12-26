"""Resolve a confirmed execution using only reads, scoped to one order."""
from decimal import Decimal, InvalidOperation
from .binance_executor import RiskBlocked

class AwaitingPrice(RiskBlocked):
    pass

def positive(v):
    try:
        n=Decimal(str(v))
        if n.is_finite() and n>0:
            return n
    except (InvalidOperation, ValueError,TypeError):
        pass
    return None

def price(ex, receipt, side):
    qty=positive(receipt.get('executedQty'))
    if not qty or receipt.get('side',side)!=side or receipt.get('symbol',ex.symbol)!=ex.symbol:
        raise RiskBlocked('成交品种、数量或方向不匹配')
    avg=positive(receipt.get('avgPrice'))
    if avg:
        return float(avg)
    oid=receipt.get('orderId')
    cid=receipt.get('clientOrderId')
    if not cid and not oid:
        raise AwaitingPrice("待核实原成交编号")
    try:
        if cid:
            row=ex.query_order(cid)
        else:
            row=ex._request('GET','/fapi/v1/order',{'symbol':ex.symbol,'orderId':oid},signed=True)
    except Exception as exc:
        raise AwaitingPrice("等待查询原成交") from exc
    if (row.get('symbol')!=ex.symbol or row.get('side')!=side
            or (oid and str(row.get('orderId'))!=str(oid))
            or (cid and row.get('clientOrderId')!=cid)):
        raise RiskBlocked("查单与回执不匹配")
    if (positive(row.get('executedQty'))!=qty or
            row.get('status') not in ('FILLED','CANCELED','EXPIRED','EXPIRED_IN_MATCH')):
        raise AwaitingPrice("等待原订单成交量确认")
    avg=positive(row.get('avgPrice'))
    if avg:
        return float(avg)
    oid=row.get('orderId')
    if not oid:
        raise AwaitingPrice("原订单暂缺编号")
    try:
        fills=ex._request('GET','/fapi/v1/userTrades',{'symbol':ex.symbol,'orderId':oid,'limit':1000},signed=True)
    except Exception as exc:
        raise AwaitingPrice("等待获取逐笔成交") from exc
    seen=set()
    total=value=Decimal(0)
    for t in fills:
        if str(t.get("orderId"))!=str(oid):
            continue
        n,px=positive(t.get("qty")),positive(t.get("price"))
        if (not n or not px or t.get('symbol')!=ex.symbol or t.get('side')!=side or
                t.get('id') is None or str(t['id']) in seen):
            raise RiskBlocked('逐笔成交重复或不匹配')
        seen.add(str(t['id']))
        total+=n
        value+=n*px
    if total!=qty:
        raise AwaitingPrice("逐笔成交量尚不完整")
    return float(value/total)
