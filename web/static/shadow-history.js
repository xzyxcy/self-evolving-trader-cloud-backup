/* Read-only history for the currently selected Demo market. */
(() => {
  "use strict";
  const names = {plan:"开局规划", waiting:"等待触价", skipping:"跳过", hold:"等待",
    filled:"模拟成交", cancel:"撤单", place_limit:"限价挂单", place_stop:"突破挂单",
    modify:"修改止盈", auto_exit:"自动平仓",tp1_partial:"部分止盈", settled:"结算", checkpoint:"旧局快照"};
  const when = t => new Date((t+28800)*1000).toISOString().slice(0,16).replace("T"," ");
  const side = p => p?.side === "buy" ? "多" : p?.side === "sell" ? "空" : "";
  const fmt = v => typeof v === "string" ? v : JSON.stringify(v, null, 2);
  function text(parent, tag, value, cls) {
    const n = document.createElement(tag);
    n.textContent = value;
    if (cls) n.className = cls;
    parent.append(n);
    return n;
  }
  window.openShadowHistory = (symbol,interval,base="") => {
    if (document.querySelector(".sh-dialog")) return;
    const dlg = document.createElement("dialog");
    dlg.className = "sh-dialog";
    dlg.setAttribute("aria-labelledby","sh-title");
    dlg.innerHTML = `<div class="sh-head"><div><h2 id="sh-title">影子决策存档</h2><span></span></div>
      <button aria-label="关闭存档" autofocus>×</button></div>
      <div class="sh-tabs"><button data-mode="all">全部</button><button data-mode="trades">订单与结算</button>
      <button data-mode="signals">关键动作</button></div>
      <div class="sh-body"></div><div class="sh-foot"></div>`;
    const q = css => dlg.querySelector(css), body=q(".sh-body"), foot=q(".sh-foot");
    q(".sh-head span").textContent = `${symbol} · ${interval} · 北京时间`;
    q(".sh-head button").onclick=()=>dlg.close();
    let ctrl, scope="all", episode="", pages=[0], index=0;
    dlg.onclose=()=>{ctrl?.abort();dlg.remove();};
    document.body.append(dlg);dlg.showModal();
    const button = (name, fn) => {
      const b=text(foot,"button",name);
      b.onclick=fn;
      return b;
    };
    async function fetchData(params,render,retry) {
      ctrl?.abort();
      const c=ctrl=new AbortController();
      const timer=setTimeout(()=>c.abort(),12000);
      body.replaceChildren();foot.replaceChildren();
      text(body,"p","正在读取存档…");
      try{
        const url=new URLSearchParams({symbol,interval,...params});
        const response=await fetch(base+"/api/strategy-history?"+url,{cache:"no-store",signal:c.signal});
        const data=await response.json();
        if(c!==ctrl || !dlg.open) return;
        if(!response.ok) throw new Error(data.error||"读取失败");
        body.replaceChildren();body.scrollTop=0;render(data);
      }catch(e){
        if(c!==ctrl || !dlg.open) return;
        body.replaceChildren();
        text(body,"p",e.name==="AbortError"?"查询超时":e.message);
        foot.replaceChildren();button("重试",retry);button("返回全部",()=>reset("all"));
      }finally{clearTimeout(timer);}
    }
    function reset(mode,id="") {
      scope=mode;episode=id;index=0;pages=[0];list();
    }
    function list() {
      q(".sh-tabs").hidden=false;
      dlg.querySelectorAll("[data-mode]").forEach(b=>b.setAttribute("aria-pressed",String(!episode&&b.dataset.mode===scope)));
      fetchData({before:pages[index],scope,episode},data=>{
        if(episode)text(body,"p","本局记录 · "+episode);
        if(!data.rows.length)text(body,"p","暂无匹配记录。新记录会在每根 K 线收盘后写入。");
        for(const r of data.rows){
          const item=text(body,"button","","sh-item");
          const action=r.kind==="blocked"?"风控拦截":r.kind==="error"?"计算异常":r.kind==="settled"?"本局结束":names[r.action]||r.action;
          text(item,"span",when(r.close)+"　"+action);
          text(item,"strong",r.title===r.action?action:r.title);
          item.onclick=()=>detail(r);
        }
        button("上一页",()=>{index--;list();}).disabled=!index;
        text(foot,"span",`第 ${index+1} 页`);
        button("下一页",()=>{pages[++index]=data.rows.at(-1).id;list();}).disabled=!data.more;
      },list);
    }
    function detail(row) {
      q(".sh-tabs").hidden=true;
      fetchData({row_id:row.id},d=>{
        text(body,"div",when(d.close)+" · "+d.episode,"sh-meta");
        const section=(title,value,open=false)=>{
          if(value==null||value==="")return;
          const pane=text(body,"details","");
          pane.open=open;text(pane,"summary",title);text(pane,"pre",fmt(value));
        };
        if(d.kind==="legacy"||d.kind==="partial")
          text(body,"p","上线前的残存记录，没有完整的 AI 原文。","sh-note");
        if(d.gap)text(body,"p","此前行情不连续，已新开一段对照。","sh-note");
        if(d.error)text(body,"p","本次计算失败 · "+d.error,"sh-note");
        if(d.trade){
          const t=d.trade;
          text(body,"h3",`${side(t)}单 · ${t.outcome} · ${t.net.toFixed(4)} USDT`);
          text(body,"p",`入场 ${t.entry}　综合出场 ${Number(t.exit.toFixed(8))}。每笔折算 100 USDT，按单边 0.04% 扣费。`);
        }
        const p=d.after?.position||d.after?.pending;
        if(d.version){
          text(body,"h3","程序动作 · "+(names[d.action]||d.action));
          if(p)text(body,"p",`${d.after.position?"持":"挂"}${side(p)} · 入场 ${p.entry} · 止损 ${p.sl} · 目标 ${p.tp1} / ${p.tp2}`);
          if(d.reason)text(body,"p",d.reason);
          if(d.risk?.blocked?.length)text(body,"p","拦截原因 · "+d.risk.blocked.join("，"),"sh-note");
          text(body,"div",d.calls?.length?`${d.model||"AI"} · ${d.calls.length} 次请求`:"本根没有请求 AI","sh-meta");
        }
        section("AI 最终原文",d.trace?.raw_output,true);
        section("经验卡原文",d.trace?.cards_text);
        section("风控与行情事实",d.risk&&{risk:d.risk,facts:d.trace.market_facts,context:d.trace.market_context});
        section("区域规划与收盘行情",d.candle&&{plan:d.plan,bar:d.candle,higher:d.higher});
        section("订单、止损与仓位变化",{before:d.before,steps:d.steps,after:d.after,exit:d.exit,trade:d.trade});
        (d.calls||[]).forEach((c,i)=>section(`第 ${i+1} 次请求与回答`,c));
        section("模型返回状态",d.trace?.attempts);
        button("返回列表",list);
        if(d.kind!=="legacy")button("查看本局",()=>reset("all",d.episode));
        button("导出记录",()=>{
          const blob=new Blob([fmt(d)],{type:"application/json"});
          const href=URL.createObjectURL(blob);
          const a=document.createElement("a");
          a.href=href;a.download=`${symbol}-shadow-${d.close}-${row.id}.json`;a.click();
          setTimeout(()=>URL.revokeObjectURL(href),30000);
        });
      },()=>detail(row));
    }
    dlg.querySelectorAll("[data-mode]").forEach(b=>b.onclick=()=>reset(b.dataset.mode));
    list();
  };
})();
