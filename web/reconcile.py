"""Discover missed fills for the active demo or live futures account. All exchange requests in this module are reads."""
import logging
import time

from . import demo_fills as fills

log = logging.getLogger(__name__)
INTERVAL = 300
DAY = 86400000


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS demo_intents(
        owner TEXT, symbol TEXT, client TEXT, algo INTEGER, kind TEXT, created INTEGER,
        PRIMARY KEY(owner,symbol,client,algo))""")
    con.execute("""CREATE TABLE IF NOT EXISTS demo_scan(
        owner TEXT, symbol TEXT, through_ms INTEGER, PRIMARY KEY(owner,symbol))""")


def remember(config, params, algo):
    if config.mode not in ('demo', 'live') or not config.api_key:
        return
    client = params.get('clientAlgoId' if algo else 'newClientOrderId', '')
    kind = next((label for prefix,label in fills.LABELS if client.startswith(prefix)), None)
    if kind:
        with fills.db() as con:
            schema(con)
            con.execute('INSERT OR IGNORE INTO demo_intents VALUES(?,?,?,?,?,?)',
                        (fills.owner_for(config.mode,config.api_key),params['symbol'],client,int(algo),kind,int(time.time())))


def register(owner, sym, client, kind, algo, ref):
    if not str(ref).isdigit() or int(ref)<=0:
        raise ValueError('Invalid exchange order reference')
    with fills.db() as con:
        con.execute("""INSERT OR IGNORE INTO jobs(owner,symbol,ref,client,kind,algo,due)
                       VALUES(?,?,?,?,?,?,0)""",(owner,sym,str(ref),client,kind,algo))


def match_intents(ex,owner,sym):
    with fills.db() as con:
        intents=con.execute("""SELECT i.* FROM demo_intents i WHERE owner=? AND symbol=?
            AND created>=? AND NOT EXISTS(SELECT 1 FROM jobs j WHERE
            j.owner=i.owner AND j.symbol=i.symbol AND j.client=i.client AND j.algo=i.algo)""",
            (owner,sym,int(time.time())-30*86400)).fetchall()
    for i in intents:
        try:
            algo=i['algo'];client=i['client']
            path='/fapi/v1/algoOrder' if algo else '/fapi/v1/order'
            params={'clientAlgoId':client} if algo else {'symbol':sym,'origClientOrderId':client}
            order=ex._request('GET',path,params,signed=True)
            if order['symbol']==sym and order['clientAlgoId' if algo else 'clientOrderId']==client:
                register(owner,sym,client,i['kind'],algo,order['algoId' if algo else 'orderId'])
        except Exception as exc:
            if '-2013' not in str(exc) and '-2011' not in str(exc):
                log.warning('委托对账暂未成功 %s %s',sym,type(exc).__name__)


def scan(ex,owner,sym,now):
    with fills.db() as con:
        row=con.execute('SELECT through_ms FROM demo_scan WHERE owner=? AND symbol=?',(owner,sym)).fetchone()
    start=max(0,row[0]-600000) if row else now-6*DAY
    # Binance time windows are bounded. Split saturated windows to retain same-timestamp fills.
    def fetch(lo,hi):
        batch=ex._request('GET','/fapi/v1/userTrades',{'symbol':sym,'startTime':lo,'endTime':hi,'limit':1000},signed=True)
        if len(batch)==1000 and lo<hi:
            mid=(hi+lo)//2
            yield from fetch(lo,mid)
            yield from fetch(mid+1,hi)
            return
        while True:
            yield from (t for t in batch if lo<=int(t['time'])<=hi)
            if len(batch)<1000 or int(batch[-1]['time'])>hi:return
            cursor=max(int(t['id']) for t in batch)+1
            batch=ex._request('GET','/fapi/v1/userTrades',{'symbol':sym,'fromId':cursor,'limit':1000},signed=True)
            if batch and min(int(t['id']) for t in batch)<cursor:raise ValueError('Trade cursor did not advance')
    while start<=now:
        end=min(start+6*DAY-1,now)
        grouped={}
        for t in fetch(start,end):
            if t['symbol']!=sym:raise ValueError('Unexpected trade symbol')
            grouped.setdefault(str(t['orderId']),[]).append(t)
        with fills.db() as con:
            for ref,batch in grouped.items():
                # Direct receipts and children previously authenticated by resolve().
                kind=con.execute("""SELECT kind FROM jobs WHERE owner=? AND symbol=? AND algo=0 AND ref=?
                    UNION SELECT kind FROM fills WHERE owner=? AND symbol=? AND order_id=? LIMIT 1""",
                    (owner,sym,ref,owner,sym,ref)).fetchone()
                if not kind:continue
                for t in batch:
                    con.execute('INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (owner,sym,str(t['id']),ref,kind[0],t['side'],str(t['price']),str(t['qty']),
                         str(t['realizedPnl']),str(t['commission']),t['commissionAsset'],int(t['time'])))
            con.execute('INSERT OR REPLACE INTO demo_scan VALUES(?,?,?)',(owner,sym,end))
        start=end+1


def once():
    from . import trading_config
    from .binance_executor import BinanceExecutor,ExecutorConfig
    cfg=trading_config.load()
    mode = cfg['mode']
    if mode not in ('demo', 'live'):
        return
    keys = cfg.get(mode, {})
    if not all(keys.get(k) for k in ('api_key', 'api_secret')):
        return
    owner = fills.owner_for(mode, keys['api_key'])
    with fills.db() as con:
        schema(con)
        symbols=[r[0] for r in con.execute('SELECT symbol FROM jobs WHERE owner=? UNION SELECT symbol FROM demo_intents WHERE owner=?',(owner,owner))]
    ex=BinanceExecutor(ExecutorConfig(mode=mode,base_url=trading_config._ENDPOINTS[mode],**keys))
    try:
        for sym in symbols:
            try:
                match_intents(ex,owner,sym)
                scan(ex,owner,sym,int(time.time()*1000)-2000)
            except Exception as exc:
                log.warning('成交对账将在下轮重试 %s %s',sym,type(exc).__name__)
    finally:ex.close()


def worker(stop):
    while not stop.is_set():
        try:once()
        except Exception as exc:log.warning('成交对账将在下轮重试 %s',type(exc).__name__)
        stop.wait(INTERVAL)
