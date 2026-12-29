"""Public USD-M data only. No key, private API client or order operations."""
from __future__ import annotations
import logging
import math
import threading
import time
from decimal import Decimal
import pandas as pd

from sim import config as C

PUBLIC = "https://fapi.binance.com"
DEMO = "https://demo-fapi.binance.com"
MAX_BPS = Decimal("10")
MAX_ATR = Decimal("0.25")
MAX_AGE = 10
MAX_SKEW = 5
GRACE = 2.0
LOG = logging.getLogger(__name__)
_lock = threading.Lock()
_confirmed = {}


def check_gap(client, symbol, side, atr, *, reverse_stop=None):
    """Compare like-for-like top-of-book quotes. Never convert prices or chase the spread."""
    def book(host):
        reply = client.get(host+"/fapi/v1/ticker/bookTicker",params={"symbol":symbol},timeout=3)
        if reply.status_code != 200:
            raise ValueError("盘口不可用")
        quote = reply.json()
        if quote.get("symbol") != symbol:
            raise ValueError("品种不一致")
        bid,ask = (Decimal(str(quote[k])) for k in ("bidPrice","askPrice"))
        ts = float(quote["time"])/1000
        if not all(x.is_finite() and x>0 for x in (bid,ask)) or bid>ask or not math.isfinite(ts):
            raise ValueError("盘口无效")
        return bid,ask,ts
    scale = Decimal(str(atr))
    if side not in ("buy","sell") or not scale.is_finite() or scale<=0:
        raise ValueError("入场方向或 ATR 缺失")
    start = time.time()
    base = book(PUBLIC)
    demo = book(DEMO)
    now = time.time()
    if (not 0 <= now-start <= MAX_SKEW or abs(base[2]-demo[2])>MAX_SKEW
            or any(not -1 <= now-b[2] <= MAX_AGE for b in (base,demo))):
        raise ValueError("正式与 Demo 盘口过期或不同步")
    for i in (0,1):
        diff = abs(base[i]-demo[i])
        limit = min(base[i]*MAX_BPS/10000,scale*MAX_ATR)
        if diff > limit:
            raise ValueError(f"正式与 Demo {'买一' if i==0 else '卖一'}价差 {diff:.6g} 超过 {limit:.6g}")
    if reverse_stop is not None:
        trigger=Decimal(str(reverse_stop))
        if not trigger.is_finite() or trigger<=0 or any(
                b[1]>=trigger if side=="buy" else b[0]<=trigger for b in (base,demo)):
            raise ValueError("反向突破价已被触及，取消追单")
    return now


def validate_frame(df, step):
    if df.empty or not df.time.is_unique or not df.time.is_monotonic_increasing:
        raise ValueError("合约 K 线为空、重复或乱序")
    if (df.time % step != 0).any() or not (df.time.diff().iloc[1:] == step).all():
        raise ValueError("合约 K 线缺口或时间未对齐")
    for field in ("open","close","high","low","tick_volume"):
        if not df[field].map(math.isfinite).all() or (df[field]<0).any():
            raise ValueError("合约 K 线数据无效")
    if ((df.low<=0)|(df.high<df.open)|(df.high<df.close)|(df.low>df.open)|(df.low>df.close)).any():
        raise ValueError("合约 K 线价格异常")


class ClosePending(ValueError):
    """The next bar has not propagated yet. Never publish an older or unverified candle."""


