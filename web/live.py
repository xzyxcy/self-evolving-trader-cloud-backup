"""实盘引擎：币安实时 K 线 → 和回测同一个 EpisodeRunner 逐根推进 → 模拟成交。

- 只把已收盘的 M15/H1 交给 AI（正在走的那根只给页面画图与盘中实时结算）。
- AI 只在每根 M15 收盘时调用一次。
- 不真下单：挂单触价成交、止盈（含 TP1 半仓与 TP2 全平）、止损及反向平仓在盘中实时结算，不等 K 线收盘。
- 读回测攒下的经验卡给 AI 参考；实盘结果写进单独的 cards_live / episodes_live。
"""
from __future__ import annotations
import collections
import dataclasses
import json
import logging
import re
import os
import threading
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pandas as pd

from sim import config as C, data as D, cards as CARDS, labels as LAB
from sim import llm as LLM
from web import telemetry
from web import orderflow as OF
from sim.engine import BarDecision, EpisodeRunner, _snap
from sim.ai_decider import AIDecider
from sim.chart_data import _chart_data
from . import binance_feed as F
from . import binance_spot as SPOT
from . import demo_reverse, demo_resting, fill_basis, entry_check
from .binance_executor import UnfilledLimit, DemoLimitWait
from . import demo_liquidity
from .binance_executor import ExecutionAdapter, ExecutorConfig, BinanceExecutor, _ACCOUNT_LOCK
from . import trading_config
from . import heat as HEAT
from . import mt5_feed as MT5
from . import tradingview_feed as TV
from . import live_checkpoint as checkpoint

ROOT = C.ROOT
_AUTO_REVIEW = (ROOT / "data" / "paired_audit" / "ENABLED").is_file()
if _AUTO_REVIEW:
    os.environ.setdefault("SET_PAIRED_CARDS","1")


def _schedule_card_review(owner, *, changed=False):
    if _AUTO_REVIEW and os.getenv("SET_PAIRED_CARDS") == "1" and owner:
        try:
            from .card_review import schedule
            schedule(owner, changed=changed)
        except Exception:
            logging.getLogger(__name__).exception("经验卡审核调度失败")


LIVE_EP_DIR = ROOT / "episodes_live"
LIVE_CARDS_DIR = ROOT / "knowledge" / "cards_live"
BOOT_M15 = 600
BOOT_H1 = 300
POLL_SEC = 1.5
MAX_CATCHUP = 8          # 较长积压仅补算已有订单，不追发过期信号


SETTINGS_FILE = Path(__file__).resolve().parent / ".live_settings.json"   # 设置页的值存盘（已 gitignore）


_FEISHU_URL = re.compile(r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9_-]{1,128}")
_LOG = logging.getLogger(__name__)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _format_feishu_order(symbol: str, interval: str, order, reason: str,
                         *, reverse_exit: bool = False, previous_order=None) -> str:
    side = "做多" if order.side == "buy" else "做空"
    kind = "突破单" if order.kind == "stop" else "限价单"
    if reverse_exit:
        updated = previous_order is not None and previous_order.side == order.side
        title = "【模拟反向平仓挂单更新】" if updated else "【模拟反向平仓挂单】"
        px_info = (f"{previous_order.entry} → {order.entry}"
                   if updated and previous_order.entry != order.entry else f"{order.entry}")
        text = (f"{title}{symbol} · {interval} · 反向{side}{kind}\n"
                f"平仓触发价：{px_info}（触发仅平仓，不反手开仓）")
    else:
        updated = previous_order is not None and previous_order.side == order.side
        title = "【模拟挂单更新】" if updated else "【模拟挂单信号】"
        text = (f"{title}{symbol} · {interval} · {side}{kind}\n"
                f"入场：{order.entry} | 止损：{order.sl}\n"
                f"止盈 1：{order.tp1} | 止盈 2：{order.tp2}")
        if updated:
            diffs = [
                f"{label} {getattr(previous_order, f)} → {getattr(order, f)}"
                for f, label in (("entry", "入场"), ("sl", "止损"), ("tp1", "止盈 1"), ("tp2", "止盈 2"))
                if getattr(previous_order, f) != getattr(order, f)
            ]
            if diffs:
                text += "\n变更：" + "；".join(diffs)
    if reason:
        text += f"\n理由：{reason[:1000]}"
    return text


def _send_feishu_order(url: str, symbol: str, interval: str, order, reason: str,
                       *, reverse_exit: bool = False, previous_order=None):
    _send_feishu_text(url, _format_feishu_order(symbol, interval, order, reason,
                                                reverse_exit=reverse_exit,
                                                previous_order=previous_order))


def _format_feishu_fill(symbol: str, interval: str, position, order_kind: str = "") -> str:
    side = "多单" if position.side == "buy" else "空单"
    kind = "（突破单）" if order_kind == "stop" else ("（限价单）" if order_kind == "limit" else "")
    return (f"【模拟挂单成交】{symbol} · {interval} · {side}{kind}\n"
            f"成交入场：{position.entry} | 止损：{position.sl}\n"
            f"止盈 1：{position.tp1} | 止盈 2：{position.tp2}")


def _send_feishu_fill(url: str, symbol: str, interval: str, position, order_kind: str = ""):
    _send_feishu_text(url, _format_feishu_fill(symbol, interval, position, order_kind))


def _format_feishu_modify(symbol: str, interval: str, previous_position, position, reason: str = "") -> str:
    side = "多单" if position.side == "buy" else "空单"
    diffs = [
        f"{label} {getattr(previous_position, f)} → {getattr(position, f)}"
        for f, label in (("sl", "止损"), ("tp1", "止盈 1"), ("tp2", "止盈 2"))
        if getattr(previous_position, f) != getattr(position, f)
    ]
    tp1_note = f"{position.tp1}（已平半仓）" if position.half_closed else f"{position.tp1}"
    text = (f"【模拟修改止盈止损】{symbol} · {interval} · {side}\n"
            f"入场：{position.entry}\n"
            f"变更：{'；'.join(diffs)}\n"
            f"当前：止损 {position.sl} | 止盈 1：{tp1_note} | 止盈 2：{position.tp2}")
    if reason:
        text += f"\n理由：{reason[:1000]}"
    return text


def _send_feishu_modify(url: str, symbol: str, interval: str, previous_position, position, reason: str = ""):
    _send_feishu_text(url, _format_feishu_modify(symbol, interval, previous_position, position, reason))


def _format_feishu_exit(symbol: str, interval: str, position, outcome: str,
                        exit_px: float | None, net_R: float | None, *, half_exit: bool = False) -> str:
    side = "多单" if position.side == "buy" else "空单"
    if half_exit:
        if getattr(position,"partial_price",0):
            price=position.partial_price
            gross=position.realized_R*position.initial_risk*position.venue_qty
            return (f"【模拟减仓成交】{symbol} · {interval} · {side}\n"
                    f"减仓均价 {price:g} | 入场 {position.entry:g} | 已实现价差 {gross:+.4f} USDT（未扣费）\n"
                    f"剩余止损 {position.sl} | TP2 {position.tp2}")
        return (f"【模拟半仓止盈提醒】{symbol} · {interval} · {side}\n"
                f"TP1 平半仓：{position.tp1} | 入场：{position.entry}\n"
                f"剩余半仓：止损 {position.sl} | TP2 {position.tp2}")
    r_text = f"{net_R:+.2f}R" if net_R is not None else "—"
    half_note = "（含 TP1 已平半仓）" if position.half_closed else ""
    px_text = f"{exit_px}" if exit_px is not None else "—"
    return (f"【模拟平仓提醒】{symbol} · {interval} · {side} · {outcome}\n"
            f"入场：{position.entry} | 平仓：{px_text}\n"
            f"净盈亏：{r_text}{half_note}")


def _send_feishu_exit(url: str, symbol: str, interval: str, position, outcome: str,
                      exit_px: float | None, net_R: float | None, *, half_exit: bool = False):
    _send_feishu_text(url, _format_feishu_exit(symbol, interval, position, outcome,
                                               exit_px, net_R, half_exit=half_exit))


def _send_feishu_batch(url: str, messages: list[str]):
    for text in messages:
        _send_feishu_text(url, text)


def _send_feishu_text(url: str, text: str) -> dict:
    if not url or not _FEISHU_URL.fullmatch(url):
        return {"ok": False, "error": "请先保存飞书 Webhook URL"}
    try:
        payload = {"msg_type": "text", "content": {"text": text}}
        req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                      headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        with build_opener(_NoRedirect()).open(req, timeout=5) as resp:
            result = json.load(resp)
        if not isinstance(result, dict) or result.get("code", result.get("StatusCode")) != 0:
            _LOG.warning("飞书机器人拒绝了通知，请检查机器人安全设置")
            return {"ok": False, "error": "飞书拒绝了消息，请检查机器人关键词、签名或 IP 白名单设置"}
        return {"ok": True}
    except Exception as exc:
        # 异常和响应正文可能包含 webhook，日志只记录错误类型。
        _LOG.warning("飞书通知发送失败：%s", type(exc).__name__)
        return {"ok": False, "error": "未能发送到飞书，请检查网络和 Webhook URL"}


def load_settings(path: Path | None = SETTINGS_FILE) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8")) if path else {}
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


DEFAULT_SOURCE = "binance_spot"
DEFAULT_MARKET_SOURCE = DEFAULT_SOURCE  # 新部署默认币安现货 XAUTUSDT，已有设置优先。
SOURCES = [(DEFAULT_SOURCE, "币安现货"), ("binance", "币安合约"), ("mt5", "MetaTrader 5 (MT5)"),
           ("tradingview", "TradingView")]
_SOURCE_NAMES = dict(SOURCES)


class _BinancePerpFeed:
    """Only use official USD-M history. Never mix spot or Demo bars into a signal."""
    PRESETS = list(dict.fromkeys([*C.PRESET_SYMBOLS, "NVDAUSDT", "QQQUSDT"]))

    def __init__(self):
        self.backend = "binance_fapi"
        self.last_error = ""

    def _use(self, name, *args):
        try:
            result = getattr(F,name)(*args)
            self.last_error = ""
            return result
        except Exception as exc:
            self.last_error = str(exc)
            raise

    def klines(self, *args):
        return self._use("klines", *args)

    def price(self, *args):
        return self._use("price", *args)


_FEEDS = {DEFAULT_SOURCE: SPOT, "binance": _BinancePerpFeed(), "mt5": MT5, "tradingview": TV}
_BINANCE_SOURCES = {DEFAULT_SOURCE, "binance"}


def _normalize_symbol(symbol: str, source: str) -> str | None:
    symbol = symbol.strip()
    if source == "tradingview":
        return TV.normalize_symbol(symbol)
    if source in _BINANCE_SOURCES:
        symbol = symbol.upper()
        pattern = r"[A-Z0-9]{3,20}"
    else:
        pattern = r"[A-Za-z0-9_.#&+/-]{1,64}"
    return symbol if re.fullmatch(pattern, symbol) else None


def _presets(source: str) -> list[str]:
    if source == 'mt5':
        return MT5.presets()
    return getattr(_FEEDS[source], "PRESETS", C.PRESET_SYMBOLS)


def switch_symbol(source, symbol, target):
    if source == target or (source in _BINANCE_SOURCES and target in _BINANCE_SOURCES):
        return symbol
    return MT5.PRESETS[0] if target == "mt5" else _presets(target)[0]


def spot_only_error(sym):
    if sym in ("NVDAUSDT","QQQUSDT"):
        return f"{sym} 是币安 TradFi 永续合约，请选择「币安合约」而非现货"
    return f"币安现货行情不可用或未找到品种：{sym}"


def saved_market(path: Path | None = SETTINGS_FILE) -> tuple[str, str, str]:
    """上次用的品种和周期；没有或不合法就用默认。"""
    s = load_settings(path)
    source = s.get("source")
    has_source = isinstance(source, str) and source in _FEEDS
    source = source if has_source else DEFAULT_MARKET_SOURCE
    stored_symbol = s.get("symbol") if has_source else None
    sym = _normalize_symbol(stored_symbol, source) if isinstance(stored_symbol, str) else None
    sym = sym or (MT5.PRESETS[0] if source == 'mt5' else _presets(source)[0])
    iv = s.get("interval", "15m")
    if not isinstance(iv, str) or iv not in C.TF_PAIR:
        iv = "15m"
    return sym, iv, source


SWITCHES={"reverse_close":"Demo 反向平仓", "early_wake":"铁丝网提前唤醒", "author_shadow":"作者原版影子策略"}


