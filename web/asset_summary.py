"""Read-only Binance balances and income, with local coverage and project-fill statistics."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import logging
import sqlite3
import threading
import time

from . import demo_fills
from .binance_executor import BinanceExecutor, ExecutorConfig

DB = Path(__file__).resolve().parents[1] / 'data' / 'asset_income.sqlite3'
TZ = timezone(timedelta(hours=8))
DAY = 86_400_000
TYPES = {'REALIZED_PNL', 'COMMISSION', 'FUNDING_FEE'}
EXIT = {'平仓', '部分止盈', '保护止损', '换密钥平仓'}
log = logging.getLogger(__name__)
_lock = threading.Lock()
_owners = {}


def now_ms():
    return int(time.time()*1000)


def number(value):
    value=Decimal(str(value))
    if not value.is_finite():raise ValueError('Invalid exchange amount')
    return value


_db_init_lock = threading.Lock()
_db_initialized = False


def database():
    global _db_initialized
    DB.parent.mkdir(parents=True,exist_ok=True)
    if not DB.exists():DB.touch(mode=0o600,exist_ok=True)
    c=sqlite3.connect(DB,timeout=10)
    c.execute('PRAGMA busy_timeout=10000')
    if not _db_initialized:
        with _db_init_lock:
            if not _db_initialized:
                c.execute('PRAGMA journal_mode=WAL')
                c.execute('''CREATE TABLE IF NOT EXISTS income(owner TEXT, kind TEXT, ref TEXT, symbol TEXT,
                          asset TEXT, amount TEXT, ts INTEGER, PRIMARY KEY(owner, kind, ref))''')
                c.execute('CREATE INDEX IF NOT EXISTS by_time ON income(owner,ts)')
                c.execute('CREATE TABLE IF NOT EXISTS coverage(owner TEXT PRIMARY KEY, start INTEGER, end INTEGER)')
                c.commit()
                _db_initialized = True
    return c


def income_rows(ex, start, end, *, remaining):
    if remaining[0]<=0:raise RuntimeError('Income page budget exceeded')
    remaining[0]-=1
    rows=ex._request('GET','/fapi/v1/income',{'startTime':start,'endTime':end,'limit':1000},signed=True)
    if len(rows)>=1000:
        if end<=start:raise RuntimeError('Income too dense to establish coverage')
        middle=(start+end)//2
        return income_rows(ex,start,middle,remaining=remaining)+income_rows(ex,middle+1,end,remaining=remaining)
    return [(r['incomeType'],str(r['tranId']),r.get('symbol',''),r['asset'],str(number(r['income'])),int(r['time']))
            for r in rows if r['incomeType'] in TYPES and start<=int(r['time'])<=end]


def synchronize(ex, owner, end):
    with closing(database()) as c:
        previous=c.execute('SELECT start,end FROM coverage WHERE owner=?',(owner,)).fetchone()
    # The exchange documents three months of retention; use 88 days as a conservative floor.
    available=end-88*DAY
    start=max(available, previous[1]-DAY) if previous else available
    records=[]
    remaining=[53]
    for left in range(start,end+1,7*DAY):
        records.extend(income_rows(ex,left,min(end,left+7*DAY-1),remaining=remaining))
    coverage=previous[0] if previous and start<=previous[1]+1 else start
    with closing(database()) as c, c:
        c.executemany('INSERT OR REPLACE INTO income VALUES(?,?,?,?,?,?,?)',[(owner,*r) for r in records])
        c.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?)',(owner,coverage,end))


def current_realized(p, rows):
    qty=number(p['quantity'])
    side='BUY' if p['side']=='long' else 'SELL'
    opened=reduced=value=profit=Decimal(0)
    order=None
    for row in rows:
        if order is not None and row['order_id']!=order: break
        n=number(row['qty'])
        if row['kind']=='开仓' and row['side']==side:
            order=row['order_id']
            opened+=n
            value+=n*number(row['price'])
        elif order is None and row['kind']=='部分止盈' and row['side']!=side:
            reduced+=n
            profit+=number(row['pnl'])
        else: break
    if opened-reduced==qty and opened and abs(value/opened-number(p['entry']))<=Decimal('0.0000001'):
        return float(profit)
    return None


def live_state(ex):
    account=ex.account()
    balance={field:float(number(account[field])) if account.get(field) not in ('',None) else None
             for field in ('totalWalletBalance','totalMarginBalance','availableBalance','totalUnrealizedProfit')}
    detail=[]
    for p in ex.all_positions():
        qty=number(p['positionAmt'])
        if not qty:continue
        detail.append(dict(symbol=p['symbol'],side='long' if qty>0 else 'short',quantity=float(abs(qty)),
                           entry=float(number(p['entryPrice'])),mark=float(number(p['markPrice'])),
                           pnl=float(number(p['unRealizedProfit'])),notional=float(abs(number(p['notional'])))))
    return dict(balance=balance,positions=detail,as_of=now_ms())


def win_stats(rows, start, end):
    groups={}
    for sym,order,kind,pnl,fee,asset,ts in rows:
        k=(sym,order)
        bucket=groups.setdefault(k,dict(ts=0,kind=kind,pnl=Decimal(0),unpriced=False))
        bucket['ts']=max(ts,bucket['ts'])
        bucket['pnl']+=number(pnl)-(number(fee) if asset=='USDT' else 0)
        bucket['unpriced'] |= asset!='USDT' and number(fee)!=0
    selected=[r for r in groups.values() if start<=r['ts']<=end]
    closed=[r for r in selected if r['kind'] in EXIT]
    countable=[r['pnl'] for r in closed if not r['unpriced']]
    wins=sum(p>0 for p in countable)
    return dict(orders=len(selected),closing_orders=len(closed),wins=wins,
                losses=sum(p<0 for p in countable),flat=sum(p==0 for p in countable),
                excluded=len(closed)-len(countable),win_rate=round(100*wins/len(countable),2) if countable else None)


def report(owner, demo_owner, start_end, now):
    with closing(database()) as db:
        coverage=db.execute('SELECT start,end FROM coverage WHERE owner=?',(owner,)).fetchone()
        income=db.execute('SELECT kind,symbol,asset,amount,ts FROM income WHERE owner=? AND ts>=? AND ts<=?',
                          (owner,max(coverage[0],start_end['year']),min(coverage[1],now))).fetchall() if coverage else []
    fills=[]
    if demo_owner:
        with demo_fills.db() as db:
            fills=db.execute('SELECT symbol,order_id,kind,pnl,fee,asset,ts FROM fills WHERE owner=? AND ts>=?',
                             (demo_owner,start_end['year']-DAY)).fetchall()
    income_by=defaultdict(list)
    fills_by=defaultdict(list)
    for r in income:
        if r[1]:income_by[r[1]].append(r)
    for r in fills:fills_by[r[0]].append(r)
    def view(rows, project):
        result={}
        for period,start in start_end.items():
            totals=defaultdict(Decimal);other=set()
            for k,_,asset,amount,ts in rows:
                if ts<start:continue
                if asset=='USDT':totals[k]+=number(amount)
                else:other.add(asset)
            result[period]=dict(net=float(sum(totals.values())),realized=float(totals['REALIZED_PNL']),
                                funding=float(totals['FUNDING_FEE']),commission=float(totals['COMMISSION']),
                                complete=bool(coverage and coverage[0]<=start),other_assets=sorted(other),
                                project=win_stats(project,start,now) if demo_owner else None)
        return result
    return dict(coverage_start=coverage[0] if coverage else None, income_as_of=coverage[1] if coverage else None,
                account_periods=view(income,fills),
                symbols={sym:view(income_by[sym],fills_by[sym]) for sym in sorted(income_by.keys()|fills_by.keys())})


def equity_history(owner, data=None):
    with closing(database()) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS equity_samples(
            owner TEXT NOT NULL, minute INTEGER NOT NULL, ts INTEGER NOT NULL,
            equity REAL NOT NULL, PRIMARY KEY(owner, minute))""")
        if data is not None:
            value = data['balance']['totalMarginBalance']
            if value is not None:
                ts = data['as_of']
                db.execute('INSERT OR REPLACE INTO equity_samples VALUES(?,?,?,?)',
                           (owner, ts // 60000, ts, value))
            return
        # Return one observed closing value per five-minute interval over the last day.
        return db.execute("""SELECT ts,equity FROM equity_samples WHERE owner=? AND ts>=?
                             GROUP BY minute / 5 HAVING ts=max(ts) ORDER BY ts""",
                          (owner, now_ms()-DAY)).fetchall()


def _refresh(config, owner, slot, fetch_income):
    ex=None
    try:
        ex=BinanceExecutor(config)
        data=live_state(ex)
        try:
            with demo_fills.db() as db:
                for p in data['positions']:
                    rows=db.execute("""SELECT order_id,kind,side,price,qty,pnl FROM fills
                        WHERE owner=? AND symbol=? ORDER BY ts DESC,length(trade_id) DESC,trade_id DESC LIMIT 1000""",
                        (demo_fills.owner_for(config.mode,config.api_key),p['symbol']))
                    p['booked']=current_realized(p, rows)
        except Exception:
            log.warning("持仓减仓明细暂不可用")
        try:
            equity_history(owner, data)
        except sqlite3.Error:
            log.exception('Could not persist equity sample')
        with _lock:slot.update(data=data,account_error=False)
    except Exception as exc:
        with _lock:slot['account_error']=True
        log.warning('Asset balance unavailable (%s)',type(exc).__name__)
    try:
        if fetch_income and ex:
            synchronize(ex,owner,now_ms())
            with _lock:slot.update(income_next=time.monotonic()+300,income_error=False)
    except Exception as exc:
        with _lock:slot.update(income_next=time.monotonic()+90,income_error=True)
        log.warning('Asset income unavailable (%s)',type(exc).__name__)
    finally:
        if ex:ex.close()
        with _lock:slot.update(running=False,next=time.monotonic()+(20 if slot.get("account_error") else 2))


def _schedule():
    cfg=ExecutorConfig.from_env()
    if cfg.mode not in {'demo','live'} or not cfg.api_key or not cfg.api_secret:
        return cfg,None,None,{}
    key=demo_fills.account(cfg.api_key)
    owner=cfg.mode+':'+key
    t=time.monotonic()
    with _lock:
        slot=_owners.setdefault(owner,{})
        if not slot.get('running') and t>=slot.get('next',0):
            slot['running']=True
            threading.Thread(target=_refresh,args=(cfg,owner,slot,t>=slot.get('income_next',0)),daemon=True).start()
        snapshot=dict(slot)
    return cfg,owner,key,snapshot


def worker(stop):
    while not stop.is_set():
        try:
            _schedule()
        except Exception as exc:
            log.warning('Asset synchronization unavailable (%s)',type(exc).__name__)
        stop.wait(60)


def status(markets=()):
    cfg,owner,key,snapshot=_schedule()
    if not owner:return {'configured':False,'mode':cfg.mode}
    now=datetime.now(TZ)
    today=now.replace(hour=0,minute=0,second=0,microsecond=0)
    periods={'month':int(today.replace(day=1).timestamp()*1000),
             'year':int(today.replace(day=1,month=1).timestamp()*1000)}
    stats=report(owner,demo_fills.owner_for(cfg.mode,cfg.api_key),periods,now_ms())
    return dict(configured=True,mode=cfg.mode,market_symbols=sorted(set(markets)),
                equity_curve=equity_history(owner), account=snapshot.get('data'),refreshing=bool(snapshot.get('running')),
                account_error=bool(snapshot.get('account_error')),income_error=bool(snapshot.get('income_error')),
                project_sync_warning=demo_fills.owner_for(cfg.mode,cfg.api_key) in demo_fills.receipt_errors,**stats)
