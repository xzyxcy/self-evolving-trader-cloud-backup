import hashlib
import hmac
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from web.binance_executor import (
    BinanceDemoExecutor,
    DemoExecutionAdapter,
    ExecutorConfig,
    RiskBlocked,
)


def test_config_accepts_live_but_rejects_cross_environment_hosts():
    ExecutorConfig(mode="live", base_url="https://fapi.binance.com").validate()
    with pytest.raises(ValueError, match="demo-fapi"):
        ExecutorConfig(mode="demo", base_url="https://fapi.binance.com").validate()
    with pytest.raises(ValueError, match="fapi.binance.com"):
        ExecutorConfig(mode="live").validate()


def test_signed_request_uses_hmac_and_api_key(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["key"] = request.headers.get("X-MBX-APIKEY")
        return httpx.Response(200, json={"serverTime": 123})

    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret")
    ex = BinanceDemoExecutor(cfg)
    ex._client.close()
    ex._client = httpx.Client(transport=httpx.MockTransport(handler), base_url=cfg.base_url,
                              headers={"X-MBX-APIKEY": cfg.api_key})
    monkeypatch.setattr("web.binance_executor.time.time", lambda: 123.456)
    assert ex._request("GET", "/fapi/v1/ping", {"x": "1"}, signed=True) == {"serverTime": 123}
    query = parse_qs(urlparse(captured["url"]).query)
    assert captured["key"] == "key"
    assert query["timestamp"] == ["123456"]
    signature = query["signature"][0]
    expected = hmac.new(b"secret", b"x=1&timestamp=123456&recvWindow=5000", hashlib.sha256).hexdigest()
    assert signature == expected
    ex.close()


def test_algo_order_uses_official_conditional_endpoint(monkeypatch):
    captured = {}
    def handler(request):
        captured["path"] = request.url.path
        captured["query"] = parse_qs(request.url.query.decode())
        return httpx.Response(200, json={"algoId": 1})
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret")
    ex = BinanceDemoExecutor(cfg)
    ex._client.close()
    ex._client = httpx.Client(transport=httpx.MockTransport(handler), base_url=cfg.base_url)
    monkeypatch.setattr("web.binance_executor.time.time", lambda: 123.456)
    ex.place_algo_order(side="SELL", type="STOP_MARKET", triggerPrice="95", closePosition="true")
    assert captured["path"] == "/fapi/v1/algoOrder"
    assert captured["query"]["algoType"] == ["CONDITIONAL"]
    assert captured["query"]["triggerPrice"] == ["95"]
    ex.close()


def test_quantity_uses_risk_budget_cap_and_step_size():
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret",
                         risk_per_trade=0.01, max_position_usdt=5000,
                         max_total_position_usdt=5000)
    ex = BinanceDemoExecutor(cfg)
    ex._symbol_info = {
        "filters": [
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ]
    }
    # Risk budget 10 / distance 79, floored to the 0.001 lot.
    assert ex.quantity_for_risk(1000,921,1000) == "0.126"
    # At the 0.5% stop floor the 18% equity cap limits notional to 180.
    assert ex.quantity_for_risk(1000,995,1000) == "0.18"
    from dataclasses import replace
    ex.config = replace(ex.config,max_position_usdt=125)
    assert ex.quantity_for_risk(1000,995,1000) == "0.125"
    with pytest.raises(RiskBlocked,match="止损距离过近"):
        ex.quantity_for_risk(1000,999,1000)
    ex.close()


def test_quantity_blocks_below_min_notional():
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret",
                         risk_per_trade=0.001, max_position_usdt=100)
    ex = BinanceDemoExecutor(cfg)
    ex._symbol_info = {
        "filters": [
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            {"filterType": "MIN_NOTIONAL", "notional": "100"},
        ]
    }
    with pytest.raises(RiskBlocked):
        ex.quantity_for_risk(50000, 49000, 100)
    ex.close()