def candles(get, decode, symbol, interval, limit):
    """Require a successor, a short grace period and matching reads before releasing a close."""
    step=C.TF_SECONDS[interval]
    if not 1<=limit<=1499:
        raise ValueError("合约 K 线请求长度无效")
    delay=GRACE-time.time()%step
    if delay>0:
        time.sleep(delay)
    # A successful REST response shortly after a close may still end one bar
    # behind. Budget shared by both confirmation reads, including a boundary race.
    waits = iter((1.0, 2.0, 3.5, 4.0))
    def sample():
        while True:
            raw=get("/fapi/v1/klines",dict(symbol=symbol, interval=interval, limit=limit+1))
            now=time.time()
            boundary=int(now)//step*step
            age=now-boundary
            if not isinstance(raw,list) or len(raw)<2:
                raise ValueError("正式合约 K 线数量不足")
            last=int(raw[-1][0])
            if last==boundary*1000 and int(raw[-2][6])==boundary*1000-1 and age>=GRACE:
                break
            if last not in ((boundary-step)*1000, boundary*1000) or (
                    last==boundary*1000 and int(raw[-2][6])!=boundary*1000-1):
                raise ValueError("正式合约 K 线有缺口或时间异常")
            delay=next(waits,None)
            if delay is None or age>=15:
                raise ClosePending("等待币安正式合约下一根及收盘确认，自动重试中")
            time.sleep(max(delay,GRACE-age))
        if any(int(k[6])+1 != int(k[0])+step*1000 or int(k[0])%(step*1000) for k in raw):
            raise ValueError("K 线时间边界异常")
        return raw,boundary
    raw,boundary=sample()
    key=(symbol,interval)
    def seal(rows):
        return tuple(tuple(r[:11]) for r in rows[-min(5,len(rows)):-1])
    sig=seal(raw)
    with _lock:
        previous=_confirmed.get(key)
    if previous != sig:
        time.sleep(.35)
        again,new_boundary=sample()
        if new_boundary!=boundary or seal(again)!=sig:
            raise ClosePending("合约收盘值尚未稳定，等待复核")
        raw=again
    closed,forming=decode(raw,limit)
    validate_frame(closed,step)
    if (not forming or forming["time"]!=boundary or int(closed.time.iloc[-1])!=boundary-step
            or not all(math.isfinite(forming[k]) and forming[k]>0 for k in ("open","high","low","close"))
            or not forming["low"]<=min(forming["open"],forming["close"])<=max(forming["open"],forming["close"])<=forming["high"]
            or not math.isfinite(forming["tick_volume"]) or forming["tick_volume"]<0):
        raise ValueError("正式合约行情滞后")
    with _lock:
        _confirmed[key]=sig
    return closed,forming


def merge(previous, incoming, interval, add_indicators):
    """Replace revised bars by timestamp. Preserve indices and never replay an emitted signal."""
    step=C.TF_SECONDS[interval]
    validate_frame(incoming,step)
    last=int(previous.time.iloc[-1])
    if int(incoming.time.iloc[-1])<last or int(incoming.time.iloc[0])>last+step:
        raise ValueError("正式合约历史回退或缺口，等待补齐")
    common=incoming[incoming.time<=last]
    common=common[common.time>=int(previous.time.iloc[0])]
    fresh=incoming[incoming.time>last]
    old=previous.tail(len(common))
    fields=[k for k in incoming if k in old and k not in ("atr","ema20","close_time")]
    if len(common) and old.time.tolist()!=common.time.tolist():
        raise ValueError("历史行情时间不匹配")
    changed=bool(len(common)) and not old[fields].reset_index(drop=True).equals(common[fields].reset_index(drop=True))
    if not changed and fresh.empty:
        return previous
    if changed:
        LOG.info("Refreshed overlapping confirmed futures candles ending %s",last)
    cut=len(previous)-len(common)
    base=previous.iloc[:cut].drop(columns=["atr","ema20","close_time"],errors="ignore")
    return add_indicators(pd.concat([base,common,fresh],ignore_index=True),interval)


def rebase(old, fresh, interval, before):
    """Reconstruct the saved chart exclusively with official contracts. No edits to past decisions."""
    step=C.TF_SECONDS[interval]
    validate_frame(fresh,step)
    if int(fresh.time.iloc[-1])<int(old.time.iloc[-1]):
        raise ValueError("正式行情未覆盖最近记录")
    first=int(old.time.iloc[0])
    while int(fresh.time.iloc[0])>first:
        end=int(fresh.time.iloc[0])
        extra=before(end,min(1000,(end-first)//step))
        validate_frame(extra,step)
        if int(extra.time.iloc[-1])+step!=end:
            raise ValueError("正式合约补齐失败")
        fresh=pd.concat([extra,fresh],ignore_index=True)
    frame=fresh[fresh.time>=first].reset_index(drop=True)
    if frame.time.iloc[:len(old)].tolist()!=old.time.tolist():
        raise ValueError("正式合约与存档时间不连续，保留原存档")
    return frame
