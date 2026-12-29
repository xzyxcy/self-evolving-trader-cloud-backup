"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

只绑定 127.0.0.1。/replay/ 下是原来的回放器（viz 目录）。
"""
from __future__ import annotations
import os
import sys
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sim import config as C
from sim.config import CYCLES
from web.card_browser import browse_cards
from web.live import LiveEngine, saved_market
from web import trading_config, demo_fills, fee_scenarios

STATIC = Path(__file__).resolve().parent / "static"
MOBILE = STATIC / "mobile"
BINANCE_GUIDE = STATIC / "binance-guide"
CLOUD_GUIDE = STATIC / "cloud-guide"
VIZ = ROOT / "viz"
PORT = 8777
RUN_ID = uuid4().hex

app = FastAPI(title="Self-Evolving Trader Live")
# 默认不开跨源；仅在显式配置 CORS_ALLOWED_ORIGINS 时允许指定来源跨 NAS/云服务器接入移动客户端
_cors_origins = [o.strip() for o in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-Market-Id"],
        allow_credentials=False,
    )
manager = None
if C.MULTI_MARKET_ENABLED:
    from web.markets import MarketManager
    manager = MarketManager()
else:
    symbol, interval, source = saved_market()
    engine = LiveEngine(symbol, interval, source=source)


@app.on_event("startup")
def _start():
    import threading
    app.state.fills_stop = threading.Event()
    threading.Thread(target=demo_fills.worker,args=(app.state.fills_stop,),daemon=True,
                     name="demo-fills").start()
    threading.Thread(target=(manager or engine).start, daemon=True).start()


@app.on_event('shutdown')
def _stop():
    app.state.fills_stop.set()
    demo_fills.wake.set()
    (manager or engine).stop()


if manager is not None:
    @app.get('/api/markets')
    def api_markets():
        return manager.list_markets()

    @app.post('/api/markets')
    async def api_add_markets(req: Request):
        return await run_in_threadpool(manager.add, await req.json())

    @app.post('/api/markets/{market_id}/select')
    def api_select_market(market_id: str):
        return manager.select(market_id)

    @app.delete('/api/markets/{market_id}')
    def api_remove_market(market_id: str):
        return manager.remove(market_id)


def _read(method, *args):
    if manager is not None:
        data = manager.read(method, *args)
    else:
        data = getattr(engine, method)(*args)
        if method in ('state', 'get_config'):
            data = dict(data, multi_market=False)
    if method == 'state':
        data['run_id'] = RUN_ID
    return JSONResponse(data)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.on_event('startup')
def _start_asset_sync():
    import threading
    from web.asset_summary import worker
    app.state.asset_stop = threading.Event()
    threading.Thread(target=worker,args=(app.state.asset_stop,),daemon=True,name='asset-income-sync').start()


@app.on_event('shutdown')
def _stop_asset_sync():
    app.state.asset_stop.set()


@app.on_event("startup")
def retire_profit_snapshot():
    # Older processes publish this one temporary, login-protected response.
    folder=STATIC / "api"
    try:
        if folder.is_dir() and not folder.is_symlink() and (folder/".profit-bridge").is_file():
            (folder/".profit-bridge").unlink(missing_ok=True)
            (folder/"profit.json").unlink(missing_ok=True)
    except OSError:
        pass


@app.on_event("startup")
def start_realtime_display():
    from web import realtime
    folder=STATIC/"api"
    if folder.is_dir() and not folder.is_symlink() and (folder/".pulse-bridge").is_file():
        try:
            (folder/".pulse-bridge").unlink(missing_ok=True)
            for name in ("pulse.json","profit.json"):
                (folder/name).unlink(missing_ok=True)
        except OSError:
            pass
    realtime.start(app)


@app.on_event("shutdown")
def stop_realtime_display():
    feed=getattr(app.state,"profit_feed",None)
    if feed:feed.stop.set()


def _profit_response(kind):
    headers={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"}
    try:
        feed=getattr(app.state,"profit_feed",None)
        if not feed and kind=="profit":
            from web.profit import report
            return JSONResponse(report(),headers=headers)
        from web.profit import identity
        if not feed or feed.key!=identity() or not feed.cache.get(kind):
            return JSONResponse({"error":True},status_code=503,headers=headers)
        return JSONResponse(feed.cache[kind],headers=headers)
    except Exception:
        return JSONResponse({"error":True},status_code=503,headers=headers)


@app.get("/static/api/profit.json")
def api_profit():
    return _profit_response("profit")


@app.get("/static/api/pulse.json")
def api_profit_pulse():
    return _profit_response("pulse")


@app.get("/api/assets/quote")
def api_asset_quote():
    from web.asset_summary import _schedule
    cfg, owner, _, snapshot = _schedule()
    account = snapshot.get('data') or {}
    return JSONResponse(dict(configured=bool(owner),mode=cfg.mode,
                             as_of=account.get('as_of'),
                             booked=sum(p.get('booked') or 0 for p in account.get('positions',[])),
                             unmatched=any(p.get('booked') is None for p in account.get('positions',[])),
                             pnl=account.get('balance', {}).get('totalUnrealizedProfit'),
                             delayed=bool(snapshot.get('account_error'))),
                        headers={'Cache-Control':'no-store'})


@app.get("/api/assets")
def api_assets():
    from web.asset_summary import status
    if manager is None:
        symbols=[engine.symbol]
    else:
        with manager.lock:
            symbols=[item.symbol for item in manager.engines.values()]
    return JSONResponse(status(symbols),headers={'Cache-Control':'no-store'})


@app.get("/api/state")
def api_state():
    return _read('state')


@app.get("/api/bars")
def api_bars():
    return _read('bars')


@app.get("/api/heat")
def api_heat(since: int = 0):
    return _read('heat_payload', since)


@app.get("/api/trace")
def api_trace():
    return _read('trace')


@app.get("/api/trading/status")
def api_trading_status():
    return _read('trading_status')


@app.post("/api/trading/emergency-stop")
def api_trading_emergency_stop():
    if manager is not None:
        return JSONResponse(manager.selected()[1].emergency_stop())
    return JSONResponse(engine.emergency_stop())


@app.get("/api/strategy-comparison")
def api_strategy_comparison():
    return _read("shadow_status")


@app.get("/api/strategy-history")
def api_strategy_history(symbol: str, interval: str, row_id: int = Query(0,ge=0,le=2**63-1),
                         before: int = Query(0,ge=0,le=2**63-1), episode: str = Query("",max_length=140),
                         scope: str = "all"):
    import sqlite3
    from web import shadow, shadow_history
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    _, selected = manager.selected() if manager is not None else (None,engine)
    owner = selected._shadow_owner()
    if not owner or (symbol,interval) != (selected.symbol,selected.interval):
        return JSONResponse({"error":"当前市场已切换或未连接 Demo"}, status_code=409, headers=headers)
    if scope not in ("all","trades","signals"):
        return JSONResponse({"error":"查询条件无效"}, status_code=422, headers=headers)
    try:
        result = shadow_history.query(shadow.ROOT, shadow._key(symbol,interval,owner),
                                      row_id=row_id, before=before, episode=episode, scope=scope)
    except (sqlite3.Error, OSError, ValueError):
        return JSONResponse({"error":"历史存档暂时不可读，请稍后重试"}, status_code=503, headers=headers)
    if result is None:
        return JSONResponse({"error":"未找到这条存档"}, status_code=404, headers=headers)
    return JSONResponse(result,headers=headers)


@app.get("/api/trading/demo-fills")
def api_demo_fills():
    mid, current = manager.selected() if manager is not None else (None,engine)
    return dict(demo_fills.history(current.symbol),market_id=mid)


@app.api_route("/api/fee-scenarios", methods=["GET", "POST"])
async def api_fee_scenario(req: Request, symbol: str):
    """Isolated what-if estimates. A market switch never redirects a save."""
    headers = {"Cache-Control": "no-store"}
    if manager is not None:
        with manager.lock:
            supported = any(e.source == "binance" and e.symbol == symbol for e in manager.engines.values())
    else:
        supported = engine.source == "binance" and engine.symbol == symbol
    if not supported:
        return JSONResponse({"error": "合约已切换或未监控，请刷新设置"}, status_code=404, headers=headers)
    try:
        update = None
        if req.method == "POST":
            if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return JSONResponse({"error": "请选择 JSON 格式"}, status_code=415, headers=headers)
            if len(await req.body()) > 4096:
                raise ValueError
            update = await req.json()
            if not isinstance(update, dict):
                raise ValueError
        result = await run_in_threadpool(fee_scenarios.scenario, symbol, update=update)
        return JSONResponse(result, headers=headers)
    except (ValueError, RecursionError):
        return JSONResponse({"error": "费用参数无效，请检查数值和单位"}, status_code=422, headers=headers)
    except fee_scenarios.Conflict:
        return JSONResponse({"error": "其他页面已修改费用，请重新加载后再填写"}, status_code=409, headers=headers)
    except OSError:
        return JSONResponse({"error": "费用文件读写失败，原设置未覆盖"}, status_code=503, headers=headers)


@app.get("/api/trading/config")
def api_trading_config():
    if manager is not None:
        return JSONResponse(manager.trading_config_status())
    return JSONResponse(trading_config.public_status())


@app.post("/api/trading/config")
async def api_set_trading_config(req: Request):
    try:
        raw = await req.json()
        body = trading_config.submission(raw)
    except ValueError as exc:
        return JSONResponse({"ok":False,"error":str(exc)},status_code=400)
    if body[body["mode"]]["api_key"] or "close_token" in raw:
        from web.key_rotation import rotate
        result = await run_in_threadpool(rotate,manager,None if manager else engine,body,
                                         raw.get("close_token"),raw.get("confirm_close_live") is True)
        return JSONResponse(result)
    if manager is not None:
        return JSONResponse(await run_in_threadpool(manager.update_trading_config, body))
    try:
        if body.get('mode') == 'live' and body.get('confirm_live') is not True:
            raise ValueError('切换实盘需要明确确认风险')
        state = engine.state()
        adapter = engine.execution_adapter
        if state.get('position') or state.get('pending') or adapter.quantity:
            raise ValueError('当前环境有持仓或待触发策略单，请先平仓并确认同步后再切换')
        if adapter.executor is not None:
            rows = adapter.executor.all_positions()
            if any(abs(float(row.get('positionAmt', 0))) > 0 for row in rows):
                raise ValueError('当前交易账户仍有持仓，禁止切换环境或修改当前账户 Key')
        mode = body.get('mode', trading_config.load()['mode'])
        if mode not in {'demo', 'live'}:
            raise ValueError('当前为信号或纸面模式，请先选择 Demo 或实盘')
        row = body.get(mode, {})
        stored = trading_config.load()[mode]
        key, secret = row.get('api_key') or stored['api_key'], row.get('api_secret') or stored['api_secret']
        if not key or not secret:
            raise ValueError('请先填写该环境的 API Key 和 Secret')
        from web.binance_executor import BinanceExecutor, ExecutorConfig
        base = 'https://fapi.binance.com' if mode == 'live' else 'https://demo-fapi.binance.com'
        probe = BinanceExecutor(ExecutorConfig(mode=mode, base_url=base, api_key=key, api_secret=secret))
        try:
            probe.validate_connection()
        finally:
            probe.close()
        status = trading_config.update(body, confirm_live=body.get('confirm_live') is True)
        result = engine.apply_trading_config()
        return JSONResponse({**result, 'trading_config': status})
    except Exception as exc:
        return JSONResponse({'ok': False, 'error': str(exc)}, status_code=400)


@app.post("/api/trading/test")
async def api_test_trading_connection(req: Request):
    try:
        body = trading_config.submission(await req.json())
    except ValueError as exc:
        return JSONResponse({"ok":False,"error":str(exc)},status_code=400)
    if manager is not None:
        return JSONResponse(await run_in_threadpool(manager.test_trading_connection, body))
    try:
        mode = body.get('mode')
        if mode not in {'demo', 'live'}:
            raise ValueError('请选择 Demo 或实盘环境')
        row = body.get(mode, {})
        stored = trading_config.load()[mode]
        key, secret = row.get('api_key') or stored['api_key'], row.get('api_secret') or stored['api_secret']
        if not key or not secret:
            raise ValueError('请先填写该环境的 API Key 和 Secret')
        base = 'https://fapi.binance.com' if mode == 'live' else 'https://demo-fapi.binance.com'
        from web.binance_executor import BinanceExecutor, ExecutorConfig
        ex = BinanceExecutor(ExecutorConfig(mode=mode, base_url=base, api_key=key, api_secret=secret))
        try:
            return JSONResponse({'ok': True, 'mode': mode, 'connection': ex.validate_connection()})
        finally:
            ex.close()
    except Exception as exc:
        return JSONResponse({'ok': False, 'error': str(exc)}, status_code=400)


@app.post("/api/toggle")
def api_toggle(req: Request):
    if manager is not None:
        return JSONResponse(manager.toggle(req.headers.get('x-market-id')))
    return JSONResponse({"paused": engine.toggle_pause()})


@app.post("/api/switch")
async def api_switch(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'), switch_only=True)
    return JSONResponse(engine.request_switch(body.get("symbol"), body.get("interval"), body.get("source")))


@app.post("/api/model/test")
def test_saved_model():
    from sim.llm import check_models
    return check_models()


@app.post("/api/trading/clear")
async def clear_saved_pair(req: Request):
    from web import live
    body = await req.json()
    mode = body.get("mode") if isinstance(body,dict) else None
    if mode not in ("demo","live") or body.get("confirm") is not True:
        return {"ok":False,"error":"请确认删除目标环境的密钥"}
    def clear():
        with (manager.lock if manager else live._ACCOUNT_LOCK), trading_config._LOCK:
            data = trading_config.load()
            if data["mode"] == mode:
                return {"ok":False,"error":"请先切换到其他环境，再删除停用环境的密钥"}
            data[mode] = {"api_key":"","api_secret":""}
            trading_config.save(data)
            return {"ok":True}
    return await run_in_threadpool(clear)


@app.get("/api/config")
def api_config():
    return _read('get_config')


@app.post("/api/config")
async def api_set_config(req: Request):
    body = await req.json()
    from urllib.parse import urlsplit
    if not isinstance(body,dict):
        return {"ok":False,"error":"请求格式错误"}
    if "model" in body:
        m = body["model"]
        if not isinstance(m,dict) or any(not isinstance(m.get(k,""),str) for k in ("base","key","model")):
            return {"ok":False,"error":"模型配置格式错误"}
        base=m.get("base","").strip()
        if base:
            try:
                u=urlsplit(base)
                if u.scheme!="https" or not u.hostname or u.username is not None or u.query or u.fragment or not u.port and u.netloc.endswith(":"):
                    raise ValueError()
            except ValueError:
                return {"ok":False,"error":"请填写 HTTPS 基础地址，不要包含账号或查询参数"}
        if any(not 33<=ord(ch)<=126 or ch=="*" for ch in m.get("key","").strip()):
            return {"ok":False,"error":"请检查 Key 中的空格或掩码"}
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'))
    result = engine.set_config(body)
    if result.get('config') is not None:
        result['config']['multi_market'] = False
    return JSONResponse(result)


@app.get("/api/experience-cards")
def api_experience_cards(source: str = "backtest", cycle: str = CYCLES[0], page: int = Query(1, ge=1)):
    if source not in ("backtest", "live") or cycle not in CYCLES:
        return JSONResponse({"error": "无效的经验卡来源或市场周期"}, status_code=400)
    return JSONResponse(browse_cards(source, cycle, page), headers={"Cache-Control": "no-store"})


@app.post("/api/feishu/test")
def api_feishu_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从飞书通知设置中发起测试"}, status_code=415)
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(target.test_feishu())


@app.get("/api/stream")
def api_stream():
    """AI 实时分析：SSE 流式推送（思考 + 正文增量）。"""
    return StreamingResponse((manager or engine).stream_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


from web.entry_reports import route as entry_route
app.add_api_route("/static/entry/data/{filename}", entry_route, methods=["GET"], include_in_schema=False)

app.mount("/static", StaticFiles(directory=STATIC), name="static")
if MOBILE.exists():
    app.mount("/mobile", StaticFiles(directory=MOBILE, html=True), name="mobile")
if BINANCE_GUIDE.exists():
    app.mount("/binance-guide", StaticFiles(directory=BINANCE_GUIDE, html=True), name="binance-guide")
if CLOUD_GUIDE.exists():
    app.mount("/cloud-guide", StaticFiles(directory=CLOUD_GUIDE, html=True), name="cloud-guide")
if VIZ.exists():
    app.mount("/replay", StaticFiles(directory=VIZ, html=True), name="replay")


if __name__ == "__main__":
    import os
    import uvicorn
    host = os.environ.get("WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("WEB_PORT", str(PORT)))
    uvicorn.run(app, host=host, port=port, log_level="warning")
