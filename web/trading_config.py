"""Persistent, environment-separated Binance trading configuration.

Secrets are stored locally with owner-only permissions where supported. API
responses must use public_status() and never expose stored secret values.
"""
from __future__ import annotations

import json
import os
from sim import secure_cfg
import threading
from pathlib import Path

_CONFIG_PATH = Path(os.environ.get("TRADING_CONFIG_PATH", Path(__file__).with_name(".trading_config.json")))
_LOCK = threading.RLock()
_ENDPOINTS = {
    "demo": "https://demo-fapi.binance.com",
    "live": "https://fapi.binance.com",
}


def _legacy() -> dict:
    mode = os.environ.get("TRADING_MODE", "demo").strip().lower()
    return {
        "mode": mode if mode in {"demo", "live", "paper", "signal"} else "demo",
        "demo": {
            "api_key": os.environ.get("BINANCE_DEMO_API_KEY", os.environ.get("BINANCE_API_KEY", "")).strip(),
            "api_secret": os.environ.get("BINANCE_DEMO_API_SECRET", os.environ.get("BINANCE_API_SECRET", "")).strip(),
        },
        "live": {
            "api_key": os.environ.get("BINANCE_LIVE_API_KEY", "").strip(),
            "api_secret": os.environ.get("BINANCE_LIVE_API_SECRET", "").strip(),
        },
    }


def load() -> dict:
    with _LOCK:
        data = _legacy()
        try:
            saved = secure_cfg.read(_CONFIG_PATH)
        except FileNotFoundError:
            return data
        if not isinstance(saved, dict):
            return data
        if saved.get("mode") in {"demo", "live", "paper", "signal"}:
            data["mode"] = saved["mode"]
        for env in _ENDPOINTS:
            row = saved.get(env)
            if isinstance(row, dict):
                for key in ("api_key", "api_secret"):
                    if isinstance(row.get(key), str):
                        data[env][key] = row[key].strip()
        return data


def save(data: dict) -> None:
    with _LOCK:
        secure_cfg.write(_CONFIG_PATH, data)


def validate_pair(row):
    if not isinstance(row, dict):
        raise ValueError("API 配置格式错误")
    pair = [row.get(k, "") for k in ("api_key", "api_secret")]
    if not all(isinstance(v, str) for v in pair):
        raise ValueError("Key 和 Secret 必须为文本")
    key, secret = [v.strip() for v in pair]
    if bool(key) != bool(secret):
        raise ValueError("请同时填写 Key 和 Secret，或两项都留空")
    if any(not 33 <= ord(ch) <= 126 or ch == "*" for ch in key+secret):
        raise ValueError("请检查密钥中的空格、掩码或特殊字符")
    return {"api_key":key,"api_secret":secret}


def submission(body):
    if not isinstance(body,dict) or body.get("mode") not in ("demo","live"):
        raise ValueError("请选择模拟盘或实盘")
    mode = body["mode"]
    other = "live" if mode == "demo" else "demo"
    if any(validate_pair(body.get(other,{})).values()):
        raise ValueError("一次只能提交一个环境")
    return {"mode":mode, mode:validate_pair(body.get(mode,{})),
            "confirm_live":body.get("confirm_live") is True}


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return value[:4] + "*" * max(4, len(value) - 8) + value[-4:]


def public_status() -> dict:
    data = load()
    return {
        "mode": data["mode"],
        "demo": {"base_url": _ENDPOINTS["demo"],
                 "configured": bool(data["demo"]["api_key"] and data["demo"]["api_secret"]),
                 "key_mask": _mask(data["demo"]["api_key"])},
        "live": {"base_url": _ENDPOINTS["live"],
                 "configured": bool(data["live"]["api_key"] and data["live"]["api_secret"]),
                 "key_mask": _mask(data["live"]["api_key"])},

    }


def update(body: dict, *, confirm_live: bool = False) -> dict:
    if not isinstance(body, dict):
        raise ValueError("请求格式错误")
    data = load()
    mode = body.get("mode", data["mode"])
    if mode not in {"demo", "live", "paper", "signal"}:
        raise ValueError("交易环境只能是 demo 或 live")
    if mode == "live" and not confirm_live:
        raise ValueError("切换实盘需要明确确认风险")
    for env in _ENDPOINTS:
        row = body.get(env)
        if row is None:
            continue
        if not isinstance(row, dict):
            raise ValueError(f"{env} API 配置格式错误")
        row = validate_pair(row)
        for key in ("api_key", "api_secret"):
            value = row.get(key, "")
            if not isinstance(value, str):
                raise ValueError("API Key 和 Secret 必须是文本")
            value = value.strip()
            if value:
                data[env][key] = value
    data["mode"] = mode
    save(data)
    return public_status()
