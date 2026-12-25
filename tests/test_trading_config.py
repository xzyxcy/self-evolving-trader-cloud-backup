import json

import pytest

from web import trading_config
from web.binance_executor import ExecutionAdapter, ExecutorConfig


@pytest.fixture
def config_path(monkeypatch, tmp_path):
    path = tmp_path / "trading.json"
    monkeypatch.setattr(trading_config, "_CONFIG_PATH", path)
    monkeypatch.setenv("TRADING_MODE", "demo")
    monkeypatch.setenv("BINANCE_API_KEY", "legacy-demo")
    monkeypatch.setenv("BINANCE_API_SECRET", "legacy-secret")
    return path


def test_configs_are_separate_and_secrets_are_masked(config_path):
    trading_config.update({"mode": "demo", "demo": {"api_key": "demo-key", "api_secret": "demo-secret"},
                           "live": {"api_key": "live-key", "api_secret": "live-secret"}})
    status = trading_config.public_status()
    assert status["demo"]["base_url"] == "https://demo-fapi.binance.com"
    assert status["live"]["base_url"] == "https://fapi.binance.com"
    assert status["demo"]["key_mask"] != "demo-key"
    assert "demo-secret" not in json.dumps(status)
    assert "live-secret" not in json.dumps(status)
    data = trading_config.load()
    assert data["demo"]["api_key"] == "demo-key"
    assert data["live"]["api_key"] == "live-key"


def test_live_switch_requires_explicit_confirmation(config_path):
    with pytest.raises(ValueError, match="确认"):
        trading_config.update({"mode": "live"})
    trading_config.update({"mode": "live"}, confirm_live=True)
    assert trading_config.load()["mode"] == "live"


def test_blank_secret_preserves_saved_value(config_path):
    trading_config.update({"demo": {"api_key": "demo-key", "api_secret": "demo-secret"}})
    trading_config.update({"demo": {"api_key": "", "api_secret": ""}})
    assert trading_config.load()["demo"] == {"api_key": "demo-key", "api_secret": "demo-secret"}


def test_executor_reads_mode_specific_credentials(config_path, monkeypatch):
    trading_config.update({"mode": "live", "demo": {"api_key": "demo-key", "api_secret": "demo-secret"},
                           "live": {"api_key": "live-key", "api_secret": "live-secret"}}, confirm_live=True)
    cfg = ExecutorConfig.from_env(symbol="ETHUSDT")
    assert cfg.mode == "live" and cfg.base_url == "https://fapi.binance.com"
    assert cfg.api_key == "live-key" and cfg.api_secret == "live-secret"
    cfg.validate()


def test_live_adapter_uses_same_reconcile_flow():
    adapter = ExecutionAdapter(ExecutorConfig(mode="live", base_url="https://fapi.binance.com",
                                              api_key="key", api_secret="secret"))
    assert adapter.enabled and adapter.environment_label == "实盘"
    assert adapter.config.mode == "live"
    adapter.executor.close()


def test_live_adapter_rebind_keeps_trading_enabled(config_path):
    trading_config.update({"mode": "live", "live": {"api_key": "live-key", "api_secret": "live-secret"}},
                          confirm_live=True)
    adapter = ExecutionAdapter(ExecutorConfig.from_env(symbol="BTCUSDT"))
    adapter.bind_market("ETHUSDT", trade_allowed=True)
    assert adapter.enabled and adapter.config.mode == "live"
    assert adapter.config.symbol == "ETHUSDT"
    assert adapter.config.base_url == "https://fapi.binance.com"
    adapter.executor.close()


def test_spot_proxy_blocks_new_live_orders():
    adapter = ExecutionAdapter(ExecutorConfig(mode="live", base_url="https://fapi.binance.com",
                                              api_key="key", api_secret="secret"))
    adapter.trade_allowed = False
    with pytest.raises(Exception, match="禁止开立新仓"):
        adapter.open_position({"side": "buy", "entry": 100, "sl": 95}, "ep")
    adapter.executor.close()
