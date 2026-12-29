"""Offline tests with a temporary cost store and no engine startup."""
import asyncio
import importlib.util
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from sim import config as C
from web import fee_scenarios as fees, live, markets


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(fees, "STORE", tmp_path / "data" / "costs.json")
    return fees.STORE


def test_read_only_template_and_symbol_isolation(store):
    assert fees.scenario("XAUUSDT")["values"]["maker"] == 0
    original = fees.scenario("BTCUSDT")
    assert original["values"]["maker"] == 0.02 and not store.exists()
    values = dict(original["values"], maker=0, taker=0, funding=-0.01, settlements=0, direction="short")
    saved = fees.scenario("BTCUSDT", update=dict(revision="", values=values))
    assert saved["revision"] and saved["values"] == values
    assert fees.scenario("BTCUSDT") == saved
    assert fees.scenario("ETHUSDT")["values"] == original["values"]
    assert saved["defaults"] == original["values"]


@pytest.mark.parametrize("bad", [
    {"maker": -1}, {"maker": True}, {"maker": "0.01"}, {"taker": None},
    {"funding": float("nan")}, {"funding": float("inf")}, {"entry_slip": -1},
    {"exit_slip": 101}, {"notional": 0}, {"stop_pct": 0}, {"settlements": 0.5},
    {"entry": "other"}, {"direction": "buy"}, {"trade_mode": "live"},
])
def test_invalid_scenarios_do_not_write(store, bad):
    with pytest.raises(ValueError):
        fees.scenario("BTCUSDT", update=dict(revision="", values=dict(fees.defaults("BTCUSDT"), **bad)))
    assert not store.exists()


def test_two_tabs_no_lost_update():
    def save(n):
        try:
            values = dict(fees.defaults("ETHUSDT"), settlements=n)
            return fees.scenario("ETHUSDT", update=dict(revision="", values=values))
        except fees.Conflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        successes = list(filter(None, workers.map(save, (1, 2))))
    assert successes == [fees.scenario("ETHUSDT")]


def test_corrupt_store_is_preserved(store):
    store.parent.mkdir()
    store.write_bytes(b'{"BTCUSDT":')
    with pytest.raises(OSError):
        fees.scenario("BTCUSDT", update=dict(revision="", values=fees.defaults("BTCUSDT")))
    assert store.read_bytes() == b'{"BTCUSDT":'


@pytest.mark.parametrize("multi", [True, False])
def test_fee_routes(monkeypatch, store, multi):
    e = SimpleNamespace(source="binance", symbol="BTCUSDT")
    m = SimpleNamespace(engines={"m1": e, "m2": SimpleNamespace(source="binance_spot", symbol="ETHUSDT")},
                        lock=threading.Lock())
    monkeypatch.setattr(C, "MULTI_MARKET_ENABLED", multi)
    monkeypatch.setattr(markets, "MarketManager", lambda: m)
    monkeypatch.setattr(live, "LiveEngine", lambda *a, **kw: e)
    monkeypatch.setattr(live, "saved_market", lambda: ("BTCUSDT", "15m", "binance"))
    spec = importlib.util.spec_from_file_location("fee_server", Path(live.__file__).with_name("server.py"))
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    async def run():
        transport = httpx.ASGITransport(app=server.app)
        url = "/api/fee-scenarios?symbol="
        btc = url + "BTCUSDT"
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get(url + "ETHUSDT")).status_code == 404
            assert (await client.post(btc, content="{}")).status_code == 415
            assert (await client.post(btc, json={"values": {}})).status_code == 422
            assert (await client.post(btc, headers={"content-type": "application/json"}, content="null")).status_code == 422
            assert not store.exists()
            data = await client.get(btc)
            assert data.headers["cache-control"] == "no-store"
            update = dict(revision="", values=dict(data.json()["values"], entry="maker", funding=-0.013))
            saved = await client.post(btc, json=update)
            assert saved.status_code == 200 and saved.json()["values"] == update["values"]
            assert (await client.post(btc, json=update)).status_code == 409
            assert (await client.get(btc)).json() == saved.json()
            e.symbol = "NVDAUSDT"
            assert (await client.post(btc, json=update)).status_code == 404
            assert (await client.get(url + e.symbol)).json()["revision"] == ""
            for path in ("/", "/mobile/"):
                page = await client.get(path)
                assert page.status_code == 200 and "fee-settings.js" in page.text and "fee-settings.css" in page.text
    asyncio.run(run())
