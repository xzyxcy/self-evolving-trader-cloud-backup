"""Account income and project exit orders. No exchange requests or credentials in output."""
from contextlib import closing
from decimal import Decimal
import sqlite3
import time

EXIT_KINDS = {'平仓','部分止盈','保护止损','换密钥平仓'}
COLUMNS = {'REALIZED_PNL':'realized','COMMISSION':'commission','FUNDING_FEE':'funding'}


def amount(value):
    v = Decimal(str(value))
    if not v.is_finite():
        raise ValueError('invalid ledger amount')
    return v


def reader(path):
    db=sqlite3.connect(path.resolve(strict=True).as_uri()+'?mode=ro', uri=True, timeout=2)
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return db


def read_income(path, owner, now):
    events, other = {}, set()
    with closing(reader(path)) as db:
        cover = db.execute('SELECT start,end FROM coverage WHERE owner=?',(owner,)).fetchone()
        if not cover:
            return None,None,[],[]
        start,end=cover
        end=min(now,end)
        for sym,ts,kind,coin,value in db.execute(
                'SELECT symbol,ts,kind,asset,amount FROM income WHERE owner=? AND ts BETWEEN ? AND ? ORDER BY ts,symbol',
                (owner,start,end)):
            if kind not in COLUMNS:continue
            if coin!='USDT':
                if amount(value):other.add(coin or '?')
                continue
            event=events.setdefault((ts,sym),dict.fromkeys(COLUMNS.values(),Decimal(0)))
            event[COLUMNS[kind]]+=amount(value)
    return start,end,[dict(t=ts,symbol=sym or '其他',**{k:float(v) for k,v in values.items()})
                     for (ts,sym),values in events.items()],sorted(other)


def read_orders(path, owner, start, end):
    groups={}
    with closing(reader(path)) as db:
        for sym,order,ts,side,kind,price,qty,gross,fee,asset in db.execute(
                '''SELECT symbol,order_id,ts,side,kind,price,qty,pnl,fee,asset FROM fills
                   WHERE owner=? AND ts<=? ORDER BY ts,length(trade_id),trade_id''',(owner,end)):
            if kind not in EXIT_KINDS:continue
            if side not in ('BUY','SELL') or not order or amount(qty)<=0 or amount(price)<=0:
                raise ValueError('invalid closing fill')
            row=groups.setdefault((sym,order),dict(t=ts,symbol=sym,side=side,kind=kind,
                quantity=Decimal(0),notional=Decimal(0),pnl=Decimal(0),fee=Decimal(0),missing=False))
            if (row['side'],row['kind'])!=(side,kind):raise ValueError('mismatched fills')
            row['t']=ts
            row['quantity']+=amount(qty)
            row['notional']+=amount(qty)*amount(price)
            row['pnl']+=amount(gross)
            if asset=='USDT':row['fee']+=amount(fee)
            elif amount(fee):row['missing']=True
    result=[]
    for r in groups.values():
        if r['t']<start:continue
        result.append(dict(symbol=r['symbol'],t=r['t'],side=r['side'],kind=r['kind'],
            qty=float(r['quantity']),price=float(r['notional']/r['quantity']),
            pnl=float(r['pnl']),fee=None if r['missing'] else float(r['fee']),
            net=None if r['missing'] else float(r['pnl']-r['fee'])))
    return sorted(result,key=lambda r:r['t'])


def identity():
    from web import trading_config, demo_fills
    cfg=trading_config.load()
    mode=cfg.get('mode')
    if mode not in ('demo','live'):return 'paper',None,None
    pair=cfg.get(mode) or {}
    key=pair.get('api_key')
    if not key or not pair.get('api_secret'):return mode,None,None
    return mode,mode+':'+demo_fills.account(key),demo_fills.owner_for(mode,key)


def report():
    from web import asset_summary, demo_fills
    now=int(time.time()*1000)
    mode,owner,project=identity()
    result=dict(version=1,updated=now,mode=mode,configured=bool(owner))
    if not owner:return result
    start,end,events,others=read_income(asset_summary.DB,owner,now)
    orders=[]
    warning=project in demo_fills.receipt_errors
    if end:
        try:
            orders=read_orders(demo_fills.DB,project,start,end)
        except (sqlite3.Error,ArithmeticError,ValueError,OSError):
            warning=True
    if (mode,owner,project)!=identity():raise ValueError('active account changed')
    return dict(result,start=start,end=end,events=events,orders=orders,other_assets=others,sync_warning=warning)
