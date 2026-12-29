"use strict";
window.renderComparison = function(node,x,esc,fx,mdhm,base=""){
    node.hidden=!x.eligible;
    if (node.hidden) return;
    const line=(name,q)=>{
      const money=q?.trades ? ((q.net>0?"+":"")+q.net.toFixed(2)) : "—";
      const win=q?.trades ? Math.round(100*q.wins/q.trades)+"%" : "—";
      return `<tr><th scope="row">${name}</th><td>${q?.trades??"—"}</td><td>${win}</td>
        <td style="color:${!q?.trades?'inherit':q.net<0?'#ff899a':'#5ce1c5'}">${money}</td></tr>`;
    };
    const flag=!x.enabled?"已关闭":x.paused?"已暂停":x.error?"等待重试":x.close?mdhm(x.close)+" 收盘":"正在初始化";
    const phase={planning:"规划区间",skipping:"跳过 "+(x.skip||0)+" 根",waiting:"等待触价",engaged:"监控中",done:"本局结束"};
    const p=x.position||x.pending;
    const position=p?((x.pending?"挂":"持")+(p.side==="buy"?"多":"空")+" · "+fx(p.entry)):(phase[x.phase]||"空仓");
    const open=node.querySelector("details")?.open;
    let html=`<div class="card-h"><span class="card-t">策略对照 · ${esc(x.symbol)}</span><span class="muted small">${esc(flag)}</span></div>`;
    if (x.error) html+="<p>"+esc(x.error)+"</p>";
    if (x.stats) {
      html+=`<table style="width:100%;font-size:14px;text-align:right;font-variant-numeric:tabular-nums;line-height:1.85">
        <thead class="muted"><tr><th>策略</th><th>平仓</th><th>胜率</th><th>等额净收益</th></tr></thead>
        <tbody>${line("云端 Demo",x.main)}${line("作者 12/25",x.stats)}</tbody></table>
        <details style="font-size:14px;line-height:1.7;overflow-wrap:anywhere;margin-top:6px">
        <summary style="cursor:pointer;color:#84ded1">影子策略 · ${esc(position)} · ${esc(x.cycle||"")}</summary>
        <div>${esc(x.reason||"暂无决策")}</div>
        <div class="muted">${mdhm(x.since)} 起 · 已处理 ${x.bars} 根 · 模型 ${x.calls} 次</div>
        <div class="muted">双方只计本段新开且已平的整笔交易。每笔折算 100 USDT，买卖各计 0.04% 手续费，不含资金费和浮盈。云端用实际成交价，影子按收盘 K 线模拟。破折号表示暂无可比样本。</div>
        ${x.gap?"<div>行情曾中断，已重新开始对照。</div>":""}
        ${x.main_error?"<div>暂时无法读取项目成交。</div>":""}
        ${(x.recent||[]).slice(-5).reverse().map(t=>`<div>${mdhm(t.t)} · ${t.side==="buy"?"多":"空"} · ${esc(t.outcome)} · ${t.net.toFixed(2)} USDT</div>`).join("")}
        </details>`;
    } else if (!x.error) html+='<div class="muted small">'+(!x.enabled?'可在设置中开启':x.paused?'等待恢复监控':'正在等待独立模拟结果，影子策略不提交订单。')+'</div>';
    html+='<button class="sh-open" type="button">查看影子决策存档</button>';
    if(node.dataset.rendered!==html){
      node.innerHTML=html;node.dataset.rendered=html;
      node.querySelector(".sh-open").onclick=()=>window.openShadowHistory(x.symbol,x.interval,base);
      if(open && node.querySelector("details"))node.querySelector("details").open=true;
    }
  };