class LiveEngine:
    # 周期标签和高周期行情提供器仍由 sim 进程共享，锁顺序：context → market → lock。
    _context_lock = threading.RLock()

    def __init__(self, symbol: str | None = None, interval: str = "15m",
                 settings_path: Path | None = SETTINGS_FILE, heat_cache: Path | None = HEAT.CACHE_FILE,
                 *, source: str = DEFAULT_SOURCE, instance_id: str | None = None):
        if instance_id is not None and not re.fullmatch(r'm[1-9][0-9]*', instance_id):
            raise ValueError('无效监控编号')
        self.instance_id = instance_id or 'default'
        self.on_mt5_resolved = None
        self._stop_event = threading.Event()
        self._threads = []
        self._capture_stream = None
        if instance_id:
            settings_path = None  # 多路设置由管理器统一持久化
        self.settings_path = settings_path       # None = 不存盘（测试用）
        self.symbol = symbol if symbol is not None else _presets(source)[0]
        self.source = source
        self._market_lock = threading.Lock()  # 切源与 AI 推进互斥；不会在持锁时等待行情
        self.interval = interval
        self.high_interval = C.TF_PAIR[interval] if instance_id else C.set_timeframe(interval)
        self.tf_sec = C.TF_SECONDS[interval]
        self.lock = threading.RLock()
        self.m15: pd.DataFrame | None = None
        self.h1: pd.DataFrame | None = None
        self.forming: dict | None = None
        self.forming_h1: dict | None = None
        self.price: float | None = None
        self.queue: collections.deque[int] = collections.deque()
        self.runner: EpisodeRunner | None = None
        self.ai: AIDecider | None = None
        self._plan_retry_index: int | None = None
        self.paused = False
        self.ai_busy = False
        self.ai_task = ""
        self.error = ""
        self.ai_error = ""
        self.ai_retry_at = 0.0
        self.feed_notice = ""
        self.connectivity_failed = False
        self.share_telemetry = False
        self.reverse_close = self.early_wake = self.author_shadow = True
        self.reverse_since = 0
        self.orderflow_on = True                # 默认开启订单流/期权辅助
        self.heat_ai_on = True                  # 默认开启热力图/成交量辅助
        self.feishu_webhook_url = ""
        self._restore_settings()                # 读回上次设置页存的值（没有就用默认）
        self.execution_adapter = ExecutionAdapter(
            symbol=self.symbol if source == "binance" else "BTCUSDT",
            trade_allowed=source == "binance",
        )
        prefix = f'.heat_{instance_id}' if instance_id else '.heat'
        if instance_id and heat_cache:
            heat_cache = heat_cache.with_name(f'{prefix}_cache.jsonl')
        spot_cache = heat_cache.with_name(f'{prefix}_spot_cache.jsonl') if heat_cache else None
        # Never reload depth buckets captured on the old Demo endpoint.
        if heat_cache:
            heat_cache = heat_cache.with_name(heat_cache.stem + "_fapi" + heat_cache.suffix)
        self._heat_feeds = {"binance": HEAT.HeatFeed(cache_path=heat_cache),
                            DEFAULT_SOURCE: HEAT.HeatFeed(cache_path=spot_cache, feed=SPOT)}
        self.history: list[dict] = []          # 已结束的实盘局（新的在后）
        self.pending_labels: list[str] = []
        self.started = False
        # 流式：当前这次 AI 调用的思考/正文缓冲 + 历史段落（SSE 推给页面）
        self.stream_cond = threading.Condition(self.lock)
        self.stream_seq = 0
        self.stream_cur = {"id": 0, "reasoning": "", "content": "", "t": 0, "phase": "", "done": True}
        self.stream_log: list[dict] = []       # 过去几段，新的在后
        self.switch_req: dict | None = None     # 待处理的切换请求
        self._decision_requested = False
        self._order_window = None
        self._intrabar_fill = None
        self._last_action_time = None
        self._checkpoint_path = LIVE_EP_DIR / '.active.json.gz' if settings_path == SETTINGS_FILE else (
            settings_path.with_suffix('.active.json.gz') if settings_path else None)
        if instance_id:
            self._checkpoint_path = LIVE_EP_DIR / f'.active_{instance_id}.json.gz'
        self._offline_end = -1
        self._restored_id = None
        self._save_failed = False
        self._poll_wakeup = threading.Event()
        self._worker_wakeup = threading.Event()
        demo_resting.init(self)
        LIVE_EP_DIR.mkdir(parents=True, exist_ok=True)
        LIVE_CARDS_DIR.mkdir(parents=True, exist_ok=True)
        self._load_history()
        self._load_pending()      # 恢复上次没补完标签的局（重启不丢，B 修复）

    # ---------------- 启动 ----------------
    def import_single_checkpoint(self):
        """首次启用时让 m1 接手旧局；沿用原局号和已有动作 ID。"""
        if self.instance_id != 'm1':
            raise ValueError('单路存档只能导入首路')
        previous = LIVE_EP_DIR / '.active.json.gz'
        if previous.exists() and not self._checkpoint_path.exists():
            previous.replace(self._checkpoint_path)
        pending = LIVE_EP_DIR / '.pending_labels.json'
        if pending.exists() and not self._pending_file().exists():
            pending.replace(self._pending_file())
            self._load_pending()

    def _activate_context(self):
        self.high_interval = C.set_timeframe(self.interval)
        D.H1_PROVIDER = self._h1_provider

    def start(self):
        with self.lock:
            if self.started or self._stop_event.is_set():
                return
            self.started = True
            if self.instance_id == 'default':
                self._activate_context()
            for name, target in [('live-poll', self._poll_loop), ('market-snapshots', self._capture_loop),
                                 ('demo-limit', lambda: demo_resting.watch(self)), ('live-ai', self._worker_loop)]:
                thread = threading.Thread(target=target, name=f'{name}-{self.instance_id}', daemon=True)
                self._threads.append(thread)
                thread.start()

    def stop(self):
        """删除一路不作废其模拟局；已落盘的检查点、历史和经验卡都保留。"""
        self._stop_event.set()
        self._rest_wake.set()
        self._poll_wakeup.set()
        self._worker_wakeup.set()
        with self.stream_cond:
            self.started = False
            self.stream_cond.notify_all()
            stream = self._capture_stream
        if stream is not None:
            stream.stop()
        for feed in self._heat_feeds.values():
            feed.stop()
        deadline = time.monotonic() + 1
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(max(0, deadline - time.monotonic()))

    def trading_status(self) -> dict:
        adapter = getattr(self, 'execution_adapter', None)
        if adapter is not None:
            status=adapter.status()
            if status.get("mode")=="demo" and getattr(self,"source",None)=="binance":
                status=dict(status,demo_limit_monitor=demo_resting.monitoring(self),
                            limit_order=demo_resting.public(self))
            return status
        return {
            "mode": "paper", "enabled": False, "reason": "执行器未初始化",
            "symbol": self.symbol, "last_error": "",
        }

    def emergency_stop(self) -> dict:
        adapter = getattr(self, 'execution_adapter', None)
        if adapter is None:
            return {"ok": False, "error": "执行器未初始化"}
        if demo_resting.busy(self):
            self.paused = True
            if demo_resting.request(self,emergency=True):
                return {"ok":True,"message":"已请求撤销 Demo 限价单，核对后仅退出实际成交量"}
        if demo_reverse.busy(self):
            self.paused = True
            demo_reverse.request_cancel(self)
            return {"ok":True,"message":"已请求撤销反向委托并平仓"}
        result = adapter.emergency_stop()
        if result.get("ok"):
            self.paused = True
        return result

    def _sync_execution(self, previous_position, position, previous_done: bool,
                        done: bool, episode_id: str, *, previous_order=None):
        adapter = getattr(self, 'execution_adapter', None)
        if adapter is None or not adapter.enabled:
            return
        adapter.trade_allowed = (getattr(self, "source", None) == "binance"
                                 and getattr(getattr(self, "_feed", None), "backend", "") != "binance_spot_proxy")
        before = dataclasses.asdict(previous_position) if previous_position is not None else None
        # A quote can cross both targets in one poll. Execute one confirmed
        # full exit instead of fabricating or retrying an intermediate TP1 leg.
        if (done and not previous_done and previous_position and position and
                previous_position.venue_qty and not previous_position.half_closed and position.half_closed):
            position=dataclasses.replace(previous_position)
            self.runner.state.position=position
            if self.runner.ep.steps:
                last=self.runner.ep.steps[-1]
                last["position"]=dataclasses.asdict(position)
                last.setdefault("extra",{})["half_closed"]=False
        current = dataclasses.asdict(position) if position is not None else None
        if (current and not before and previous_order and previous_order.kind=="limit"
                and adapter.config.mode=="demo"):
            current["_limit_until"]=demo_liquidity.expires(previous_order,self.interval)
        try:
            receipts = adapter.reconcile(before, current, previous_done, done, episode_id)
            if fill_basis.active(self) and self.runner and self.runner.episode_id==episode_id:
                try:
                    fill_basis.settle(self, receipts)
                except fill_basis.AwaitingPrice:
                    fill_basis.defer(self, receipts)
                    return False
        except UnfilledLimit as exc:
            # A terminal, zero-quantity FOK is a cancelled intent, never a simulated fill.
            with self.lock:
                r=self.runner
                if r.episode_id!=episode_id:
                    raise
                if previous_position is not None:
                    if done or not position.half_closed or previous_position.half_closed:
                        raise
                    r.state.position=dataclasses.replace(previous_position)
                    self._intrabar_fill=self._venue_quote=None
                    if r.ep.steps and r.ep.steps[-1].get("position"):
                        r.ep.steps[-1]["position"]=dataclasses.asdict(previous_position)
                    adapter._record("减仓未成交，保留原仓和保护止损")
                    self._save_active()
                    return False
                r.state.position=None
                r.state.pending=None
                r.state.risk=0
                self._intrabar_fill=self._order_window=None
                step=r.ep.steps[-1]
                if (isinstance(exc,DemoLimitWait) and previous_order is not None and not r.done
                        and previous_order.kind=="limit" and adapter.config.mode=="demo"
                        and time.time()<demo_liquidity.expires(previous_order,self.interval)):
                    # Only for a pre-submit liquidity miss. No POST, no order ID, no TTL extension.
                    previous_order._wait_reason=str(exc)
                    previous_order._probe_qty=exc.quantity
                    previous_order._probe_after=time.monotonic()+2
                    r.state.pending=previous_order
                    if (step.get("extra") or {}).get("intrabar"):
                        r.ep.steps.pop()
                    else:
                        step.update(position=None,pending=dataclasses.asdict(previous_order),
                            decision=dataclasses.asdict(BarDecision("hold",reason=str(exc))),
                            extra={"applied":False,"no_fill":True})
                    adapter._record("已触价，等待 Demo 盘口："+str(exc))
                    self._save_active()
                    return False
                step.update(position=None,pending=None,
                    decision=dataclasses.asdict(BarDecision("cancel",reason=str(exc))),
                    extra={"applied":True,"no_fill":True})
                r._finish(str(exc))
                if "-5021" in str(exc):
                    _LOG.warning("%s %s FOK -5021: flat, no orders, skipped entry; monitoring continues",
                                 self.symbol, episode_id)
                adapter._record(str(exc))
                self._save_active()
            return False
        except Exception as exc:
            with self.lock:
                self.paused = True
                self.error = f"{adapter.environment_label} 执行异常，已暂停新交易：{exc}"
                if (previous_position is not None and position is not None
                        and position.half_closed and not previous_position.half_closed
                        and getattr(adapter, 'tp1_confirmed', None) is False
                        and self.runner and self.runner.episode_id == episode_id
                        and self.runner.state.position is position):
                    self.runner.state.position = dataclasses.replace(previous_position)
                    self._save_active()
            _LOG.exception("%s execution failed", adapter.environment_label)
            return False

    # Backward-compatible private name used by older tests/integrations.
    def _sync_demo_execution(self, previous_position, position, previous_done: bool,
                             done: bool, episode_id: str, *, previous_order=None):
        return self._sync_execution(previous_position, position, previous_done, done, episode_id,
                                    previous_order=previous_order)

    def trading_config_status(self):
        return trading_config.public_status()

    def apply_trading_config(self):
        """Rebind this engine after credentials/mode are saved by the manager."""
        if demo_resting.busy(self):
            return dict(ok=False,error="请先暂停并等待 Demo 预挂单对账完成")
        adapter = getattr(self, 'execution_adapter', None)
        if adapter is None:
            return {'ok': False, 'error': '执行器未初始化'}
        state = self.state()
        if state.get('position') or state.get('pending') or adapter.quantity:
            return {'ok': False, 'error': '当前环境有持仓或待触发策略单，请先平仓并确认同步后再切换'}
        with _ACCOUNT_LOCK:
            ex = adapter.executor
            if ex is not None:
                try:
                    if any(abs(float(row.get('positionAmt', 0))) > 0 for row in ex.all_positions()):
                        return {'ok': False, 'error': '当前交易账户仍有持仓，禁止切换环境或修改当前账户 Key'}
                except Exception as exc:
                    return {'ok': False, 'error': f'无法确认当前账户持仓，已拒绝切换：{exc}'}
            adapter.bind_market(self.symbol, trade_allowed=self.source == 'binance')
            if adapter.enabled:
                try:
                    adapter.on_restore(None, '')
                except Exception as exc:
                    return {'ok': False, 'error': f'新环境对账失败：{exc}'}
        return {'ok': True, 'trading': adapter.status()}

    @property
    def _feed(self):
        return _FEEDS[self.source]

    @property
    def heat(self):
        return self._heat_feeds.get(self.source)

    def _bootstrap(self):
        if self.source == 'mt5':
            actual = MT5.resolve(self.symbol)
            if self.on_mt5_resolved:
                self.on_mt5_resolved(self, actual)
            elif actual != self.symbol:
                with self.lock:
                    self.symbol = actual
                    if not self._save_settings():
                        raise RuntimeError('无法保存 MT5 实际品种名称')
        m, fm = self._feed.klines(self.symbol, self.interval, BOOT_M15)
        h, fh = self._feed.klines(self.symbol, self.high_interval, BOOT_H1)
        if len(m) < C.WARMUP_BARS or h.empty:
            raise RuntimeError(f"{self.symbol} 历史行情不足，等待至少 {C.WARMUP_BARS} 根主周期 K 线")
        m, h = F.add_indicators(m, self.interval), F.add_indicators(h, self.high_interval)
        if self.source=="binance":
            high_sec=C.TF_SECONDS[self.high_interval]
            if int(h.time.iloc[-1])+high_sec != (int(m.time.iloc[-1])+self.tf_sec)//high_sec*high_sec:
                raise RuntimeError("合约主图与大周期初始化不一致")
        price = fm["close"] if fm else float(m["close"].iloc[-1])
        if self._stop_event.is_set():
            return
        if self.source == "binance" and getattr(self._feed, "backend", "") == "binance_spot_proxy":
            self.orderflow_on = False
            self.heat_ai_on = False
            self.feed_notice = "币安永续 REST 暂不可达，信号临时使用币安现货公共行情；当前行情不适合提交新订单，已禁止开新仓。"
        if self.heat is not None and self.heat_ai_on:
            self.heat.start(self.symbol, price)
            if self._stop_event.is_set():
                self.heat.stop()
                return
            if self.heat.symbol != self.symbol:
                self.heat.set_symbol(self.symbol, price)
        with self.lock:
            if self._checkpoint_path and self._checkpoint_path.exists():
                try:
                    m = checkpoint.restore(self, self._checkpoint_path, m, official=self.source=="binance",forming=fm)
                    self._restored_id = self.runner.episode_id
                except Exception as exc:
                    self.runner = self.ai = None
                    raise RuntimeError(f'恢复原模拟局失败，暂停开新局：{exc}') from exc
            self.m15, self.h1 = m, h
            self.forming, self.forming_h1 = fm, fh
            if self.source=="binance" and self.runner and self._restored_id:
                self._save_active()
            self.price = price
            self.error = ""
            self.connectivity_failed = False
        adapter = getattr(self, 'execution_adapter', None)
        if adapter is not None and adapter.enabled:
            try:
                if demo_resting.busy(self):
                    self._rest_wake.set()
                elif not demo_reverse.pending_recovery(self) and not self._reconcile_demo_flat(restoring=True):
                    position = self.runner.state.position if self.runner is not None else None
                    if position is not None and self.runner.ep and adapter.config.mode=="demo":
                        adapter._opening_client=next(((s.get("extra") or {}).get("venue_client_id","")
                            for s in self.runner.ep.steps if (s.get("decision") or {}).get("action")=="filled"),"")
                    adapter.on_restore(position, self.runner.episode_id if self.runner is not None else "")
                    fill_basis.restore(self)
                    if self.runner and position is None and self.runner.state.pending:
                        pending = self.runner.state.pending
                        reason = self._demo_entry_guard(pending.entry, pending.sl)
                        if reason:
                            with self.lock:
                                self.runner.state.pending = None
                                j = self.queue[0]-1 if self.queue else len(m)-1
                                decision = BarDecision("cancel", reason=f"[入场风控] 恢复时取消未触发策略单：{reason}")
                                self.runner.ep.steps.append(_snap(j, m.iloc[j], self.runner.state, decision,
                                                                  extra={"applied":True,"restored":True}))
                                self._save_active()
            except Exception as exc:
                with self.lock:
                    self.paused = True
                    self.error = f"{adapter.environment_label} 重启对账失败，已暂停：{exc}"
                    _LOG.exception("%s restore reconciliation failed",self.symbol)
                    adapter._record("重启对账失败",str(exc))

    def _reconcile_demo_flat(self, *, restoring=False):
        """A local strategy position cannot outlive a confirmed flat Demo account."""
        adapter = getattr(self, 'execution_adapter', None)
        r = self.runner
        if (adapter is None or not adapter.enabled or adapter.config.mode not in ('demo','live')
                or r is None or r.done or r.ep is None or r.state.position is None):
            return False
        now = time.monotonic()
        if not restoring and getattr(self, '_demo_flat_episode', None) != r.episode_id:
            self._demo_flat_episode = r.episode_id
            self._demo_flat_check_at = now + 30
            return False
        if not restoring and now < getattr(self, '_demo_flat_check_at', 0):
            return False
        self._demo_flat_check_at = now + 30
        try:
            with _ACCOUNT_LOCK:
                if not adapter.demo_flat_without_orders(r.episode_id):
                    return False
        except Exception:
            # Unavailable or ambiguous exchange data cannot authorize a local reset.
            return False
        with self.lock:
            if r is not self.runner or r.done or r.state.position is None:
                return False
            if r.ep.episode_id != r.episode_id:
                raise RuntimeError('对账时模拟局编号不一致')
            archive = LIVE_EP_DIR / (adapter.config.mode + '_reconciled')
            archive.mkdir(mode=0o700, exist_ok=True)
            checkpoint.write(archive / f'{r.episode_id}-{time.time_ns()}.json.gz', checkpoint.snapshot(self))
            doc = dataclasses.asdict(r.ep)
            doc.update(symbol=self.symbol, outcome=f'{adapter.environment_label} 已确认空仓，按账户状态结束本地局',
                       gross_R=None, cost_R=None, net_R=None, result_R=None,
                       meta={'source':f'{self.source}_live','symbol':self.symbol,'interval':self.interval,
                             'exchange_reconciled':True})
            finished = LIVE_EP_DIR / f'{r.episode_id}.json'
            if finished.exists():
                doc = json.loads(finished.read_text(encoding='utf-8'))
            else:
                checkpoint.write(finished, doc)
            self.history = [h for h in self.history if h['episode_id'] != r.episode_id]
            self.history.append(self._summary(doc))
            self.history = self.history[-30:]
            self.runner = self.ai = None
            self._restored_id = self._order_window = self._intrabar_fill = self._plan_retry_index = None
            self.queue.clear()
            self._save_active()
            adapter.sync_confirmed_demo_flat()
        return True


    def _save_active(self):
        path = getattr(self, '_checkpoint_path', None)
        if not path:
            return
        self._save_failed = True
        if self.runner is None:
            path.unlink(missing_ok=True)
        else:
            checkpoint.write(path, checkpoint.snapshot(self))
        self._save_failed = False

    def _h1_provider(self, m15_close_time: int, n: int | None):
        h = self.h1
        hi_sec = C.TF_SECONDS[self.high_interval]
        closed = h[h["time"] + hi_sec <= m15_close_time]
        if n:
            closed = closed.tail(n)
        return closed.reset_index(drop=True)

    # ---------------- 流式：AI 边想边推 ----------------
    def _open_stream(self, phase: str):
        """一根 K 线的决策开始：开一段新流（本段内的重试都并进来）。"""
        with self.stream_cond:
            self.stream_seq += 1
            self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "",
                               "t": int(time.time()), "phase": phase, "done": False}
            self.ai_busy = True
            self.ai_task = {"plan": "开局判周期", "manual": "手动模拟决策"}.get(phase, "逐根决策")
            self.stream_cond.notify_all()

    def _make_sink(self, phase: str, try_idx: int = 0):
        """返回写入当前段的 sink。try_idx>0 表示本段内的重试，先插一个分隔标记。
        若还没开段（兼容直接调用），则补开一段。"""
        with self.stream_cond:
            if self._stop_event.is_set():
                raise InterruptedError('监控已停止')
            if self.stream_cur.get("done", True):
                self._open_stream_locked(phase)
            if try_idx > 0:
                sep = f"\n\n── 第 {try_idx + 1} 次（重挑，上次不合规）──\n"
                self.stream_cur["content"] += sep
                self.stream_cond.notify_all()

        def sink(piece: str, kind: str):
            with self.stream_cond:
                if self._stop_event.is_set():
                    raise InterruptedError('监控已停止')
                if kind == "reasoning":
                    self.stream_cur["reasoning"] += piece
                else:
                    self.stream_cur["content"] += piece
                self.stream_cond.notify_all()
        return sink

    def _open_stream_locked(self, phase: str):
        """已持 stream_cond 时开段。"""
        self.stream_seq += 1
        self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "",
                           "t": int(time.time()), "phase": phase, "done": False}
        self.ai_busy = True
        self.ai_task = {"plan": "开局判周期", "manual": "手动模拟决策"}.get(phase, "逐根决策")
        self.stream_cond.notify_all()

    def _flush_stream(self):
        with self.stream_cond:
            cur = self.stream_cur
            cur["done"] = True
            if cur["reasoning"] or cur["content"]:
                self.stream_log.append(dict(cur))
                self.stream_log = self.stream_log[-12:]
            self.stream_cond.notify_all()

    def _capture_loop(self):
        try:
            self._capture_until_stopped()
        finally:
            if self._capture_stream is not None:
                self._capture_stream.stop()
                self._capture_stream = None

    def _capture_until_stopped(self):
        """网络与存储不占用 AI 线程；单线程拥有 stream，切换后丢弃旧请求。"""
        from microstructure import storage, tradeflow
        stream = active = None
        due = 0
        while not self._stop_event.is_set():
            try:
                with self.lock:
                    key = self.source, self.symbol, self.interval, self.orderflow_on, self.heat_ai_on
                    frame, price, heat = self.m15, self.price, self.heat
                source, symbol, interval, flow_on, heat_on = key
                if key != active:
                    if stream is not None:
                        stream.stop()
                        self._capture_stream = None
                    stream, active, due = None, key, 0
                if (source not in _BINANCE_SOURCES or not (flow_on or heat_on) or
                        frame is None or price is None or time.monotonic() < due):
                    self._stop_event.wait(1)
                    continue
                due = time.monotonic() + 30
                data = {}
                if flow_on:
                    if stream is None:
                        try:
                            from microstructure.stream import MarketStream
                            stream = MarketStream(symbol, spot=source == DEFAULT_SOURCE)
                            with self.lock:
                                self._capture_stream = stream
                                if self._stop_event.is_set():
                                    return
                                stream.start()
                        except Exception:
                            stream = None
                            _LOG.exception('实时深度不可用，保留K线成交数据')
                    try:
                        data['options'] = OF.snapshot_data(symbol, interval)
                    except Exception:
                        _LOG.exception('衍生品数据不可用')
                    if self._stop_event.is_set():
                        return
                    try:
                        minutes, _ = _FEEDS[source].klines(symbol, '1m', 180)
                        data['flow'] = tradeflow.features(minutes, '1m')
                    except F.FeedVerification as exc:
                        _LOG.warning("%s 1m 成交数据本轮未确认，下轮重试：%s", symbol, exc)
                    except Exception:
                        _LOG.exception('%s 分钟成交数据不可用', symbol)
                    if stream is not None:
                        data['book'] = stream.snapshot()
                if heat_on and heat is not None and heat.symbol == symbol:
                    try:
                        atr = float(frame['atr'].iloc[-1])
                        profile = heat.profile_data(price, atr)
                        profile['text'] = '\n'.join(filter(None, [heat.ai_text(price, atr), profile.get('text')]))
                        data['profile'] = profile
                    except Exception:
                        _LOG.exception('成交分布不可用')
                if data and not self._stop_event.is_set() and key == (self.source, self.symbol, self.interval, self.orderflow_on, self.heat_ai_on):
                    if source=="binance":
                        data["analysis_source"]="fapi.binance.com"
                    storage.save(source, symbol, interval, time.time_ns() // 1000000, data)
            except Exception:
                _LOG.exception('市场快照采集失败')
                self._stop_event.wait(5)

    def _market_context(self, frame):
        from microstructure import context, tradeflow
        if self.source not in _BINANCE_SOURCES or not (self.orderflow_on or self.heat_ai_on):
            return {}
        period = C.TF_SECONDS[self.interval]
        close = int(frame['time'].iloc[-1]) + period
        # 补跑积压K线绝不能带入现在的盘口。最新一根则按实际决策时刻取数。
        now = time.time_ns() // 1000000
        cutoff = now if close <= now / 1000 < close + period else close * 1000
        data = context.at_close(self.source, self.symbol, self.interval, cutoff, period,
                                flow=self.orderflow_on, heat=self.heat_ai_on,
                                required_origin="fapi.binance.com" if self.source=="binance" else None)
        if self.orderflow_on:
            tf_flow = tradeflow.features(frame, self.interval)
            if tf_flow.get('available'):
                cur_flow = data.get('flow') or {}
                if not cur_flow.get('available'):
                    if not data:
                        data = dict(source=self.source, symbol=self.symbol, interval=self.interval,
                                    available_ms=close * 1000, age_s=(cutoff - close * 1000) // 1000)
                    data['flow'] = tf_flow
                elif cur_flow.get('interval') != self.interval:
                    merged = dict(cur_flow)
                    merged['text'] = '\n'.join(filter(None, [cur_flow.get('text', ''),
                                                             f"当前周期{self.interval}：{tf_flow['text']}"]))
                    if tf_flow.get('divergence') is not None:
                        merged['divergence'] = tf_flow['divergence']
                    data['flow'] = merged
        return data

    def stream_events(self):
        """SSE 生成器：先发快照，再按片段推增量。只比较长度，不排队，断线重连也不会乱。"""
        def ev(name, data):
            return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self.stream_cond:
            log = [dict(x) for x in self.stream_log[-6:]]
            cur = dict(self.stream_cur)
        yield ev("snapshot", {"log": log, "cur": cur})
        cid, r_len, c_len, done = cur["id"], len(cur["reasoning"]), len(cur["content"]), cur["done"]
        idle = 0
        while not self._stop_event.is_set():
            with self.stream_cond:
                self.stream_cond.wait(timeout=1.0)
                if self._stop_event.is_set():
                    return
                cur = dict(self.stream_cur)
            if cur["id"] != cid:
                yield ev("start", cur)
                cid, r_len, c_len, done = cur["id"], len(cur["reasoning"]), len(cur["content"]), cur["done"]
                idle = 0
                continue
            out = {}
            if len(cur["reasoning"]) > r_len:
                out["reasoning"] = cur["reasoning"][r_len:]; r_len = len(cur["reasoning"])
            if len(cur["content"]) > c_len:
                out["content"] = cur["content"][c_len:]; c_len = len(cur["content"])
            if out:
                out["id"] = cid
                yield ev("delta", out)
                idle = 0
            if cur["done"] and not done:
                done = True
                yield ev("end", {"id": cid})
            idle += 1
            if idle >= 15:
                idle = 0
                yield ": ping\n\n"

    # ---------------- 行情轮询 ----------------
    def _poll_market(self, h1_tick: int) -> int:
        m, fm = self._feed.klines(self.symbol, self.interval, 8)
        with self.lock:
            previous = self.m15
        last_t = int(previous["time"].iloc[-1])
        fresh = m[m["time"] > last_t]
        if len(fresh) and int(fresh["time"].iloc[0]) - last_t > self.tf_sec:
            m, fm = self._feed.klines(self.symbol, self.interval, 200)
            fresh = m[m["time"] > last_t]
        updated = previous
        if self.source=="binance":
            updated = F.primary_quotes.merge(previous,m,self.interval,F.add_indicators)
        elif len(fresh):
            if self.source in ('binance', 'binance_spot') and any(
                    int(t) != last_t + i * self.tf_sec for i, t in enumerate(fresh.time, 1)):
                raise RuntimeError('行情存在缺口，保留当前模拟局并等待补齐')
            base = previous.drop(columns=['atr', 'ema20', 'close_time'], errors='ignore')
            updated = F.add_indicators(pd.concat([base, fresh], ignore_index=True), self.interval)
        if self.source=="binance" and len(fresh) and len(m)<200:
            # Check a broader overlap at each close without queuing any old candle twice.
            expanded, newest = self._feed.klines(self.symbol,self.interval,200)
            if int(expanded.time.iloc[-1]) != int(m.time.iloc[-1]):
                raise RuntimeError("行情复核跨越收盘，下一轮重试")
            updated=F.primary_quotes.merge(previous,expanded,self.interval,F.add_indicators)
            fm=newest
        refresh_high = len(fresh) > 0 or h1_tick <= 0
        if refresh_high:
            h, fh = self._feed.klines(self.symbol, self.high_interval, BOOT_H1)
            if h.empty:
                raise RuntimeError("大周期无已收盘 K 线")
            h = F.add_indicators(h, self.high_interval)
            if self.source=="binance" and int(h.time.iloc[-1])+C.TF_SECONDS[self.high_interval] != (
                    int(updated.time.iloc[-1])+self.tf_sec)//C.TF_SECONDS[self.high_interval]*C.TF_SECONDS[self.high_interval]:
                raise RuntimeError("合约主图与大周期收盘时点不一致")
            h1_tick = 2 if self.source == "tradingview" else 20
        price = fm["close"] if fm else float(updated["close"].iloc[-1])
        # 指标和大周期成功后才一起提交主图游标与决策队列，失败留待下轮补抓。
        with self.lock:
            self.m15, self.forming, self.price = updated, fm, price
            if getattr(self, '_order_window', None) is not None and fm:
                self._observe_after_order(fm)
            if getattr(self, '_intrabar_fill', None) is not None and fm:
                self._observe_window(self._intrabar_fill, fm)
            if refresh_high:
                self.h1, self.forming_h1 = h, fh
            self.queue.extend(range(len(previous), len(updated)))
            self.error = ""
            self.connectivity_failed = False
        wakeup = getattr(self, '_worker_wakeup', None)
        if wakeup is not None:
            wakeup.set()
        if len(fresh):
            self._check_labels()
        return h1_tick - 1

    def _shadow_owner(self):
        from .demo_fills import owner_for
        a = self.execution_adapter
        if self.source=="binance" and a.enabled and a.config.mode=="demo" and demo_reverse.bound(self):
            return owner_for("demo",a.config.api_key)
        return None

    def _shadow_tick(self):
        if self.paused or not self.author_shadow or self.switch_req:
            return
        try:
            owner=self._shadow_owner()
            if not owner or getattr(self._feed,"backend","")=="binance_spot_proxy":
                return
            frame=self.m15
            if frame is None or self.h1 is None or len(frame)<C.WARMUP_BARS:
                return
            from . import shadow
            stamp=int(frame.time.iloc[-1])
            if shadow.due(self.symbol,self.interval,owner,stamp):
                context=self._market_context(frame.tail(C.CONTEXT_BARS))
                shadow.offer(self.symbol,self.interval,frame,self.h1,context,self.orderflow_on,owner)
        except Exception as exc:
            _LOG.warning("影子策略未排入本轮 (%s)",type(exc).__name__)

    def shadow_status(self):
        from . import shadow, demo_fills
        owner=self._shadow_owner()
        view=shadow.report(self.symbol,self.interval,owner,demo_fills.DB) if owner else {}
        return dict(symbol=self.symbol,interval=self.interval,enabled=self.author_shadow,eligible=bool(owner),
                    paused=self.paused,reverse_close=self.reverse_close,early_wake=self.early_wake,**view)

    def _poll_loop(self):
        h1_tick = 0
        failures = 0
        while not self._stop_event.is_set():
            self._poll_wakeup.clear()
            try:
                self._apply_switch()
                if self.m15 is None:
                    self._restoring=True
                    try:
                        self._bootstrap()
                    finally:
                        self._restoring=False
                    h1_tick = 2 if self.source == "tradingview" else 20
                    continue
                h1_tick = self._poll_market(h1_tick)
                if failures:
                    _LOG.warning("%s %s 行情已恢复，之前连续失败 %d 次", self.symbol, self.interval, failures)
                    failures = 0
                self._shadow_tick()
            except Exception as e:
                failures += 1
                if failures in (1,3) or failures % 30 == 0:
                    _LOG.warning("%s %s 行情重试 #%d (%s)", self.symbol, self.interval,
                                 failures, type(e).__name__)
                name = _SOURCE_NAMES[self.source]
                with self.lock:
                    self.error = f"{name}行情获取失败：{e}"
                    self.connectivity_failed = (
                        (self.source == "binance" and isinstance(e, F.FeedUnavailable)
                         and not isinstance(e, F.FeedVerification))
                        or (self.source == "tradingview" and isinstance(e, TV.FeedUnavailable))
                    )
            delay = 15 if self.source == "tradingview" else (5 if self.m15 is None else POLL_SEC)
            self._poll_wakeup.wait(delay)

    # ---------------- AI 决策线程 ----------------
    def _worker_loop(self):
        while not self._stop_event.is_set():
            try:
                if not self._context_lock.acquire(timeout=.25):
                    continue
                try:
                    if self._stop_event.is_set():
                        return
                    self._activate_context()
                    wakeup = getattr(self, '_worker_wakeup', None)
                    if wakeup is not None:
                        wakeup.clear()
                    with self._market_lock:
                        delay = self._worker_step()
                    with self.lock:
                        self.ai_error = ""
                        self.ai_retry_at = 0.0
                finally:
                    self._context_lock.release()
                if delay and not self._stop_event.is_set():
                    wakeup = getattr(self, '_worker_wakeup', None)
                    if wakeup is not None:
                        wakeup.wait(delay)
                    else:
                        self._stop_event.wait(delay)
            except Exception as e:
                self._set_busy(False)
                if self._stop_event.is_set():
                    return
                with self.lock:
                    self.ai_error = f"AI 调用出错，20 秒后重试：{e}"
                    self.ai_retry_at = time.time() + 20
                _LOG.warning("%s %s %s AI 请求失败：%s", self.source, self.symbol,
                             self.interval, str(e)[:300])
                self._stop_event.wait(20)

    def _worker_step(self):
        if getattr(self,"_restoring",False) or self.m15 is None or self.switch_req:
            return 1
        if getattr(self, '_save_failed', False):
            with self.lock:
                self._save_active()
        if demo_resting.sync(self):
            return .5
        if not demo_reverse.busy(self) and self._reconcile_demo_flat():
            return 0
        if fill_basis.resume(self):
            return 3
        reverse_delay = demo_reverse.step(self)
        if reverse_delay is not None:
            return reverse_delay
        current = self.runner.state.position if self.runner and not self.runner.done else None
        if current and fill_basis.active(self) and not current.venue_qty:
            # Never manage an exchange position using the plan price or a pre-fill high/low.
            fill_basis.restore(self)
            if not self.runner.state.position.venue_qty:
                return 3
        fill_basis.review(self)
        if self.paused:
            self._decision_requested = False
            adapter = getattr(self, 'execution_adapter', None)
            if adapter is not None and adapter.enabled and self.m15 is not None:
                self._check_live_execution(self.m15)
            return 1
        if self.runner is None or self.runner.done:
            if self.runner is not None and self.runner.done:
                self._finalize(self.runner)
            self._new_episode()
            return 0
        with self.lock:
            if len(self.queue) > MAX_CATCHUP:
                self._offline_end = self.queue[-1]
            j = self.queue[0] if self.queue else None
            df = self.m15
        if j is None:
            if self._check_live_execution(df):
                return 0
            if not self._decision_requested:
                return 0.5
            self._decision_requested = False
            self._decide_latest_close(df)
            return 0
        self._set_busy(True, self._task_name())
        previous_order = (dataclasses.replace(self.runner.state.pending)
                          if self.runner.state.pending is not None else None)
        previous_position = (dataclasses.replace(self.runner.state.position)
                             if self.runner.state.position is not None else None)
        previous_done = self.runner.done
        previous_half_closed = bool(previous_position and previous_position.half_closed)
        bar_t = int(df['time'].iloc[j])
        with self.lock:
            intrabar_fill = getattr(self, '_intrabar_fill', None)
            has_window = intrabar_fill is not None and intrabar_fill['time'] == bar_t
            already_filled = has_window and intrabar_fill.get('filled_here', True)
            if has_window:
                execution_bar = self._observe_window(intrabar_fill, df.iloc[j])
            else:
                execution_bar = self._observe_after_order(df.iloc[j]) if self._order_window else None
        passive = j <= getattr(self, '_offline_end', -1)
        if self.runner.state.position and fill_basis.active(self):
            execution_bar = fill_basis.quote_bar(self, df.iloc[j])
        self.runner.feed(df, j, execution_bar=execution_bar, passive=passive,
                         already_filled=already_filled, wake_on_breakout=getattr(self,"early_wake",True))
        with self.lock:
            self._order_window = None
            if getattr(self, '_intrabar_fill', None) is not None and self._intrabar_fill['time'] <= bar_t:
                self._intrabar_fill = None
            ep = self.runner.ep
            if ep and ep.steps and ep.steps[-1].get('bar_index') == j and 'decision' in ep.steps[-1]:
                self._last_action_time = int(df['time'].iloc[j])
            if self.queue and self.queue[0] == j:
                self.queue.popleft()
            self._save_active()
        if demo_resting.sync(self):
            self._set_busy(False)
            return .5
        synced = self._sync_demo_execution(
            previous_position, self.runner.state.position,
            previous_done, self.runner.done, self.runner.episode_id, previous_order=previous_order,
        )
        self._set_busy(False)
        if synced is not False and not passive:
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=previous_done,
                previous_half_closed=previous_half_closed,
                bar_close=float(df['close'].iloc[j]),
            )
        return 0

    def _dispatch_feishu(self, messages: list[str], name: str = "feishu-notify"):
        if getattr(self, '_stop_event', None) and self._stop_event.is_set():
            return
        url = self.feishu_webhook_url
        if url and messages:
            threading.Thread(target=_send_feishu_batch, name=name, daemon=True,
                             args=(url, list(messages))).start()

    def _build_order_msg(self, previous_order) -> str | None:
        r = self.runner
        if r is None:
            return None
        order = r.state.pending
        if order is not None and order != previous_order:
            pos = r.state.position
            reverse_exit = pos is not None and order.side != pos.side
            last_step = r.ep.steps[-1] if (r.ep and r.ep.steps) else {}
            decision = last_step.get("decision") or {}
            return _format_feishu_order(
                self.symbol, self.interval, dataclasses.replace(order),
                decision.get("reason") or "",
                reverse_exit=reverse_exit,
                previous_order=previous_order,
            )
        return None

    def _build_fill_msg(self, previous_position, previous_order=None) -> str | None:
        r = self.runner
        if r is None or previous_position is not None or r.state.position is None:
            return None
        order_kind = previous_order.kind if previous_order is not None else ""
        return _format_feishu_fill(
            self.symbol, self.interval, dataclasses.replace(r.state.position), order_kind
        )

    def _build_modify_msg(self, previous_position) -> str | None:
        r = self.runner
        if r is None or previous_position is None or r.state.position is None:
            return None
        pos = r.state.position
        if pos.side != previous_position.side or pos.entry != previous_position.entry:
            return None
        # TP1 触发自动移保本已在【模拟半仓止盈提醒】中展示，不再重复推送“修改止盈止损”。
        if (pos.half_closed and not previous_position.half_closed
                and previous_position.tp1 == pos.tp1 and previous_position.tp2 == pos.tp2):
            return None
        if not any(getattr(previous_position, f) != getattr(pos, f) for f in ("sl", "tp1", "tp2")):
            return None
        last_step = r.ep.steps[-1] if (r.ep and r.ep.steps) else {}
        decision = last_step.get("decision") or {}
        reason = (decision.get("reason") or "") if decision.get("action") == "modify" else ""
        return _format_feishu_modify(
            self.symbol, self.interval, previous_position, dataclasses.replace(pos), reason
        )

    def _build_exit_msg(self, previous_done: bool, previous_half_closed: bool, bar_close: float) -> str | None:
        r = self.runner
        if r is None or r.state.position is None:
            return None
        pos = dataclasses.replace(r.state.position)
        if r.done and not previous_done and r.ep is not None and r.ep.result_R is not None:
            last_step = r.ep.steps[-1] if r.ep.steps else {}
            last_dec = last_step.get("decision") or {}
            last_ex = last_step.get("extra") or {}
            exit_px = last_ex.get("exit") if last_dec.get("action") == "auto_exit" else bar_close
            outcome = r.ep.outcome or "平仓"
            net_R = r.ep.net_R if r.ep.net_R is not None else r.ep.result_R
            return _format_feishu_exit(self.symbol, self.interval, pos, outcome, exit_px, net_R)
        if not r.done and pos.half_closed and not previous_half_closed:
            return _format_feishu_exit(
                self.symbol, self.interval, pos, "TP1半仓止盈", pos.tp1, None, half_exit=True
            )
        return None

    def _notify_step_events(self, previous_order, previous_position,
                            previous_done: bool, previous_half_closed: bool, bar_close: float):
        # 按单根 K 线真实发生顺序推送：成交 → 半仓/平仓 → 修改止盈止损 → 新挂单/更新挂单
        msgs = [
            m for m in (
                self._build_fill_msg(previous_position, previous_order),
                self._build_exit_msg(previous_done, previous_half_closed, bar_close),
                self._build_modify_msg(previous_position),
                self._build_order_msg(previous_order),
            ) if m
        ]
        self._dispatch_feishu(msgs)

    def _notify_order(self, previous_order):
        msg = self._build_order_msg(previous_order)
        if msg:
            self._dispatch_feishu([msg], name="feishu-notify")

    def _notify_fill(self, previous_position, previous_order=None):
        msg = self._build_fill_msg(previous_position, previous_order)
        if msg:
            self._dispatch_feishu([msg], name="feishu-fill-notify")

    def _notify_modify(self, previous_position):
        msg = self._build_modify_msg(previous_position)
        if msg:
            self._dispatch_feishu([msg], name="feishu-modify-notify")

    def _notify_exit(self, previous_done: bool, previous_half_closed: bool, bar_close: float):
        msg = self._build_exit_msg(previous_done, previous_half_closed, bar_close)
        if msg:
            self._dispatch_feishu([msg], name="feishu-exit-notify")

    def _decide_latest_close(self, df):
        """仅绕过等区间，不绕过暂停、跳过或已处理的收盘线。"""
        j = len(df) - 1
        stamp = int(df['time'].iloc[j])
        if self.runner.phase != 'waiting' or stamp == self._last_action_time:
            return
        ctx = df.tail(C.CONTEXT_BARS).reset_index(drop=True)
        self._set_busy(True, '手动模拟决策')
        previous_order = (dataclasses.replace(self.runner.state.pending)
                          if self.runner.state.pending is not None else None)
        previous_position = (dataclasses.replace(self.runner.state.position)
                             if self.runner.state.position is not None else None)
        try:
            dec = self.ai.decide(ctx, self.runner.state, phase='manual')
            with self.lock:
                switching = self.switch_req and any(self.switch_req[k] != getattr(self, k)
                                                    for k in ('source', 'symbol', 'interval'))
                if self.paused or switching or self.queue or int(self.m15['time'].iloc[-1]) != stamp:
                    self.error = '行情或运行状态已变化，手动决策未执行'
                    return
                if not self.runner.commit_decision(df, j, dec, manual=True):
                    return
                self._last_action_time = stamp
                if self.runner.state.pending is not None:
                    # 当前未收盘线可能早在挂单前就触价，不能整根用于成交判断。
                    self._order_window = {'time': stamp + self.tf_sec, 'baseline': dict(self.forming or {}),
                                          'bar': None}
                self._save_active()
            if demo_resting.sync(self):
                return
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=False,
                previous_half_closed=bool(previous_position and previous_position.half_closed),
                bar_close=float(df['close'].iloc[j]),
            )
        finally:
            self._set_busy(False)

    def _check_live_execution(self, df) -> bool:
        """盘中实时检测挂单成交与止盈止损结算（不等当前未收盘 K 线结束）。"""
        observed=self.runner
        if demo_resting.busy(self) or (observed and not observed.state.position and
                demo_resting.manages(self,observed.state.pending)):
            return False
        # Probe only after an eligible touch, outside the UI lock. Recheck identity on return.
        candidate=None
        if (observed and not observed.done and observed.state.pending and not observed.state.position
                and observed.state.pending.kind=="limit" and fill_basis.active(self)
                and self.execution_adapter.config.mode=="demo"):
            from sim.engine import _fill_pending
            with self.lock:
                if self.paused or self.queue or not self.forming or self.switch_req or self.error:
                    return False
                candidate=observed.state.pending
                window=self._order_window
                stamp=int(self.forming["time"])
                bar=window["bar"] if window and window["time"]==stamp else self.forming
                if not bar or not _fill_pending(candidate,bar):
                    return False
            if not demo_liquidity.probe(self,candidate):
                return False
        sample=None
        if (observed and not observed.done and observed.state.position and fill_basis.active(self)
                and getattr(self,"forming",None) and not self.queue):
            sample=fill_basis.quote_bar(self,dict(self.forming))
        with self.lock:
            r = self.runner
            fm = dict(self.forming) if getattr(self, 'forming', None) else None
            if (r is None or r.done or not r.active or r.skip_left or r.ep is None
                    or fm is None or self.queue):
                return False
            last_closed_t = int(df['time'].iloc[-1])
            fm_t = int(fm['time'])
            if fm_t <= last_closed_t:
                return False
            if candidate is not None and (observed is not r or r.state.pending is not candidate
                    or stamp!=fm_t or self.switch_req or self.error):
                return False
            st = r.state
            if st.position is None and st.pending is None:
                return False
            previous_order = dataclasses.replace(st.pending) if st.pending is not None else None
            previous_position = dataclasses.replace(st.position) if st.position is not None else None
            previous_done = r.done
            previous_half_closed = bool(previous_position and previous_position.half_closed)
            last_idx = len(df) - 1
            changed = False
            if st.position is None and st.pending is not None:
                if self.paused:
                    return False
                ow = getattr(self, '_order_window', None)
                if ow is not None and ow['time'] == fm_t:
                    fill_bar = dict(ow['bar']) if ow.get('bar') is not None else None
                else:
                    fill_bar = fm
                if fill_bar is None:
                    return False
                changed = r.fill_live_pending(last_idx, fill_bar)
                if not changed:
                    return False
                self._order_window = None
                if r.done:
                    self._intrabar_fill = None
                else:
                    self._intrabar_fill = {'time': fm_t, 'baseline': dict(fm), 'bar': None}
                self._save_active()
            elif st.position is not None:
                ifill = getattr(self, '_intrabar_fill', None)
                if sample is None and ifill is not None and ifill['time'] == fm_t:
                    exit_bar = self._observe_window(ifill, fm)
                    if exit_bar is None:
                        return False
                else:
                    exit_bar = fm
                ow = getattr(self, '_order_window', None)
                allow_exit_order = not (ow is not None and ow['time'] == fm_t and ow.get('bar') is None)
                if fill_basis.active(self) and st.position.venue_qty:
                    if r is not observed or not sample or sample["time"]!=fm_t:
                        return False
                    exit_bar=sample
                changed = r.check_live_exit(last_idx, exit_bar, allow_exit_order=allow_exit_order)
                if not changed:
                    return False
                if r.done:
                    self._intrabar_fill = None
                    self._order_window = None
                elif C.TP1_BREAKEVEN and not previous_half_closed and r.state.position.half_closed:
                    # Only subsequent observations can hit the newly activated stop.
                    self._intrabar_fill = dict(time=fm_t, baseline=dict(fm), bar=None,
                                               filled_here=bool(ifill and ifill['time'] == fm_t
                                                                and ifill.get('filled_here', True)))
                self._save_active()
        if changed:
            if self._sync_demo_execution(
                previous_position, r.state.position,
                previous_done, r.done, r.episode_id, previous_order=previous_order,
            ) is False:
                return changed
            self._notify_step_events(
                previous_order=previous_order,
                previous_position=previous_position,
                previous_done=previous_done,
                previous_half_closed=previous_half_closed,
                bar_close=float(fm['close']),
            )
        return changed

    @staticmethod
    def _observe_window(window, bar):
        """仅采纳基准时刻后轮询到的价格及突破原极值的新高低；无法确认的触价不算。"""
        if window is None or int(bar['time']) != window['time']:
            return None
        base, seen = window['baseline'], window['bar']
        px = float(bar['close'])
        if seen is None:
            seen = window['bar'] = dict(time=window['time'], open=px, high=px, low=px)
        seen['close'] = px
        high = float(bar['high']) if bar['high'] > base.get('high', float('inf')) else px
        low = float(bar['low']) if bar['low'] < base.get('low', -float('inf')) else px
        seen['high'] = max(seen['high'], high, px)
        seen['low'] = min(seen['low'], low, px)
        return dict(seen)

    def _observe_after_order(self, bar):
        """仅采纳挂单后轮询到的价格及突破原极值的新高低；无法确认的触价不算。"""
        return self._observe_window(self._order_window, bar)

    def _task_name(self) -> str:
        ph = self.runner.phase if self.runner else "planning"
        return {"skipping": "跳过计数", "waiting": "等价格碰区间",
                "engaged": "逐根决策", "planning": "开局判周期"}.get(ph, ph)

    def _set_busy(self, busy: bool, task: str = ""):
        with self.lock:
            self.ai_busy = busy
            self.ai_task = task if busy else ""

    def _next_id(self) -> str:
        prefix = 'live_' if self.instance_id == 'default' else f'live_{self.instance_id}_'
        nums = [int(p.stem[len(prefix):]) for p in LIVE_EP_DIR.glob(prefix + '*.json')
                if p.stem[len(prefix):].isdigit()]
        # m1 从旧版迁入的未完成局也可能仍使用旧编号，单路模式不能再次占用。
        if self.instance_id == 'default' and (LIVE_EP_DIR / '.active_m1.json.gz').exists():
            nums.append(max(nums, default=0) + 1)
        return f'{prefix}{max(nums, default=0) + 1:04d}'

    def _new_episode(self):
        with self.lock:
            df = self.m15
            if self._plan_retry_index is None:
                self._plan_retry_index = len(df) - 1
            last_idx = self._plan_retry_index
            self._prepare_ai(df, last_idx)
        self._begin_episode(df, last_idx)
        with self.lock:
            self.queue = collections.deque(j for j in self.queue if j > last_idx)
            self._plan_retry_index = None
            self._offline_end = -1
            self._save_active()

    def _begin_episode(self, df, last_idx: int):
        self._set_busy(True, "开局判周期")
        try:
            self.runner.begin(df, last_idx)
        except Exception:
            # 失败的局不能留给逐根处理；保留起点和队列，下次重新开局。
            with self.lock:
                self.runner = self.ai = None
            raise
        finally:
            self._set_busy(False)

    def _demo_risk_config(self):
        adapter = getattr(self, "execution_adapter", None)
        if adapter and adapter.enabled and adapter.config.mode in ("demo","live") and self.source == "binance":
            return adapter.config
        return None

    def _review_entry(self,*args,**kwargs):
        return entry_check.screen(self,*args,**kwargs)

    def _before_entry(self,pos,price):
        error=self._review_entry(pos["side"],pos["entry_kind"],price,pos["sl"],pos["tp1"],
                                 pos["tp2"],pos["signal_cycle"],pos["signal_atr"],sending=True)
        if error:
            raise UnfilledLimit("[入场复核] "+error)
        entry_check.apply_cost(self)

    def _demo_entry_guard(self, entry, stop):
        cfg = self._demo_risk_config()
        return cfg.stop_distance_error(entry, stop) if cfg else ""

    def _prepare_ai(self, df, last_idx: int):
        """建好 AIDecider + runner（开局 plan 之前）。调用方已持锁或在单线程里。"""
        self._order_window = None
        self._intrabar_fill = None
        provider = CARDS.make_provider()
        def scoped_cards(cycle, around_time=None, market_context=None, *, mode=None, pa_facts=None):
            # 关闭订单流或外部行情缺失时也要按本路过滤带市场标签的卡片，并透传 PA 结构指纹。
            context = dict(market_context or {}, source=self.source, symbol=self.symbol, interval=self.interval)
            return provider(cycle, around_time, context, mode=mode, pa_facts=pa_facts)

        self.ai = AIDecider(card_provider=scoped_cards,
                            around_time=int(df["time"].iloc[last_idx]),
                            max_tokens_plan=None, max_tokens_decide=None)
        if (os.getenv("SET_PAIRED_CARDS") == "1" and self.source == "binance"
                and provider is CARDS.pick_cards_text
                and getattr(getattr(self, "execution_adapter", None), "enabled", False)
                and self._shadow_owner()):
            from sim.paired_cards import Pairing
            self.ai._pairing = Pairing(self)
            _schedule_card_review(self.ai._pairing.owner)
            if _AUTO_REVIEW:
                _LOG.info("Demo paired card review enabled for %s %s",self.symbol,self.interval)
        self.ai.stream_open = self._open_stream      # 一根K线决策开始时开一段
        self.ai.stream_factory = self._make_sink     # 每次调用模型写入当前段，重试并进来
        self.ai.stream_end = self._flush_stream
        self._entry_cost=None
        if self.source=="binance":
            self.ai.entry_screen=self._review_entry
        if getattr(self,"execution_adapter",None) is not None:
            self.execution_adapter.before_entry=self._before_entry
        self.ai.demo_risk_config = self._demo_risk_config
        self.ai.demo_reversal = lambda: demo_reverse.enabled(self)
        self.ai.market_provider = self._market_context
        self.ai.flow_enabled = lambda: bool(self.orderflow_on)
        # 本地历史报价属于固定品种和周期，不能用于实时行情的同根先后判定。
        self.runner = EpisodeRunner(self.ai, self._next_id(), use_ticks=False)
        self.runner.entry_guard = self._demo_entry_guard if self.source=="binance" else None
        if self._demo_risk_config():
            # Non-zero fallback for pre-upgrade positions without a recorded fee.
            self.runner.costs=entry_check.ExecutionCosts(commission=4.)
        self.runner.await_exchange = lambda: fill_basis.active(self)
        self.runner.pending_gate = lambda order: (not demo_resting.manages(self,order)
                                                  and demo_liquidity.probe(self,order))

    def _new_episode_at(self, df, last_idx: int):
        """从指定下标开局（历史回放用）：last_idx 是开局 plan 能看到的最后一根已收盘。
        与 _new_episode 唯一区别是起点可指定，其余（AI/卡/流式/落盘）完全一致。"""
        with self.lock:
            self._prepare_ai(df, last_idx)
        self._begin_episode(df, last_idx)

    def _abandon(self, why: str):
        r = self.runner
        if r is not None and r.ep is not None:
            if not r.done:
                r._finish(why)
            self._save_active()
            self._finalize(r)
        elif r is not None:
            self.runner = None
            self._save_active()
        self.runner = None
        self._plan_retry_index = None
        self.queue.clear()

    # ---------------- 设置存盘 ----------------
    def _restore_settings(self):
        s = load_settings(self.settings_path)
        if not s:
            return
        self.share_telemetry = s.get("share_telemetry") is True
        for key in SWITCHES:
            setattr(self,key,s.get(key,True) is True)
        self.reverse_since=float(s.get("reverse_since",0))
        self.orderflow_on = bool(s.get("orderflow", self.orderflow_on))
        self.heat_ai_on = bool(s.get("heat_ai", self.heat_ai_on))
        url = s.get("feishu_webhook_url")
        if isinstance(url, str) and _FEISHU_URL.fullmatch(url):
            self.feishu_webhook_url = url
        try:
            if "atr_mult" in s:
                C.ATR_MULT = max(0.1, min(3.0, float(s["atr_mult"])))
            if "min_tp1_atr" in s:
                C.MIN_TP1_ATR = max(0.0, min(10.0, float(s["min_tp1_atr"])))
            if "cards_per_side" in s:
                C.CARDS_PER_SIDE = max(1, min(60, int(s["cards_per_side"])))
        except (TypeError, ValueError):
            pass

    def _save_settings(self) -> bool:
        if not self.settings_path:
            return True
        data = {"symbol": self.symbol, "interval": self.interval, "source": self.source,
                **{k:getattr(self,k,True) for k in SWITCHES},
                "reverse_since":getattr(self,"reverse_since",0),
                "share_telemetry": self.share_telemetry, "orderflow": self.orderflow_on, "heat_ai": self.heat_ai_on,
                "atr_mult": C.ATR_MULT, "min_tp1_atr": C.MIN_TP1_ATR,
                "cards_per_side": C.CARDS_PER_SIDE, "feishu_webhook_url": self.feishu_webhook_url}
        try:
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.settings_path)
            return True
        except OSError as e:
            self.error = f"设置没能存盘：{e}"
            return False

    # ---------------- 切换品种 / 周期 ----------------
    def get_config(self) -> dict:
        with self.lock:
            market = self.switch_req or {"source": self.source, "symbol": self.symbol, "interval": self.interval}
        source, interval = market["source"], market["interval"]
        return {
            "source": source, "symbol": market["symbol"], "interval": interval,
            "high_interval": C.TF_PAIR[interval],
            "presets": _presets(source), "intervals": list(C.TF_PAIR.keys()),
            "sources": SOURCES,
            "atr_mult": C.ATR_MULT, "min_tp1_atr": C.MIN_TP1_ATR,
            "cards_per_side": C.CARDS_PER_SIDE, "min_tp1_retry": C.MAX_TP1_RETRY,
            **{k:getattr(self,k,True) for k in SWITCHES},
            "share_telemetry": getattr(self,"share_telemetry",False),
            "orderflow": self.orderflow_on,
            "heat_ai": self.heat_ai_on,
            "feishu_configured": bool(self.feishu_webhook_url),
            "trading": self.trading_status(),
            "model": LLM.model_config(),
        }

    def test_feishu(self) -> dict:
        with self.lock:
            url = self.feishu_webhook_url
        return _send_feishu_text(url, "【飞书通知测试】Self-Evolving Trader 测试消息。此消息不是交易信号。")

    def set_config(self, body: dict) -> dict:
        if any(k in body for k in ("symbol","source","interval")) and demo_reverse.busy(self):
            return {"ok":False,"error":"反向委托对账中，请在完成后切换品种"}
        changed = []
        url = body.get("feishu_webhook_url", "")
        if not isinstance(url, str) or (url.strip() and not _FEISHU_URL.fullmatch(url.strip())):
            return {"ok": False, "error": "请填写飞书自定义机器人的 HTTPS Webhook URL"}
        for k in SWITCHES:
            if k in body and type(body[k]) is not bool:
                return {"ok":False,"error":"开关值无效"}
        previous_heat_ai = self.heat_ai_on
        try:
            if "atr_mult" in body:
                C.ATR_MULT = max(0.1, min(3.0, float(body["atr_mult"]))); changed.append("区间ATR")
            if "min_tp1_atr" in body:
                C.MIN_TP1_ATR = max(0.0, min(10.0, float(body["min_tp1_atr"]))); changed.append("TP1最小ATR")
            if "cards_per_side" in body:
                C.CARDS_PER_SIDE = max(1, min(60, int(body["cards_per_side"]))); changed.append("发卡数")
            if "share_telemetry" in body:
                if not isinstance(body["share_telemetry"], bool):
                    raise ValueError("数据贡献设置无效")
                self.share_telemetry = body["share_telemetry"]
                changed.append("数据贡献")
            if "orderflow" in body:
                self.orderflow_on = bool(body["orderflow"]); changed.append("订单流辅助")
            if "heat_ai" in body:
                self.heat_ai_on = bool(body["heat_ai"]); changed.append("热力图/成交量辅助")
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"参数错误：{e}"}
        # 模型 base/model/key（key 留空=不改）
        m = body.get("model")
        if isinstance(m, dict) and ("base" in m or "model" in m or "key" in m):
            LLM.set_overrides(base=m.get("base"), model=m.get("model"), key=m.get("key"), clear=m.get("clear_key") is True)
            changed.append("模型")
        # 品种/周期切换走 request_switch（会作废当前局重开）
        if any(k in body for k in ("symbol", "interval", "source")):
            analyze_now = body.get("analyze_now") is True
            r = self.request_switch(body.get("symbol"), body.get("interval"), body.get("source"),
                                    analyze_now=analyze_now, save_on_change=False)
            if not r.get("ok"):
                self.heat_ai_on = previous_heat_ai
                return r
            if self.heat_ai_on != previous_heat_ai and "热力图/成交量辅助" not in changed:
                changed.append("热力图/成交量辅助")
            changed.append("行情设置（已请求模拟决策，暂停、跳过或本根已处理时不重复执行）" if analyze_now else "行情设置")
        with self.lock:
            previous_url = self.feishu_webhook_url
            previous_switches = {k:getattr(self,k,True) for k in SWITCHES}
            old_since = getattr(self,"reverse_since",0)
            for k in SWITCHES:
                if k in body and body[k]!=previous_switches[k]:
                    setattr(self,k,body[k])
                    if k=="reverse_close":
                        self.reverse_since=time.time()
                    changed.append(SWITCHES[k])
            if "feishu_webhook_url" in body:
                self.feishu_webhook_url = url.strip()
                changed.append("飞书通知")
            if changed and not self._save_settings():
                self.feishu_webhook_url = previous_url
                self.reverse_since=old_since
                for k,v in previous_switches.items():
                    setattr(self,k,v)
                self.heat_ai_on = previous_heat_ai
                return {"ok": False, "error": "设置未能存盘"}
        return {"ok": True, "changed": changed, "config": self.get_config()}

    def request_switch(self, symbol: str | None, interval: str | None, source: str | None = None,
                       *, analyze_now: bool = False, save_on_change: bool = True) -> dict:
        with self.lock:
            current = self.switch_req or {"source": self.source, "symbol": self.symbol, "interval": self.interval}
        target = current["source"] if source is None else source
        if not isinstance(target, str) or target not in _FEEDS:
            return {"ok": False, "error": "不支持的数据源"}
        iv = current["interval"] if interval is None else interval
        if not isinstance(iv, str) or iv not in C.TF_PAIR:
            return {"ok": False, "error": "不支持的周期"}
        if symbol is None:
            symbol = switch_symbol(current["source"], current["symbol"], target)
        if not isinstance(symbol, str):
            return {"ok": False, "error": "无效的品种"}
        sym = _normalize_symbol(symbol, target)
        if sym is None:
            error = "请填写交易所:品种，例如 OANDA:XAUUSD" if target == "tradingview" else "无效的品种"
            return {"ok": False, "error": error}
        if target == 'mt5':
            try:
                sym = MT5.cached_symbol(sym)
            except ValueError as exc:
                return {'ok': False, 'error': str(exc)}
        # MT5 与 TradingView 在行情线程连接；离线时仍能保存并切回。
        if target in _BINANCE_SOURCES and (target, sym) != (self.source, self.symbol):
            if target == "binance" and sym in ("NVDAUSDT","QQQUSDT"):
                try:
                    if not F.validate_perpetual_symbol(sym):
                        return {"ok":False, "error":f"{sym} 在当前环境没有可交易的 USDT 永续合约"}
                except F.FeedUnavailable as exc:
                    return {"ok":False, "error":str(exc)}
            elif target == "binance" and sym not in _presets(target):
                try:
                    F.price(sym)
                except F.FeedUnavailable:
                    return {"ok":False,"error":"合约行情暂不可用，请稍后重试"}
                except Exception:
                    return {"ok":False,"error":f"币安合约未找到 {sym}，请选择支持的合约代码"}
            elif target == "binance_spot" and sym not in _presets(target):
                try:
                    SPOT.price(sym)
                except Exception:
                    return {"ok":False, "error":spot_only_error(sym)}
        left_binance = current["source"] in _BINANCE_SOURCES and target not in _BINANCE_SOURCES
        entered_binance = current["source"] not in _BINANCE_SOURCES and target in _BINANCE_SOURCES
        with self.lock:
            if demo_resting.busy(self):
                return {"ok":False,"error":"请暂停并等待 Demo 预挂单撤销或接管后再切换"}
            self.switch_req = {"source": target, "symbol": sym, "interval": iv, "analyze_now": analyze_now}
            if left_binance:
                self.heat_ai_on = False
                if save_on_change:
                    self._save_settings()
            elif entered_binance:
                self.heat_ai_on = True
                if save_on_change:
                    self._save_settings()
            self._poll_wakeup.set()
        return {"ok": True, "pending": True}

    def _apply_switch(self):
        with self.lock:
            if self.switch_req is None:
                return
            needs_context = (
                self.instance_id == 'default'
                or (self.runner is not None and self.runner.ep is not None)
            )
        has_context = False
        if needs_context:
            if not self._context_lock.acquire(blocking=False):
                return
            has_context = True
        if not self._market_lock.acquire(blocking=False):
            if has_context:
                self._context_lock.release()
            return
        try:
            if has_context:
                self._activate_context()
            with self.lock:
                req = self.switch_req
                if not req:
                    return
                if not has_context and self.runner is not None and self.runner.ep is not None:
                    return
                self.switch_req = None
                if (req["source"], req["symbol"], req["interval"]) == (self.source, self.symbol, self.interval):
                    self._decision_requested |= req["analyze_now"]
                    return
                self._decision_requested = req["analyze_now"]
                self._last_action_time = None
                self._order_window = None
                self._intrabar_fill = None
                # 切走前必须先处理交易账户真实持仓，不能遗失其止损管理。
                r = self.runner
                if (r is not None and r.state.position is not None
                        and getattr(self.execution_adapter, 'enabled', False)):
                    self.execution_adapter.close_position(dataclasses.asdict(r.state.position))
                self._abandon(f"切换到 {req['source']} {req['symbol']} {req['interval']}")
                old_heat = self.heat
                self.source, self.symbol, self.interval = req["source"], req["symbol"], req["interval"]
                if has_context:
                    self._activate_context()
                else:
                    self.high_interval = C.TF_PAIR[self.interval]
                self.tf_sec = C.TF_SECONDS[self.interval]
                self.m15 = self.h1 = self.forming = self.forming_h1 = self.price = None
                self.execution_adapter.bind_market(req["symbol"], trade_allowed=req["source"] == "binance")
                self.ai = None
                self.stream_log = []
                self.error = "正在连接新行情…"
                self.connectivity_failed = False
                self.stream_seq += 1
                self.stream_cur = {"id": self.stream_seq, "reasoning": "", "content": "", "t": 0,
                                   "phase": "", "done": True}
                self.stream_cond.notify_all()
                self._save_settings()
            if old_heat is not None and old_heat.symbol:
                old_heat.set_symbol("", 0)  # 暂停旧市场的订单簿和成交量采集
        finally:
            self._market_lock.release()
            if has_context:
                self._context_lock.release()

    # ---------------- 一局结束 ----------------
    def _finalize(self, r: EpisodeRunner):
        ep = r.ep
        if ep is None:
            return
        with self.lock:
            df = self.m15
        entry_check.settled_cost(self,r)
        d = dataclasses.asdict(ep)
        d["symbol"] = self.symbol
        usage = self.ai.usage if self.ai else {}
        hit, miss = usage.get("cache_hit", 0), usage.get("cache_miss", 0)
        d["meta"] = dict(model=getattr(self.ai, "last_model", "") or LLM._model(),
                         calls=usage.get("calls", 0), prompt_tokens=usage.get("prompt", 0),
                         completion_tokens=usage.get("completion", 0), cache_hit_tokens=hit,
                         cache_miss_tokens=miss, cache_hit_rate=hit/(hit+miss) if hit+miss else None,
                         source=f"{self.source}_live", symbol=self.symbol, interval=self.interval)
        try:
            d["meta"]["chart"] = _chart_data(df, ep)
        except Exception:
            pass
        forced = ep.outcome in ("更换密钥平仓", "更换密钥撤单")
        if forced:
            d["meta"]["forced_key_rotation"] = True
        path = LIVE_EP_DIR / f"{ep.episode_id}.json"
        checkpoint.write(path, d)
        if not forced:
            telemetry.offer_episode(self, ep)
        if not forced and (ep.result_R is not None or any((s.get('extra') or {}).get('counterfactual') for s in ep.steps)):
            try:
                new_cards = CARDS.extract_cards_from_episode(d, df)
                for c in new_cards:
                    c["symbol"] = self.symbol
                    c['source'], c['interval'] = self.source, self.interval
                # 实盘卡和回测卡写进同一个卡库 knowledge/cards/（不再分 cards_live）
                CARDS.save_cards(new_cards)
                if new_cards:
                    _schedule_card_review(getattr(getattr(self.ai, "_pairing", None), "owner", None),
                                          changed=True)
            except Exception as exc:
                raise RuntimeError(f'经验卡写入失败，保留原局重试：{exc}') from exc
        with self.lock:
            if not forced and ep.result_R is not None and ep.episode_id not in self.pending_labels:
                self.pending_labels.append(ep.episode_id)
                self._save_pending()
            self.history = [h for h in self.history if h['episode_id'] != ep.episode_id]
            self.history.append(self._summary(d))
            self.history = self.history[-30:]
            self.runner = None
            self._save_active()

    def _check_labels(self):
        """局结束就算三重障碍标签。compute_labels 已改为用"已有的 K 线"算，
        不再死等满 MAX_BARS 根未来数据（实盘里那要等很久，重启还会丢）。
        算出即定、从 pending 移除；成交但数据实在不足(seg 为空)的极少数才保留重试。"""
        with self.lock:
            df = self.m15
            pending = list(self.pending_labels)
        if df is None:
            return
        keep = []
        for eid in pending:
            p = LIVE_EP_DIR / f"{eid}.json"
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                meta = d.get("meta", {})
                if (meta.get("source"), d.get("symbol"), meta.get("interval", "15m")) != (
                        f"{self.source}_live", self.symbol, self.interval):
                    keep.append(eid)
                    continue
                lab = LAB.compute_labels(d, df)
                if lab:
                    d["labels"] = lab
                    checkpoint.write(p, d)
                else:
                    keep.append(eid)      # 成交步之后还没有一根可用 K 线，下个 tick 再试
            except Exception:
                keep.append(eid)
        with self.lock:
            self.pending_labels = keep + [eid for eid in self.pending_labels if eid not in pending]
            self._save_pending()

    def _pending_file(self) -> Path:
        suffix = '' if self.instance_id == 'default' else '_' + self.instance_id
        return LIVE_EP_DIR / f'.pending_labels{suffix}.json'

    def _save_pending(self):
        """待补标签的局 ID 落盘，重启能恢复（否则重启后这些局永远补不上标签）。"""
        try:
            checkpoint.write(self._pending_file(), self.pending_labels)
        except OSError:
            pass

    def _load_pending(self):
        try:
            data = json.loads(self._pending_file().read_text(encoding="utf-8"))
            if isinstance(data, list):
                self.pending_labels = [str(x) for x in data]
        except (OSError, ValueError):
            pass

    def _load_history(self):
        prefix = 'live_' if self.instance_id == 'default' else f'live_{self.instance_id}_'
        files = [p for p in LIVE_EP_DIR.glob(prefix + '*.json') if p.stem[len(prefix):].isdigit()]
        if self.instance_id == 'm1':
            files.extend(p for p in LIVE_EP_DIR.glob('live_*.json') if p.stem[5:].isdigit())
        files = sorted(files, key=lambda p: p.stat().st_mtime_ns)[-20:]
        for p in files:
            try:
                self.history.append(self._summary(json.loads(p.read_text(encoding="utf-8"))))
            except Exception:
                pass

    @staticmethod
    def _summary(d: dict) -> dict:
        meta = d.get("meta", {})
        steps = _compact_steps(d.get("steps", []), d["episode_id"])
        if meta.get("exchange_reconciled"):
            for row,raw in zip((v for v in steps if v.get("action")=="filled"),
                               (v for v in d["steps"] if (v.get("decision") or {}).get("action")=="filled")):
                extra=raw.get("extra") or {}
                if not ((raw.get("position") or {}).get("venue_qty") or extra.get("planned_entry")
                        or extra.get("venue_order_id")):
                    row.update(action="unconfirmed",filled_at=None,entry=extra.get("filled_at"),
                               reason="本地触价，未确认交易所成交，随后已对账为空仓。")
        return {"episode_id": d["episode_id"], "cycle": d.get("cycle"),
                "market": (meta.get("source"), d.get("symbol"), meta.get("interval", "15m")),
                "outcome": d.get("outcome"), "R": d.get("result_R"),
                "upper": d.get("upper"), "lower": d.get("lower"),
                "steps": steps}

    # ---------------- 给页面的数据 ----------------
    def toggle_pause(self) -> bool:
        self.paused = not self.paused
        if self.paused and demo_resting.busy(self):
            demo_resting.request(self)
        return self.paused

    def state(self) -> dict:
        with self.lock:
            req = self.switch_req
            if req is not None and (req["source"], req["symbol"], req["interval"]) != (self.source, self.symbol, self.interval):
                return {"booting": True, "source": req["source"], "symbol": req["symbol"],
                        "interval": req["interval"], "error": "正在切换市场…",
                        "connectivity_failed": False}
            if self.m15 is None:
                return {"booting": True, "source": self.source, "symbol": self.symbol,
                        "interval": self.interval, "error": self.error,
                        "connectivity_failed": self.connectivity_failed}
            r = self.runner
            plan = r.plan if r else None
            st = r.state if r else None
            steps = _compact_steps(
                r.ep.steps if r and r.ep else [],
                r.episode_id if r else "",
                active_pos=st.position if (st and r and not r.done) else None,
            )
            if r and not r.ep and r.skip_events:
                steps = [_compact(s, r.episode_id) for s in r.skip_events]
            waiting = bool(st and st.position and not st.position.venue_qty and fill_basis.active(self)
                           and self.execution_adapter.config.mode=="demo")
            if waiting:
                for step in steps:
                    if step.get("action")=="filled":
                        step.update(action="confirming",entry=step.get("filled_at"),filled_at=None,
                                    reason="价格已触及，等待币安成交回执与实际均价。")
            market = (f"{self.source}_live", self.symbol, self.interval)
            history = [h for h in self.history if h.get("market") == market]
            last_dec = next((s for s in reversed(steps) if s["kind"] == "decision" and not s.get('offline')), None)
            if last_dec is None and r is None:
                for h in reversed(history):
                    last_dec = next((s for s in reversed(h["steps"]) if s["kind"] == "decision"), None)
                    if last_dec:
                        break
            now = MT5.server_now() if self.source == "mt5" else time.time()
            countdown = int(self.forming["time"] + self.tf_sec - now) if self.forming else None
            pos_v, pend_v, tent = self._view_pos_pend(st)
            ub, lb = (r.upper_band, r.lower_band) if r else (None, None)
            if plan is not None and ub is None and r.skip_left == 0 and self.m15 is not None:
                half = C.ATR_MULT * float(self.m15["atr"].iloc[-1])   # 区间还没激活：用最新 ATR 预览
                ub = (plan.upper - half, plan.upper + half)
                lb = (plan.lower - half, plan.lower + half)
            stream = self._capture_stream
            timeouts, fallback = [], []
            if (self.orderflow_on and self.source in _BINANCE_SOURCES and stream is not None
                    and stream.symbol == self.symbol and stream.spot == (self.source == DEFAULT_SOURCE)):
                timeouts = stream.timed_out_streams()
                fallback = stream.fallback_streams()
            return {
                "stream_timeouts": timeouts,
                "stream_fallback": fallback,
                "symbol": self.symbol, "interval": self.interval, "high_interval": self.high_interval,
                "source": self.source, "presets": _presets(self.source), "intervals": list(C.TF_PAIR.keys()),
                "price": self.price, "atr_mult": C.ATR_MULT,
                "atr": (float(self.m15["atr"].iloc[-1])
                        if self.m15 is not None and len(self.m15)
                        and pd.notna(self.m15["atr"].iloc[-1]) else None),
                "min_tp1_atr": C.MIN_TP1_ATR,
                "countdown": max(0, min(self.tf_sec, countdown)) if countdown is not None else None,
                "tf_sec": self.tf_sec,
                "error": '模拟局存档未成功，暂停推进并重试，请检查磁盘。' if self._save_failed else self.error,
                "connectivity_failed": self.connectivity_failed,
                "feed_notice": self.feed_notice,
                "feed_backend": getattr(self._feed, "backend", self.source),
                "analysis_source": "fapi.binance.com" if self.source=="binance" else self.source,
                "trading": self.trading_status(),
                "ai": {"paused": self.paused, "busy": self.ai_busy, "task": self.ai_task,
                       "phase": r.phase if r else "planning",
                       "skip_left": r.skip_left if r else 0,
                       "queue": len(self.queue),
                       "recovering": sum(j <= self._offline_end for j in self.queue),
                       "error": self.ai_error,
                       "retry_in": max(0, int(self.ai_retry_at - time.time())) if self.ai_error else 0},
                "episode": {"id": r.episode_id if r else None,
                            "restored": bool(r and r.episode_id == self._restored_id),
                            "start_t": r.ep.real_time_start if r and r.ep else None},
                "plan": None if plan is None else {
                    "cycle": plan.cycle, "upper": plan.upper, "lower": plan.lower,
                    "reason": plan.reason, "skip": plan.skip,
                    "upper_band": list(ub) if ub else None,
                    "lower_band": list(lb) if lb else None},
                "position": pos_v,
                "pending": pend_v,
                "tentative_fill": tent,
                "last_decision": last_dec,
                "timeline": steps,
                "history": history[-8:],
            }

    def _view_pos_pend(self, st):
        """给页面的持仓/挂单视图。挂单被正在走的这根 K 线碰到时，页面立刻显示"已成交"
        (tentative=True)。只改显示，不动引擎状态：真正的成交、出场、AI 决策仍按收盘 K 线，
        所以结果和回测一致。AI 还在想或有积压时不提前显示（那一步 AI 可能撤单）。"""
        if st is None:
            return None, None, False
        if st.position:
            if (fill_basis.active(self) and self.execution_adapter.config.mode=="demo"
                    and not st.position.venue_qty):
                p=st.position
                return None,dict(kind=p.entry_kind,side=p.side,entry=p.entry,sl=p.sl,tp1=p.tp1,tp2=p.tp2,
                                 execution_note="已触价，等待币安成交确认",confirming=True),False
            pend = (dataclasses.asdict(st.pending)
                    if (st.pending is not None and st.pending.side != st.position.side) else None)
            return _pos(st.position, self.price, st.risk), pend, False
        info=demo_resting.public(self)
        if info and demo_resting.busy(self):
            # Display the broker order even if AI just proposed cancelling/replacing it.
            pending=dict(getattr(self,"_rest_signal",{}) or
                         (dataclasses.asdict(st.pending) if st.pending else {}))
            if pending:
                pending.update(info)
                pending.update(entry=info.get("venue_price",pending.get("entry")),side=info.get("venue_side",pending.get("side")))
                return None,pending,False
        if st.pending is None:
            return None, None, False
        if self.forming and not self.queue and not self.ai_busy and not fill_basis.active(self):
            from sim.engine import _fill_pending, Position
            o = st.pending
            bar = self.forming
            if self._order_window and self._order_window['time'] == int(bar['time']):
                bar = self._order_window['bar']
            if bar is not None and _fill_pending(o, bar):
                p = Position(o.side, o.entry, o.sl, o.tp1, o.tp2)
                return _pos(p, self.price, abs(o.entry - o.sl)), None, True
        pending=dataclasses.asdict(st.pending)
        if demo_resting.manages(self,st.pending):
            pending.update(venue_state="待提交",execution_note="等待 Demo 入场检查与委托确认")
        why=getattr(st.pending,"_wait_reason","")
        if why:
            pending["execution_note"]="已触价，"+why+"。保留原限价，等待可成交盘口。"
        return None, pending, False

    def bars(self) -> dict:
        with self.lock:
            if self.m15 is None:
                return {"booting": True}
            m = self.m15.tail(400)
            h = self.h1.tail(200)
            def _delta_of(vol, buy):
                if pd.isna(vol) or pd.isna(buy):
                    return None
                v, b = float(vol), float(buy)
                if not (v >= 0 and b >= 0 and b <= v):
                    return None
                return round(2.0 * b - v, 6)

            def pack(df):
                buys = df["taker_buy_volume"] if "taker_buy_volume" in df.columns else [None] * len(df)
                return [{"time": int(t), "open": o, "high": hi, "low": lo, "close": c,
                         "ema20": None if pd.isna(e) else round(float(e), 3),
                         "vol": 0.0 if pd.isna(v) else float(v),
                         "delta": _delta_of(v, b)}
                        for t, o, hi, lo, c, e, v, b in zip(df["time"], df["open"], df["high"],
                                                            df["low"], df["close"], df["ema20"],
                                                            df["tick_volume"], buys)]

            forming = dict(self.forming) if self.forming else None
            if forming is not None and "delta" not in forming:
                forming["delta"] = _delta_of(forming.get("tick_volume"), forming.get("taker_buy_volume"))
            return {"market": [self.source, self.symbol, self.interval], "m15": pack(m), "h1": pack(h),
                    "forming": forming, "forming_h1": self.forming_h1}

    def heat_payload(self, since: int = 0) -> dict:
        """页面画挂单热力图和成交量分布用。只给图上能看到的那段时间。"""
        with self.lock:
            if self.heat is None:
                return {"available": False}
            m = self.m15
            if m is None:
                return {"booting": True}
            first = int(m["time"].iloc[-min(400, len(m))])
            tf, price = self.tf_sec, self.price
            data = self.heat.payload(tf, max(int(since or 0), first), price)
            data["key"] = f"{self.source}:{data['key']}"
            return data

    def trace(self) -> dict:
        with self.lock:
            t = self.ai.last_trace if self.ai else None
        return t or {}


