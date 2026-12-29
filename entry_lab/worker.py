"""Isolated, read-only Demo observer. No trading libraries, tokens or LLM."""
import json,os,sys,sqlite3,time,math,tempfile,urllib.parse,urllib.request
from pathlib import Path
from contextlib import closing
import engine,sources

STATE=Path('/state')
OUT=Path('/out/summary.json')
MODE=Path('/mode/pulse.json')
def publish(path,val):
    data=json.dumps(val,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(data);f.flush();os.fsync(f.fileno())
    os.chmod(f.name,0o644)
    os.replace(f.name,path)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a):raise ValueError('unexpected redirect')
def get(endpoint,**args):
    if endpoint not in ('exchangeInfo','klines'):raise ValueError()
    url='https://demo-fapi.binance.com/fapi/v1/'+endpoint
    if args:url+='?'+urllib.parse.urlencode(args)
    with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(url,timeout=7) as f:
        return json.loads(f.read(8*1024*1024))
def markets():
    out={}
    for s in get('exchangeInfo')['symbols']:
        if not sources.safe_symbol(s['symbol']) or s.get('contractType') not in ('PERPETUAL','TRADIFI_PERPETUAL'):continue
        by={q['filterType']:q for q in s['filters']}
        try:
            d=dict(tick=float(by['PRICE_FILTER']['tickSize']),lot=float(by['LOT_SIZE']['stepSize']),
                   minimum=float(by['LOT_SIZE']['minQty']),notional=float(by['MIN_NOTIONAL']['notional']))
            if all(math.isfinite(v)and v>0 for v in d.values()):out[s['symbol']]=d
        except (KeyError,TypeError,ValueError):continue
    if not out:raise ValueError()
    return out
