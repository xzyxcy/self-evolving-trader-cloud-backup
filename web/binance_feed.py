"""币安 U 本位永续公开行情（无需 key）：K 线 + 最新价。

时间统一为 UTC 秒（K 线开盘时间）。只把"已收盘"的 K 线交给 AI；
正在走的那根单独返回，只给页面画图用。
"""
from __future__ import annotations
from . import primary_quotes
import threading
import time
import httpx
import pandas as pd
from sim import data as D

# Public analysis never receives credentials and is independent of the execution venue.
def public_base() -> str:
    return primary_quotes.PUBLIC


_TF_SEC = {"15m": 900, "1h": 3600}


class FeedError(RuntimeError):
    pass


class FeedUnavailable(FeedError):
    """连接失败、地区限制或上游服务不可用。"""


class FeedVerification(FeedUnavailable):
    """HTTP succeeded, but no usable confirmed close is available yet."""


_client = httpx.Client(timeout=httpx.Timeout(6.0, connect=4.0))
_symbol_lock = threading.Lock()
_symbol_cache = (0.0, frozenset())


def validate_perpetual_symbol(symbol: str) -> bool:
    """依据当前环境的币安官方 exchangeInfo 校验 USD-M 永续，缓存 5 分钟。"""
    global _symbol_cache
    symbol = symbol.strip().upper()
    now = time.monotonic()
    with _symbol_lock:
        cached_at, symbols = _symbol_cache
        if now - cached_at < 300:
            return symbol in symbols
        try:
            r = _client.get(public_base() + "/fapi/v1/exchangeInfo", timeout=15)
            if r.status_code != 200:
                raise FeedUnavailable(f"无法验证永续合约（HTTP {r.status_code}）")
            rows = r.json().get("symbols", [])
            valid = frozenset(row["symbol"] for row in rows
                              if row.get("contractType") in {"PERPETUAL", "TRADIFI_PERPETUAL"}
                              and row.get("quoteAsset") == "USDT"
                              and row.get("status") == "TRADING")
        except (httpx.RequestError, ValueError, KeyError, TypeError) as exc:
            raise FeedUnavailable(f"无法验证永续合约：{type(exc).__name__}") from exc
        _symbol_cache = (now, valid)
        return symbol in valid


def _get(path: str, params: dict):
    last = None
    for attempt in range(3):
        try:
            r = _client.get(public_base() + path, params=params)
        except httpx.RequestError as e:
            last = type(e).__name__
        else:
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in (403, 451):
                raise FeedUnavailable(last)
            if r.status_code < 500:
                raise FeedError(last)
        if attempt < 2:
            time.sleep(1 + attempt)
    raise FeedUnavailable(last)


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict | None]:
    """返回 (已收盘K线DataFrame, 正在走的那根dict或None)。
    time=开盘UTC秒；保留基础资产成交量、成交额、笔数及主动买入字段。"""
    try:
        return primary_quotes.candles(_get, decode_klines, symbol, interval, limit)
    except primary_quotes.ClosePending as exc:
        raise FeedVerification(str(exc)) from exc
    except (KeyError,IndexError,ValueError,TypeError,OverflowError) as exc:
        raise FeedVerification(f"正式合约收盘复核失败：{exc}") from exc


def before(symbol,interval,end,limit):
    raw = _get("/fapi/v1/klines", {"symbol":symbol,"interval":interval,
                                   "limit":limit,"endTime":int(end)*1000-1})
    return decode_klines(raw,limit)[0]


def decode_klines(raw: list, limit: int) -> tuple[pd.DataFrame, dict | None]:
    """币安现货和合约的 K 线行使用相同字段布局。"""
    now_ms = int(time.time() * 1000)
    rows, forming = [], None
    columns = ["time", "open", "high", "low", "close", "tick_volume"]
    extras = {"quote_volume": float, "trade_count": int, "taker_buy_volume": float,
              "taker_buy_quote_volume": float}
    for k in raw:
        bar = {"time": int(k[0]) // 1000, "open": float(k[1]), "high": float(k[2]),
               "low": float(k[3]), "close": float(k[4]), "tick_volume": float(k[5])}
        if int(k[6]) < now_ms:          # close_time 已过 = 已收盘
            for i, (name, convert) in enumerate(extras.items(), 7):
                try:
                    bar[name] = convert(k[i])
                except (IndexError, TypeError, ValueError, OverflowError):
                    bar[name] = None  # 缺失不能解释为主动买入量为零
            rows.append(bar)
        else:
            try:
                bar["taker_buy_volume"] = float(k[9])
            except (IndexError, TypeError, ValueError, OverflowError):
                pass
            forming = bar
    df = pd.DataFrame(rows[-limit:], columns=columns + list(extras))
    return df, forming


def add_indicators(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """和回测同一套 ATR/EMA20 算法（只用过去数据）。"""
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    df["atr"] = D._atr(df, 14)
    df["ema20"] = D._ema(df["close"], 20)
    if interval == "1h":
        df["close_time"] = df["time"] + 3600
    return df


def price(symbol: str) -> float:
    d = _get("/fapi/v1/ticker/price", {"symbol": symbol})
    return float(d["price"])