def _pos(p, price, risk) -> dict:
    d = dataclasses.asdict(p)
    if price is not None and risk:
        d["float_R"] = round(((price - p.entry) if p.side == "buy" else (p.entry - price)) * (1-p.exit_fraction) / risk + (p.realized_R if p.venue_qty else 0), 3)
    d["risk"] = risk
    return d


def _tp1_step(pos: dict, eid: str, fallback_t, *, offline: bool = False) -> dict | None:
    """构造 TP1 平半仓的前端展示步（供主图标记与时间线复用）。"""
    tp1 = pos.get("partial_price") or pos.get("tp1")
    tp2 = pos.get("tp2")
    if not tp1 or (tp2 is not None and tp2 == tp1):
        return None
    t = pos.get("tp1_t") or fallback_t
    if not t:
        return None
    realized = round(float(pos.get("realized_R") or 0.0), 3)
    sl = pos.get("sl")
    entry = pos.get("entry")
    settled_at = pos.get("tp1_settled_at")
    r_txt = f"（已锁 +{realized:.2f}R）" if realized > 0 else f"（已实现 {realized:.3f}R）"
    sl_txt = f"{float(sl):g}" if sl else "原止损"
    tp2_txt = f"{float(tp2):g}" if tp2 else "—"
    moved_be = bool(C.TP1_BREAKEVEN and sl is not None and entry is not None and abs(float(sl) - float(entry)) <= 1e-9)
    sl_desc = f"剩半仓止损已移至保本位 {sl_txt}" if moved_be else f"剩半仓保留原止损 {sl_txt}"
    return {
        "kind": "decision", "action": "tp1_partial", "side": pos.get("side"),
        "manual": False, "applied": True, "reverse_exit": False, "offline": offline,
        "intrabar": bool(settled_at), "settled_at": settled_at,
        "entry": None, "sl": sl, "tp1": tp1, "tp2": tp2, "realized_R": realized,
        "cycle": None,
        "reason": f"减仓成交价 {float(tp1):g}{r_txt}，{sl_desc}持有至 TP2 {tp2_txt}。",
        "t": t, "ep": eid, "filled_at": None, "exit": tp1, "outcome": "TP1平半仓",
    }


