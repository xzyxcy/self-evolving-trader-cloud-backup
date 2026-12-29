"""Cloud PnL display only. Never writes the fill/income stores or sends an order."""
import json
import os
import math
import re
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from decimal import Decimal

from . import profit as ledger

def now():
    return int(time.time()*1000)

def value(v):
    return isinstance(v,(float,int)) and not isinstance(v,bool) and math.isfinite(v)

def enrich(account, marks, current):
    # Use the venue position as the anchor. Reprice the remaining quantity, never the original size.
    if not account:return None
    rows=[]
    for base in account.get('positions',[]):
        p=dict(base,stream=False,mark_at=account['as_of'])
        hit=marks.get(base['symbol'])
        if hit:
            ts,mark=hit
            if (value(mark) and mark>0 and -1000<=current-ts<=3200 and ts>=account['as_of']
                    and base['side'] in ('long','short') and base['symbol'].endswith('USDT')
                    and all(value(base.get(k)) for k in ('pnl','mark','quantity','entry'))
                    and base['quantity']>0 and base['mark']>0 and base['entry']>0):
                sign=1 if base['side']=='long' else -1
                # Only extrapolate when the USDT linear contract formula agrees with Binance.
                model=(base['mark']-base['entry'])*base['quantity']*sign
                if abs(model-base['pnl'])<=max(.001,abs(model)*1e-6):
                    p.update(mark=mark,mark_at=ts,stream=True,
                             pnl=round(base['pnl']+sign*base['quantity']*(mark-base['mark']),8))
        rows.append(p)
    return dict(as_of=account['as_of'],balance=account.get('balance',{}),positions=rows)

class Marks:
    def __init__(self,stop):
        self.stop=stop
        self.target=None
        self.quotes={}
        self.lock=threading.Lock()
    def select(self,key,symbols):
        wanted=(key,tuple(sorted({s for s in symbols if re.fullmatch('[A-Z0-9]{2,28}USDT',s)})))
        with self.lock:
            if self.target!=wanted:
                self.target=wanted
                self.quotes.clear()
            return dict(self.quotes)
    def run(self):
        import websocket
        delay=1
        while not self.stop.is_set():
            target=self.target
            if not target or not target[1]:
                self.stop.wait(.4)
                continue
            key,symbols=target
            host={'demo':'demo-fstream.binance.com','live':'fstream.binance.com'}[key[0]]
            url='wss://'+host+'/market/stream?streams='+'/'.join(s.lower()+'@markPrice@1s' for s in symbols)
            w=None
            try:
                w=websocket.create_connection(url,timeout=5)
                while not self.stop.is_set() and self.target==target:
                    a=json.loads(w.recv())['data']
                    t,s,m=int(a['E']),a['s'],float(a['p'])
                    if a.get('e')!='markPriceUpdate' or s not in symbols or not math.isfinite(m) or m<=0:continue
                    with self.lock:
                        if self.target==target and t>self.quotes.get(s,(0,))[0]:
                            self.quotes[s]=(t,m)
                    delay=1
            except Exception:
                self.stop.wait(delay)
                delay=min(delay*2,30)
            finally:
                if w:
                    try:w.close()
                    except Exception:pass

def tail(key,start,end):
    from . import asset_summary as a, demo_fills as f
    from .binance_executor import BinanceExecutor,ExecutorConfig
    cfg=ExecutorConfig.from_env()
    if (cfg.mode not in ('demo','live') or not cfg.api_key or not cfg.api_secret or
        (cfg.mode,cfg.mode+':'+f.account(cfg.api_key),f.owner_for(cfg.mode,cfg.api_key))!=key):
        raise ValueError('account changed')
    # GET only, one shared exchange request per refresh. Capped catch-up, independent of viewer count.
    with closing(BinanceExecutor(cfg)) as ex:
        rows=a.income_rows(ex,start,end,remaining=[1])
    return key,start,end,rows

