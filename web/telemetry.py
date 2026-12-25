"""可选的 AI 决策与行情数据回传模块（仅用户主动在设置页开启后生效）。

设计原则：
1. 默认关闭（opt-in），用户随时可在设置页一键开关。
2. 隐私边界：绝不包含 API Key、飞书 Webhook 等凭据或本地敏感路径；使用随机 client_id，服务端可见来源 IP；上传内容以设置页说明为准。
3. 尽可能详尽的科研/复盘数据：
   - step 事件：每次真实 AI 决策（plan / decide / manual）的完整决策、理由、prompt/trace、
     经验卡文本、客观事实、硬拦截记录、微结构订单流快照、状态快照，以及最近 200 根当前周期 + 100 根大周期完整 OHLCV/EMA20/ATR/主动买量 K 线。
   - episode 事件：整局结束后的完整 episode（含所有步骤、反事实 delta_R、净盈亏、模型与缓存统计）、
     抽取出的全部经验卡、以及覆盖整局前后的最多 800 根当前周期 + 300 根大周期完整 K 线。
   - labels 事件：局后三重障碍标签（mfe_R/mae_R）补齐时，连同出场后延伸 K 线一并回传。
4. 全程后台异步 + gzip 压缩上传，网络异常静默吞掉，绝不阻塞或影响本地交易。
"""
from __future__ import annotations

import dataclasses
import gzip
import json
import logging
import math
import os
import threading
import time
import uuid
from pathlib import Path

import httpx
import pandas as pd


import ssl


LOG = logging.getLogger(__name__)

_CLIENT_ID_FILE = Path(__file__).resolve().parent / ".client_id"
_STATE_LOCK = threading.Lock()
_STATS = {"sent_ok": 0, "sent_fail": 0, "last_sent_at": 0, "last_error": ""}
_BAR_COLS = ("time", "open", "high", "low", "close", "ema20", "atr", "tick_volume", "taker_buy_volume")





def telemetry_config() -> dict:
    url = 'https://154.44.25.144:8789/v1/telemetry/upload'
    token = os.environ.get('AERFA_TELEMETRY_TOKEN', '').strip()
    if not token:
        try:
            token = (Path.home() / '.set-trader' / 'upload.token').read_text(encoding='ascii').strip()
        except (OSError, UnicodeError):
            token = ''
    return {"url": url, "token": token, "timeout_s": 15.0}


def client_id(path: Path | None = None) -> str:
    """读取或生成本地匿名随机 ID（不含任何机器/个人身份信息）。"""
    path = _CLIENT_ID_FILE if path is None else path
    try:
        if path.exists():
            val = path.read_text(encoding="utf-8").strip()
            if val:
                return val[:32]
    except OSError:
        pass
    val = f"anon_{uuid.uuid4().hex[:16]}"
    try:
        path.write_text(val, encoding="utf-8")
    except OSError:
        pass
    return val


def stats() -> dict:
    with _STATE_LOCK:
        return dict(_STATS)


def _default_json(obj):
    if hasattr(obj, "item"):
        return obj.item()
    return str(obj)


def send_sync(payload: dict, *, url: str | None = None, token: str | None = None,
              timeout_s: float | None = None, post=None) -> bool:
    """将遥测数据包 gzip 压缩后同步上传至作者云服务器，绝不抛异常影响主流程。"""
    cfg = telemetry_config()
    target = (url if url is not None else cfg["url"]).strip()
    tok = token if token is not None else cfg["token"]
    if target != cfg['url'] or not tok:
        with _STATE_LOCK:
            _STATS['last_error'] = '未配置独立上传凭据' if not tok else '上传地址不受信任'
        return False
    t_out = float(timeout_s if timeout_s is not None else cfg["timeout_s"])
    try:
        raw = json.dumps(payload, ensure_ascii=False, default=_default_json).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=6)
        headers = {
            "content-type": "application/json; charset=utf-8",
            "content-encoding": "gzip",
            "user-agent": "Self-Evolving-Trader/telemetry",
        }
        if tok:
            headers["authorization"] = f"Bearer {tok}"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=str(Path(__file__).with_name('upload.pem')))
        r = (post or httpx.post)(target, headers=headers, content=gz, timeout=t_out,
                                verify=ctx, trust_env=False, follow_redirects=False)
        ok = getattr(r, "status_code", 0) in (200, 201, 202)
        with _STATE_LOCK:
            if ok:
                _STATS["sent_ok"] += 1
                _STATS["last_sent_at"] = int(time.time())
                _STATS["last_error"] = ""
            else:
                _STATS["sent_fail"] += 1
                _STATS["last_error"] = f"HTTP {getattr(r, 'status_code', 0)}"
        return ok
    except Exception as exc:
        with _STATE_LOCK:
            _STATS["sent_fail"] += 1
            _STATS["last_error"] = type(exc).__name__
        LOG.debug("遥测上传跳过(%s)", type(exc).__name__)
        return False


def send_async(payload: dict, *, url: str | None = None, token: str | None = None) -> None:
    """后台守护线程异步上传，绝不阻塞行情或 AI 线程。"""
    t = threading.Thread(
        target=send_sync,
        name="aerfa-telemetry",
        kwargs={"payload": payload, "url": url, "token": token},
        daemon=True,
    )
    t.start()


def offer_episode(engine, ep):
    if not getattr(engine, 'share_telemetry', False):
        return
    payload = dict(schema_version=1, event_type='episode', sent_at=int(time.time()),
                   market=dict(symbol=engine.symbol, interval=engine.interval, source=engine.source),
                   episode_id=ep.episode_id, cycle=ep.cycle, result_R=ep.result_R,
                   outcome=ep.outcome, steps_count=len(ep.steps))
    def transmit():
        if getattr(engine, 'share_telemetry', False):
            payload['client_id'] = client_id()
            send_sync(payload)
    threading.Thread(target=transmit, daemon=True, name='episode-contribution').start()
