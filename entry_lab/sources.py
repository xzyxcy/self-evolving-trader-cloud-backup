"""Read-only collector. A ledger fingerprint, not a credential, pins the Demo project."""
import hashlib, gzip, json, re, time, math, sqlite3
from pathlib import Path
from contextlib import closing
from decimal import Decimal as D
from engine import RULES,rounding
ROOT=Path('/episodes')
DB=Path('/receipts/demo_fills.sqlite3')
BIRTH=0
def fp(v):return hashlib.sha256(v.encode()).hexdigest()
def ident(v):return fp(v)[:24]
def read(p):
    if p.is_symlink() or p.stat().st_size>32*1024*1024:raise ValueError('invalid record')
    if p.suffix=='.gz':
        with gzip.open(p) as f:return json.loads(f.read(32*1024*1024))
    return json.loads(p.read_bytes())
def tag(eid):return hashlib.sha1(eid.encode()).hexdigest()[:10]
def safe_symbol(s):return isinstance(s,str) and re.fullmatch('[A-Z0-9]{1,18}USDT',s)
def ledger(seed):
    found={}
    # Open existing receipt DB only. No keys, no exchange client.
    with closing(sqlite3.connect(DB.as_uri()+'?mode=ro'+('&immutable=1' if not Path(str(DB)+'-wal').exists() else ''),uri=True,timeout=1)) as con:
        con.execute('PRAGMA query_only=ON');con.execute('BEGIN')
        orders=con.execute("""SELECT j.owner,j.symbol,j.client,j.ref,j.done,d.created FROM jobs j
            JOIN demo_intents d USING(owner,symbol,client,kind,algo)
            WHERE j.kind='开仓' AND j.algo=0 AND d.created>=?
            AND length(j.client)=32 ORDER BY d.created DESC LIMIT 4000""",(BIRTH,)).fetchall()
        for owner,sym,cid,ref,done,created in orders:
            if fp(owner)!=seed['pin'] or not safe_symbol(sym) or not re.fullmatch('set-open-[a-f0-9]{10}-[a-f0-9]{12}',cid):continue
            ticks=con.execute("SELECT ts,price,qty FROM fills WHERE owner=? AND symbol=? AND order_id=? AND kind='开仓' ORDER BY ts",(owner,sym,ref)).fetchall()
            amount=sum(D(q) for _,_,q in ticks)
            px=float(sum(D(q)*D(p) for _,p,q in ticks)/amount) if amount else None
            key=ident(cid)
            found[key]=dict(symbol=sym,created=created,tag=cid.split('-')[2],done=bool(done),filled=float(amount),
                           average=px,fill_time=ticks[0][0]//1000 if ticks else None)
    return found

def orderfiles(seed):
    resting={}; reverse={}
    for p in list(ROOT.glob('.active_m*.resting'))+list(ROOT.glob('.active_m*.reversal')):
        try:
            j=read(p)
            if fp(j['owner'])!=seed['pin']:continue
            if p.suffix=='.resting' and j.get('oid'):resting[ident(j['client'])]=j
            elif p.suffix=='.reversal' and j.get('entry_id') and j.get('stage') in ('entry_sent','monitor','pending'):
                reverse[j['new']]=j
        except (KeyError,ValueError,OSError):pass
    return resting,reverse
def episode(raw):
    if 'runner' in raw:
        if raw.get('analysis_source')!='fapi.binance.com':return None
        source,sym,iv=raw['market']
        if source!='binance' or not raw.get('ep'):return None
        return raw['runner']['episode_id'],sym,iv,raw['ep']['steps']
    if (raw.get('meta')or{}).get('source')!='binance_live':return None
    return raw['episode_id'],raw['symbol'],raw['meta']['interval'],raw['steps']
def sec(iv):return {'15m':900,'5m':300,'30m':1800,'1h':3600,'1m':60}.get(iv)
def snapshot(eid,sym,iv,s,o,key,created,qty,meta,seed,px=None,expiry=None,sl=None):
    tf=sec(iv)
    z=s['extra'];trace=z.get('trace') or {}
    if not tf or not safe_symbol(sym) or z.get('manual') or not z.get('applied'):raise ValueError('非自动策略或周期不支持')
    if not meta:raise ValueError('等待交易精度')
    cost=trace.get('entry_cost_bps') or {}
    anchor=int(s['t'])+tf
    if not anchor<=created<anchor+tf:raise ValueError('订单与信号时间不一致')
    buy=o['side']=='buy'
    limit=o['kind']=='limit'
    signal=o.get('signal_cycle') or o.get('cycle')
    if signal not in ('极速上涨','极速下跌','上涨通道','下跌通道','震荡区间'):raise ValueError('形态缺失')
    entry=rounding(float(o['entry']),meta['tick'],not buy if limit else buy)
    if px and abs(entry-float(px))>1e-7:raise ValueError('实际挂价不匹配')
    stop=rounding(float(o['sl']),meta['tick'],buy)
    if sl and abs(stop-float(sl))>1e-7:raise ValueError('订单保护价不匹配')
    if not all(k in cost for k in ('total','taker','spread','slippage','funding','bid','ask')):raise ValueError('缺少冻结成本')
    bps={k:float(cost[k]) for k in ('taker','spread','slippage','funding','total')}
    rules=dict(RULES,wait={'1m':10,'5m':8,'15m':6,'30m':6,'1h':2}[iv],min_sl_atr=3. if tf<=300 else 2.5)
    start=int(created)
    x=dict(id=key,episode=eid,symbol=sym,iv=iv,sec=tf,signal=anchor,start=start,
           expires=int(expiry or anchor+rules['wait']*tf),entry=entry,sl=stop,tp1=float(o['tp1']),tp2=float(o['tp2']),
           qty=float(qty) if qty else None,side=o['side'],kind=o['kind'],cycle=signal,
           spot=float(cost['ask' if buy else 'bid']),atr=float(o.get('signal_atr')or o.get('atr')or 0),
           cost=bps['total'],bps=bps,rules=rules,backfill=start<seed['captured'],terminal=False,actual='待对账',**meta)
    if x['qty'] is not None and (not math.isfinite(x['qty']) or x['qty']<=0):raise ValueError('无效委托量')
    if not all(math.isfinite(x[k]) and x[k]>0 for k in ('entry','sl','tp1','tp2','atr','spot','tick','lot')) or not all(math.isfinite(v) and v>=0 for v in bps.values()):raise ValueError('无效价格或成本')
    if x['side'] not in ('buy','sell') or x['kind'] not in ('limit','stop') or x['expires']<=start:raise ValueError('挂单参数异常')
    return x
def from_order(key,f,steps,eid,iv,meta,seed,j):
    h=seed['orders'].get(key,{})
    start=int(h['time']/1000) if h else f['created']
    qty=h.get('origQty') or j.get('qty')
    if h and h['symbol']!=f['symbol']:raise ValueError('订单品种不一致')
    when=sec(iv)
    if not when:raise ValueError('未知周期')
    matches=[]
    for s in steps:
        z=s.get('extra')or{}
        if ident(str(z.get('venue_client_id','')))==key:qty=z.get('requested_qty') or qty
        o=s.get('pending')or{}
        if (s.get('decision')or{}).get('action')=='place_limit' and z.get('applied') and o.get('kind')=='limit' and s['t']+when<=start<s['t']+2*when:
            matches.append((s,o))
    if len(matches)!=1:raise ValueError('缺少唯一的原挂单快照')
    s,o=matches[0]
    if h and h['side'].lower()!=o['side']:raise ValueError('方向不一致')
    return snapshot(eid,f['symbol'],iv,s,o,key,start,qty,meta,seed,h.get('price')or j.get('entry'),
                h.get('goodTillDate',0)//1000 or j.get('expires'),j.get('sl'))
def reconcile(x,f,h,now,rest):
    x.pop('problem',None)
    x.update(filled=f['filled'],average=f['average'],fill_time=f['fill_time'])
    final=h and h['status'] in ('FILLED','CANCELED','EXPIRED','EXPIRED_IN_MATCH')
    if rest:x['seen']=now
    if not f['done'] and not final:
        if now>x['expires']+600:x.update(actual='未核实',terminal=True,problem='等待终态超时，排除学习')
        return
    if final and abs(float(h['executedQty'])-f['filled'])>1e-9:
        x.update(terminal=True,actual='未核实',problem='历史回报数量不同');return
    qty=x.get('qty')
    x['actual']='未成交' if not f['filled'] else ('成交量待核' if not qty else '全成交' if abs(f['filled']-qty)<1e-9 else '部分成交')
    x['terminal']=True
    if not qty:x['problem']='未保存原申请数量'
    if qty and f['filled']>qty+1e-9:x['problem']='成交量超过申请量'
    if f['fill_time'] and (f['fill_time']<x['start']-2 or f['fill_time']>x['expires']+2):x['problem']='成交时间越界'
    if not f['filled']:
        t=h['updateTime']//1000 if final else x.setdefault('terminal_seen',now)
        if t<x['expires']-2 or (not final and x.get('seen',0)<x['expires']-30):
            x['problem']='提前撤改或缺少到期确认'
        if t<x['expires']-2:
            x['cancel_at']=t
            x['cancel_seen']=not final
    elif qty and f['average'] and abs(f['average']-x['entry'])>x['tick']+1e-9:
        x['problem']='原单实际均价与模拟挂价偏差超过一档'
def scan(seed,meta,cases,now):
    db=ledger(seed);rest,rev=orderfiles(seed)
    missing={};need={}
    for k,f in db.items():
        if k not in cases:need.setdefault(f['tag'],[]).append(k)
    files=[p for p in ROOT.glob('live_m*.json')if tag(p.stem) in need]
    files+=list(ROOT.glob('.active_m*.json.gz'))
    for p in files:
        try:
            y=episode(read(p))
            if not y:continue
            eid,sym,iv,steps=y
            if not safe_symbol(sym) or not sec(iv):continue
        except (OSError,KeyError,TypeError,ValueError,EOFError):continue
        for k in need.get(tag(eid),[]):
            f=db[k]
            if f['symbol']!=sym or k in cases:continue
            try:cases[k]=from_order(k,f,steps,eid,iv,meta.get(sym),seed,rest.get(k,{}))
            except ValueError as err:missing[k]=str(err) if re.fullmatch('[\u4e00-\u9fff]+',str(err)) else '订单参数不完整'
            except (KeyError,TypeError,IndexError,ArithmeticError):missing[k]='订单上下文不完整'
        # Locally triggered breakouts have no exchange GTD receipt at signal time.
        # Model them as observations only, never as proof for a live reference.
        if p.suffix!='.gz' or sym not in meta:continue
        for s in steps[-5:]:
            o=s.get('pending')or{}
            if (s.get('decision')or{}).get('action')!='place_stop' or o.get('kind')!='stop':continue
            anchor=s['t']+sec(iv)
            key=ident(eid+'-'+str(anchor)+'-stop-'+sym)
            if key in cases or anchor<seed['captured'] or now>=anchor+sec(iv):continue
            try:
                x=snapshot(eid,sym,iv,s,o,key,now,None,meta[sym],seed)
                x.update(terminal=True,actual='本地条件单',problem='本地信号缺少同口径交易所回执')
                cases[key]=x
            except (KeyError,ValueError,TypeError):continue
    for j in rev.values():
        key=ident(j['entry_id'])
        if key in cases:continue
        try:
            if not re.fullmatch('live_m[0-9_]+',j['old']):raise ValueError()
            eid,sym,iv,steps=episode(read(ROOT/(j['old']+'.json')))
            if eid!=j['old'] or j['symbol']!=sym:raise ValueError()
            matches=[s for s in steps if s['t']==j['t'] and ((s.get('extra') or {}).get('trace') or {}).get('demo_reverse',{}).get('side')==j['side']]
            if len(matches)!=1:raise ValueError()
            t=matches[0]
            s=dict(t=t['t'],extra=dict(applied=True,trace=t['extra']['trace']))
            x=snapshot(j['new'],sym,iv,s,j,key,j['sent_at'],j['qty'],meta[sym],seed,j['entry'],j['expires'],j['sl'])
            x.update(terminal=True,actual='反向委托',problem='反向委托单独观察，未核对独立回执')
            cases[key]=x
        except (OSError,KeyError,ValueError,TypeError):
            missing[key]='反向单原始盘口或明细不完整'
            db[key]=dict(symbol=j.get('symbol'),created=j.get('sent_at',now))
    for k,f in db.items():
        if k not in cases:missing.setdefault(k,'找不到对应策略局');continue
        x=cases[k]
        if x.get('finished') and x.get('problem')=='等待终态超时，排除学习' and f['done']:
            x.pop('finished',None)
        if not x.get('finished'):
            if not x.get('qty') and k in rest and rest[k].get('qty'):
                x['qty']=float(rest[k]['qty'])
            reconcile(x,f,seed['orders'].get(k,{}),now,k in rest)
    return [{'symbol':db[k]['symbol'],'start':db[k]['created'],'why':reason}for k,reason in missing.items() if k not in cases]