def merge_income(path,key,overlay,ts):
    # Fill times have milliseconds. Income often reports the same event rounded down to seconds.
    with closing(ledger.reader(path)) as db:
        cover=db.execute('SELECT start,end FROM coverage WHERE owner=?',(key[1],)).fetchone()
        if not cover:return None,None,[],[],Counter()
        start,end=cover
        end=min(ts,end)
        by_id={(k,ref):(s,t,k,coin,amt) for k,ref,s,coin,amt,t in db.execute(
            'SELECT kind,ref,symbol,asset,amount,ts FROM income WHERE owner=? AND ts BETWEEN ? AND ?',
            (key[1],start,end))}
    if overlay and overlay[0]==key and overlay[1]<=end+1:
        _,left,right,rows=overlay
        end=max(end,min(ts,right))
        for k,ref,s,coin,amt,t in rows:
            if max(start,left)<=t<=min(right,ts):
                by_id[(k,str(ref))]=(s,t,k,coin,amt)
    grouped,other,receipts={},set(),Counter()
    for s,t,k,coin,amt in by_id.values():
        if k not in ledger.COLUMNS:continue
        n=ledger.amount(amt)
        if coin!='USDT':
            if n:other.add(coin or '?')
            continue
        if t>=ts-900000:receipts[(s,t//1000,k,n)]+=1
        item=grouped.setdefault((t,s or '其他'),dict.fromkeys(ledger.COLUMNS.values(),Decimal(0)))
        item[ledger.COLUMNS[k]]+=n
    events=[dict(t=t,symbol=s,**{k:float(n) for k,n in vals.items()})
            for (t,s),vals in sorted(grouped.items())]
    return start,end,events,sorted(other),receipts

def recent_fills(path,project,ts):
    with closing(ledger.reader(path)) as db:
        return db.execute('SELECT symbol,ts,pnl,fee,asset FROM fills WHERE owner=? AND ts>=? ORDER BY ts',
                          (project,ts-900000)).fetchall()

def awaiting(rows,receipts,end):
    pool=receipts.copy()
    for s,t,gross,fee,asset in rows:
        if not end or t>end:return True
        for kind,n in [('REALIZED_PNL',ledger.amount(gross)),('COMMISSION',-ledger.amount(fee) if asset=='USDT' else Decimal(0))]:
            if not n:continue
            k=(s,t//1000,kind,n)
            if pool[k]<=0:return True
            pool[k]-=1
    return False

def build(key,overlay,ts,rows):
    from . import asset_summary as a, demo_fills as f
    start,end,events,others,receipts=merge_income(a.DB,key,overlay,ts)
    orders=ledger.read_orders(f.DB,key[2],start or 0,ts)
    return dict(version=1,mode=key[0],configured=True,updated=ts,start=start,end=end,events=events,
                orders=orders,other_assets=others,latest_fill=max((r[1]for r in rows),default=0),
                pending=awaiting(rows,receipts,end),sync_warning=key[2] in f.receipt_errors)

def native_account(key):
    from .asset_summary import _schedule
    cfg,owner,_,slot=_schedule()
    if owner!=key[1]:raise ValueError('different account')
    return slot.get('data'),bool(slot.get('account_error'))

def fingerprint(a):
    if not a:return None
    return (a['balance'].get('totalWalletBalance'),
            tuple(sorted((r['symbol'],r['side'],r['quantity'],r['entry']) for r in a['positions'])))

class Feed:
    def __init__(self,stop,account=native_account,sink=None):
        self.stop,self.account,self.sink=stop,account,sink
        self.marks=Marks(stop)
        self.key=None
        self.cache={}
        self.overlay=None
        self.next_pull=0
        self.guard=0
        self.refresh_after=0
        self.pulling=False
        self.last_income=None
        self.last_fills=None
        self.last_balance=None
        self.last_build=0
        self.generation=0
        self.changed=0
        self.rev=''
    def refresh(self,key,left,right,num):
        try:
            result=tail(key,left,right)
            if self.generation==num:
                self.overlay=result
                self.next_pull=right+30000
        except Exception:
            if self.generation==num:
                self.next_pull=self.guard=now()+60000
        finally:self.pulling=False
    def publish(self,which,data):
        if self.sink:self.sink(which,data)
        self.cache[which]=data
    def reset(self,key):
        self.generation+=1
        self.key=key
        self.last_fills=self.last_balance=self.last_income=self.overlay=None
        self.changed=self.refresh_after=self.guard=self.next_pull=self.last_build=0
        self.marks.select(key,[])
        empty=dict(version=1,mode=key[0],configured=False,updated=now())
        self.publish('pulse',empty)
        self.publish('profit',empty)
    def step(self):
        from . import demo_fills as f
        key=ledger.identity()
        if os.getenv("ENTRY_SIGNAL_DIR"):
            from web.entry_reports import signal
            signal(key)
        if key!=self.key:self.reset(key)
        if not key[1]:return
        a,err=self.account(key)
        ts=now()
        quotes=self.marks.select(key,[r['symbol']for r in (a or {}).get('positions',[])])
        fp=fingerprint(a)
        rows=recent_fills(f.DB,key[2],ts)
        if (fp and self.last_balance and fp!=self.last_balance) or (self.last_fills is not None and self.last_fills!=rows):
            self.changed=ts
        if fp:self.last_balance=fp
        report=self.cache.get('profit',{})
        overlay=self.overlay
        if (not report.get('rev') or ts-self.last_build>=10000 or self.last_fills!=rows
                or overlay is not self.last_income):
            r=build(key,overlay,ts,rows)
            self.last_fills=rows
            self.last_build=ts
            self.last_income=overlay
            if ledger.identity()!=key:return self.reset(ledger.identity())
            if any(r[k]!=report.get(k)for k in r if k!='updated') or not report.get('rev'):
                self.rev=uuid.uuid4().hex
            r['rev']=self.rev
            self.publish('profit',r)
            report=r
        end=report.get('end') or 0
        due=ts>=self.next_pull or report['pending'] or self.changed>end
        if due and end and ts-end<3600000 and ts>=self.guard and not self.pulling:
            self.guard=ts+(30000 if report['pending'] and ts-max(self.changed,report['latest_fill'])>=60000 else 5000)
            self.pulling=True
            threading.Thread(target=self.refresh,args=(key,max(report['start'],end-600000),ts,self.generation),
                             daemon=True,name='read-profit-income').start()
        if ledger.identity()!=key:return self.reset(ledger.identity())
        self.publish('pulse',dict(version=1,updated=ts,mode=key[0],configured=True,rev=self.rev,
            pending=bool(report['pending'] or self.changed>end or not end),
            account_error=err,account=enrich(a,quotes,ts)))
    def run(self):
        threading.Thread(target=self.marks.run,daemon=True,name='profit-mark-stream').start()
        while not self.stop.is_set():
            t=time.monotonic()
            try:self.step()
            except Exception:
                for k in ('pulse','profit'):
                    try:self.publish(k,dict(error=True,updated=now()))
                    except Exception:pass
                self.stop.wait(2)
            self.stop.wait(max(.1,1-(time.monotonic()-t)))

def start(app):
    stop=threading.Event()
    feed=Feed(stop)
    app.state.profit_feed=feed
    threading.Thread(target=feed.run,daemon=True,name='profit-live').start()
