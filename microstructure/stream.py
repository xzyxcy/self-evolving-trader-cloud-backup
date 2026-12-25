"""Optional Binance public data, independent of trading and REST bar ingestion."""
from __future__ import annotations

from collections import deque
import json
import logging
import math
import re
import threading
import time

import httpx

from .orderbook import OrderBook, OutOfSync
from .profile import from_trades

log = logging.getLogger(__name__)


def _events(trades, book, now):
    """Heuristic candidates only. Freeze the first four minutes before testing the last."""
    split = now - 60
    before = [p for ts, p, _ in trades if ts <= split]
    after = [(p, q) for ts, p, q in trades if ts > split]
    if len(before) < 10 or len(after) < 5:
        return []
    hi, lo = max(before), min(before)
    close = after[-1][0]
    out = []
    for side, sign, edge, recovery in [('BUY', 1, hi, 'ask_recovery'),
                                        ('SELL', -1, lo, 'bid_recovery')]:
        if any(sign * (p - edge) > 0 for p, _ in after):
            held = all(sign * (p - edge) > 0 for p, _ in after[-3:])
            if held:
                out.append(side + '_BREAKOUT_CANDIDATE')
            elif sign * (close - edge) <= 0:
                out.append(side + '_BREAKOUT_REJECTION')
        imbalance = sum(q for _, q in after) / sum(abs(q) for _, q in after)
        progress = sign * (close - after[0][0])
        if (sign * imbalance >= 0.4 and progress <= book['ask'] - book['bid']
                and (book[recovery] or 0) >= 0.7):
            out.append(side + '_ABSORPTION_CANDIDATE')
    return out