class FakeExecutor:
    def __init__(self):
        self.symbol = "BTCUSDT"
        self.stops = {}
        self.calls = []
        self.amount = 0.0

    def preflight(self):
        return {"equity": 1000.0, "daily_realized_pnl": 0.0}

    def quantity_for_risk(self, entry, stop, equity):
        return "0.01"

    def set_leverage(self):
        self.calls.append(("leverage",))

    def place_order(self, **kwargs):
        self.calls.append(("order", kwargs))
        if kwargs.get("type") == "MARKET" and not kwargs.get("reduceOnly"):
            self.amount += float(kwargs["quantity"])
        elif kwargs.get("reduceOnly"):
            self.amount = max(0.0, self.amount - float(kwargs["quantity"]))
        return {"status": "FILLED", "executedQty": kwargs["quantity"], "orderId": len(self.calls),
                "clientOrderId":kwargs["newClientOrderId"], "symbol":self.symbol}

    def place_algo_order(self, **kwargs):
        self.calls.append(("algo_order", kwargs))
        stop=dict(kwargs,orderType=kwargs["type"],algoId=len(self.calls),algoStatus="NEW",symbol=self.symbol)
        self.stops[kwargs["clientAlgoId"]]=stop
        return stop.copy()

    def positions(self):
        return ([dict(symbol=self.symbol,positionSide="BOTH",positionAmt=str(self.amount),
                      markPrice="101",entryPrice="100")] if self.amount else [])

    def _request(self,method,path,params,*,signed):
        assert signed
        if (method,path)==("GET","/fapi/v1/openAlgoOrders"):
            return list(self.stops.values())
        if (method,path)==("DELETE","/fapi/v1/algoOrder"):
            return self.stops.pop(params["clientAlgoId"])
        raise AssertionError((method,path))

    def position_amount(self):
        return self.amount

    def position_snapshot(self):
        if not self.amount:
            return None
        return {"symbol": "BTCUSDT", "amount": self.amount, "quantity": self.amount,
                "side": "buy", "entry_price": 100.0, "mark_price": 101.0,
                "unrealized_pnl": self.amount * 0.01, "notional": self.amount * 101.0,
                "roi_percent": 0.01, "leverage": 1.0, "liquidation_price": 0.0,
                "update_time": 1}

    def floor_quantity(self, qty):
        return f"{qty:.3f}"

    def cancel_all(self):
        self.calls.append(("cancel_all",))


def test_adapter_reconcile_open_partial_and_close(monkeypatch):
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret")
    adapter = DemoExecutionAdapter(cfg)
    fake = FakeExecutor()
    adapter.executor = fake
    import time
    from web import binance_feed
    fake.config=cfg
    fake.symbol=cfg.symbol
    def snapshot(url,params,timeout):
        return httpx.Response(200,json=dict(symbol=cfg.symbol,time=time.time()*1000,
                                            bidPrice="100",askPrice="100.01"))
    monkeypatch.setattr(binance_feed._client,"get",snapshot)
    pos = {"signal_atr":1., "side": "buy", "entry": 100.0, "sl": 95.0, "tp1": 105.0,
           "tp2": 110.0, "half_closed": False}
    adapter.reconcile(None, pos, False, False, "ep1")
    assert fake.amount == pytest.approx(0.01)
    assert any(c[0] == "algo_order" and c[1]["type"] == "STOP_MARKET" for c in fake.calls)

    half = {**pos, "half_closed": True}
    adapter.reconcile(pos, half, False, False, "ep1")
    assert fake.amount == pytest.approx(0.005)
    assert any(c[0] == "order" and c[1].get("reduceOnly") == "true" for c in fake.calls)

    adapter.reconcile(half, half, False, True, "ep1")
    assert fake.amount == pytest.approx(0.0)
    assert not fake.stops


def test_position_snapshot_uses_exchange_mark_and_pnl():
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret")
    ex = BinanceDemoExecutor(cfg)
    ex.all_positions = lambda: [{"symbol": "BTCUSDT", "positionAmt": "-0.0022",
                                "entryPrice": "44862.5", "markPrice": "44827.47",
                                "unRealizedProfit": "0.077", "notional": "-98.62",
                                "leverage": "1", "liquidationPrice": "2308338", "updateTime": 123}]
    snap = ex.position_snapshot()
    assert snap["side"] == "sell" and snap["quantity"] == pytest.approx(0.0022)
    assert snap["entry_price"] == pytest.approx(44862.5)
    assert snap["mark_price"] == pytest.approx(44827.47)
    assert snap["unrealized_pnl"] == pytest.approx(0.077)
    assert snap["roi_percent"] == pytest.approx(0.077 / 98.62 * 100)
    ex.close()


