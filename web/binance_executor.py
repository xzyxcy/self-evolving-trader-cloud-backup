"""币安 USDⓈ-M 统一执行器，支持 Demo 与实盘。

安全边界：
- Demo 与实盘使用独立 Key、独立端点，配置校验拒绝混用。
- 只实现成交所需的最小私有接口，不提供提现、转账、杠杆借贷接口。
- 所有开仓先经过权益比例仓位、最小止损距离、浮亏合并熔断、保证金健康度与杠杆检查。
- 订单结果不确定时先查单，绝不盲目重复提交。
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any
from urllib.parse import urlencode

import httpx

from . import trading_config, demo_fills, demo_liquidity


class UnfilledLimit(Exception):
    """Confirmed terminal FOK without a fill or an open position."""


class DemoLimitWait(UnfilledLimit):
    """No order POST attempted. The exact local intent may continue until original expiry."""
    def __init__(self, reason, quantity):
        super().__init__(reason)
        self.quantity = quantity


class BinanceAPIError(RuntimeError):
    """Keep the exchange code separate from diagnostic text."""
    def __init__(self, message="", *, code=None):
        super().__init__(message)
        self.code = code


class RiskBlocked(RuntimeError):
    """风控检查阻止了本次操作。"""


@dataclass(frozen=True)
class ExecutorConfig:
    mode: str = "paper"
    symbol: str = "BTCUSDT"
    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://demo-fapi.binance.com"
    risk_per_trade: float = 0.005
    # 绝对 USDT 硬顶与权益比例上限同时生效，实际取更严格者；比例上限适配账户资金变化。
    max_position_usdt: float = 2500.0
    max_position_pct: float = 0.18
    daily_loss_limit_usdt: float = 5.0
    daily_loss_limit_pct: float = 0.01
    max_drawdown_pct: float = 0.02
    min_stop_distance_pct: float = 0.005
    min_available_balance_pct: float = 0.10
    max_leverage: int = 1
    max_open_positions: int = 12
    max_total_position_usdt: float = 4000.0
    max_total_position_pct: float = 0.70
    recv_window: int = 5000

    @classmethod
    def from_env(cls, *, symbol: str | None = None) -> "ExecutorConfig":
        def number(name: str, default: float) -> float:
            try:
                return float(os.environ.get(name, str(default)))
            except (TypeError, ValueError):
                return default

        def integer(name: str, default: int) -> int:
            try:
                return int(number(name, default))
            except (ValueError, OverflowError):
                return default

        try:
            leverage = integer("BINANCE_MAX_LEVERAGE", 1)
        except ValueError:
            leverage = 1
        stored = trading_config.load()
        mode = stored["mode"]
        credentials = stored.get(mode, {"api_key": "", "api_secret": ""})
        base_url = ("https://fapi.binance.com" if mode == "live"
                    else "https://demo-fapi.binance.com")
        return cls(
            mode=mode,
            symbol=(symbol or os.environ.get("BINANCE_SYMBOL", "BTCUSDT")).strip().upper(),
            api_key=credentials.get("api_key", ""),
            api_secret=credentials.get("api_secret", ""),
            base_url=base_url,
            risk_per_trade=number("BINANCE_RISK_PER_TRADE", 0.005),
            max_position_usdt=number("BINANCE_MAX_POSITION_USDT", 2500.0),
            max_position_pct=number("BINANCE_MAX_POSITION_PCT", 0.18),
            daily_loss_limit_usdt=number("BINANCE_DAILY_LOSS_LIMIT_USDT", 5.0),
            daily_loss_limit_pct=number("BINANCE_DAILY_LOSS_LIMIT_PCT", 0.01),
            max_drawdown_pct=number("BINANCE_MAX_DRAWDOWN_PCT", 0.02),
            min_stop_distance_pct=number("BINANCE_MIN_STOP_DISTANCE_PCT", 0.005),
            min_available_balance_pct=number("BINANCE_MIN_AVAILABLE_BALANCE_PCT", 0.10),
            max_leverage=max(1, min(leverage, 1)),
            max_open_positions=max(1, min(integer("BINANCE_MAX_OPEN_POSITIONS", 12), 12)),
            max_total_position_usdt=number("BINANCE_MAX_TOTAL_POSITION_USDT", 4000.0),
            max_total_position_pct=number("BINANCE_MAX_TOTAL_POSITION_PCT", 0.70),
            recv_window=5000,
        )

    def stop_distance_error(self, entry: float, stop: float, *, atr: float | None = None) -> str:
        distance = abs(entry - stop)
        if not (entry > 0 and stop > 0 and distance > 0):
            return "止损距离无效"
        minimum = max(entry * self.min_stop_distance_pct, 1.5 * float(atr or 0))
        if distance < minimum:
            return (f"止损距离过近（{distance/entry:.2%} < {minimum/entry:.2%}），"
                    "拒绝因过近止损放大仓位")
        return ""

    def validate(self) -> None:
        if self.mode not in {"signal", "paper", "demo", "live"}:
            raise ValueError("交易模式只能是 signal、paper、demo 或 live")
        expected = "https://fapi.binance.com" if self.mode == "live" else "https://demo-fapi.binance.com"
        if self.base_url != expected:
            raise ValueError(f"{self.mode} 模式必须使用官方端点 {expected}，已拒绝端点混用")
        if not 0 < self.risk_per_trade <= 0.02:
            raise ValueError("单笔风险比例必须在 0 到 2% 之间")
        if self.max_position_usdt <= 0 or self.daily_loss_limit_usdt <= 0:
            raise ValueError("仓位与亏损上限必须为正数")
        if not 0 < self.max_position_pct <= 1 or not 0 < self.max_total_position_pct <= 1:
            raise ValueError("单品种与账户总仓位权益比例必须在 0 到 100% 之间")
        if not 0 < self.daily_loss_limit_pct <= 0.2 or not 0 < self.max_drawdown_pct <= 0.5:
            raise ValueError("日亏损比例与合并回撤熔断比例超出允许范围")
        if not 0 <= self.min_stop_distance_pct <= 0.05 or not 0 <= self.min_available_balance_pct <= 0.9:
            raise ValueError("最小止损距离与可用保证金比例超出允许范围")
        if self.max_leverage != 1:
            raise ValueError("当前版本强制使用 1 倍杠杆")
        if self.max_total_position_usdt <= 0 or self.max_total_position_usdt < self.max_position_usdt:
            raise ValueError("账户总仓位上限必须为正且不低于单品种上限")
        if not 1 <= self.max_open_positions <= 12:
            raise ValueError("账户同时持仓上限必须在 1 到 12 之间")


class BinanceExecutor:
    """最小币安 USD-M REST 客户端，端点由模式严格限定。"""

    def __init__(self, config: ExecutorConfig):
        config.validate()
        self.config = config
        self.symbol = config.symbol
        self._client = httpx.Client(
            base_url=config.base_url,
            timeout=httpx.Timeout(10.0, connect=5.0),
            headers={"X-MBX-APIKEY": config.api_key} if config.api_key else {},
        )
        self._symbol_info: dict[str, Any] | None = None
        self._last_account: dict | None = None

    def close(self) -> None:
        self._client.close()

    @property
    def environment_label(self) -> str:
        return "实盘" if self.config.mode == "live" else "Demo"

    def validate_connection(self) -> dict:
        """Read-only signed account check used before enabling an environment."""
        account = self.account()
        if account.get("canTrade") is False:
            raise BinanceAPIError(f"{self.environment_label} API 当前不允许合约交易")
        return {"equity": self.equity(), "open_positions": self.position_amount()}

    def _request(self, method: str, path: str, params: dict | None = None, *, signed: bool = False) -> Any:
        original = dict(params or {})
        attempts = 3 if method == 'GET' and self.config.mode in ('demo','live') else 1
        for attempt in range(attempts):
            params = dict(original)
            if signed:
                if not self.config.api_key or not self.config.api_secret:
                    raise BinanceAPIError(f"未配置{self.environment_label} API Key")
                params["timestamp"] = int(time.time() * 1000)
                params["recvWindow"] = self.config.recv_window
                query = urlencode(params)
                params["signature"] = hmac.new(
                    self.config.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
                ).hexdigest()
            try:
                response = self._client.request(method, path, params=params)
            except httpx.HTTPError as exc:
                if attempt + 1 < attempts and isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError)):
                    time.sleep(0.35 * (attempt + 1))
                    continue
                raise BinanceAPIError(f"币安 {self.environment_label} 网络请求失败：{type(exc).__name__}") from exc
            break
        try:
            data = response.json()
        except ValueError as exc:
            raise BinanceAPIError(f"币安 {self.environment_label} 返回非 JSON：HTTP {response.status_code}") from exc
        if response.status_code >= 400 or (isinstance(data, dict) and data.get("code") not in (None, 200, 201, "200", "201")):
            code = data.get("code") if isinstance(data, dict) else response.status_code
            msg = data.get("msg") if isinstance(data, dict) else response.text[:200]
            raise BinanceAPIError(f"币安 {self.environment_label} 拒绝请求：{code} {msg}", code=code if isinstance(data, dict) else None)
        return data

    def ping(self) -> int:
        data = self._request("GET", "/fapi/v1/ping")
        return int(data.get("serverTime", 0))

    def exchange_info(self) -> dict:
        if self._symbol_info is None:
            data = self._request("GET", "/fapi/v1/exchangeInfo")
            symbols = {row.get("symbol"): row for row in data.get("symbols", [])}
            info = symbols.get(self.symbol)
            if not info:
                raise BinanceAPIError(f"{self.environment_label} 不存在合约 {self.symbol}")
            if info.get("status") != "TRADING":
                raise BinanceAPIError(f"{self.environment_label} 合约 {self.symbol} 当前不可交易")
            if info.get("contractType") not in {"PERPETUAL", "TRADIFI_PERPETUAL"}:
                raise BinanceAPIError(f"{self.symbol} 不是永续合约")
            self._symbol_info = info
        return self._symbol_info

    def _filters(self) -> dict[str, dict]:
        return {row["filterType"]: row for row in self.exchange_info().get("filters", [])}

    def floor_quantity(self, quantity: float) -> str:
        lot = self._filters().get("LOT_SIZE", {})
        step = Decimal(str(lot.get("stepSize", "0.001")))
        minimum = Decimal(str(lot.get("minQty", "0.001")))
        value = (Decimal(str(quantity)) / step).to_integral_value(rounding=ROUND_DOWN) * step
        if value < minimum:
            raise RiskBlocked("计算出的数量低于币安最小下单量")
        return format(value.normalize(), "f")

    def _effective_position_cap(self, equity: float) -> float:
        """单笔名义上限：绝对硬顶与权益比例取更严格者。"""
        return min(self.config.max_position_usdt, max(0.0, float(equity)) * self.config.max_position_pct)

    def _effective_total_cap(self, equity: float) -> float:
        """账户总名义上限：绝对硬顶与权益比例取更严格者。"""
        return min(self.config.max_total_position_usdt, max(0.0, float(equity)) * self.config.max_total_position_pct)

    def _effective_daily_loss_limit(self, equity: float) -> float:
        """当日已实现亏损上限：绝对硬顶与权益比例取更严格者。"""
        return min(abs(self.config.daily_loss_limit_usdt),
                   max(0.0, float(equity)) * self.config.daily_loss_limit_pct)

    def quantity_for_risk(self, entry: float, stop: float, equity: float, *,
                          atr: float | None = None) -> str:
        entry = float(entry)
        stop = float(stop)
        error = self.config.stop_distance_error(entry, stop, atr=atr)
        if error:
            raise RiskBlocked(error)
        distance = abs(entry - stop)
        risk_amount = max(0.0, equity) * self.config.risk_per_trade
        by_risk = risk_amount / distance
        by_cap = self._effective_position_cap(equity) / entry
        quantity = min(by_risk, by_cap)
        filters = self._filters()
        min_notional = float(filters.get("MIN_NOTIONAL", {}).get("notional", 0))
        if quantity * float(entry) < min_notional:
            raise RiskBlocked("风险预算低于币安最小名义金额")
        return self.floor_quantity(quantity)

    def account(self) -> dict:
        data = self._request("GET", "/fapi/v3/account", signed=True)
        self._last_account = data
        return data

    def equity(self) -> float:
        data = self.account()
        for key in ("totalWalletBalance", "totalMarginBalance", "availableBalance"):
            try:
                return float(data.get(key, 0))
            except (TypeError, ValueError):
                continue
        raise BinanceAPIError(f"无法读取 {self.environment_label} 账户权益")

    def all_positions(self) -> list[dict]:
        return self._request("GET", "/fapi/v3/positionRisk", signed=True)

    def positions(self) -> list[dict]:
        return [row for row in self.all_positions() if row.get("symbol") == self.symbol]

    def position_amount(self) -> float:
        rows = self.positions()
        return sum(abs(float(row.get("positionAmt", 0))) for row in rows)

    def position_snapshot(self) -> dict | None:
        """返回账户真实持仓；盈亏和标记价均以币安 positionRisk 为准。"""
        rows = [row for row in self.positions() if abs(float(row.get("positionAmt", 0))) > 0]
        if not rows:
            return None
        row = rows[0]
        amount = float(row.get("positionAmt", 0))
        entry = float(row.get("entryPrice", 0))
        mark = float(row.get("markPrice", 0))
        pnl = float(row.get("unRealizedProfit", 0))
        notional = abs(float(row.get("notional", amount * mark)))
        return {"symbol": row.get("symbol", self.symbol), "amount": amount,
                "quantity": abs(amount), "side": "buy" if amount > 0 else "sell",
                "entry_price": entry, "mark_price": mark, "unrealized_pnl": pnl,
                "notional": notional, "roi_percent": pnl / notional * 100 if notional else 0,
                "leverage": float(row.get("leverage", self.config.max_leverage)),
                "liquidation_price": float(row.get("liquidationPrice", 0)),
                "update_time": row.get("updateTime")}

    def open_orders(self) -> list[dict]:
        return self._request("GET", "/fapi/v1/openOrders", {"symbol": self.symbol}, signed=True)

    def daily_realized_pnl(self) -> float:
        now = datetime.now(timezone.utc)
        start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        rows = self._request(
            "GET", "/fapi/v1/income",
            {"incomeType": "REALIZED_PNL", "startTime": start, "limit": 1000},
            signed=True,
        )
        return sum(float(row.get("income", 0)) for row in rows)

    def ensure_one_way(self) -> None:
        mode = self._request('GET', '/fapi/v1/positionSide/dual', signed=True)
        if mode.get('dualSidePosition') is not False:
            raise RiskBlocked(f'{self.environment_label} 未确认单向持仓模式，请核对账户设置')

    def set_leverage(self) -> None:
        self._request(
            "POST", "/fapi/v1/leverage",
            {"symbol": self.symbol, "leverage": self.config.max_leverage}, signed=True,
        )

    def _remember_order(self, payload, *, algo):
        from . import reconcile
        try:
            reconcile.remember(self.config, payload, algo)
        except Exception:
            demo_fills.log.exception('委托留档失败，将使用交易所回执同步')

    def place_order(self, **params) -> dict:
        payload = {"symbol": self.symbol, "newOrderRespType": "RESULT", **params}
        self._remember_order(payload, algo=False)
        reply = self._request("POST", "/fapi/v1/order", payload, signed=True)
        demo_fills.submitted(self.config, payload, reply, algo=False)
        return reply

    def cancel_all(self) -> None:
        self._request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": self.symbol}, signed=True)
        self._request("DELETE", "/fapi/v1/algoOpenOrders", {"symbol": self.symbol}, signed=True)

    def place_algo_order(self, **params) -> dict:
        payload = {"algoType": "CONDITIONAL", "symbol": self.symbol, **params}
        self._remember_order(payload, algo=True)
        reply = self._request("POST", "/fapi/v1/algoOrder", payload, signed=True)
        demo_fills.submitted(self.config, payload, reply, algo=True)
        return reply

    def query_order(self, client_order_id: str) -> dict:
        return self._request(
            "GET", "/fapi/v1/order",
            {"symbol": self.symbol, "origClientOrderId": client_order_id}, signed=True,
        )

    def preflight(self, *, planned_notional: float | None = None) -> dict:
        self.exchange_info()
        self.ensure_one_way()
        equity = self.equity()
        pnl = self.daily_realized_pnl()
        rows = [row for row in self.all_positions() if abs(float(row.get("positionAmt", 0))) > 0]
        unrealized = sum(float(row.get("unRealizedProfit", 0)) for row in rows)

        daily_limit = self._effective_daily_loss_limit(equity)
        if pnl <= -daily_limit:
            raise RiskBlocked(
                f"已达到 {self.environment_label} 账户当日亏损上限（{daily_limit:.2f} USDT），停止所有品种开仓"
            )
        drawdown_limit = max(0.0, equity) * self.config.max_drawdown_pct
        if pnl + unrealized <= -drawdown_limit:
            raise RiskBlocked(
                f"{self.environment_label} 账户浮亏与当日已实现亏损合计达到 {drawdown_limit:.2f} USDT，触发回撤熔断"
            )
        # 可用保证金健康度：不等到交易所被动拒单，提前停止新开仓。
        account = self._last_account or {}
        try:
            available = float(account.get("availableBalance", equity))
        except (TypeError, ValueError):
            available = equity
        if account and available < max(0.0, equity) * self.config.min_available_balance_pct:
            raise RiskBlocked(
                f"{self.environment_label} 可用保证金不足（{available:.2f} / {equity:.2f} USDT），停止新开仓"
            )

        if any(row.get("symbol") == self.symbol for row in rows):
            raise RiskBlocked(f"{self.environment_label} 账户该品种已有持仓，拒绝重复开仓")
        # Native Demo reverse entries reserve exposure until confirmed by the
        # account. Include them when other markets run normal entry checks.
        reserved_count = 0
        reserved_notional = 0.
        if self.config.mode == "demo":
            from pathlib import Path
            import json
            owner = demo_fills.owner_for("demo", self.config.api_key)
            held = {r["symbol"] for r in rows}
            folder=Path(__file__).resolve().parents[1]/"episodes_live"
            for pending in [*folder.glob(".*.reversal"),*folder.glob(".*.resting")]:
                try:
                    journal = json.loads(pending.read_text())
                except FileNotFoundError:
                    continue
                if journal["owner"]!=owner or journal["stage"]!="entry_sent" or journal.get("flat") or journal.get("zero"):
                    continue
                if pending.suffix==".resting" and journal["symbol"] in held:
                    # During a partial fill, reserve the whole unfilled remainder too.
                    current=sum(abs(float(r["positionAmt"])) for r in rows if r["symbol"]==journal["symbol"])
                    reserved_notional+=max(0.,float(journal["qty"])-current)*float(journal["entry"])
                if journal["symbol"] not in held:
                    if journal["symbol"]==self.symbol:
                        raise RiskBlocked("该品种已挂交易所反向委托" if pending.suffix==".reversal" else "该品种已挂交易所限价委托")
                    reserved_count += 1
                    reserved_notional += float(journal["qty"])*float(journal["entry"])
        if len(rows)+reserved_count >= self.config.max_open_positions:
            raise RiskBlocked(f"已达到 {self.environment_label} 账户同时持仓上限")
        used = sum(abs(float(row.get("positionAmt", 0))) * float(row.get("markPrice", 0)) for row in rows)
        position_cap = self._effective_position_cap(equity)
        total_cap = self._effective_total_cap(equity)
        planned = float(planned_notional) if planned_notional is not None else position_cap
        if used + reserved_notional + planned > total_cap:
            raise RiskBlocked(
                f"将达到 {self.environment_label} 账户总名义仓位上限"
                f"（{used:.2f} + {planned:.2f} > {total_cap:.2f} USDT）"
            )
        return {"equity": equity, "daily_realized_pnl": pnl, "unrealized_pnl": unrealized,
                "available_balance": available, "open_positions": len(rows),
                "used_position_usdt": used, "planned_notional": planned,
                "position_cap_usdt": position_cap, "total_cap_usdt": total_cap}


# Backward-compatible names for existing imports and third-party integrations.
BinanceDemoExecutor = BinanceExecutor


# 同一进程内串行化私有账户操作，避免多品种同时通过持仓/亏损检查后超额开仓。
_ACCOUNT_LOCK = threading.RLock()


class ExecutionAdapter:
    """把引擎状态变化镜像到当前币安环境，并保存执行状态供页面展示。"""

    def __init__(self, config: ExecutorConfig | None = None, *, symbol: str | None = None,
                 trade_allowed: bool = True):
        self.config = config or ExecutorConfig.from_env(symbol=symbol)
        self.trade_allowed = trade_allowed
        self.enabled = False
        self.reason = ""
        self.last_error = ""
        self.last_action = "未执行"
        self.quantity = ""
        self.leverage = self.config.max_leverage
        self.daily_realized_pnl: float | None = None
        self.unrealized_pnl: float | None = None
        self.available_balance: float | None = None
        self.equity: float | None = None
        self.exchange_position: dict | None = None
        self.position_error = ""
        self._position_checked_at = 0.0
        self._lock = threading.RLock()
        self.executor: BinanceExecutor | None = None
        try:
            self.config.validate()
            if self.config.mode not in {"demo", "live"}:
                self.reason = "当前为信号/纸面模式，不提交订单"
            elif not self.trade_allowed:
                self.reason = "该监控未使用币安 USDⓈ-M 永续行情，不提交订单"
            elif not self.config.api_key or not self.config.api_secret:
                self.reason = f"尚未配置币安 {self.environment_label} API Key"
            else:
                self.executor = BinanceExecutor(self.config)
                self.enabled = True
                self.reason = f"{self.environment_label} 已启用，等待风控检查"
        except Exception as exc:
            self.reason = str(exc)

    @property
    def environment_label(self) -> str:
        return "实盘" if self.config.mode == "live" else "Demo"

    def bind_market(self, symbol: str, *, trade_allowed: bool) -> None:
        """行情切换后重新绑定标的；绝不在已有持仓时改写下单标的。"""
        with _ACCOUNT_LOCK, self._lock:
            if self.quantity and self.executor is not None:
                try:
                    if self.executor.position_amount() > 0:
                        raise RiskBlocked(f"{self.environment_label} 仍有持仓，不能切换执行标的")
                except RiskBlocked:
                    raise
                except Exception:
                    raise RiskBlocked(f"无法确认 {self.environment_label} 持仓状态，不能切换执行标的") from None
            previous = self.executor
            self.executor = None
            if previous is not None:
                previous.close()
            self.config = ExecutorConfig.from_env(symbol=symbol)
            self.trade_allowed = trade_allowed
            self.enabled = False
            self.reason = ""
            self.last_error = ""
            self.last_action = "未执行"
            self.quantity = ""
            self.daily_realized_pnl = self.equity = None
            self.exchange_position = None
            self.position_error = ""
            self._position_checked_at = 0.0
            try:
                self.config.validate()
                if self.config.mode not in {"demo", "live"}:
                    self.reason = "当前为信号/纸面模式，不提交订单"
                elif not self.trade_allowed:
                    self.reason = "该监控未使用币安 USDⓈ-M 永续行情，不提交订单"
                elif not self.config.api_key or not self.config.api_secret:
                    self.reason = f"尚未配置币安 {self.environment_label} API Key"
                else:
                    self.executor = BinanceExecutor(self.config)
                    self.enabled = True
                    self.reason = f"{self.environment_label} 已启用，等待风控检查"
            except Exception as exc:
                self.reason = str(exc)

    def _refresh_exchange_position(self) -> None:
        if not self.enabled or not self.quantity or self.executor is None:
            return
        with self._lock:
            if time.monotonic() - self._position_checked_at < 3:
                return
            self._position_checked_at = time.monotonic()
        try:
            snapshot = self.executor.position_snapshot()
            with self._lock:
                self.exchange_position = snapshot
                self.position_error = ""
                if snapshot is None:
                    self.quantity = ""
        except Exception as exc:
            with self._lock:
                self.position_error = str(exc)

    def status(self) -> dict:
        self._refresh_exchange_position()
        with self._lock:
            return {
                "mode": self.config.mode,
                "enabled": self.enabled,
                "reason": self.reason,
                "symbol": self.config.symbol,
                "base_url": self.config.base_url,
                "risk_per_trade": self.config.risk_per_trade,
                "max_position_usdt": self.config.max_position_usdt,
                "max_position_pct": self.config.max_position_pct,
                "daily_loss_limit_usdt": self.config.daily_loss_limit_usdt,
                "daily_loss_limit_pct": self.config.daily_loss_limit_pct,
                "max_drawdown_pct": self.config.max_drawdown_pct,
                "min_stop_distance_pct": self.config.min_stop_distance_pct,
                "min_available_balance_pct": self.config.min_available_balance_pct,
                "max_leverage": self.config.max_leverage,
                "max_open_positions": self.config.max_open_positions,
                "max_total_position_usdt": self.config.max_total_position_usdt,
                "max_total_position_pct": self.config.max_total_position_pct,
                "quantity": self.quantity,
                "equity": self.equity,
                "daily_realized_pnl": self.daily_realized_pnl,
                "unrealized_pnl": self.unrealized_pnl,
                "available_balance": self.available_balance,
                "exchange_position": self.exchange_position,
                "position_error": self.position_error,
                "last_action": self.last_action,
                "last_error": self.last_error,
            }

    def _record(self, action: str, error: str = "") -> None:
        with self._lock:
            self.last_action = action
            self.last_error = error

    def _require(self) -> BinanceExecutor:
        if not self.enabled or self.executor is None:
            raise RiskBlocked(self.reason or f"{self.environment_label} 执行器未启用")
        return self.executor

    @staticmethod
    def _tag(episode_id: str) -> str:
        return hashlib.sha1(episode_id.encode("utf-8")).hexdigest()[:10]

    def _demo_position(self, side, expected_qty=None):
        ex = self._require()
        rows = [r for r in ex.positions() if Decimal(r['positionAmt'])]
        if not rows:
            return None
        row = rows[0]
        qty = Decimal(row['positionAmt'])
        if len(rows) != 1 or row.get('positionSide') != 'BOTH' or (qty > 0) != (side == 'buy'):
            raise RiskBlocked(f'{self.environment_label} 持仓方向或模式不一致，暂停并核对持仓')
        if expected_qty is not None and abs(qty) != Decimal(str(expected_qty)):
            return None
        return row

    def _demo_stop(self, stop, tag, expected_qty=None, *, restore=False):
        ex = self._require()
        price = Decimal(str(stop))
        side = 'SELL' if self._side == 'buy' else 'BUY'
        prefix = f'set-sl-{tag}'
        client_id = prefix + '-' + hashlib.sha1(str(price.normalize()).encode()).hexdigest()[:8]

        def active():
            return ex._request('GET', '/fapi/v1/openAlgoOrders', {'symbol': ex.symbol}, signed=True)

        def matches(orders):
            return next((o for o in orders if o.get('clientAlgoId') in (prefix, client_id)
                         and o.get('algoStatus') == 'NEW' and o.get('orderType') == 'STOP_MARKET'
                         and o.get('side') == side and o.get('workingType') == 'MARK_PRICE'
                         and str(o.get('closePosition')).lower() == 'true'
                         and Decimal(str(o.get('triggerPrice'))) == price), None)

        for delay in (0, .35, .75, 1.5):
            if delay:
                time.sleep(delay)
            row = self._demo_position(self._side, expected_qty)
            if row is None:
                continue
            orders = active()
            confirmed = matches(orders)
            if restore and not confirmed:
                raise RiskBlocked(f'{self.environment_label} 重启核对：未找到 {stop:g} 的有效保护止损，已暂停以便检查')
            if not confirmed:
                mark = Decimal(row['markPrice'])
                if (side == 'SELL' and mark <= price) or (side == 'BUY' and mark >= price):
                    raise RiskBlocked(f'{self.environment_label} 标记价已越过止损价，已暂停以便检查持仓')
                try:
                    ex.place_algo_order(side=side, type='STOP_MARKET', triggerPrice=format(price, 'f'),
                                        closePosition='true', workingType='MARK_PRICE', clientAlgoId=client_id)
                except BinanceAPIError as exc:
                    if '拒绝请求：-4509 ' in str(exc):
                        continue
                    if not matches(active()):
                        raise
                confirmed = matches(active())
                if not confirmed:
                    raise RiskBlocked(f'{self.environment_label} 止损已提交但未查到有效挂单，暂停并核对订单')
            if not restore:
                for old in orders:
                    old_id = old.get('clientAlgoId', '')
                    if old_id != confirmed['clientAlgoId'] and (old_id == prefix or old_id.startswith(prefix + '-')):
                        ex._request('DELETE', '/fapi/v1/algoOrder', {'clientAlgoId': old_id}, signed=True)
            self._record(f'{self.environment_label} 已确认保护止损 {stop:g}')
            return
        raise RiskBlocked(f'{self.environment_label} 已提交开仓，但持仓或止损未确认，已暂停以便核对')


    def _confirm_rejected_demo_open(self):
        """A rejected FOK has no order-history row. Confirm the account, never repeat POST."""
        ex = self._require()
        if (self.config.mode != "demo" or ex.config.mode != "demo" or
                ex.symbol != self.config.symbol or self.config.base_url.rstrip("/") != "https://demo-fapi.binance.com"
                or ex.config.base_url.rstrip("/") != self.config.base_url.rstrip("/")):
            return False

        def flat():
            rows = ex.all_positions()
            if not isinstance(rows, list):
                return False
            for row in rows:
                if not isinstance(row, dict) or not row.get("symbol"):
                    return False
                if row["symbol"] == ex.symbol:
                    amount = Decimal(str(row["positionAmt"]))
                    if not amount.is_finite() or amount != 0:
                        return False
            return True

        if not flat():
            return False
        orders = ex.open_orders()
        if not isinstance(orders, list) or orders:
            return False
        algos = ex._request("GET", "/fapi/v1/openAlgoOrders", {"symbol": ex.symbol}, signed=True)
        return isinstance(algos, list) and not algos and flat()

    def _market_fill(self, client_id, *, limit=None, **params):
        ex = self._require()
        try:
            request = {"type":"MARKET"} if limit is None else {"type":"LIMIT","price":limit,"timeInForce":"FOK"}
            reply = ex.place_order(**request, newClientOrderId=client_id, **params)
        except BinanceAPIError as exc:
            if (self.config.mode == "demo" and limit is not None and client_id.startswith("set-open-")
                    and "reduceOnly" not in params and exc.code in (-5021, "-5021")):
                try:
                    clear = self._confirm_rejected_demo_open()
                except Exception as check:
                    raise RiskBlocked("Demo FOK 拒单 -5021，账户复核失败，暂停核对") from check
                if not clear:
                    raise RiskBlocked("Demo FOK 拒单 -5021，未确认空仓和无挂单，暂停核对") from exc
                raise UnfilledLimit("Demo 限价未能立即全部成交（-5021），已核实空仓且无挂单，放弃本单，继续监控") from exc
            if '网络请求失败' not in str(exc) and '非 JSON' not in str(exc):
                raise
            reply = {}
        if reply.get('status') != 'FILLED':
            reply = ex.query_order(client_id)
            demo_fills.submitted(self.config, {"symbol": ex.symbol, "newClientOrderId": client_id}, reply)
        if (reply.get("clientOrderId",client_id)!=client_id or reply.get("symbol",ex.symbol)!=ex.symbol
                or reply.get("side",params["side"])!=params["side"]):
            raise RiskBlocked("成交回执与本次委托不匹配，停止自动处理")
        if (limit is not None and reply.get("status") in ("EXPIRED","CANCELED","EXPIRED_IN_MATCH")
                and reply.get("clientOrderId")==client_id and Decimal(str(reply.get("executedQty","-1")))==0
                and (params.get("reduceOnly")=="true" or not ex.position_amount())):
            raise UnfilledLimit("限价未能立即全部成交，已撤销，不追市价")
        if (reply.get('status') != 'FILLED'
                or Decimal(str(reply.get('executedQty', 0))) != Decimal(params['quantity'])):
            raise RiskBlocked('委托未确认全部成交，暂停核对订单')
        return dict(reply,clientOrderId=client_id,side=params["side"],symbol=ex.symbol)

    def check_entry_gap(self,side,atr,*,reverse_stop=None):
        if self.config.mode != "demo":
            return
        from . import primary_quotes, binance_feed
        try:
            ex=self._require()
            if (self.config.base_url.rstrip("/") != primary_quotes.DEMO or
                    ex.config.mode!="demo" or ex.config.base_url.rstrip("/") != primary_quotes.DEMO
                    or ex.symbol!=self.config.symbol):
                raise ValueError("Demo 执行环境或品种不符")
            return primary_quotes.check_gap(binance_feed._client,ex.symbol,side,atr,
                                             reverse_stop=reverse_stop)
        except Exception as exc:
            reason=str(exc) if isinstance(exc,ValueError) else "无法取得有效双端报价"
            raise RiskBlocked("[入场价差复核] "+reason) from exc

    def open_position(self, position: dict, episode_id: str) -> dict | None:
        if not self.trade_allowed:
            raise RiskBlocked("当前未使用对应的币安永续行情，禁止开立新仓")
        ex = self._require()
        try:
            checks = ex.preflight()
            with self._lock:
                self.available_balance = checks.get("available_balance")
                self.unrealized_pnl = checks.get("unrealized_pnl")
                self.equity = checks["equity"]
                self.daily_realized_pnl = checks["daily_realized_pnl"]
            entry = float(position["entry"])
            stop = float(position["sl"])
            limit = None
            if self.config.mode == "demo" and position.get("entry_kind")=="limit":
                from decimal import ROUND_UP
                tick = Decimal(ex._filters()["PRICE_FILTER"]["tickSize"])
                mode = ROUND_DOWN if position["side"]=="buy" else ROUND_UP
                px = (Decimal(str(entry))/tick).to_integral_value(rounding=mode)*tick
                limit = format(px,"f")
                entry = float(px)
                if (entry-stop)*(1 if position["side"]=="buy" else -1)<=0:
                    raise UnfilledLimit("按最小变动价取整后止损不再有效，已放弃入场")
            if getattr(self,"before_entry",None):
                self.before_entry(position,entry)
            atr = position.get("atr")
            quantity = (ex.quantity_for_risk(entry, stop, checks["equity"], atr=atr)
                        if atr is not None else ex.quantity_for_risk(entry, stop, checks["equity"]))
            try:
                gap_atr=position.get("signal_atr") or atr
                checked=self.check_entry_gap(position["side"],gap_atr)
                ex.set_leverage()
                if checked is not None and not 0<=time.time()-checked<=1:
                    checked=self.check_entry_gap(position["side"],gap_atr)
            except RiskBlocked as exc:
                if str(exc).startswith("[入场价差复核]"):
                    raise UnfilledLimit(str(exc)) from exc
                raise
            if limit is not None:
                why = demo_liquidity.reason(ex.symbol, position["side"], limit, quantity)
                if "_limit_until" in position and time.time() >= position["_limit_until"]:
                    raise UnfilledLimit("限价单到期，未提交到 Demo")
                if why or (checked is not None and not 0 <= time.time()-checked <= 1):
                    raise DemoLimitWait(why or "价差复核已过时，等待新报价", quantity)
            tag = self._tag(episode_id)
            result = self._market_fill(f'set-open-{tag}', limit=limit, quantity=quantity,
                                       side='BUY' if position['side'] == 'buy' else 'SELL')
            with self._lock:
                self.quantity = quantity
                self._side = position['side']
            self._demo_stop(stop, tag, result['executedQty'])
            try:
                with self._lock:
                    self.exchange_position = ex.position_snapshot()
                    self._position_checked_at = time.monotonic()
            except Exception as exc:
                with self._lock:
                    self.position_error = str(exc)
            return result
        except Exception as exc:
            if not isinstance(exc,UnfilledLimit):
                self._record(f"{self.environment_label} 开仓失败", str(exc))
            raise

    def partial_close(self, position: dict) -> dict | None:
        ex = self._require()
        try:
            row = self._demo_position(position['side'])
            if row is None:
                raise RiskBlocked('止盈前未确认持仓')
            amount = abs(Decimal(row['positionAmt']))
            limit=None
            if position.get("venue_qty"):
                from .fill_basis import book
                basis = Decimal(str(row.get("entryPrice") or 0))
                if basis<=0 or abs(basis-Decimal(str(position["entry"])))>max(Decimal("1e-7"),basis*Decimal("1e-8")):
                    raise RiskBlocked("减仓前交易所均价不一致，保留保护单")
                px = Decimal(str(book(ex,position["side"])))
                sign=1 if position["side"]=="buy" else -1
                if self.config.mode=="demo":
                    from decimal import ROUND_UP
                    tick=Decimal(ex._filters()["PRICE_FILTER"]["tickSize"])
                    rounding=ROUND_UP if sign==1 else ROUND_DOWN
                    target=(Decimal(str(position["tp1"]))/tick).to_integral_value(rounding=rounding)*tick
                    if (target-basis)*sign<=0:
                        raise RiskBlocked("第一目标已不在盈利方向，保留保护单")
                    if (px-target)*sign<0:
                        raise UnfilledLimit("可成交价已回撤，继续等待减仓目标")
                    limit=format(target,"f")
                elif (px-basis)*sign<=0:
                    raise RiskBlocked("可成交价格已回到亏损区间，保留原仓与保护单")
            quantity = ex.floor_quantity(float(amount / 2))
            if not 0 < Decimal(quantity) < amount:
                raise RiskBlocked('无法按最小交易单位减半')
            exit_side = 'sell' if position['side']=='buy' else 'buy'
            if limit is not None:
                why = demo_liquidity.reason(ex.symbol,exit_side,limit,quantity)
                if why:
                    raise UnfilledLimit(why)
            try:
                result = self._market_fill(f'set-tp1-{int(time.time() * 1000)}', limit=limit, quantity=quantity,
                                          side=exit_side.upper(), reduceOnly='true')
            except BinanceAPIError as exc:
                if (limit is None or self.config.mode!='demo' or exc.code not in (-5021,'-5021')
                        or not getattr(self,'_episode_tag',None)):
                    raise
                # Reduce-only FOK refused. Require same size, basis and original stop before waiting.
                current=self._demo_position(position['side'],amount)
                if current is None or Decimal(str(current['entryPrice']))!=basis:
                    raise RiskBlocked('Demo 减仓拒绝后原仓不一致，暂停核对') from exc
                if not position.get('_prior_stop'):
                    raise RiskBlocked('Demo 减仓拒绝后无法确认原止损，暂停核对') from exc
                self._demo_stop(position['_prior_stop'],self._episode_tag,amount,restore=True)
                raise UnfilledLimit('Demo 减仓未成交，保留原仓和保护止损') from exc
            self._record(f"{self.environment_label} 已减仓 {quantity}")
            return result
        except Exception as exc:
            self._record(f"{self.environment_label} 半仓止盈失败", str(exc))
            raise

    def _protection_price(self, position):
        price = Decimal(str(position["sl"]))
        if position.get("half_closed") and price == Decimal(str(position["entry"])):
            row = self._demo_position(position["side"])
            if not row or Decimal(str(row.get("entryPrice") or 0)) <= 0:
                raise RiskBlocked("移保本前无法确认交易所持仓均价，保留现有保护单")
            return float(row["entryPrice"])
        return float(price)

    def _venue_stop(self, position):
        from decimal import ROUND_DOWN, ROUND_UP
        price=self._protection_price(position)
        if not (position.get("half_closed") and position["sl"]==position["entry"]):
            return price
        tick=Decimal(self._require()._filters()["PRICE_FILTER"]["tickSize"])
        direction=ROUND_UP if position["side"]=="buy" else ROUND_DOWN
        return float((Decimal(str(price))/tick).to_integral_value(rounding=direction)*tick)

    def update_stop(self, position: dict, episode_id: str) -> None:
        ex = self._require()
        try:
            self._side = position["side"]
            self._demo_stop(self._venue_stop(position), self._tag(episode_id))
        except Exception as exc:
            self._record(f"{self.environment_label} 更新止损失败", str(exc))
            raise

    def close_position(self, position: dict | None = None) -> dict | None:
        ex = self._require()
        try:
            rows = [r for r in ex.positions() if Decimal(r['positionAmt'])]
            if rows:
                qty = Decimal(rows[0]['positionAmt'])
                side = 'buy' if qty > 0 else 'sell'
                if len(rows) != 1 or rows[0].get('positionSide') != 'BOTH' or (position and position['side'] != side):
                    raise RiskBlocked('平仓方向或持仓模式不一致')
                quantity = format(abs(qty), 'f')
                result=self._market_fill(f'set-close-{int(time.time() * 1000)}', quantity=quantity,
                                  side='SELL' if qty > 0 else 'BUY', reduceOnly='true')
            else:
                quantity = '0'
            if ex.position_amount() or ex.position_amount():
                raise RiskBlocked('尚未确认空仓，保留止损')
            if getattr(self, '_episode_tag', None):
                prefix = 'set-sl-' + self._episode_tag
                orders = ex._request('GET', '/fapi/v1/openAlgoOrders', {'symbol': ex.symbol}, signed=True)
                for order in orders:
                    key = order.get('clientAlgoId') or ''
                    if key == prefix or key.startswith(prefix + '-'):
                        ex._request('DELETE', '/fapi/v1/algoOrder', {'clientAlgoId': key}, signed=True)
            self.quantity = ""
            self.exchange_position = None
            self._record(f"{self.environment_label} 平仓 {quantity}")
            return result if rows else None
        except Exception as exc:
            self._record(f"{self.environment_label} 平仓失败", str(exc))
            raise

    def reconcile(self, previous_position: dict | None, position: dict | None,
                  previous_done: bool, done: bool, episode_id: str) -> None:
        if not self.enabled:
            return
        try:
            with _ACCOUNT_LOCK:
                receipts = {}
                self._episode_tag = self._tag(episode_id)
                if previous_position is None and position is not None:
                    receipts["open"]=self.open_position(position, episode_id)
                elif previous_position is not None and position is not None:
                    if position.get("half_closed") and not previous_position.get("half_closed"):
                        self.tp1_confirmed = False
                        partial_request=position
                        if self.config.mode=="demo" and position.get("venue_qty"):
                            partial_request=dict(position, _prior_stop=previous_position.get("venue_sl") or previous_position["sl"])
                        receipts["partial"]=self.partial_close(partial_request)
                        self.tp1_confirmed = True
                    if not done and float(position.get("sl") or 0) != float(previous_position.get("sl") or 0):
                        if self.config.mode=="demo" and position.get("venue_qty") and receipts.get("partial"):
                            receipts["venue_sl"]=previous_position.get("venue_sl") or previous_position["sl"]
                        else:
                            self.update_stop(position, episode_id)
                if done and not previous_done and position is not None:
                    receipts["close"]=self.close_position(position)
            self._record(self.last_action if self.last_action != "未执行" else f"{self.environment_label} 状态已同步")
            return receipts
        except UnfilledLimit:
            # LiveEngine owns the rollback of the tentative local fill.
            raise
        except Exception as exc:
            self._record(f"{self.environment_label} 执行异常，已暂停新交易", str(exc))
            raise

    def demo_flat_without_orders(self, episode_id):
        if not self.enabled or self.config.mode not in ('demo','live'):
            return False
        ex = self._require()
        if ex.position_amount() != 0 or ex.open_orders():
            return False
        orders = ex._request('GET', '/fapi/v1/openAlgoOrders', {'symbol': self.config.symbol}, signed=True)
        if not isinstance(orders, list) or orders:
            return False
        try:
            cid='set-open-'+self._tag(episode_id)
            actual=getattr(self,"_opening_client","")
            opening=ex.query_order(actual if actual.startswith(cid+"-") else cid)
        except BinanceAPIError as exc:
            if '拒绝请求：-2013 ' not in str(exc):
                raise
        else:
            if opening.get('status') not in {'FILLED','CANCELED','EXPIRED','EXPIRED_IN_MATCH','REJECTED'}:
                return False
            if time.time() - int(opening['updateTime']) / 1000 < 30:
                return False
        return ex.position_amount() == 0

    def sync_confirmed_demo_flat(self):
        with self._lock:
            self.quantity = ''
            self.exchange_position = None
            self.position_error = ''
            self._position_checked_at = time.monotonic()
            if not self.last_error:
                self.last_action = f'{self.environment_label} 已确认空仓，同步结束本地局'

    def on_restore(self, position, episode_id: str) -> None:
        if not self.enabled:
            return
        if dataclasses.is_dataclass(position):
            position = dataclasses.asdict(position)
        ex = self._require()
        try:
            amount = ex.position_amount()
            if position is None and amount > 0:
                raise RiskBlocked(f"{self.environment_label} 账户有持仓但本地无对应局，已暂停以避免重复交易")
            if position is not None:
                if amount <= 0:
                    raise RiskBlocked(f"本地有持仓但 {self.environment_label} 账户为空，已暂停以避免重复开仓")
                self._side = position["side"]
                self.quantity = ex.floor_quantity(amount)
                try:
                    self.exchange_position = ex.position_snapshot()
                    self._position_checked_at = time.monotonic()
                except Exception as exc:
                    self.position_error = str(exc)
                self._episode_tag = self._tag(episode_id)
                self._demo_stop(position.get("venue_sl") or self._venue_stop(position), self._episode_tag, restore=True)
            self._record(f"{self.environment_label} 重启对账完成")
        except Exception as exc:
            self._record(f"{self.environment_label} 重启对账失败", str(exc))
            raise

    def emergency_stop(self) -> dict:
        if not self.enabled:
            return {"ok": False, "error": self.reason or f"{self.environment_label} 执行器未启用"}
        try:
            with _ACCOUNT_LOCK:
                self.close_position()
            return {"ok": True, "status": self.status()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "status": self.status()}


DemoExecutionAdapter = ExecutionAdapter
