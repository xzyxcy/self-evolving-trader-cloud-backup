/* Self-Evolving Trader · 安卓移动客户端
   直接连接 NAS / 云服务器上的 /api/*，与桌面浏览器共用同一套策略、风控和交易配置。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const KEY_BASE = "set.serverBase";
  const KEY_COLORS = "set.desktopColors";
  const CYCLE_COLOR = { "极速上涨": "#34f5c8", "极速下跌": "#ff5c7a", "上涨通道": "#4ade80",
                        "下跌通道": "#f87171", "震荡区间": "#a78bfa" };
  const ACT = { hold: "不动", place_stop: "挂突破单", place_limit: "挂限价单", cancel: "撤单",
                modify: "延伸止盈", close: "平仓", filled: "成交", confirming: "已触价 · 待确认", unconfirmed: "已触价 · 未确认成交", tp1_partial: "TP1平半仓", auto_exit: "出场" };
  const EVT = { init_zone: "给出区间", rezone: "换区间", skip: "跳过" };
  const PHASE = {
    planning: ["◎", "开局判周期", "AI 正在结合主图和大周期，判断周期并给出支撑阻力"],
    skipping: ["⏸", "跳过铁丝网", "行情没有清晰结构，AI 选择先观望"],
    waiting: ["◇", "等待价格碰到区间", "价格进入支撑或阻力带后，开始逐根决策"],
    engaged: ["◆", "逐根决策中", "每根主图 K 线收盘后，AI 决定挂单、撤单或持有"],
    done: ["✓", "本局结束", "马上开始下一局"],
  };
  const PHASE_NAME = { planning: "开局判周期", skipping: "重新判周期", waiting: "等待入场",
                       engaged: "逐根决策", plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" };
  const colors = () => {
    const st = getComputedStyle(document.documentElement);
    const c = n => st.getPropertyValue(n).trim();
    return { up: c("--up"), down: c("--down"), ema: c("--ema"), res: c("--res"), sup: c("--sup"),
             entry: c("--entry"), sl: c("--sl"), tp: c("--tp"), accent: c("--accent"),
             order: "#a78bfa", cancel: "#cbd5e1", fill: "#38bdf8", tp1: "#4ade80", exit: "#fbbf24" };
  };
  let C = colors();
  const pad = n => String(n).padStart(2, "0");
  const fmtCountdown = sec => {
    const s = Math.max(0, Math.floor(sec)), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  };
  const hm = t => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const mdhm = t => { const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const fx = (v, d = 2) => (v === null || v === undefined || v === 0 || isNaN(v)) ? "—" : Number(v).toFixed(d);
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const isBinanceSource = s => s === "binance" || s === "binance_spot";

  let BASE = "", activeId = null, S = null, CFG = null, marketData = null, tradingCfg = null;
  let lastPrice = null, mutating = false, timers = [], stream = null, streamErr = 0;
  let segs = new Map(), liveSeg = null, lastStreamSig = "", decSig = "", posSig = "", tlSig = "", topSig = "";
  let panes=null, barGeneration=0, pendingBars=null;

  /* ---------------- 基础请求 ---------------- */
  function normalizeUrl(raw) {
    let u = String(raw || "").trim().replace(/\/+$/, "");
    if (!u) return location.origin;
    if (!/^https?:\/\//i.test(u)) u = "http://" + u;
    try { return new URL(u).origin; } catch { throw new Error("地址格式不正确"); }
  }
  async function api(path, opts = {}) {
    const ctrl = new AbortController();
    const to = setTimeout(() => ctrl.abort(), opts.timeout || 10000);
    const headers = Object.assign({}, opts.headers || {});
    if (opts.body !== undefined) headers["Content-Type"] = "application/json";
    if (activeId) headers["X-Market-Id"] = activeId;
    try {
      const res = await fetch(BASE + path, {
        method: opts.method || "GET", headers,
        body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
        cache: "no-store", signal: ctrl.signal,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
      return data;
    } catch (e) {
      if (e.name === "AbortError") throw new Error("连接超时，请检查服务器或网络");
      throw e;
    } finally { clearTimeout(to); }
  }
  let toastTimer = 0;
  function toast(msg) {
    const el = $("toast"); el.textContent = msg; el.classList.add("show");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove("show"), 2800);
  }
  async function confirmBox(title, text, danger = true) {
    $("confirmTitle").textContent = title;
    $("confirmText").textContent = text;
    $("confirmYes").className = "btn " + (danger ? "danger" : "primary");
    const dlg = $("confirmDialog"); dlg.showModal();
    return new Promise(resolve => {
      const close = ans => { dlg.close(); $("confirmYes").onclick = null; $("confirmNo").onclick = null; resolve(ans); };
      $("confirmYes").onclick = () => close(true);
      $("confirmNo").onclick = () => close(false);
      dlg.oncancel = () => close(false);
    });
  }

  /* ---------------- 服务器入口 ---------------- */
  function presets() {
    const list = [{ label: "当前服务器（同源）", url: "" }];
    const saved = localStorage.getItem(KEY_BASE);
    if (saved && saved !== location.origin) list.push({ label: "上次连接：" + saved.replace(/^https?:\/\//, ""), url: saved });
    $("gatePresets").replaceChildren(...list.map(p => {
      const b = document.createElement("button"); b.type = "button"; b.textContent = p.label;
      b.onclick = () => { $("gateUrl").value = p.url; $("gateMsg").textContent = ""; };
      return b;
    }));
  }
  function showGate(msg = "") {
    stopPolling(); $("gate").hidden = false; $("app").hidden = true;
    $("gateMsg").textContent = msg; $("gateMsg").className = "msg";
    $("gateUrl").value = localStorage.getItem(KEY_BASE) || "";
    presets();
  }
  let connecting = 0, reconnectTimer = 0;
  async function connect(urlRaw, save = true, attempt = 0) {
    const serial = ++connecting;
    clearTimeout(reconnectTimer);
    let base;
    try { base = normalizeUrl(urlRaw); } catch (e) { $("gateMsg").textContent = e.message; return; }
    $("gateMsg").textContent = "正在连接 " + base + " …";
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 7000);
    let retry = true;
    try {
      const s = await fetch(base + "/api/state", { cache: "no-store", signal:ctrl.signal });
      if (!s.ok) {
        retry = s.status >= 500;
        throw new Error("服务器返回 " + s.status);
      }
      const data = await s.json();
      if (!data || !data.symbol || (!data.booting && !data.ai)) throw new Error("行情状态尚未就绪");
    } catch (e) {
      if (serial !== connecting) return;
      if (retry && attempt < 3) {
        const delay = [2,4,8][attempt];
        $("gateMsg").textContent = "看板连接暂时中断，" + delay + " 秒后重试";
        reconnectTimer = setTimeout(() => connect(base, save, attempt+1), delay*1000);
      } else {
        $("gateMsg").textContent = "连接失败：" + (e.name === "AbortError" ? "请求超时" : e.message) + "，请重新连接";
      }
      return;
    } finally { clearTimeout(timer); }
    if (serial !== connecting) return;
    BASE = base;
    if (save) localStorage.setItem(KEY_BASE, BASE);
    $("serverTag").textContent = BASE.replace(/^https?:\/\//, "");
    $("gate").hidden = true; $("app").hidden = false;
    await setupCharts();
    startPolling();
  }
  function boot() {
    if ("serviceWorker" in navigator && /^https?:$/.test(location.protocol)) {
      navigator.serviceWorker.register("./sw.js").catch(() => {});
    }
    if (localStorage.getItem(KEY_COLORS) === "1") document.body.classList.add("desktop-colors");
    $("gateConnect").onclick = () => connect($("gateUrl").value);
    $("gateUrl").addEventListener("keydown", e => { if (e.key === "Enter") connect($("gateUrl").value); });
    const saved = localStorage.getItem(KEY_BASE);
    if (saved) connect(saved, false);
    else if (location.protocol === "http:" || location.protocol === "https:") connect(location.origin, false);
    else showGate();
  }

  /* ---------------- 图表 ---------------- */
  let LW = null, chart = null, mainC = null, mainE = null, highChart = null, volumeChart = null;
  let priceLines = [], plSig = "", mkSig = "", barTimes = new Set();
  function chartOpts() {
    return {
      autoSize: true, handleScroll:{vertTouchDrag:false},
      layout: { background: { type: "solid", color: "transparent" }, textColor: "#a5b5c9",
                fontFamily: "ui-monospace, Consolas, monospace", fontSize: 13, attributionLogo: false },
      grid: { vertLines: { color: "rgba(120,190,235,.05)" }, horzLines: { color: "rgba(120,190,235,.06)" } },
      rightPriceScale: { minimumWidth:80, borderColor: "rgba(120,190,235,.14)", scaleMargins: { top: .08, bottom: .08 } },
      timeScale: { borderColor: "rgba(120,190,235,.14)", rightOffset: 6, barSpacing: 7,
                   timeVisible: true, secondsVisible: false, tickMarkFormatter: hm },
      crosshair: { mode: LW.CrosshairMode.Normal,
                   vertLine: { color: "rgba(94,234,212,.35)", labelBackgroundColor: "#0d9488" },
                   horzLine: { color: "rgba(94,234,212,.35)", labelBackgroundColor: "#0d9488" } },
      localization: { timeFormatter: mdhm, priceFormatter: p => p.toFixed(2) },
    };
  }
  function loadChartLib() {
    return new Promise((resolve, reject) => {
      if (window.LightweightCharts) return resolve(window.LightweightCharts);
      const s = document.createElement("script");
      s.src = BASE + "/static/vendor/lightweight-charts.js";
      s.onload = () => resolve(window.LightweightCharts);
      s.onerror = () => reject(new Error("图表库加载失败"));
      document.head.append(s);
    });
  }
  async function setupCharts() {
    try { LW = await loadChartLib(); } catch { $("mainChart").innerHTML = '<div class="empty">图表组件加载失败，请检查服务器连接</div>'; return; }
    C = colors();
    ++barGeneration; pendingBars=null;
    panes?.remove(); chart?.remove();
    priceLines=[]; plSig=mkSig=""; barTimes.clear();
    $("mainChart").innerHTML = "";
    chart = LW.createChart($("mainChart"), chartOpts());
    const candle = { upColor: C.up, downColor: C.down, borderUpColor: C.up, borderDownColor: C.down,
                     wickUpColor: C.up, wickDownColor: C.down, priceLineColor: C.accent };
    mainC = chart.addCandlestickSeries(candle);
    mainE = chart.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                  lastValueVisible: false, crosshairMarkerVisible: false });
    highChart=LW.createChart($("h1Chart"), chartOpts());
    volumeChart=LW.createChart($("volumeChart"), chartOpts());
    panes=window.createTraderPanes({main:chart,mainC,mainE,high:highChart,volume:volumeChart,
      candleOpts:candle, colors:C, narrow:()=>window.innerWidth<=900});
  }
  function foldPanel(name,folded) {
    $(name+"Panel").classList.toggle("folded",folded);
    $(name+"Btn").setAttribute("aria-expanded",String(!folded));
    panes?.layout();
  }
  function setPriceLines(s) {
    if (!mainC) return;
    const lines = [], p = s.position, o = s.pending;
    if (p) {
      lines.push([p.entry, C.entry, "入场"], [p.sl, C.sl, "止损"], [p.tp1, C.tp, "TP1"]);
      if (p.tp2 && p.tp2 !== p.tp1) lines.push([p.tp2, C.tp, "TP2"]);
      if (o && o.side !== p.side && o.entry) lines.push([o.entry, C.sl, "反向平仓"]);
    } else if (o) {
      lines.push([o.entry, C.entry, o.kind === "stop" ? "突破挂单" : "限价挂单"], [o.sl, C.sl, "止损"], [o.tp1, C.tp, "TP1"]);
      if (o.tp2 && o.tp2 !== o.tp1) lines.push([o.tp2, C.tp, "TP2"]);
    }
    const sig = JSON.stringify(lines);
    if (sig === plSig) return;
    plSig = sig;
    priceLines.forEach(l => mainC.removePriceLine(l));
    priceLines = lines.map(([price, color, title]) => mainC.createPriceLine({
      price, color, title, lineWidth: color === C.sl ? 2 : 1,
      lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true }));
  }
  // 币安账户成交回执：本地引擎按“账户空仓”结束时可能没有 auto_exit，保护止损以账户成交为准补画。
  let accountStopFills = [], accountStopSig = "";
  function setEvents(s) {
    if (!mainC) return;
    const steps = [...(s.history || []).slice(-3).flatMap(h => h.steps), ...(s.timeline || [])];
    const ev = [];
    for (const st of steps) {
      if (st.kind !== "decision" || !st.t) continue;
      if (st.action === "place_stop" || st.action === "place_limit")
        ev.push({ t: st.t, side: st.side, type: "order",
                  text: st.reverse_exit ? "平仓挂单" : (st.side === "buy" ? "挂多" : "挂空") });
      else if (st.action === "cancel" && st.applied !== false)
        ev.push({ t: st.t, type: "cancel", text: "撤单" });
      else if (st.action === "filled") ev.push({ t: st.t, type: "fill", text: "成交" });
      else if (st.action === "tp1_partial") ev.push({ t: st.t, type: "tp1", text: "TP1" });
      else if (st.action === "auto_exit") {
        const outcome = st.outcome || "出场";
        const isStop = /止损/.test(outcome);
        ev.push({ t: st.t, type: isStop ? "sl" : "exit", text: isStop ? "止损" : outcome });
      }
    }
    const step = Number(s.tf_sec) || 900;
    const seenStopBars = new Set(ev.filter(e => e.type === "sl").map(e => Math.floor(e.t / step)));
    const seenOrders = new Set();
    for (const f of accountStopFills) {
      if (!f || !f.ts) continue;
      const order = String(f.order_id || f.trade_id || "");
      if (order && seenOrders.has(order)) continue;
      if (order) seenOrders.add(order);
      const t = Math.floor(Number(f.ts) / 1000 / step) * step;
      const bucket = Math.floor(t / step);
      if (seenStopBars.has(bucket)) continue;
      seenStopBars.add(bucket);
      ev.push({ t, type: "sl", text: "止损" });
    }
    const markers = ev.filter(e => barTimes.has(e.t)).map(e => ({
      time: e.t,
      position: e.type === "order" ? (e.side === "buy" ? "belowBar" : "aboveBar") : "aboveBar",
      color: e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill
             : e.type === "tp1" ? C.tp1 : e.type === "sl" ? C.sl : C.exit,
      shape: e.type === "order" ? (e.side === "buy" ? "arrowUp" : "arrowDown") : (e.type === "fill" || e.type === "cancel") ? "circle" : "square",
      text: e.text,
    })).sort((a, b) => a.time - b.time);
    const sig = JSON.stringify(markers);
    if (sig !== mkSig) { mkSig = sig; mainC.setMarkers(markers); }
  }
  async function loadBars() {
    if (!S || !panes || mutating || document.hidden || pendingBars===barGeneration) return;
    const generation=pendingBars=barGeneration;
    try {
      const d = await api("/api/bars", { timeout: 6000 });
      if (!S || !d || generation!==barGeneration || (d.market_id && d.market_id!==activeId)) return;
      if (d.booting) { panes.reset(); barTimes.clear(); return; }
      if (!Array.isArray(d.m15) || (d.market && JSON.stringify(d.market)!==JSON.stringify([S.source,S.symbol,S.interval]))) return;
      const {current,changed}=panes.rows(d,S);
      if (changed) barTimes=new Set(d.m15.map(b=>b.time));
      if (current) barTimes.add(current.time);
      setPriceLines(S); setEvents(S);
    } catch (e) { if (generation===barGeneration) console.warn("图表更新失败",e.message); }
    finally { if (pendingBars===generation) pendingBars=null; }
  }

  /* ---------------- 状态渲染 ---------------- */
  function renderTop(s) {
    const sig = JSON.stringify([s.symbol, s.interval, s.source, s.price, s.countdown, s.ai, s.trading, s.feed_notice, s.stream_fallback, s.error, s.connectivity_failed]);
    if (sig === topSig) return;
    topSig = sig;
    $("symName").textContent = s.symbol || "—";
    $("tfChip").textContent = s.interval || "";
    panes?.labels(s);
    $("marketSource").textContent = s.feed_backend === "binance_spot_proxy" ? "BINANCE · PERP / 现货信号"
      : (s.source === "binance" ? "BINANCE · PERP" : s.source === "binance_spot" ? "BINANCE · SPOT" : s.source || "行情");
    const pe = $("price");
    if (s.price != null) {
      pe.textContent = Number(s.price).toFixed(2);
      if (lastPrice !== null && s.price !== lastPrice) {
        pe.classList.remove("up", "down"); void pe.offsetWidth;
        pe.classList.add(s.price > lastPrice ? "up" : "down");
      }
      lastPrice = s.price;
    }
    const a = s.ai || {}, tr = s.trading || {};
    const live = tr.mode === "live", demo = tr.mode === "demo";
    const pill = $("tradePill");
    pill.textContent = live ? (tr.enabled ? "实盘交易" : "实盘待配置") : demo ? (tr.enabled ? "DEMO 交易" : "DEMO 待配置")
      : (tr.mode === "signal" ? "SIGNAL" : "PAPER");
    pill.className = "trade-pill" + ((demo || live) && tr.enabled ? (live ? " live" : " demo") : "") + (tr.last_error ? " error" : "");
    pill.title = tr.last_error || s.feed_notice || tr.reason || "当前执行模式";
    const ap = $("aiPill");
    if (s.error && /等待币安正式合约|尚未稳定/.test(s.error)) setAi("收盘复核中", "显示上次行情", "busy");
    else if (s.connectivity_failed) setAi("行情重连中", "显示上次行情", "err");
    else if (a.error) setAi("AI 请求异常", a.retry_in ? `${a.retry_in}s 后重试` : "正在自动重试", "err");
    else if (a.paused) setAi("AI 已暂停", "点击继续", "paused");
    else if (a.recovering) setAi("恢复模拟局", `剩 ${a.recovering} 根`, "busy");
    else if (a.busy) setAi("AI 思考中", a.task || "", "busy");
    else setAi(a.phase === "skipping" ? "AI 观望" : "AI 待命",
      { waiting: "等价格碰区间", skipping: `跳过剩 ${a.skip_left} 根`, engaged: "下一根收盘决策", planning: "准备开局" }[a.phase] || a.phase || "", "");
    if (!a.error && (s.stream_fallback || []).length) $("aiSub").textContent += " · REST降级";
    const tfSec = s.tf_sec || 900;
    $("cdNum").textContent = s.countdown != null && isFinite(s.countdown) ? fmtCountdown(s.countdown) : "--:--";
    $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
    $("btnPause").textContent = a.paused ? "继续" : "暂停";
  }
  function setAi(main, sub, cls) {
    $("aiPill").className = "ai-pill " + cls;
    $("aiMain").textContent = main; $("aiSub").textContent = sub || "—";
  }
  const cycleChip = c => c ? `<span class="cyc" style="background:${CYCLE_COLOR[c] || "#5eead4"}">${esc(c)}</span>` : "";
  const rr = st => (st.entry && st.sl && st.tp1) ? (Math.abs(st.tp1 - st.entry) / Math.abs(st.entry - st.sl)).toFixed(2) : "—";
  function actBadge(st) {
    const a = st.action;
    if (st.reverse_exit) return `<span class="badge b-order">${st.manual ? "手动 · " : ""}反向平仓(${a === "place_stop" ? "突破" : "限价"})</span>`;
    let cls = "";
    if (a === "place_stop" || a === "place_limit") cls = st.side === "buy" ? "b-buy" : "b-sell";
    else if (a === "filled") cls = "b-fill"; else if (a === "tp1_partial") cls = "b-tp1";
    else if (a === "auto_exit") cls = "b-exit"; else if (a === "cancel") cls = "b-cancel";
    else if (a === "modify") cls = "b-order";
    const side = (a === "place_stop" || a === "place_limit") ? (st.side === "buy" ? " · 多" : " · 空") : "";
    const status = st.applied === false && a !== "hold" ? " · 未执行" : "";
    return `<span class="badge ${cls}">${st.manual ? "手动 · " : ""}${ACT[a] || a}${side}${status}</span>`;
  }
  function renderDecision(s) {
    const sig = JSON.stringify([s.ai?.phase, s.ai?.skip_left, s.episode, s.plan, s.last_decision, s.tf_sec]);
    if (sig === decSig) return;
    decSig = sig;
    const ph = PHASE[s.ai?.phase] || PHASE.planning;
    let h = `<div class="card"><div class="card-h"><span class="card-t">STAGE · 阶段</span><span class="muted small mono">${s.episode?.restored ? "已恢复 · " : ""}${esc(s.episode?.id || "")}</span></div>
      <div class="phase"><div class="phase-ico">${ph[0]}</div><div><div class="phase-main">${ph[1]}${s.ai?.phase === "skipping" ? ` · 剩 ${s.ai.skip_left} 根` : ""}</div><div class="phase-sub">${ph[2]}</div></div></div></div>`;
    const p = s.plan;
    if (p && s.ai?.phase !== "skipping") {
      h += `<div class="card"><div class="card-h"><span class="card-t">ZONE · 区间</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>阻力</span><b class="c-res">${fx(p.upper)}</b></div>
        <div><span>支撑</span><b class="c-sup">${fx(p.lower)}</b></div>
        <div><span>阻力带</span><b class="small">${p.upper_band ? fx(p.upper_band[0]) + " – " + fx(p.upper_band[1]) : "—"}</b></div>
        <div><span>支撑带</span><b class="small">${p.lower_band ? fx(p.lower_band[0]) + " – " + fx(p.lower_band[1]) : "—"}</b></div></div>
        ${p.reason ? `<div class="reason">${esc(p.reason)}</div>` : ""}</div>`;
    }
    const d = s.last_decision;
    if (d) {
      h += `<div class="card"><div class="card-h"><span class="card-t">DECISION · 最新决策</span>
        <span class="muted small mono">${d.settled_at ? mdhm(d.settled_at) : (d.t ? mdhm(d.t + s.tf_sec) : "")}</span></div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">${actBadge(d)} ${cycleChip(d.cycle)}</div>`;
      if (d.action === "tp1_partial" && d.exit) h += `<div class="kv"><div><span>平半仓价</span><b class="c-tp">${fx(d.exit)}</b></div>
        <div><span>减仓盈亏（未扣费）</span><b class="${d.realized_R<0?"c-sl":"c-tp"}">${d.realized_R!=null ? (d.realized_R>0?"+":"") + Number(d.realized_R).toFixed(3) + "R" : "—"}</b></div>
        <div><span>剩余止损</span><b class="c-sl">${fx(d.sl)}</b></div><div><span>剩余 TP2</span><b class="c-tp">${fx(d.tp2)}</b></div></div>`;
      else if (d.reverse_exit && d.entry) h += `<div class="kv"><div><span>平仓触发价</span><b class="c-sl">${fx(d.entry)}</b></div>
        <div><span>方式</span><b>${d.action === "place_stop" ? "突破触发·仅平仓" : "限价触发·仅平仓"}</b></div></div>`;
      else if (d.entry) h += `<div class="kv"><div><span>入场</span><b class="c-entry">${fx(d.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(d.sl)}</b></div><div><span>TP1</span><b class="c-tp">${fx(d.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(d.tp2)}</b></div><div><span>TP1 盈亏比</span><b>${rr(d)}</b></div></div>`;
      if (d.reason) h += `<div class="reason">${esc(d.reason)}</div>`;
      h += `</div>`;
    }
    $("decCards").innerHTML = h;
    // 图表页底部放一个精简区间卡，便于盯盘
    const qp = $("quickPlan");
    if (p && s.ai?.phase !== "skipping") {
      qp.innerHTML = `<div class="card"><div class="card-h"><span class="card-t">当前区间</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>阻力</span><b class="c-res">${fx(p.upper)}</b></div><div><span>支撑</span><b class="c-sup">${fx(p.lower)}</b></div></div></div>`;
    } else qp.innerHTML = "";
  }
  function renderPosition(s) {
    const sig = JSON.stringify([s.position, s.pending, s.price, s.tentative_fill, s.trading?.mode,
                                s.trading?.enabled, s.trading?.exchange_position, s.trading?.position_error, s.trading?.status]);
    if (sig === posSig) return;
    posSig = sig;
    $("posDot").classList.toggle("on", !!(s.position || s.pending));
    const p = s.position, o = s.pending, tr = s.trading || {};
    let h;
    if (p) {
      const R = p.float_R ?? 0;
      const lo = Math.min(p.sl, p.tp2, p.entry), hi = Math.max(p.sl, p.tp2, p.entry);
      const pos = v => ((v - lo) / ((hi - lo) || 1) * 100).toFixed(1);
      const buy = p.side === "buy";
      const accountLive = ["demo", "live"].includes(tr.mode) && tr.enabled;
      const envName = tr.mode === "live" ? "实盘" : "Demo";
      const x = accountLive ? tr.exchange_position : null;
      const pnl = x ? x.unrealized_pnl : R;
      const account = x ? `<div class="muted small">币安 ${envName} 账户实际数据</div>
        <div class="bigR ${Number(pnl) >= 0 ? "c-up" : "c-down"}">${Number(pnl) >= 0 ? "+" : ""}${Number(pnl).toFixed(x ? 4 : 2)} ${x ? "USDT" : "R"}</div>
        <div class="muted small">收益率 ${Number(x.roi_percent) >= 0 ? "+" : ""}${Number(x.roi_percent).toFixed(4)}% · 标记价 ${fx(x.mark_price)}</div>
        <div class="kv"><div><span>实际入场均价</span><b class="c-entry">${fx(x.entry_price)}</b></div>
        <div><span>实际数量</span><b>${x.quantity} ${esc((s.symbol || "").replace(/USDT$/, ""))}</b></div>
        <div><span>名义仓位</span><b>${Number(x.notional).toFixed(2)} USDT</b></div>
        <div><span>杠杆 / 强平价</span><b>${x.leverage}× / ${x.liquidation_price ? fx(x.liquidation_price) : "—"}</b></div></div>
        <div class="muted small">策略参考：${R >= 0 ? "+" : ""}${R.toFixed(2)} R（按策略入场价计算，非账户实际盈亏）</div>`
        : `<div class="muted small">账户数据暂不可用${tr.position_error ? "：" + esc(tr.position_error) : ""}</div>`;
      h = `<div class="card"><div class="card-h"><span class="card-t">POSITION · ${accountLive ? envName + " 持仓" : "模拟持仓"}</span>
        <span class="badge ${(x ? x.side === "buy" : buy) ? "b-buy" : "b-sell"}">${(x ? x.side === "buy" : buy) ? "多单" : "空单"}${s.tentative_fill ? " · 待收盘确认" : ""}</span></div>
        ${account}
        <div class="bar-track" style="background:linear-gradient(90deg, rgba(255,92,122,.45), rgba(255,255,255,.06) 50%, rgba(46,230,182,.45))">
          <span class="bar-mark" style="left:${pos(s.price)}%"></span>
          <span class="bar-lbl" style="left:${pos(p.sl)}%;color:${C.sl}">SL</span>
          <span class="bar-lbl" style="left:${pos(p.entry)}%;color:${C.entry}">入场</span>
          <span class="bar-lbl" style="left:${pos(p.tp1)}%;color:${C.tp}">TP1</span>
          <span class="bar-lbl" style="left:${pos(p.tp2)}%;color:${C.tp}">TP2</span></div>
        <div class="kv"><div><span>策略入场</span><b class="c-entry">${fx(p.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(p.sl)}</b></div><div><span>TP1</span><b class="c-tp">${fx(p.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(p.tp2)}</b></div><div><span>每 R 风险</span><b>${fx(p.risk)}</b></div>
        <div><span>半仓</span><b>${p.half_closed ? "TP1 已平一半" : "未平"}</b></div>
        ${(o && o.side !== p.side && o.entry) ? `<div><span>反向平仓</span><b class="c-sl">${fx(o.entry)} (${o.kind === "stop" ? "突破" : "限价"})</b></div>` : ""}</div>
        <div class="set-hint">止盈止损及反向平仓触价即实时结算（不等收盘）；TP1 平一半。</div></div>`;
    } else if (o) {
      const dist = s.price != null ? (o.entry - s.price) : null;
      const accountLive = ["demo", "live"].includes(tr.mode) && tr.enabled;
      h = `<div class="card"><div class="card-h"><span class="card-t">ORDER · ${accountLive ? (tr.mode === "live" ? "实盘" : "Demo") + (o.venue_state ? " "+esc(o.venue_state) : o.confirming ? " 待确认" : o.execution_note ? " 等待盘口" : " 待触发") : "挂单中"}</span>
        <span class="badge ${o.side === "buy" ? "b-buy" : "b-sell"}">${o.kind === "stop" ? "突破单" : "限价单"} · ${o.side === "buy" ? "多" : "空"}</span></div>
        <div class="kv"><div><span>挂单价</span><b class="c-entry">${fx(o.entry)}</b></div>
        <div><span>距现价</span><b>${dist == null ? "—" : (dist >= 0 ? "+" : "") + dist.toFixed(2)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(o.sl)}</b></div><div><span>TP1 / TP2</span><b class="c-tp small">${fx(o.tp1)} / ${fx(o.tp2)}</b></div></div>
        <div class="set-hint">${o.execution_note ? esc(o.execution_note) : "每根收盘 AI 可以撤单或改价。"}</div></div>`;
    } else h = `<div class="card"><div class="empty">空仓 · 没有挂单</div></div>`;
    $("posCards").innerHTML = h;
    const env = tr.mode === "live" ? "实盘" : tr.mode === "demo" ? "Demo" : "信号/纸面模式";
    const ts = `<div class="card"><div class="card-h"><span class="card-t">EXECUTION · 执行状态</span>
      <span class="badge">${esc(env)}</span></div>
      <div class="kv"><div><span>交易开关</span><b>${tr.enabled ? "已启用" : "未启用"}</b></div>
      <div><span>API 状态</span><b>${tr.configured ? "已配置" : "待配置"}</b></div></div>
      ${tr.reason || tr.last_error ? `<div class="reason">${esc(tr.last_error || tr.reason)}</div>` : ""}
      <div class="set-hint">当前市场：${esc(s.symbol)} · ${esc(s.interval)}。紧急停止会立即暂停 AI 并撤出可撤订单。</div>
      <div style="margin-top:10px"><button type="button" id="btnEmergency2" class="btn danger wide">紧急停止交易</button></div></div>`;
    $("tradingStatus").innerHTML = ts;
    $("btnEmergency2").onclick = emergencyStop;
  }
  function tlItem(st, tfSec) {
    const time = st.settled_at ? hm(st.settled_at) : (st.t ? hm(st.kind === "decision" ? st.t + tfSec : st.t) : "--:--");
    let line, detail = "";
    if (st.kind === "event") {
      line = `<span class="badge">${EVT[st.event] || st.event}</span>` +
        (st.event === "skip" ? `跳过 ${st.n} 根` : `${cycleChip(st.cycle)} 阻力 ${fx(st.upper)} · 支撑 ${fx(st.lower)}`);
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    } else {
      line = actBadge(st);
      if (st.action === "filled") line += ` @ ${fx(st.filled_at)}`;
      else if (st.action === "confirming" || st.action === "unconfirmed") line += ' · 触发价 ' + fx(st.entry);
      else if (st.action === "tp1_partial") line += ` @ ${fx(st.exit)}${st.realized_R ? ` <b class="${st.realized_R<0?"c-sl":"c-tp"} small">${st.realized_R>0?"+":""}${Number(st.realized_R).toFixed(3)}R</b>` : ""}`;
      else if (st.action === "auto_exit") line += `${esc(st.outcome || "")} @ ${fx(st.exit)}`;
      else if (st.reverse_exit && st.entry) line += `<span class="mono small">@ ${fx(st.entry)} · 仅平仓</span>`;
      else if (st.entry) line += `<span class="mono small">${fx(st.entry)} / SL ${fx(st.sl)}</span>`;
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    }
    return `<div class="tl-item"><div class="tl-time">${time}</div><div><div class="tl-line">${line}</div><div class="tl-detail">${detail}</div></div></div>`;
  }
  function renderTimeline(s) {
    const d = s.last_decision;
    const sig = JSON.stringify([s.timeline?.length, s.history?.length, s.episode?.id, d?.t, d?.action, d?.settled_at, d?.exit, d?.applied]);
    if (sig === tlSig) return;
    tlSig = sig;
    let h = `<div class="tl-ep"><span>当前 · ${esc(s.episode?.id || "—")}</span></div>`;
    h += (s.timeline || []).length ? [...s.timeline].reverse().map(x => tlItem(x, s.tf_sec)).join("") : `<div class="card"><div class="empty">还没有动作</div></div>`;
    for (const ep of [...(s.history || [])].reverse()) {
      const R = ep.R == null ? "—" : (ep.R >= 0 ? "+" : "") + ep.R.toFixed(2) + "R";
      h += `<div class="tl-ep"><span>${esc(ep.episode_id)} · ${esc(ep.outcome || "")}</span><span class="${ep.R > 0 ? "c-up" : ep.R < 0 ? "c-down" : ""}">${R}</span></div>`;
      h += [...ep.steps].reverse().filter(x => !(x.kind === "decision" && x.action === "hold")).map(x => tlItem(x, s.tf_sec)).join("");
    }
    $("tlBox").innerHTML = h;
    $("tlBox").querySelectorAll(".tl-item").forEach(el => el.addEventListener("click", () => el.classList.toggle("open")));
  }

  /* ---------------- 多品种 ---------------- */
  let marketSig = "";
  function renderMarkets(data) {
    marketData = data;
    const sig = JSON.stringify(data);
    if (sig === marketSig) return;
    marketSig = sig;
    const list = $("marketList");
    list.replaceChildren(...data.markets.map(m => {
      const card = document.createElement("div");
      card.className = "watch-card" + (m.id === activeId ? " active" : "");
      const phase = m.error ? "行情异常" : m.booting ? "连接中" : m.paused ? "已暂停" : m.busy ? (m.task || "分析中") : PHASE_NAME[m.phase] || "等待中";
      const price = m.price == null ? "—" : Number(m.price).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 8 });
      const posTxt = m.position ? "持仓" : m.pending ? "挂单" : "空仓";
      const badge = m.trading?.last_error ? "交易异常" : m.ai_error ? "AI异常" :
        /等待币安正式合约|尚未稳定/.test(m.error || "") ? "等收盘确认" : (m.error || phase);
      const b = document.createElement("button"); b.type = "button"; b.className = "watch-pick";
      b.innerHTML = `<span><b>${esc(m.symbol)}</b><em>${esc(m.interval)}</em></span>
        <span><strong>${esc(price)}</strong></span>
        <span><i class="${m.error || m.ai_error || m.trading?.last_error ? "bad" : ""}">${esc(badge)}</i> · ${esc(posTxt)}</span>`;
      b.onclick = async () => {
        if (m.id === activeId || mutating) return;
        const r = await api(`/api/markets/${encodeURIComponent(m.id)}/select`, { method: "POST" });
        if (r.ok) { activeId = r.active || m.id; resetView(); }
        else toast(r.error || "切换失败");
      };
      card.append(b);
      if (data.markets.length > 1 && !m.position && !m.trading?.quantity) {
        const rm = document.createElement("button"); rm.type = "button"; rm.className = "watch-remove";
        rm.textContent = "×"; rm.style.cssText = "position:absolute;top:2px;right:4px;color:var(--muted);font-size:15px";
        card.style.position = "relative";
        rm.onclick = async e => {
          e.stopPropagation();
          if (!await confirmBox("移除监控", `确定移除 ${m.symbol} · ${m.interval}？`)) return;
          const r = await api(`/api/markets/${encodeURIComponent(m.id)}`, { method: "DELETE" });
          if (r.ok) { activeId = r.active || activeId; resetView(); } else toast(r.error || "移除失败");
        };
        card.append(rm);
      }
      return card;
    }));
    $("marketAdd").disabled = data.markets.length >= data.max_markets;
  }
  async function loadMarkets() {
    if (!activeId || mutating || document.hidden) return;
    try {
      const d = await api("/api/markets", { timeout: 6000 });
      if (d.active && d.active !== activeId) { activeId = d.active; resetView(); return; }
      renderMarkets(d);
    } catch {}
  }
  function openMarketDialog() {
    if (!activeId || !marketData) return toast("多市场模式未就绪");
    if (!CFG) return toast("配置读取中，请稍后");
    $("marketSourceSelect").replaceChildren(...CFG.sources.map(([k, n]) => new Option(n, k)));
    $("marketSourceSelect").value = CFG.source;
    $("marketIntervals").replaceChildren(...CFG.intervals.map(iv => {
      const l = document.createElement("label"), i = document.createElement("input");
      i.type = "checkbox"; i.value = iv; i.checked = iv === CFG.interval;
      l.append(i, iv); return l;
    }));
    $("marketSymbols").value = ""; $("marketError").textContent = "";
    updateEstimate(); $("marketDialog").showModal();
  }
  function batchValues() {
    const source = $("marketSourceSelect").value;
    let text = $("marketSymbols").value;
    if (source !== "mt5") text = text.toUpperCase();
    return { source, symbols: [...new Set(text.split(/[\s,，]+/).filter(Boolean))],
             intervals: [...$("marketIntervals").querySelectorAll("input:checked")].map(x => x.value) };
  }
  function updateEstimate() {
    if (!marketData) return;
    const { symbols, intervals } = batchValues();
    const slots = marketData.max_markets - marketData.markets.length;
    $("marketEstimate").textContent = `${symbols.length} 品种 × ${intervals.length} 周期 · 剩余 ${slots} 个名额`;
  }
  async function submitMarkets(e) {
    e.preventDefault();
    const { source, symbols, intervals } = batchValues();
    if (!symbols.length || !intervals.length) { $("marketError").textContent = "请填写品种并至少选一个周期"; return; }
    mutating = true;
    try {
      const r = await api("/api/markets", { method: "POST", body: { source, symbols: symbols.join(", "), intervals } });
      if (!r.ok) throw new Error(r.error || "添加失败");
      $("marketDialog").close();
      toast(`已新增 ${r.added} 路，跳过重复 ${r.skipped} 路`);
      if (r.active !== activeId) { activeId = r.active; resetView(); }
      await loadMarkets();
    } catch (err) { $("marketError").textContent = err.message; }
    finally { mutating = false; }
  }

  /* ---------------- AI 流 ---------------- */
  const partialStr = (raw, key) => {
    const m = raw.match(new RegExp(`"${key}"\\s*:\\s*"`)); if (!m) return null;
    let i = m.index + m[0].length, out = "";
    while (i < raw.length) {
      const ch = raw[i];
      if (ch === "\\") { const nx = raw[i + 1]; if (nx === undefined) break; out += nx === "n" ? "\n" : nx === "t" ? "  " : nx; i += 2; continue; }
      if (ch === '"') break;
      out += ch; i++;
    }
    return out;
  };
  const partialNum = (raw, key) => { const m = raw.match(new RegExp(`"${key}"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)\\s*[,}]`)); return m ? Number(m[1]) : null; };
  function chipsHtml(raw, phase) {
    const out = [];
    if (phase === "plan" && /"action"\s*:\s*"(place_stop|place_limit)"/.test(raw))
      out.push('<span class="badge b-exit">设想 · 未下单</span>');
    const act = partialStr(raw, "action"), cyc = partialStr(raw, "cycle");
    if (act && /"action"\s*:\s*"[^"]*"/.test(raw)) {
      const side = partialStr(raw, "side") || "";
      out.push(`<span class="badge ${act === "place_stop" || act === "place_limit" ? (side === "buy" ? "b-buy" : "b-sell") : ""}">${ACT[act] || act}${side ? (side === "buy" ? " · 多" : " · 空") : ""}</span>`);
    }
    if (cyc && /"cycle"\s*:\s*"[^"]*"/.test(raw)) out.push(cycleChip(cyc));
    const skipV = partialNum(raw, "skip"), skipping = skipV !== null && skipV > 0;
    const nums = skipping ? [["skip", "跳过", ""]]
      : [["upper", "阻力", "c-res"], ["lower", "支撑", "c-sup"], ["entry", "入场", "c-entry"],
         ["sl", "止损", "c-sl"], ["tp1", "TP1", "c-tp"], ["tp2", "TP2", "c-tp"]];
    for (const [k, label, cls] of nums) {
      const v = partialNum(raw, k);
      if (v === null || (v === 0 && k !== "skip") || (k === "skip" && !v)) continue;
      out.push(`<span class="chip"><span>${label}</span><b class="${cls}">${k === "skip" ? v + " 根" : v.toFixed(2)}</b></span>`);
    }
    return out.join("");
  }
  function makeSeg(d, instant) {
    $("streamEmpty")?.remove();
    const el = document.createElement("div"); el.className = "seg-item";
    const cost = d.cost != null ? ` · ${Number(d.cost).toFixed(3)}s` : "";
    el.innerHTML = `<div class="seg-head"><span>${esc((d.settled_at || d.t) ? mdhm(d.settled_at || d.t) : "")}${cost}</span><span class="seg-chips"></span></div>
      <div class="seg-body"></div>`;
    const g = { el, rRaw: "", cRaw: "", done: !!d.done, phase: d.phase || "" };
    feedSeg(g, d.reasoning || "", d.content || "", instant);
    $("streamPane").append(el);
    segs.set(d.id, g);
    if (segs.size > 30) { const old = segs.keys().next().value; segs.get(old)?.el.remove(); segs.delete(old); }
    return g;
  }
  function feedSeg(g, r, c, instant) {
    g.rRaw += r; g.cRaw += c;
    const chips = chipsHtml(g.rRaw + g.cRaw, g.phase);
    g.el.querySelector(".seg-chips").innerHTML = chips;
    const body = g.el.querySelector(".seg-body");
    const txt = (g.rRaw ? "【思考】\n" + g.rRaw.slice(0, 900) : "") + (g.cRaw ? (g.rRaw ? "\n\n" : "") + g.cRaw.slice(0, 2500) : "");
    body.textContent = txt;
    const pane = $("streamPane");
    if (instant || pane.scrollHeight - pane.scrollTop - pane.clientHeight < 60) pane.scrollTop = pane.scrollHeight;
  }
  function connectStream() {
    stream?.close();
    if (!BASE) return;
    const es = stream = new EventSource(BASE + "/api/stream");
    const on = (type, fn) => es.addEventListener(type, e => { if (stream === es) fn(e); });
    on("snapshot", e => {
      const d = JSON.parse(e.data);
      $("streamPane").querySelectorAll(".seg-item").forEach(x => x.remove()); segs.clear();
      for (const x of (d.log || [])) if (!segs.has(x.id)) makeSeg(x, true);
      const cur = d.cur;
      if (cur && cur.id && !segs.has(cur.id) && (cur.reasoning || cur.content || !cur.done)) liveSeg = makeSeg(cur, true);
      $("streamStatus").textContent = cur && !cur.done ? "分析中" : "实时连接";
      if (!segs.size) $("streamPane").innerHTML = '<div id="streamEmpty" class="empty">等待 AI 分析…</div>';
    });
    on("start", e => {
      const d = JSON.parse(e.data);
      if (d.done && !d.reasoning && !d.content) return;
      liveSeg = segs.get(d.id) || makeSeg(d, false);
      $("streamStatus").textContent = "分析中";
    });
    on("delta", e => {
      const d = JSON.parse(e.data); const g = segs.get(d.id);
      if (g) { feedSeg(g, d.reasoning || "", d.content || ""); $("streamStatus").textContent = "分析中"; }
    });
    on("end", e => {
      const d = JSON.parse(e.data); const g = segs.get(d.id);
      if (g) g.done = true;
      $("streamStatus").textContent = "实时连接";
    });
    es.onerror = () => {
      if (stream !== es) return;
      $("streamStatus").textContent = "重连中…";
      streamErr++;
      es.close();
      if (stream === es) stream = null;
      if (streamErr <= 3) setTimeout(() => { if (document.visibilityState === "visible") connectStream(); }, 1200 * streamErr);
    };
  }

  /* ---------------- 设置 ---------------- */
  async function loadSettings() {
    try {
      CFG = await api("/api/config");
      tradingCfg = await api("/api/trading/config");
      renderSettings();
    } catch (e) { $("settingsBox").innerHTML = `<div class="card"><div class="empty">${esc(e.message)}</div></div>`; }
  }
  const switchHtml = (id, checked, disabled = false) =>
    `<label class="switch"><input type="checkbox" id="${id}" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}><span class="slider"></span></label>`;
  function renderSettings() {
    if (!CFG || !tradingCfg) return;
    const isBin = isBinanceSource(CFG.source);
    const sa = CFG.sources.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join("");
    const iv = CFG.intervals.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join("");
    const opts = CFG.presets.map(x => `<option value="${esc(x)}"></option>`).join("");
    const tc = tradingCfg;
    $("settingsBox").innerHTML = `
      <div class="card"><div class="card-h"><span class="card-t">SERVER · 服务器</span><span class="muted small">${esc(BASE.replace(/^https?:\/\//, ""))}</span></div>
        <div class="set-row"><label>切换 NAS / 云服务器</label><button type="button" id="btnServer" class="btn">切换</button></div>
        <div class="set-hint">切换后需重新连接；API Key 等凭据始终保存在所选服务器上，不存手机。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">TRADING · 交易环境</span>
        <span class="muted small">${tc.mode === "live" ? "实盘" : tc.mode === "demo" ? "模拟盘" : esc(String(tc.mode).toUpperCase())}</span></div>
        <div class="set-row"><label>交易 API Key / Demo Key</label><button type="button" id="btnApi2" class="btn primary">配置</button></div>
        <div class="set-hint">Demo：${tc.demo?.configured ? "已配置 " + esc(tc.demo.key_mask) : "未配置"} · 实盘：${tc.live?.configured ? "已配置 " + esc(tc.live.key_mask) : "未配置"}。切换实盘需勾选风险确认，有持仓/待触发单时禁止切换。</div></div>

      ${CFG.source === "binance" ? '<div class="card" id="feeSettings"></div>' : ""}
      <div class="card"><div class="card-h"><span class="card-t">ASSIST · AI 辅助数据</span><span class="muted small">仅币安</span></div>
        <div class="set-row"><label>订单流 / 期权辅助</label>${switchHtml("setOF", !!CFG.orderflow, !isBin)}</div>
        <div class="set-hint">含持仓量、主动买卖比、多空比、期权墙/IV；现货模式仅作辅助参考。</div>
        <div class="set-row"><label>挂单热力 / 成交量分布辅助</label>${switchHtml("setHeatAI", !!CFG.heat_ai, !isBin)}</div>
        <div class="set-hint">把挂单墙、买卖量比、POC 与价值区转为数字发给 AI。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">MARKET · 品种与周期</span></div>
        <div class="set-row"><label for="setSource">数据源</label><select id="setSource" class="sel">${sa}</select></div>
        <div class="set-row"><label for="setSym">品种</label><input id="setSym" class="txt" list="symOpts" value="${esc(CFG.symbol)}" maxlength="64" autocomplete="off" spellcheck="false"><datalist id="symOpts">${opts}</datalist></div>
        <div class="set-row"><button type="button" id="applySymbol" class="btn primary wide">应用并决策</button></div>
        <div class="set-row"><label for="setTf">当前周期</label><select id="setTf" class="sel">${iv}</select></div>
        <div class="set-hint">大周期：${esc(CFG.high_interval)}（自动）。切换市场会结束当前模拟局。</div></div>

      <div class="card" id="strategySwitches"><div class="card-h"><span class="card-t">策略控制</span>
        <span class="muted small">全部监控品种 · 自动保存</span></div>
        <div class="set-row"><label for="setReverse">反向平仓 · 仅 Demo</label>${switchHtml("setReverse",CFG.reverse_close)}</div>
        <div class="set-hint">开启后，AI 发出反向信号会先平仓，通过风控才挂新单。关闭后只提示机会。已提交的委托继续对账。</div>
        <div class="set-row"><label for="setWake">铁丝网提前唤醒</label>${switchHtml("setWake",CFG.early_wake)}</div>
        <div class="set-hint">跳过期间，收盘确认有效突破就提前交给 AI 判断。关闭后等待原定根数。</div>
        <div class="set-row"><label for="setShadow">作者原版影子策略</label>${switchHtml("setShadow",CFG.author_shadow)}</div>
        <div class="set-hint">在 Demo 中独立调用当前模型，会消耗额外 Token。只模拟成交，结果显示在「决策」。中断超一根收盘线会分段统计。</div>
      </div>

      ${BASE === location.origin ? `
      <details class="card mobile-library" id="mobileLibrary">
        <summary>CARDS · 经验卡库</summary>
        <div role="status" id="mobileLibrarySummary">正在读取经验卡…</div>
      </details>
      <a class="entry-study" href="/static/entry/index.html?from=mobile">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 3v18h18M7 15l4-5 4 3 6-8m-5 0h5v5"/></svg>
        <span><strong>入场经验</strong><small>影子复盘 · 正在跟踪 · 入场经验卡</small></span>
        <svg width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path d="m7 4 6 6-6 6"/></svg>
      </a>` : ""}

      <div class="card"><div class="card-h"><span class="card-t">MODEL · 模型</span><span class="muted small">${CFG.model?.is_custom ? "自定义" : "默认网关"}</span></div>
        <div class="set-row"><label for="setBase">API URL</label></div><input id="setBase" class="txt" value="${esc(CFG.model?.base || "")}" placeholder="https://.../v1">
        <div class="set-row"><label for="setModel">模型名</label></div><input id="setModel" class="txt" value="${esc(CFG.model?.model || "")}" placeholder="接口支持的型号">
        <div class="set-row"><label for="setKey">API Key</label></div><input id="setKey" class="txt" type="password" placeholder="${CFG.model?.has_key ? esc(CFG.model.key_mask) + "（留空=不改）" : "填入你的 Key"}">
        <div class="set-row"><span id="modelMsg" class="muted small"></span><button type="button" id="saveModel" class="btn primary">保存模型</button></div></div>

      <div class="card"><div class="card-h"><span class="card-t">RULES · 规则参数</span></div>
        ${stepperRow("min_tp1_atr", "TP1 最小盈利", CFG.min_tp1_atr, 0.5, "ATR")}
        ${stepperRow("atr_mult", "区间宽度", CFG.atr_mult, 0.25, "ATR")}
        ${stepperRow("cards_per_side", "每侧发经验卡", CFG.cards_per_side, 5, "张")}</div>

      <div class="card"><div class="card-h"><span class="card-t">DISPLAY · 显示</span></div>
        <div class="set-row"><label for="shareCloudStats">向作者贡献已结束策略局摘要</label><input type="checkbox" id="shareCloudStats" ${CFG.share_telemetry?"checked":""}></div>
        <div class="set-hint">开启后发送匿名标识、品种、周期、局号、市场形态、结局和 R 收益。默认关闭。</div>
        <div class="set-row"><label>涨跌配色：红涨绿跌</label>${switchHtml("setColorMode", !document.body.classList.contains("desktop-colors"))}</div>
        <div class="set-hint">关闭后与桌面浏览器涨跌配色一致，仅影响本机显示。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">FEISHU · 通知</span><span class="muted small">${CFG.feishu_configured ? "已配置" : "未配置"}</span></div>
        <input id="setFeishu" class="txt" type="password" placeholder="飞书机器人 Webhook URL">
        <div class="set-row"><button type="button" id="clearFeishu" class="btn" ${CFG.feishu_configured ? "" : "disabled"}>关闭通知</button>
          <button type="button" id="testFeishu" class="btn" ${CFG.feishu_configured ? "" : "disabled"}>发送测试</button>
          <button type="button" id="saveFeishu" class="btn primary">保存</button></div>
        <div id="feishuMsg" class="msg"></div></div>

      <details class="card blk"><summary>查看最近一次发给 AI 的内容</summary>
        <button type="button" id="traceBtn2" class="btn">加载</button>
        <div id="traceBody" class="trace-body">点「加载」查看</div></details>`;
    $("setSource").value = CFG.source; $("setTf").value = CFG.interval;
    $("setBase").value = CFG.model?.base || ""; $("setModel").value = CFG.model?.model || "";
    const library = $("mobileLibrary");
    if (library) library.ontoggle = async () => {
      if (!library.open || library.dataset.loading) return;
      const summary = $("mobileLibrarySummary");
      library.dataset.loading = "1";
      summary.textContent = "正在读取经验卡…";
      try {
        const data = await api("/api/experience-cards");
        if (!summary.isConnected) return;
        summary.innerHTML = `<table><thead><tr><th>市场周期</th><th>总数</th><th>正向</th><th>负向</th><th>其他</th></tr></thead>
          <tbody>${data.cycles.map(row => `<tr><th>${esc(row.cycle)}</th><td>${esc(row.total)}</td><td>${esc(row.wins)}</td><td>${esc(row.losses)}</td><td>${esc(row.other)}</td></tr>`).join("")}</tbody></table>`;
      } catch {
        summary.textContent = "卡库暂时无法读取，收起后重新展开可重试。";
      } finally {
        delete library.dataset.loading;
      }
    };
    bindSettings();
    if (CFG.source === "binance") window.FeeSettings?.mount($("feeSettings"), CFG.symbol, BASE, () => S);
  }
  function stepperRow(field, label, val, step, unit) {
    return `<div class="set-row"><label>${label}</label><div class="stepper">
      <button type="button" data-f="${field}" data-d="-${step}">−</button><b id="v_${field}">${val}</b><span>${unit}</span>
      <button type="button" data-f="${field}" data-d="${step}">+</button></div></div>`;
  }
  async function postCfg(body) {
    const r = await api("/api/config", { method: "POST", body });
    if (r.ok === false) throw new Error(r.error || "设置失败");
    if (r.config) CFG = r.config;
    return r;
  }
  function bindSettings() {
    $("btnServer").onclick = () => showGate();
    $("btnApi2").onclick = openTradingDialog;
    const applyMarket = async body => {
      if (mutating) return;
      mutating = true;
      try {
        const before = activeId;
        const r = await api("/api/config", { method: "POST", body });
        if (r.error && r.ok !== true) throw new Error(r.error);
        if (r.active && r.active !== before) activeId = r.active;
        if (r.market_id || r.config?.market_id) activeId = r.market_id || r.config.market_id;
        await loadSettings();
        if (r.active && r.active !== before) resetView();
        else { decSig = posSig = tlSig = ""; await loadState(); }
        toast("已应用，等待下一根决策");
      } catch (e) { toast(e.message); }
      finally { mutating = false; }
    };
    $("setSource").onchange = e => applyMarket({ source: e.target.value });
    $("applySymbol").onclick = () => {
      const sym = $("setSym").value.trim(); if (!sym) return toast("请输入品种");
      applyMarket({ symbol: sym });
    };
    $("setTf").onchange = e => applyMarket({ interval: e.target.value });
    $("setOF").onchange = e => applyMarket({ orderflow: e.target.checked });
    for(const [id,key] of [["setReverse","reverse_close"],["setWake","early_wake"],["setShadow","author_shadow"]]){
      $(id).onchange=async e=>{
        const box=e.target, checked=box.checked;
        box.disabled=true;
        try{
          const result=await postCfg({[key]:checked});
          box.checked=result?.config?.[key]??!checked;
          if(result?.ok){ CFG=result.config; loadComparison(); }
        }catch{box.checked=!checked;toast("开关保存失败");}
        finally{box.disabled=false;}
      };
    }
    $("shareCloudStats").onchange = async e => {
      const box=e.target, wanted=box.checked; box.disabled=true;
      try { const result=await postCfg({share_telemetry:wanted}); if(!result?.ok)box.checked=!wanted; }
      catch {box.checked=!wanted;toast("数据贡献设置保存失败");} finally {box.disabled=false;}
    };
    $("setHeatAI").onchange = e => applyMarket({ heat_ai: e.target.checked });
    $("setColorMode").onchange = e => {
      document.body.classList.toggle("desktop-colors", !e.target.checked);
      localStorage.setItem(KEY_COLORS, e.target.checked ? "0" : "1");
      C = colors(); setupCharts().then(() => loadBars());
    };
    $("settingsBox").querySelectorAll(".stepper button").forEach(b => b.onclick = async () => {
      const f = b.dataset.f, d = Number(b.dataset.d);
      const cur = Number($("v_" + f).textContent), next = Math.max(0, Math.round((cur + d) * 100) / 100);
      $("v_" + f).textContent = next;
      try { await postCfg({ [f]: next }); } catch (e) { $("v_" + f).textContent = cur; toast(e.message); }
    });
    $("saveModel").onclick = async () => {
      const msg = $("modelMsg"); msg.textContent = "保存中…";
      try {
        await postCfg({ model: { base: $("setBase").value.trim(), model: $("setModel").value.trim(), key: $("setKey").value } });
        $("setKey").value = ""; msg.textContent = "已保存"; await loadSettings();
      } catch (e) { msg.textContent = e.message; }
    };
    $("saveFeishu").onclick = async () => {
      const url = $("setFeishu").value.trim(); if (!url) return toast("请输入 Webhook URL");
      try { await postCfg({ feishu_webhook_url: url }); $("setFeishu").value = ""; toast("已保存"); await loadSettings(); }
      catch (e) { toast(e.message); }
    };
    $("clearFeishu").onclick = async () => {
      if (!await confirmBox("关闭通知", "确定关闭飞书通知？", false)) return;
      try { await postCfg({ feishu_webhook_url: "" }); toast("已关闭"); await loadSettings(); } catch (e) { toast(e.message); }
    };
    $("testFeishu").onclick = async () => {
      try { const r = await api("/api/feishu/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: {} });
        $("feishuMsg").textContent = r.ok ? "测试消息已发送" : (r.error || "发送失败"); }
      catch (e) { $("feishuMsg").textContent = e.message; }
    };
    $("traceBtn2").onclick = async () => {
      $("traceBody").textContent = "加载中…";
      try { const r = await api("/api/trace"); $("traceBody").textContent = JSON.stringify(r, null, 2).slice(0, 12000); }
      catch (e) { $("traceBody").textContent = e.message; }
    };
  }

  /* ---------------- 交易配置弹窗 ---------------- */
  async function openTradingDialog() {
    try { tradingCfg = await api("/api/trading/config"); } catch {}
    const tc = tradingCfg || { mode: "demo", demo: {}, live: {} };
    $("tradingModeSelect").value = ["demo", "live"].includes(tc.mode) ? tc.mode : "demo";
    $("demoApiKey").placeholder = tc.demo?.configured ? tc.demo.key_mask + "（留空=不改）" : "填入模拟盘 API Key";
    $("demoApiSecret").placeholder = tc.demo?.configured ? "已保存（留空=不改）" : "填入模拟盘 API Secret";
    $("liveApiKey").placeholder = tc.live?.configured ? tc.live.key_mask + "（留空=不改）" : "填入实盘 API Key";
    $("liveApiSecret").placeholder = tc.live?.configured ? "已保存（留空=不改）" : "填入实盘 API Secret";
    $("confirmLiveTrading").checked = false;
    $("tradingMsg").textContent = "";
    ["demoApiKey", "demoApiSecret", "liveApiKey", "liveApiSecret"].forEach(id => $(id).value = "");
    $("tradingDialog").showModal();
  }
  const tradingPayload = () => ({
    mode: $("tradingModeSelect").value, confirm_live: $("confirmLiveTrading").checked,
    demo: { api_key: $("demoApiKey").value.trim(), api_secret: $("demoApiSecret").value.trim() },
    live: { api_key: $("liveApiKey").value.trim(), api_secret: $("liveApiSecret").value.trim() },
  });
  async function emergencyStop() {
    if (!await confirmBox("紧急停止", "将暂停当前市场的 AI 执行并撤出可撤订单，确定继续？")) return;
    try {
      const r = await api("/api/trading/emergency-stop", { method: "POST" });
      toast(r.ok ? "已紧急停止" : (r.error || "停止失败"));
      loadState();
    } catch (e) { toast(e.message); }
  }

  /* ---------------- 轮询与生命周期 ---------------- */
  async function loadComparison() {
    if (document.hidden || !S || mutating) return;
    const node=$("authorComparison"), before=activeId;
    if (S.trading?.mode!=="demo") {node.hidden=true;return;}
    const x=await api("/api/strategy-comparison").catch(()=>null);
    if (!x || before!==activeId || (x.market_id && x.market_id!==activeId) || S?.symbol!==x.symbol || S?.interval!==x.interval) return;
    window.renderComparison(node,x,esc,fx,mdhm,BASE);
  }
  async function loadAccountStops() {
    if (!S || mutating || document.hidden) return;
    if (S.trading?.mode !== "demo") {
      if (accountStopFills.length) { accountStopFills = []; accountStopSig = ""; setEvents(S); }
      return;
    }
    const symbol = S.symbol, mid = activeId;
    try {
      const data = await api("/api/trading/demo-fills", { timeout: 6000 });
      if (!S || activeId !== mid || S.symbol !== symbol || data.symbol !== symbol || S.trading?.mode !== "demo") return;
      const stops = (data.fills || []).filter(t => t.kind === "保护止损");
      const sig = JSON.stringify(stops.map(t => [t.order_id, t.ts]));
      if (sig !== accountStopSig) {
        accountStopFills = stops; accountStopSig = sig; setEvents(S);
      }
    } catch {}
  }
  let stateGeneration = null, stateFailures = 0;
  async function loadState() {
    if (mutating || document.hidden || !BASE || stateGeneration === barGeneration) return;
    const generation = stateGeneration = barGeneration;
    try {
      const s = await api("/api/state", { timeout: 6000 });
      if (generation!==barGeneration) return;
      if (!s || !s.symbol || (!s.booting && !s.ai)) throw new Error("行情状态响应不完整");
      if (stateFailures) topSig = "";
      stateFailures = 0;
      const first=!S;
      const id = s.multi_market ? s.market_id : null;
      const changed = id !== activeId || (S && [S.source, S.symbol, S.interval].join() !== [s.source, s.symbol, s.interval].join());
      const refresh=!S||S.symbol!==s.symbol||S.interval!==s.interval||S.trading?.mode!==s.trading?.mode;
      S = s;
      if(refresh){$("authorComparison").hidden=true;loadComparison();}
      if (changed) { activeId = id; resetView(); }
      else if(first) loadBars();
      $("marketStrip").hidden = !id;
      if (s.booting) {
        $("price").textContent = "—";
        if (/等待币安正式合约|尚未稳定/.test(s.error || "")) setAi("收盘复核中", "等待正式合约数据", "busy");
        else if (s.connectivity_failed) setAi("行情重连中", "自动重试", "err");
        else setAi("初始化中", "正在连接行情…", "paused");
        return;
      }
      renderTop(s); renderDecision(s); renderPosition(s); renderTimeline(s);
      loadAccountStops();
      if (s.error && !s.connectivity_failed && !/等待币安正式合约|尚未稳定/.test(s.error)) toast(s.error);
    } catch (e) {
      if (generation === barGeneration && ++stateFailures >= 3) setAi("看板重连中", "数据暂未更新", "err");
    } finally {
      if (stateGeneration === generation) stateGeneration = null;
    }
  }
  function resetView() {
    ++barGeneration; pendingBars=null;
    lastPrice=null; setPriceLines({}); mkSig=""; mainC?.setMarkers([]); barTimes.clear();
    panes?.reset();
    for (const name of ["h1","volume"]) foldPanel(name,false);
    accountStopFills = []; accountStopSig = "";
    decSig = posSig = tlSig = topSig = marketSig = "";
    segs.clear(); streamErr = 0;
    connectStream();
    loadMarkets();
    if (S && (S.market_id || null)===activeId) loadBars();
    else { S=null; loadState(); }
  }
  function startPolling() {
    stopPolling();
    timers.push(setInterval(loadState, 1500));
    timers.push(setInterval(loadBars, 3000));
    timers.push(setInterval(loadMarkets, 2500));
    timers.push(setInterval(loadAccountStops, 3000));
    timers.push(setInterval(loadComparison,10000));
    loadSettings();
    loadState();
    connectStream();
  }
  function stopPolling() { timers.forEach(clearInterval); timers = []; stream?.close(); stream = null; }
  function switchTab(tab) {
    document.querySelectorAll("#nav button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
    document.querySelectorAll(".page").forEach(p => p.classList.toggle("active", p.id === "page-" + tab));
    $("main").scrollTop = 0;
    if (tab === "settings") loadSettings();
    if (tab === "chart") panes?.layout();
  }

  /* ---------------- 事件绑定 ---------------- */
  $("nav").addEventListener("click", e => {
    const b = e.target.closest("button[data-tab]"); if (b) switchTab(b.dataset.tab);
  });
  for (const name of ["h1","volume"]) $(name+"Btn").onclick=()=>
    foldPanel(name,!$(name+"Panel").classList.contains("folded"));
  $("fitBtn").onclick = ()=>panes?.latest();
  $("btnApi").onclick = openTradingDialog;
  $("btnEmergency").onclick = emergencyStop;
  $("btnPause").onclick = $("aiPill").onclick = async () => {
    try {
      const r = await api("/api/toggle", { method: "POST" });
      toast(r.paused ? "AI 已暂停" : "AI 已继续"); loadState();
    } catch (e) { toast(e.message); }
  };
  $("marketAdd").onclick = openMarketDialog;
  $("marketCancel").onclick = () => $("marketDialog").close();
  $("marketForm").onsubmit = submitMarkets;
  $("marketForm").oninput = updateEstimate;
  $("tradingCancel").onclick = () => $("tradingDialog").close();
  $("tradingForm").onsubmit = async e => {
    e.preventDefault();
    const msg = $("tradingMsg"), btn = $("saveTradingConfig"), payload = tradingPayload();
    if (payload.mode === "live" && !payload.confirm_live) { msg.textContent = "切换实盘前必须勾选风险确认"; return; }
    btn.disabled = true; msg.textContent = "正在保存并应用…";
    try {
      const r = await api("/api/trading/config", { method: "POST", body: payload, timeout: 15000 });
      if (!r.ok) { msg.textContent = r.error || "保存失败"; return; }
      if (r.trading_config) tradingCfg = r.trading_config;
      $("tradingDialog").close();
      toast(payload.mode === "live" ? "已切换到实盘" : "已切换到模拟盘");
      loadSettings(); loadState();
    } catch (err) { msg.textContent = err.message; }
    finally { btn.disabled = false; }
  };
  for (const [id, mode] of [["testDemoConnection", "demo"], ["testLiveConnection", "live"]]) {
    $(id).onclick = async () => {
      const msg = $("tradingMsg"); msg.textContent = `正在测试${mode === "live" ? "实盘" : "模拟盘"}连接…`;
      try {
        const payload = tradingPayload(); payload.mode = mode;
        const r = await api("/api/trading/test", { method: "POST", body: payload, timeout: 15000 });
        msg.textContent = r.ok ? `连接成功，权益 ${Number(r.connection?.equity || 0).toFixed(2)} USDT` : (r.error || "连接失败");
      } catch (e) { msg.textContent = e.message; }
    };
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") { loadState(); loadBars(); if (!stream) connectStream(); }
  });
  boot();
})();
