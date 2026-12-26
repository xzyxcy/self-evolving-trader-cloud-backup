"""Read-only settlement of Binance demo orders submitted by this application."""
from contextlib import contextmanager
from decimal import Decimal
import hashlib
import logging
from pathlib import Path
import sqlite3
import threading
import time

from . import trading_config

DB = Path(__file__).resolve().parents[1] / "data" / "demo_fills.sqlite3"
wake = threading.Event()
log = logging.getLogger(__name__)
last_error = False
receipt_errors = set()
LABELS = (("set-key-close-","换密钥平仓"),("set-open-","开仓"),("set-tp1-","部分止盈"),
          ("set-close-","平仓"),("set-sl-","保护止损"))
TERMINAL = {"FILLED","CANCELED","EXPIRED","EXPIRED_IN_MATCH","REJECTED"}


def account(key):
    return hashlib.sha256(key.encode()).hexdigest()


_init_lock = threading.Lock()


def owner_for(mode, key):
    digest = account(key)
    return digest if mode == 'demo' else mode + ':' + digest


def _init(con):
    with _init_lock:
        # A reopened path may now point to a different database.
        present = con.execute("""SELECT count(*) FROM sqlite_master WHERE
            (type='table' AND name IN ('jobs','fills')) OR
            (type='index' AND name='filltime')""").fetchone()[0]
        if present == 3:
            return
        con.execute("PRAGMA busy_timeout=10000")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("""CREATE TABLE IF NOT EXISTS jobs(
            owner TEXT,symbol TEXT,ref TEXT,client TEXT,kind TEXT,algo INTEGER,
            due INTEGER,failures INTEGER DEFAULT 0,done INTEGER DEFAULT 0,
            PRIMARY KEY(owner,symbol,algo,ref))""")
        con.execute("""CREATE TABLE IF NOT EXISTS fills(
            owner TEXT,symbol TEXT,trade_id TEXT,order_id TEXT,kind TEXT,
            side TEXT,price TEXT,qty TEXT,pnl TEXT,fee TEXT,asset TEXT,ts INTEGER,
            PRIMARY KEY(owner,symbol,trade_id))""")
        con.execute("CREATE INDEX IF NOT EXISTS filltime ON fills(owner,symbol,ts DESC)")
        con.commit()


@contextmanager
def db():
    DB.parent.mkdir(exist_ok=True,parents=True)
    if not DB.exists():
        DB.touch(mode=0o600,exist_ok=True)
    con = sqlite3.connect(DB,timeout=10)
    con.row_factory = sqlite3.Row
    try:
        _init(con)
        with con:
            yield con
    finally:
        con.close()


def submitted(config, params, reply, algo=False):
    """Record the exact receipt. Never convert a sync failure into an order retry."""
    global last_error
    if config.mode not in ("demo","live") or not config.api_key:
        return
    try:
        client = params.get("clientAlgoId" if algo else "newClientOrderId","")
        kind = next((name for prefix,name in LABELS if client.startswith(prefix)),None)
        if not kind:
            return
        ref = str(reply["algoId" if algo else "orderId"])
        if not ref.isdigit() or int(ref)<=0:
            raise ValueError()
        with db() as c:
            c.execute("INSERT OR IGNORE INTO jobs(owner,symbol,ref,client,kind,algo,due) VALUES(?,?,?,?,?,?,0)",
                      (owner_for(config.mode, config.api_key),params["symbol"],ref,client,kind,int(algo)))
        wake.set()
    except Exception:
        receipt_errors.add(owner_for(config.mode, config.api_key))
        log.error("项目成交回执写入失败，请核对订单")