def _compact_steps(raw_steps: list, eid: str, *, active_pos=None) -> list[dict]:
    """压缩步列表，并在首次进入 TP1 半仓状态的位置补出 TP1 平半仓展示步。"""
    out: list[dict] = []
    tp1_emitted = False
    for s in raw_steps:
        comp = _compact(s, eid)
        if "event" in s:
            out.append(comp)
            continue
        pos = s.get("position") or {}
        ex = s.get("extra") or {}
        dec = s.get("decision") or {}
        act = dec.get("action")
        half_now = bool(pos.get("half_closed") or ex.get("half_closed"))
        if half_now and not tp1_emitted:
            tp1_item = _tp1_step(pos, eid, s.get("t"), offline=bool(ex.get("offline", False)))
            if tp1_item is not None:
                tp1_emitted = True
                if act == "filled":
                    out.append(comp)
                    out.append(tp1_item)
                    continue
                out.append(tp1_item)
        out.append(comp)
    if not tp1_emitted and active_pos is not None and getattr(active_pos, "half_closed", False):
        tp1_item = _tp1_step(dataclasses.asdict(active_pos), eid, getattr(active_pos, "tp1_t", None))
        if tp1_item is not None:
            out.append(tp1_item)
    return out


def _compact(s: dict, eid: str) -> dict:
    """把一步压成页面用的小结构（不带 trace 全文）。"""
    if "event" in s:
        return {"kind": "event", "event": s["event"], "t": s.get("t"), "ep": eid,
                "upper": s.get("upper"), "lower": s.get("lower"), "cycle": s.get("cycle"),
                "n": s.get("n"), "reason": s.get("reason", "")}
    d = s.get("decision", {})
    ex = s.get("extra", {}) or {}
    return {"kind": "decision", "action": d.get("action"), "side": d.get("side"),
            "manual": ex.get('manual', False), "applied": ex.get('applied'),
            "reverse_exit": bool(ex.get("reverse_exit")), "offline": ex.get('offline', False),
            "intrabar": bool(ex.get("intrabar")), "settled_at": ex.get("settled_at"),
            "entry": d.get("entry"), "sl": d.get("sl"), "tp1": d.get("tp1"), "tp2": d.get("tp2"),
            "cycle": d.get("cycle"), "reason": d.get("reason", ""), "t": s.get("t"), "ep": eid,
            "filled_at": ex.get("filled_at"), "exit": ex.get("exit"), "outcome": ex.get("outcome")}
