(() => {
  const strip=document.getElementById('assetSummary');
  const dialog=document.getElementById('assetDialog');
  if (!strip || !dialog) return;
  const body=dialog.querySelector('.asset-body');
  const select=dialog.querySelector('select');
  const period=dialog.querySelector('select[name=period]');
  select.name='symbol';
  let data, busy=false, failed=false;
  const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const amt=x=>x==null?'—':Number(x).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
  const date=x=>x?new Date(x).toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'}):'—';
  const when=x=>x?new Date(x).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai'}):'—';
  const metric=(name,value,change=null)=>`<div class="asset-metric"><span>${name}</span><b class="${change>0?'asset-up':change<0?'asset-down':''}">${value}</b></div>`;
  const scoped=(x,which)=>x[which]==null?'—':(x[which].win_rate==null?'—':`${x[which].win_rate.toFixed(1)}%`);
  const shownPnl=p=>data.income_as_of?amt(p?.net):'—';
  let quote=null, requestingQuote=false, quoteFailed=false;
  function paintFloat() {
    const cell=strip.querySelector('[data-float]');
    if (!cell || !data?.configured) return;
    const account=data.account;
    const useQuote=quote?.configured && quote.mode===data.mode && quote.as_of >= (account?.as_of || 0);
    const floating=useQuote ? quote.pnl : account?.balance?.totalUnrealizedProfit;
    const booked=useQuote ? quote.booked : (account?.positions||[]).reduce((s,p)=>s+(p.booked||0),0);
    const unmatched=useQuote ? quote.unmatched : account?.positions?.some(p=>p.booked==null);
    const value=floating==null?null:Number(floating)+(booked||0);
    cell.querySelector('small').textContent=value==null?'':'浮动 '+amt(floating)+' · 已实现 '+amt(booked)+'（费前）'+(unmatched?' 部分仓位仅含浮动':'');
    const at=useQuote ? quote.as_of : account?.as_of;
    const delayed=quoteFailed || (useQuote ? quote.delayed : data.account_error) || Date.now()-at>15000;
    cell.querySelector('span').textContent='持仓综合盈亏'+(at ? ' · '+when(at) : '')+(delayed && at ? '（延迟）' : '');
    const b=cell.querySelector('b');
    b.textContent=amt(value);
    b.className=value>0?'asset-up':value<0?'asset-down':'';
  }
  async function refreshQuote() {
    if (requestingQuote || document.hidden) return;
    requestingQuote=true;
    try {
      const r=await fetch('/api/assets/quote',{cache:'no-store',signal:AbortSignal.timeout(6500)});
      if (!r.ok) throw Error('asset quote');
      quote=await r.json();
      quoteFailed=false;
    } catch (_) { quoteFailed=true; }
    finally { requestingQuote=false;paintFloat(); }
  }
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){refresh();refreshQuote();}});
  setInterval(refreshQuote,3000);
  function renderStrip() {
    if (!data?.configured) {
      strip.querySelector('.asset-overview').textContent=data?'当前模式未配置币安交易 Key':failed?'账户汇总读取失败':'正在读取账户汇总…';
      return;
    }
    const a=data.account?.balance||{}, month=data.account_periods.month, year=data.account_periods.year;
    strip.querySelector('.asset-mode').textContent=data.mode==='live'?'实盘':'Demo';
    strip.querySelector('.asset-overview').innerHTML =
      metric('账户权益',amt(a.totalMarginBalance)) + metric('可用余额',amt(a.availableBalance)) +
      ('<div class="asset-metric" data-float><span>持仓综合盈亏</span><b>—</b><small style="display:block;white-space:normal"></small></div>') + metric('当前持仓',data.account?`${data.account.positions.length} 项`:'—') +
      metric(month.complete?'本月净收益':'本月已覆盖收益',shownPnl(month),month.net) +
      metric(year.complete?'本年净收益':'本年已覆盖收益',shownPnl(year),year.net);
    const note=failed||data.account_error||data.income_error?'部分数据暂未同步，显示最近结果':
      data.account?`资产 ${when(data.account.as_of)} · 收益至 ${date(data.income_as_of)}`:'正在同步…';
    strip.querySelector('.asset-status').textContent=note;
    paintFloat();
  }
  function equityChart() {
    const points = (data.equity_curve || []).filter(p => p.every(Number.isFinite));
    const title = '<h3>全账户权益 · 近 24 小时</h3>';
    if (!points.length) return title + '<p class="asset-status">等待首次权益快照</p>';
    const balances = points.map(p => p[1]);
    const low = Math.min(...balances), high = Math.max(...balances);
    const first = points[0][0], last = points[points.length-1][0];
    const x = t => 4 + (t-first) / Math.max(1,last-first) * 312;
    const y = v => high === low ? 50 : 92 - (v-low)/(high-low)*84;
    const trace = points.map(([t,v],i) => {
      const previous = points[i-1];
      return (previous && t-previous[0] <= 600000 ? 'L' : 'M') + x(t) + ' ' + y(v);
    }).join(' ');
    const marks = points.map(([t,v]) => `<circle cx="${x(t)}" cy="${y(v)}" r="1.8"/>`).join('');
    return title + `<figure class="asset-equity"><figcaption>含浮动盈亏 · ${amt(low)} 至 ${amt(high)} USDT</figcaption>
      <svg viewBox="0 0 320 100" role="img" aria-label="全账户权益曲线"><path d="${trace}" fill="none" stroke="currentColor" stroke-width="2"/><g fill="currentColor">${marks}</g></svg>
      <footer><span>${when(first)}</span><span>${points.length === 1 ? '首个采样点' : when(last)}</span></footer></figure>`;
  }
  function renderDialog() {
    if (!data?.configured) {body.textContent=failed?'账户数据读取失败':'当前模式未配置交易账户';return;}
    const prior=select.value;
    const available=[...new Set([...data.market_symbols,...Object.keys(data.symbols),...(data.account?.positions||[]).map(p=>p.symbol)])].sort();
    select.replaceChildren(new Option('全账户',''),...available.map(s=>new Option(s,s)));
    select.value=available.includes(prior)?prior:'';
    const symbol=select.value;
    const tc=data.account_periods;
    const stats=symbol?(data.symbols[symbol]||Object.fromEntries(Object.entries(tc).map(([k,v])=>[k,{...v,net:0,realized:0,funding:0,commission:0,other_assets:[],project:v.project?{orders:0,closing_orders:0,wins:0,losses:0,flat:0,excluded:0,win_rate:null}:null}]))):tc;
    const pnl=stats[period.value];
    const x=pnl.project;
    const positions=(data.account?.positions||[]).filter(p=>!symbol||p.symbol===symbol);
    const bal=data.account?.balance||{};
    body.innerHTML=`${equityChart()}${!symbol?`<div class="asset-grid">${metric('合约钱包余额',amt(bal.totalWalletBalance))}${metric('账户权益',amt(bal.totalMarginBalance))}${metric('未实现盈亏',amt(bal.totalUnrealizedProfit),bal.totalUnrealizedProfit)}</div>`:''}
      <div class="asset-grid">${metric('已实现净收益',shownPnl(pnl),pnl.net)}${metric('平仓盈亏',data.income_as_of?amt(pnl.realized):'—',pnl.realized)}${metric('交易手续费',data.income_as_of?amt(pnl.commission):'—')}${metric('资金费净额',data.income_as_of?amt(pnl.funding):'—',pnl.funding)}
      ${metric('项目成交订单',x?.orders??'—')}${metric('项目平仓订单',x?.closing_orders??'—')}${metric('项目平仓单胜率',scoped(pnl,'project'))}</div>
      <p class="asset-status">收益以 USDT 计，排除划转。${!data.income_as_of?'流水同步中。':`${pnl.complete?'覆盖所选期间':'期间流水未完全覆盖'}，本地连续覆盖自 ${date(data.coverage_start)} 至 ${date(data.income_as_of)}。`}
      ${pnl.other_assets.length?`另有 ${esc(pnl.other_assets.join('、'))} 流水未折算。`:''}</p>
      ${x?`<p class="asset-status">胜率按已同步的当前账户项目平仓单计，含分批减仓。同一订单多次成交计一单，按扣除该单 USDT 手续费后的结果判胜负。盈利 ${x.wins} · 亏损 ${x.losses} · 持平 ${x.flat}${x.excluded?` · 未计 ${x.excluded}`:''}。${data.project_sync_warning?'成交同步有历史异常，请与币安订单核对。':''}</p>`:''}
      <h3>当前持仓</h3>${positions.length?`<div class="asset-table"><table><thead><tr><th>品种</th><th>方向</th><th>数量</th><th>入场价</th><th>标记价</th><th>剩仓浮动</th><th>本仓已实现（费前）</th><th>综合盈亏</th></tr></thead><tbody>${positions.map(p=>`<tr><td>${esc(p.symbol)}</td><td>${p.side==='long'?'多':'空'}</td><td>${p.quantity}</td><td>${amt(p.entry)}</td><td>${amt(p.mark)}</td><td class="${p.pnl>=0?'asset-up':'asset-down'}">${amt(p.pnl)}</td><td>${p.booked==null?'未匹配':amt(p.booked)}</td><td class="${p.pnl+(p.booked||0)>=0?'asset-up':'asset-down'}">${amt(p.pnl+(p.booked||0))}</td></tr>`).join('')}</tbody></table></div>`:data.account?'所选范围暂无持仓':'正在读取账户持仓'}`;
  }
  async function refresh() {
    if (busy) return;
    busy=true;
    try {
      const response=await fetch('/api/assets',{cache:'no-store',signal:AbortSignal.timeout(8000)});
      if (!response.ok) throw Error('assets request');
      data=await response.json(); failed=false;
    } catch (_) {failed=true;}
    finally {busy=false;renderStrip();if(dialog.open)renderDialog();}
  }
  strip.querySelector('button').addEventListener('click',()=>{
    renderDialog();
    const current=document.getElementById('symName')?.textContent.trim();
    select.value=[...select.options].some(o=>o.value===current)?current:'';
    renderDialog();dialog.showModal();refresh();
  });
  dialog.querySelector('.asset-close').onclick=()=>dialog.close();
  select.onchange=period.onchange=renderDialog;
  refresh();setInterval(()=>{if(!document.hidden)refresh();},12000);
})();