class MarketStream:
    def __init__(self, symbol: str, spot: bool):
        self.symbol, self.spot = symbol.upper(), spot
        if not re.fullmatch(r'[A-Z0-9_]+', self.symbol):
            raise ValueError('invalid Binance symbol')
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads = []
        self._sockets = {}
        self._errors = {}
        self._transport = {}
        self._book = None
        self._trades = deque(maxlen=150000)
        self._trade_id = self._trade_since = None

    def start(self):
        # Lazy import: replay / simulation never requires websocket-client.
        import websocket
        with self._lock:
            if any(t.is_alive() for t in self._threads):
                return
            self._stop.clear()
            self._errors.clear()
            self._threads = [threading.Thread(target=self._worker,
                              args=(kind, websocket.create_connection), daemon=True,
                              name=f'{self.symbol}-{kind}') for kind in ('depth', 'trade')]
            for t in self._threads:
                t.start()

    def stop(self):
        with self._lock:
            self._stop.set()
            sockets = list(self._sockets.values())
        for ws in sockets:
            try:
                ws.shutdown()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=0.3)

    def timed_out_streams(self):
        # REST 降级成功后不再把一次 WebSocket 握手超时当成持续故障。
        with self._lock:
            return [kind for kind in ('trade', 'depth')
                    if self._transport.get(kind) != 'rest'
                    and self._errors.get(kind, '').endswith(('Timeout', 'TimeoutError', 'TimeoutException'))]

    def fallback_streams(self):
        with self._lock:
            return [kind for kind in ('trade', 'depth') if self._transport.get(kind) == 'rest']

    def _url(self, kind):
        suffix = 'depth@100ms' if kind == 'depth' else 'aggTrade'
        base = 'stream.binance.com:443' if self.spot else (
            'fstream.binance.com/public' if kind == 'depth' else 'fstream.binance.com/market')
        return f'wss://{base}/ws/{self.symbol.lower()}@{suffix}'

    def _bootstrap(self):
        url = ('https://api.binance.com/api/v3/depth' if self.spot else
               'https://fapi.binance.com/fapi/v1/depth')
        response = httpx.get(url, params={'symbol': self.symbol, 'limit': 1000}, timeout=6)
        response.raise_for_status()
        return OrderBook(response.json(), self.spot)

    def _rest_url(self, kind):
        # Keep public fallback data in the same environment as private trading.
        if self.spot:
            base = 'https://api.binance.com/api/v3'
        else:
            from web.trading_config import load
            host = 'fapi.binance.com' if load()['mode'] == 'live' else 'demo-fapi.binance.com'
            base = f'https://{host}/fapi/v1'
        return base + ('/depth' if kind == 'depth' else ('/trades' if not self.spot else '/trades'))

    def _rest_get(self, kind, params):
        response = httpx.get(self._rest_url(kind), params=params, timeout=6)
        response.raise_for_status()
        return response.json()

    def _rest_worker(self, kind):
        """Official REST fallback; never substitutes spot data for perpetual markets."""
        log.warning('%s %s using official REST fallback', self.symbol, kind)
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                if kind == 'depth':
                    data = self._rest_get(kind, {'symbol': self.symbol, 'limit': 1000})
                    now = time.time()
                    with self._lock:
                        if self._stop.is_set():
                            return
                        book = OrderBook(data, self.spot)
                        book.synced = True
                        book.record_snapshot(now)
                        self._book = book
                else:
                    params = {'symbol': self.symbol, 'limit': 1000}
                    if self._trade_id is not None:
                        params['fromId'] = self._trade_id + 1
                    rows = self._rest_get(kind, params)
                    if not isinstance(rows, list):
                        raise ValueError('invalid aggregate trades response')
                    with self._lock:
                        if self._stop.is_set():
                            return
                        for row in rows:
                            self._trade({'s': self.symbol, 'a': row['id'], 'T': row['time'],
                                         'p': row['price'], 'q': row['qty'], 'm': row['isBuyerMaker']})
                with self._lock:
                    self._transport[kind] = 'rest'
                    self._errors.pop(kind, None)
            except Exception as exc:
                with self._lock:
                    self._errors[kind] = type(exc).__name__
                log.warning('%s %s REST fallback reset: %s', self.symbol, kind, type(exc).__name__)
            self._stop.wait(max(1.0, 4.0 - (time.monotonic() - started)))

    def _worker(self, kind, connect):
        delay = 1
        while not self._stop.is_set():
            ws = None
            started = time.monotonic()
            try:
                try:
                    ws = connect(self._url(kind), timeout=8)
                except Exception:
                    # Handshake failures include timeout, 403/418/451 and rate limits.
                    self._rest_worker(kind)
                    return
                ws.settimeout(60)
                with self._lock:
                    self._sockets[kind] = ws
                    self._transport[kind] = 'websocket'
                while not self._stop.is_set():
                    msg = json.loads(ws.recv())
                    if msg.get('s') != self.symbol:
                        raise OutOfSync('unexpected symbol')
                    # First event retained; later events wait in the socket during REST.
                    if kind == 'depth' and self._book is None:
                        book = self._bootstrap()
                        with self._lock:
                            self._book = book
                    with self._lock:
                        if kind == 'depth':
                            if not self._book.update(msg):
                                continue
                        else:
                            self._trade(msg)
                        self._errors.pop(kind, None)
            except Exception as exc:
                if not self._stop.is_set():
                    with self._lock:
                        self._errors[kind] = type(exc).__name__
                    log.warning('%s %s stream reset: %s', self.symbol, kind, type(exc).__name__)
                    if type(exc).__name__ in ('TimeoutError', 'HTTPStatusError',
                                              'WebSocketBadStatusException', 'ConnectionError'):
                        self._rest_worker(kind)
                        return
            finally:
                with self._lock:
                    self._sockets.pop(kind, None)
                    if kind == 'depth':
                        self._book = None
                    else:
                        self._trades.clear()
                        self._trade_id = self._trade_since = None
                if ws is not None:
                    try:
                        ws.close(timeout=1)
                    except OSError:
                        pass
            if time.monotonic() - started > 120:
                delay = 1
            self._stop.wait(delay)
            delay = min(60, delay * 2)

    def _trade(self, msg):
        tid, ts = int(msg['a']), int(msg['T']) / 1000
        if self._trade_id is not None:
            if tid <= self._trade_id:
                return
            if tid != self._trade_id + 1 or ts < self._trades[-1][0]:
                raise OutOfSync('aggregate trade gap')
        p, q = float(msg['p']), float(msg['q'])
        if not (0 < p < math.inf and 0 < q < math.inf and isinstance(msg['m'], bool)):
            raise ValueError('invalid trade')
        if self._trade_since is None:
            self._trade_since = ts
        while self._trades and self._trades[0][0] <= ts - 300:
            self._trades.popleft()
        if len(self._trades) == self._trades.maxlen:
            self._trade_since = self._trades[1][0]
        self._trades.append((ts, p, -q if msg['m'] else q))
        self._trade_id = tid

    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            book = self._book
            bt = book.samples[-1][0] if book and book.synced else None
            tt = self._trades[-1][0] if self._trades else None
            quality = 'warming'
            if self._stop.is_set():
                quality = 'stopped'
            elif self._errors:
                quality = 'error'
            elif bt is not None and tt is not None:
                if not (-2 <= now - bt <= 10 and -2 <= now - tt <= 15):
                    quality = 'stale'
                elif now - max(book.since, self._trade_since) >= 60:
                    quality = 'live'
            result = dict(symbol=self.symbol, market='spot' if self.spot else 'perpetual',
                          timestamp=now, available_at=now, depth_time=bt, trade_time=tt,
                          quality=quality, errors=dict(self._errors), events=[], text='')
            if quality != 'live':
                return result
            result.update(book.features(now))
            trades = [t for t in self._trades if t[0] > now - 300]
            coverage = min(300, int(now - max(book.since, self._trade_since)))
        result['coverage_s'] = coverage
        result['delta_1m'] = sum(q for ts, _, q in trades if ts > now - 60)
        if coverage == 300:
            result['delta_5m'] = sum(q for _, _, q in trades)
            result['events'] = _events(trades, result, now)
        else:
            result['ofi_5m'] = None
        # Fixed relative price granularity (about 1 bp), actual traded sizes only.
        step = 10 ** (math.floor(math.log10(trades[-1][1])) - 4)
        result['profile'] = from_trades([(p, abs(q)) for _, p, q in trades], step)
        market = '现货' if self.spot else '永续'
        with self._lock:
            degraded = any(self._transport.get(k) == 'rest' for k in ('depth', 'trade'))
        if degraded and not self.spot:
            from web.trading_config import load
            mode = ('实盘 REST降级' if load()['mode'] == 'live' else 'DEMO REST降级')
        else:
            mode = 'REST降级' if degraded else '实时'
        ofi = f"{result['ofi_1m']:+.5g}" if result['ofi_1m'] is not None else '不可用（快照无法计算）'
        text = (f"币安{market} {self.symbol} {mode}：近1分钟主动成交差 {result['delta_1m']:+.5g}，"
                f"盘口批次OFI {ofi}，五档OBI {result['obi']:+.3f}，"
                f"点差 {result['spread_bps']:.2f}bp")
        if result['profile']:
            text += f"，近{coverage}秒逐价成交POC {result['profile']['poc']:.8g}"
        if result['events']:
            text += '；候选事件（非确认）：' + '、'.join(result['events'])
        result['text'] = text
        return result