def test_preflight_uses_account_wide_risk_limits():
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret",
                         max_position_usdt=100, max_open_positions=2,
                         max_total_position_usdt=300)
    ex = BinanceDemoExecutor(cfg)
    ex.exchange_info = lambda: {"symbol": "BTCUSDT"}
    ex.ensure_one_way = lambda: None
    ex.equity = lambda: 5000.0
    ex.daily_realized_pnl = lambda: -1.0
    ex.all_positions = lambda: [
        {"symbol": "ETHUSDT", "positionAmt": "1", "markPrice": "100"},
    ]
    ex._symbol_info = {"filters": []}
    checks = ex.preflight()
    assert checks["open_positions"] == 1 and checks["used_position_usdt"] == 100
    ex.all_positions = lambda: [
        {"symbol": "ETHUSDT", "positionAmt": "1", "markPrice": "100"},
        {"symbol": "SOLUSDT", "positionAmt": "1", "markPrice": "50"},
    ]
    with pytest.raises(RiskBlocked, match="同时持仓"):
        ex.preflight()
    ex.all_positions = lambda: [{"symbol": "ETHUSDT", "positionAmt": "4", "markPrice": "100"}]
    with pytest.raises(RiskBlocked, match="总名义仓位"):
        ex.preflight()
    ex.all_positions = lambda: [{"symbol": "BTCUSDT", "positionAmt": "1", "markPrice": "100"}]
    with pytest.raises(RiskBlocked, match="该品种已有持仓"):
        ex.preflight()
    ex.daily_realized_pnl = lambda: -5.0
    with pytest.raises(RiskBlocked, match="账户当日亏损"):
        ex.preflight()
    ex.close()


def test_adapter_binds_symbol_and_rejects_non_perp_market(monkeypatch, tmp_path):
    from web import live
    monkeypatch.setattr(live, "LIVE_EP_DIR", tmp_path / "episodes")
    monkeypatch.setattr(live, "LIVE_CARDS_DIR", tmp_path / "cards")
    monkeypatch.setenv("TRADING_MODE", "demo")
    monkeypatch.setenv("BINANCE_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "test-secret")
    engine = live.LiveEngine("ETHUSDT", "15m", source="binance", settings_path=None)
    assert engine.execution_adapter.config.symbol == "ETHUSDT"
    engine.execution_adapter.executor.close()
    monkeypatch.setenv("TRADING_MODE", "paper")
    engine.execution_adapter.bind_market("SOLUSDT", trade_allowed=True)
    assert engine.execution_adapter.config.symbol == "SOLUSDT"
    engine.execution_adapter.bind_market("SOLUSDT", trade_allowed=False)
    assert not engine.execution_adapter.enabled
    assert "不提交订单" in engine.execution_adapter.reason


def test_restore_accepts_engine_position_dataclass():
    from sim.engine import Position
    cfg = ExecutorConfig(mode="demo", api_key="key", api_secret="secret")
    adapter = DemoExecutionAdapter(cfg)
    fake = FakeExecutor()
    fake.amount = 0.01
    stop_id="set-sl-"+adapter._tag("ep1")
    fake.place_algo_order(clientAlgoId=stop_id,type="STOP_MARKET",side="SELL",triggerPrice="95",
                          workingType="MARK_PRICE",closePosition="true")
    fake.calls.clear()
    adapter.executor = fake
    adapter.on_restore(Position("buy", 100.0, 95.0, 105.0, 110.0, initial_risk=5.0), "ep1")
    assert not fake.calls
    assert list(fake.stops)==[stop_id]
    assert adapter.status()["last_action"] == "Demo 重启对账完成"


def test_adapter_is_safe_without_credentials():
    adapter = DemoExecutionAdapter(ExecutorConfig(mode="demo"))
    assert not adapter.enabled
    assert "API Key" in adapter.reason
    adapter.reconcile(None, {"side": "buy", "entry": 1, "sl": 0.5}, False, False, "ep")
    assert adapter.status()["last_action"] == "未执行"


def test_perpetual_feed_never_falls_back_to_spot(monkeypatch):
    from web import live

    feed = live._BinancePerpFeed()
    monkeypatch.setattr(live.F, "klines", lambda *args: (_ for _ in ()).throw(RuntimeError("fapi down")))
    monkeypatch.setattr(live.SPOT, "klines", lambda *args: ("spot-bars", None))
    with pytest.raises(RuntimeError,match="fapi down"):
        feed.klines("BTCUSDT", "15m", 10)
    assert feed.backend == "binance_fapi"
    assert "fapi down" in feed.last_error


def test_live_engine_calls_adapter_and_pauses_on_failure():
    from threading import RLock
    from unittest.mock import Mock
    from sim.engine import Position
    from web.live import LiveEngine

    engine = LiveEngine.__new__(LiveEngine)
    engine.lock = RLock()
    engine.paused = False
    engine.error = ""
    engine.execution_adapter = Mock(enabled=True)
    pos = Position("buy", 100.0, 95.0, 105.0, 110.0, initial_risk=5.0)
    engine._sync_demo_execution(None, pos, False, False, "ep1")
    engine.execution_adapter.reconcile.assert_called_once()
    assert engine.execution_adapter.reconcile.call_args.args[0] is None
    assert engine.execution_adapter.reconcile.call_args.args[1]["side"] == "buy"

    engine.execution_adapter.reconcile.side_effect = RuntimeError("demo down")
    engine._sync_demo_execution(None, pos, False, False, "ep1")
    assert engine.paused is True
    assert "demo down" in engine.error