def resolve(ex, job):
    """Match both exchange ID and local client ID, including a triggered stop's child."""
    ref, symbol = job["ref"], job["symbol"]
    if job["algo"]:
        algo = ex._request("GET","/fapi/v1/algoOrder",{"algoId":ref},signed=True)
        if (str(algo["algoId"])!=ref or algo["clientAlgoId"]!=job["client"]
                or algo["symbol"]!=symbol):
            raise ValueError()
        child = algo.get("actualOrderId")
        if not child or str(child) in ("0","-1"):
            return algo["algoStatus"] in ("CANCELED","EXPIRED","REJECTED"), []
        ref = str(child)
    order = ex._request("GET","/fapi/v1/order",{"symbol":symbol,"orderId":ref},signed=True)
    if str(order["orderId"])!=ref or order["symbol"]!=symbol:
        raise ValueError()
    if not job["algo"] and order["clientOrderId"]!=job["client"]:
        raise ValueError()
    qty = Decimal(order["executedQty"])
    rows = {}
    if qty>0:
        params = {"symbol":symbol,"orderId":ref,"limit":1000}
        while True:
            trades = ex._request("GET","/fapi/v1/userTrades",params.copy(),signed=True)
            for t in trades:
                if str(t["orderId"])!=ref or t["symbol"]!=symbol:
                    continue
                tid = str(t["id"])
                rows[tid] = (job["owner"],symbol,tid,ref,job["kind"],t["side"],str(t["price"]),
                             str(t["qty"]),str(t["realizedPnl"]),str(t["commission"]),
                             t["commissionAsset"],int(t["time"]))
            if len(trades)<1000 or sum(Decimal(x[7]) for x in rows.values())>=qty:
                break
            cursor = max(int(t["id"]) for t in trades)+1
            if cursor<=params.get("fromId",0):
                raise ValueError()
            params["fromId"]=cursor
    complete = order["status"] in TERMINAL and sum(Decimal(x[7]) for x in rows.values())==qty
    if order["status"]=="FILLED" and not qty:
        complete = False
    return complete,list(rows.values())


def tick():
    from .binance_executor import BinanceExecutor, ExecutorConfig
    cfg = trading_config.load()
    mode = cfg['mode']
    if mode not in ('demo', 'live'):
        return
    keys = cfg[mode]
    if not keys["api_key"] or not keys["api_secret"]:
        return
    owner = owner_for(mode, keys["api_key"])
    with db() as c:
        jobs = c.execute("""SELECT * FROM jobs WHERE owner=? AND done=0 AND due<=?
                         ORDER BY due LIMIT 8""",(owner,int(time.time()))).fetchall()
    if not jobs:
        return
    ex = BinanceExecutor(ExecutorConfig(mode=mode,base_url=trading_config._ENDPOINTS[mode],**keys))
    try:
        for job in jobs:
            try:
                done, rows = resolve(ex,job)
                failures = 0
                delay = 8 if job["algo"] else 3
            except Exception:
                failures = job["failures"]+1
                delay = min(300, 3*2**min(7,failures))
                done, rows = False, []
            with db() as c:
                c.executemany("INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",rows)
                c.execute("""UPDATE jobs SET due=?,failures=?,done=?
                             WHERE owner=? AND symbol=? AND algo=? AND ref=?""",
                          (int(time.time())+delay,failures,int(done),owner,job["symbol"],job["algo"],job["ref"]))
    finally:
        ex.close()


def worker(stop):
    global last_error
    from . import reconcile
    threading.Thread(target=reconcile.worker,args=(stop,),name='demo-reconciliation',daemon=True).start()
    while not stop.is_set():
        wake.clear()
        try:
            tick()
        except Exception:
            last_error = True
            log.warning("项目成交同步暂不可用，稍后自动重试")
        wake.wait(3)


def history(symbol):
    cfg = trading_config.load()
    mode = cfg['mode']
    key = cfg.get(mode, {}).get('api_key', '')
    owner = owner_for(mode, key)
    with db() as c:
        rows = c.execute("""SELECT trade_id,order_id,kind,side,price,qty,pnl,fee,asset,ts
                            FROM fills WHERE owner=? AND symbol=?
                            ORDER BY ts DESC, length(trade_id) DESC, trade_id DESC LIMIT 100""",
                         (owner,symbol)).fetchall()
        status = c.execute("""SELECT COUNT(*),MAX(failures) FROM jobs
                               WHERE owner=? AND symbol=? AND done=0""",(owner,symbol)).fetchone()
    return dict(mode=mode,symbol=symbol,configured=bool(key),pending=status[0],warning=owner in receipt_errors or bool(status[1]),
                fills=[display_fill(row) for row in rows])


def display_fill(row):
    item=dict(row)
    if item["kind"]=="部分止盈":
        gross=Decimal(item["pnl"])
        if item["asset"]=="USDT":
            net=gross-Decimal(item["fee"])
            item["display_kind"]="减仓亏损" if net<0 else "减仓盈利" if net>0 else "减仓持平"
            item["close_net"]=str(net)
        else:
            item["display_kind"]="减仓成交"
    return item