def setup(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS bars(s TEXT,t INTEGER,o REAL,h REAL,l REAL,c REAL,PRIMARY KEY(s,t)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS cases(id TEXT PRIMARY KEY, raw TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, raw TEXT NOT NULL);''')
def load(db):
    return {k:json.loads(r) for k,r in db.execute('SELECT id,raw FROM cases')}
def persist(db,cases):
    with db:
        db.executemany('INSERT OR REPLACE INTO cases VALUES (?,?)',[(k,json.dumps(x,ensure_ascii=False,allow_nan=False)) for k,x in cases.items() if not x.get('saved')])
    for x in cases.values():x['saved']=True
def bars(db,s,a,b,quota):
    # Do not cross the last closed minute or infer missing ticks.
    items={t:tuple(vals)for t,*vals in db.execute('SELECT t,o,h,l,c FROM bars WHERE s=? AND t>=? AND t<?',(s,a,b))}
    t=a
    while t<b:
        if t in items:t+=60;continue
        if not quota[0]:break
        end=min(b,t+60*999);quota[0]-=1
        result=get('klines',symbol=s,interval='1m',startTime=t*1000,endTime=end*1000-1,limit=999)
        if not isinstance(result,list):raise ValueError()
        new={}
        for r in result:
            idx=int(r[0])//1000
            if int(r[0])%60000 or not t<=idx<end or int(r[6])!=idx*1000+59999:continue
            data=tuple(map(float,r[1:5]))
            if not all(math.isfinite(p) and p>0 for p in data):continue
            if idx in items and items[idx]!=data:raise ValueError()
            new[idx]=data
        with db:db.executemany('INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?)',[(s,i,*vs) for i,vs in new.items()])
        items.update(new)
        if t not in items:break
    return items
def curve(series,x,rows,end):
    # Group only available closed minutes, never bridge a missing minute.
    last=max((r.get('end',end) for r in rows),default=end)
    span=x['sec']
    candles=[]
    for t in range(x['start']//60*60,last,60):
        if t not in series:break
        o,h,l,c=series[t]
        at=t//span*span
        if candles and candles[-1][0]==at:
            b=candles[-1];b[2]=max(h,b[2]);b[3]=min(l,b[3]);b[4]=c;b[5]=t+60
        else:candles.append([at,o,h,l,c,t+60])
    if candles:
        file='k-'+sources.ident('chart/'+x['id'])+'.json'
        if x.get('chartEnd')!=candles[-1][-1] or not (OUT.parent/file).exists():
            publish(OUT.parent/file,candles)
            x.update(chart=file,chartEnd=candles[-1][-1])
def simulate(db,x,now,quota):
    end=min((now-4)//60*60,x['expires']+(x['rules']['extra']+x['rules']['hold'])*x['sec']+120)
    start=x['start']//60*60
    series=bars(db,x['symbol'],start,end,quota)
    rows=[engine.path(x,k,series,end)for k in engine.ROUTES]
    curve(series,x,rows,end)
    x['routes']=rows
    x['review']=engine.classify(x,rows)
    if any(z['status']=='行情缺口'for z in rows):
        x['review']=dict(label='跟踪中',why='等待补齐分钟行情')
        if now>end+86400:
            x['review']=dict(label='数据不足',why='分钟行情缺口超过一天')
        else:return
    if x['review']['label'] not in ('跟踪中','等待对账'):
        x['finished']=max(now,max(z['end'] for z in rows))
def public(cases,missing,stamp,issues,enabled):
    rows=[]
    for i,x in enumerate(sorted(cases.values(),key=lambda x:x['start'])):
        keys='symbol iv side cycle kind start expires entry spot atr sl tp1 tp2 qty actual filled average fill_time cancel_at cancel_seen cost bps review routes backfill finished chart chartEnd'.split()
        row={k:x[k] for k in keys if k in x}
        row['n']=i+1
        row.setdefault('review',dict(label='跟踪中',why='等待行情'))
        rows.append(row)
    ready=[dict(x,review=x.get('review',{'label':'跟踪中'})) for x in cases.values()]
    seq={x['id']:i+1 for i,x in enumerate(sorted(cases.values(),key=lambda x:x['start']))}
    cards=[]
    for c in engine.evidence(ready):
        c['n']=seq[c.pop('id')];c['votes']=[[seq[k],d] for k,d in c['votes']];cards.append(c)
    return dict(updated=stamp,learning=enabled,reference=False,rows=rows[::-1],cards=cards[::-1],
        missing=missing,issues=sorted(set(issues)),rules=engine.RULES)
def cycle(db,seed,cases,cache):
    now=int(time.time());issues=[]
    switches=sources.read(STATE/'settings.json')
    if switches.get('ENTRY_REFERENCE') is not False:issues.append('引用请求已拦截，此版本只做复盘')
    enabled=switches.get('ENTRY_LEARNING') is True
    if not enabled or now-MODE.stat().st_mtime>180 or sources.read(MODE).get('mode')!='demo':
        with db:db.execute("INSERT OR REPLACE INTO meta VALUES ('resume',?)",(str(now),))
        publish(OUT,public(cases,[],now,issues+['已暂停或未确认 Demo 状态'],False))
        return
    resume=db.execute("SELECT raw FROM meta WHERE k='resume'").fetchone()
    if resume:seed=dict(seed,captured=max(int(resume[0]),seed['captured']))
    if now>=cache.get('next',0):
        try:
            cache.update(info=markets(),next=now+21600)
            with db:db.execute("INSERT OR REPLACE INTO meta VALUES ('markets',?)",(json.dumps(cache['info']),))
        except Exception:
            issues.append('交易精度更新延迟');cache['next']=now+60
    if not cache.get('info'):
        prev=db.execute("SELECT raw FROM meta WHERE k='markets'").fetchone()
        if prev:cache['info']=json.loads(prev[0])
        else:issues.append('等待交易精度')
    missing=sources.scan(seed,cache.get('info',{}),cases,now)
    for x in cases.values():
        if not x.get('finished'):x.pop('saved',None)
    persist(db,cases)
    quota=[18]
    for x in sorted(cases.values(),key=lambda x:-x['start']):
        if x.get('finished'):continue
        x.pop('saved',None)
        try:
            simulate(db,x,now,quota)
            if x.get('review',{}).get('why')=='等待补齐分钟行情':issues.append('部分分钟行情待补')
        except Exception as e:
            print('minute',x['symbol'],type(e).__name__,getattr(e,'code',''))
            issues.append('部分行情延迟，等待重试')
            x['review']=dict(label='跟踪中',why='等待补齐分钟行情')
    persist(db,cases)
    summary=public(cases,missing,now,issues,True)
    publish(OUT,summary)
    signature=(len(cases),len(missing),len(summary['cards']),len([x for x in cases.values() if x.get('finished')]),tuple(summary['issues']))
    if signature!=cache.get('last'):print('cases/missing/cards/finished/warnings',signature);cache['last']=signature
def main(once):
    import fcntl
    lock=(STATE/'worker.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    seed=sources.read(STATE/'seed.json')
    with closing(sqlite3.connect(STATE/'lab.sqlite3')) as db:
        setup(db);cases=load(db);cache={}
        while True:
            try:cycle(db,seed,cases,cache)
            except Exception as e:
                print('cycle',type(e).__name__)
                if once:raise
                if OUT.exists():
                    report=sources.read(OUT)
                    report.update(issues=['资料更新延迟，保留上次结果'])
                    publish(OUT,report)
                cases=load(db)
            if once:break
            time.sleep(12)
if __name__=='__main__':main('--once' in sys.argv)
