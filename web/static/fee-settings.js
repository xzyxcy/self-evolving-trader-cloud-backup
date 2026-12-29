/* What-if costs only. No trading credentials or order endpoints. */
(() => {
  "use strict";
  const money = n => n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 });
  const risk = n => n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 }) + "R";
  function estimate(v) {
    const unit = v.notional / 100;
    const commission = unit * (v[v.entry] + v[v.exit]);
    const slip = unit * (v.entry_slip + v.exit_slip);
    const funding = unit * v.funding * v.settlements * (v.direction === "long" ? 1 : -1);
    const oneR = unit * v.stop_pct;
    const net = commission + slip + funding;
    const total = Math.abs(net) < Number.EPSILON * 4 * (commission + slip) ? 0 : net;
    return { commission, slip, funding, oneR, total, r: total / oneR };
  }

  async function request(url, update) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 10000);
    try {
      const res = await fetch(url, {
        cache: "no-store", signal: ctrl.signal,
        ...(update ? { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(update) } : {})
      });
      const data = await res.json();
      if (!res.ok) throw Object.assign(new Error(data.error || "请刷新后重试"), { status: res.status });
      return data;
    } catch (err) {
      if (err.status) throw err;
      throw new Error(update ? "保存结果未知，请重新加载核对" : "费用读取失败，请重试");
    } finally { clearTimeout(timer); }
  }

  function mount(card, symbol, base, state) {
    if (!card) return;
    const url = base + "/api/fee-scenarios?symbol=" + encodeURIComponent(symbol);
    card.innerHTML = `<div class="card-h"><span class="card-t">交易费用</span><span class="fee-symbol"></span></div>
      <div class="fee-mini" role="status">正在读取…</div>
      <button type="button" class="fee-open" disabled>填写交易费用</button>`;
    card.querySelector(".fee-symbol").textContent = symbol;
    const info = card.querySelector(".fee-mini"), open = card.querySelector("button");
    const render = data => {
      const v = data.values, e = estimate(v);
      info.textContent = `${data.revision ? "已保存" : "示例"} · 挂单 ${v.maker}% / 吃单 ${v.taker}%\n` +
        `按 ${money(v.notional)} USDT 试算，往返${e.total < 0 ? "净收入" : "成本"} ${money(Math.abs(e.total))} USDT（${risk(Math.abs(e.r))}）`;
      open.textContent = data.revision ? "修改交易费用" : "填写交易费用";
      open.disabled = false;
      open.onclick = () => edit(data, url, state, saved => {
        if (card.isConnected) render(saved);
        else {
          const current = document.getElementById("feeSettings");
          if (current?.dataset.endpoint === url) current.feeReload();
        }
      });
    };
    async function load() {
      open.disabled = true;
      try { render(await request(url)); }
      catch (e) {
        info.textContent = e.message;
        open.textContent = "重新读取";
        open.disabled = false;
        open.onclick = load;
      }
    }
    card.feeReload = load;
    card.dataset.endpoint = url;
    load();
  }

  function edit(data, url, state, onSaved) {
    if (document.querySelector(".fee-dialog")) return;
    const dialog = document.createElement("dialog");
    dialog.className = "fee-dialog";
    dialog.setAttribute("aria-labelledby", "feeTitle");
    function numeric(name, title, unit = "%") {
      const [min, max] = data.limits[name];
      return `<label><span>${title}</span><span class="fee-field">
        <input name="${name}" type="number" inputmode="${name === "settlements" ? "numeric" : "decimal"}" required
          min="${min}" max="${max}" step="${name === "settlements" ? 1 : "any"}" autocomplete="off">
        <span>${unit}</span></span></label>`;
    }
    function select(name, title, options = [["taker", "吃单 Taker"], ["maker", "挂单 Maker"]]) {
      return `<label>${title}<select name="${name}">${options.map(([v,t]) =>
        `<option value="${v}">${t}</option>`).join("")}</select></label>`;
    }
    dialog.innerHTML = `<form novalidate>
      <div class="fee-head"><div><h2 id="feeTitle">交易费用</h2><b class="fee-symbol"></b></div>
        <button type="button" data-close aria-label="关闭交易费用" autofocus>×</button></div>
      <div class="fee-body">
        <div class="fee-note">费率填 0.05 代表 0.05%。仅用于试算，不改变下单、风控或账单。</div>
        <div class="fee-group"><h3>手续费与滑点</h3><small data-state></small></div>
        <div class="fee-grid fee-wide">
          ${numeric("maker","挂单费率 Maker")}${numeric("taker","吃单费率 Taker")}
          ${numeric("entry_slip","开仓滑点")}${numeric("exit_slip","平仓滑点")}
        </div>
        <div class="fee-group"><h3>资金费</h3><button type="button" data-sign>切换费率正负</button></div>
        <div class="fee-grid">${numeric("funding","每期资金费率")}${numeric("settlements","结算次数","次")}</div>
        <div class="fee-choice" role="group" aria-label="持仓方向">
          <label><input type="radio" name="direction" value="long"><span>做多</span></label>
          <label><input type="radio" name="direction" value="short"><span>做空</span></label>
        </div>
        <p data-funding></p>
        <div class="fee-group"><h3>试算条件</h3><button type="button" data-use hidden>带入当前持仓</button></div>
        <div class="fee-grid fee-wide">
          ${select("entry","开仓方式")}${select("exit","平仓方式")}
          ${numeric("notional","单边成交额","USDT")}${numeric("stop_pct","初始止损距离")}
        </div>
        <p>按开平仓成交额相同估算。1R 是触及初始止损时的预计亏损，未计费用。</p>
        <div class="fee-details"></div>
      </div>
      <div class="fee-bottom">
        <div class="fee-total" aria-live="polite"><span></span><strong></strong></div>
        <div class="fee-error" role="alert"></div>
        <div class="fee-actions">
          <button type="button" data-reset>恢复示例</button><button type="button" data-close>取消</button>
          <button type="submit">保存费用</button>
        </div>
      </div>
    </form>`;

    const q = selector => dialog.querySelector(selector);
    const form = q("form"), fields = form.elements, error = q(".fee-error");
    const save = q("[type=submit]"), label = q("[data-state]");
    q(".fee-symbol").textContent = data.symbol;
    let busy = false, stale = false;
    function read() {
      const values = {};
      for (const name of Object.keys(data.limits)) {
        const input = fields[name];
        if (!input.validity.valid || !Number.isFinite(input.valueAsNumber)) return null;
        values[name] = input.valueAsNumber;
      }
      for (const name of ["direction","entry","exit"]) values[name] = fields[name].value;
      return values;
    }
    function preview() {
      const v = read(), e = v && estimate(v);
      const f = fields.funding.valueAsNumber;
      q("[data-funding]").textContent = (!f ? "每期费率可填正数或负数。" :
        f > 0 ? "正费率，多头付给空头。" : "负费率，空头付给多头。") + "不跨结算点填 0 次。";
      q(".fee-total span").textContent = !e ? "请检查输入" : e.total < 0 ? "往返净收入" : "往返成本";
      q(".fee-total strong").textContent = e ? `${money(Math.abs(e.total))} USDT · ${risk(Math.abs(e.r))}` : "—";
      q(".fee-details").textContent = e ? `手续费 ${money(e.commission)}　滑点 ${money(e.slip)}\n资金费${e.funding < 0 ? "收入" : "支出"} ${money(Math.abs(e.funding))}　1R = ${money(e.oneR)} USDT` : "";
      if (!stale) error.textContent = "";
    }
    function fill(values, note) {
      for (const [k, v] of Object.entries(values)) fields[k].value = v;
      label.textContent = note;
      preview();
    }
    form.oninput = () => { label.textContent = "未保存"; preview(); };
    q("[data-reset]").onclick = () => fill(data.defaults, "示例 · 未保存");
    q("[data-sign]").onclick = () => {
      const n = fields.funding.valueAsNumber;
      if (Number.isFinite(n) && n) fill({ funding: -n }, "未保存");
      else fields.funding.focus();
    };
    const current = state();
    const p = current?.symbol === data.symbol && current.source === "binance" && current.position;
    const venue = current?.trading?.exchange_position;
    if (p && venue && p.side === venue.side && venue.quantity > 0 && venue.entry_price > 0 &&
        Math.abs(p.entry - venue.entry_price) < 1e-7 && p.initial_risk > 0 &&
        Math.abs(venue.quantity - p.venue_qty * (1 - p.exit_fraction)) < 1e-8) {
      q("[data-use]").hidden = false;
      q("[data-use]").onclick = () => fill({
        notional: +(venue.entry_price * venue.quantity).toFixed(6),
        stop_pct: +(100 * p.initial_risk / venue.entry_price).toFixed(6),
        direction: p.side === "buy" ? "long" : "short"
      }, "持仓快照 · 未保存");
    }
    dialog.querySelectorAll("[data-close]").forEach(btn => btn.onclick = () => dialog.close());
    dialog.oncancel = ev => { if (busy) ev.preventDefault(); };
    dialog.onclose = () => dialog.remove();
    form.onsubmit = async ev => {
      ev.preventDefault();
      if (busy) return;
      const values = read();
      if (!stale && !values) {
        const invalid = q("input:invalid");
        if (invalid) {
          error.textContent = `${invalid.closest("label").firstElementChild.textContent}需填 ${invalid.min} 至 ${invalid.max}${invalid.step === "1" ? " 的整数" : " 的数值"}`;
          invalid.focus();
        }
        return;
      }
      busy = true;
      const reload = stale;
      save.textContent = reload ? "读取中…" : "保存中…";
      dialog.querySelectorAll("button, input, select").forEach(el => el.disabled = true);
      try {
        const result = await request(url, reload ? null : { revision: data.revision, values });
        onSaved(result);
        if (!reload) dialog.close();
        else {
          data = result;
          stale = false;
          fill(result.values, "已重新加载");
        }
      } catch (e) {
        stale = stale || e.status === 409 || !e.status;
        error.textContent = e.message;
      } finally {
        busy = false;
        dialog.querySelectorAll("button, input, select").forEach(el => el.disabled = false);
        save.textContent = stale ? "重新加载" : "保存费用";
      }
    };
    document.body.append(dialog);
    fill(data.values, data.revision ? "已保存" : "示例 · 非实时费率");
    dialog.showModal();
  }
  window.FeeSettings = { mount };
})();
