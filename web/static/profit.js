(() => {
'use strict';
const $ = id => document.getElementById(id);
const BJ = 8*3600*1000, day = 86400000, pageSize = 10;
const dateAt = t => new Date(t+BJ).toISOString().slice(0,19).replace('T',' ');
const validTime = t => Number.isFinite(t) && t>=0 && t<8640000000000;
const pct = (n,d) => d ? (100*n/d).toFixed(1)+'%' : '—';
const tone = n => n>0 ? 'pos' : n<0 ? 'neg' : '';
const price = n => Number.isFinite(n) ? String(n) : '—';
const amount = (n,sign=true) => {
  if(!Number.isFinite(n))return '—';
  const dp=n===0 || Math.abs(n)>=0.01 ? 2 : Math.min(8,Math.ceil(-Math.log10(Math.abs(n)))+1);
  return (sign&&n>0?'+':'')+n.toFixed(dp);
};
const round = n => Number(n.toFixed(8));
function ledger(events) {
  let realized=0, commission=0, funding=0, peak=0, dd=0, sum=0;
  const points=[0], ticks=[];
  for (const item of events) {
    realized+=item.realized;
    commission+=item.commission;
    funding+=item.funding;
    const last=ticks[ticks.length-1];
    const change=item.realized+item.commission+item.funding;
    if(last?.t===item.t) last.change+=change;
    else ticks.push({t:item.t,change});
  }
  for(const tick of ticks) {
    sum+=tick.change;
    peak=Math.max(peak,sum);
    dd=Math.max(dd,peak-sum);
    points.push(round(sum));
  }
  return {sum:round(sum),dd:round(dd),ticks,points,realized:round(realized),
    commission:round(commission),funding:round(funding)};
}
function results(orders) {
  let wins=0,losses=0,priced=0;
  for(const row of orders)if(Number.isFinite(row.net)){
    priced++;
    wins+=Number(row.net>0);
    losses+=Number(row.net<0);
  }
  return {wins,losses,priced,n:orders.length,rate:pct(wins,priced)};
}
let data=null,period='all',page=0,active=[],stats,loading=false,failed=false;
let pulse=null,waiting=false,tickError=false;
window.profitReport=()=>({data,pulse,symbol:$('symbol').value});
if(new URLSearchParams(location.search).get('from')==='mobile')document.querySelector('.back').href='/mobile/';
function money(id,n){
  $(id).textContent=amount(n);
  $(id).className=tone(n);
  $(id).title=Number.isFinite(n)?String(n)+' USDT':'';
}
function addRow(table,cells,value) {
  const row=$(table).insertRow();
  cells.forEach(v=>{row.insertCell().textContent=v;});
  row.lastChild.className=tone(value);
}
function empty(table,columns,msg){
  const cell=$(table).insertRow().insertCell();
  cell.colSpan=columns;cell.className='empty';cell.textContent=msg;
}
function drawTrades(){
  const pages=Math.ceil(active.length/pageSize);
  page=Math.max(0,Math.min(page,pages-1));
  $('pages').hidden=pages<=1;
  $('prev').disabled=!page;$('next').disabled=page+1>=pages;
  $('page').textContent=(page+1)+' / '+pages;
  $('trades').replaceChildren();
  const end=active.length-page*pageSize;
  for(const row of active.slice(Math.max(0,end-pageSize),end).reverse()){
    addRow('trades',[dateAt(row.t),row.symbol,row.side==='BUY'?'平空':row.side==='SELL'?'平多':'—',
      row.kind || '平仓',price(row.qty),price(row.price),amount(row.pnl),amount(row.fee,false),
      Number.isFinite(row.net)?amount(row.net):'未计价'],row.net);
  }
  if(!active.length)empty('trades',9,'此区间暂无项目平仓单');
}
function plot(){
  const chart=$('chart');
  if(!stats||!chart.clientWidth)return;
  $('focus').textContent='';
  const {points,ticks}=stats,n=ticks.length;
  if(!n){
    chart.textContent='此区间暂无账户流水';$('range').textContent='';
    chart.onpointermove=chart.onpointerleave=null;return;
  }
  const lo=points.reduce((a,b)=>Math.min(a,b),0),hi=points.reduce((a,b)=>Math.max(a,b),0);
  const scale=Math.max(-lo,hi)||1, dp=Math.max(2,Math.min(8,2-Math.floor(Math.log10(scale))));
  const w=chart.clientWidth,h=chart.clientHeight,left=Math.min(102,22+7*scale.toFixed(dp).length),right=w-8,bottom=h-30;
  const pad=scale*0.10,low=lo-pad,high=hi+pad;
  const x=i=>left+(right-left)*i/n, y=v=>bottom-(bottom-9)*(v-low)/(high-low);
  const path=points.map((v,i)=>(i?'L':'M')+x(i).toFixed(2)+' '+y(v).toFixed(2)).join('');
  $('range').textContent=dateAt(ticks[0].t).slice(0,10)+' 至 '+dateAt(ticks[n-1].t).slice(0,10);
  let svg='<svg role="img" aria-label="按账户流水顺序累计的净盈亏，单位为USDT" viewBox="0 0 '+w+' '+h+'"><defs><linearGradient id="fill" x2="0" y2="1"><stop stop-color="#50eed3" stop-opacity=".24"/><stop offset="1" stop-color="#50eed3" stop-opacity=".01"/></linearGradient></defs><g font-size="12" fill="#9eb3c8">';
  const line=(a,b,c,d,color)=>'<path d="M'+a+' '+b+'L'+c+' '+d+'" stroke="'+color+'" stroke-dasharray="4 4"/>';
  const label=(a,b,str,anchor='end')=>'<text x="'+a+'" y="'+b+'" text-anchor="'+anchor+'">'+str+'</text>';
  for(let i=-2;i<=2;i++){
    const val=scale*i/2;
    if(val<low||val>high)continue;
    svg+=line(left,y(val),right,y(val),i?'#24374a':'#698098')+label(left-7,y(val)+4,val.toFixed(dp));
  }
  svg+=label(left,h-7,'起点','start')+label(right,h-7,'第 '+n+' 组');
  if(n>=4 && right-left>200)svg+=label(x(Math.floor(n/2)),h-7,'第 '+Math.floor(n/2)+' 组','middle');
  svg+='</g><path d="'+path+'L'+right+' '+bottom+'H'+left+'Z" fill="url(#fill)"/><path d="'+path+'" fill="none" stroke="#5eead4" stroke-width="2.5" stroke-linejoin="round"/>';
  svg+='<circle id="cursor" r="5" fill="#69ffe3" stroke="#0c2933" stroke-width="2"/></svg>';
  chart.innerHTML=svg;
  function focus(i){
    const dot=$('cursor');
    dot.setAttribute('cx',x(i));dot.setAttribute('cy',y(points[i]));
    const row=ticks[i-1];
    $('focus').textContent=row ? dateAt(row.t).slice(5)+' · 变动 '+amount(round(row.change))+' · 累计 '+amount(points[i]) : '起点 0.00 USDT';
  }
  chart.onpointermove=e=>focus(Math.max(0,Math.min(n,Math.round(n*(e.clientX-chart.getBoundingClientRect().left-left)/(right-left)))));
  chart.onpointerleave=()=>focus(n);
  focus(n);
}
function drawGroups(events,orders){
  const grouped=new Map();
  function group(sym){
    if(!grouped.has(sym))grouped.set(sym,{orders:[],sum:null});
    return grouped.get(sym);
  }
  for(const e of events) {
    const g=group(e.symbol);
    g.sum=(g.sum||0)+e.realized+e.commission+e.funding;
  }
  for(const o of orders)group(o.symbol).orders.push(o);
  $('groups').replaceChildren();
  for(const [sym,g] of [...grouped].sort((a,b)=>(b[1].sum??-Infinity)-(a[1].sum??-Infinity))){
    const m=results(g.orders),v=g.sum===null?null:round(g.sum);
    addRow('groups',[sym,m.n,m.rate,amount(v)],v);
  }
  if(!grouped.size)empty('groups',4,'此区间暂无记录');
}
function coverage(now){
  const bj=new Date(now+BJ),year=bj.getUTCFullYear();
  const from={all:0,day:Math.floor((now+BJ)/day)*day-BJ,
    month:Date.UTC(year,bj.getUTCMonth(),1)-BJ,year:Date.UTC(year,0,1)-BJ}[period];
  const known=validTime(data.start)&&validTime(data.end)&&data.end>=data.start;
  const start=known?Math.max(data.start,from):null;
  const hasRange=known&&start<=data.end;
  $('coverage').textContent=hasRange?'账本覆盖 '+dateAt(start)+' 至 '+dateAt(data.end)+' · 北京时间':
    known?'所选时段暂无账本覆盖':'尚未确认账本覆盖时间';
  const partial=!hasRange || (period!=='all' && data.start>from) || now-data.end>90000 || data.sync_warning;
  $('incomplete').hidden=!partial;
  $('incomplete').textContent='当前仅显示已同步时段';
  return from;
}
function draw(){
  const notices=[];
  if(failed)notices.push(data?.configured?'读取失败，保留上次结果。':'暂时无法读取账本，15 秒后自动重试。');
  if(data?.configured===false)notices.push('当前账户未配置，请在看板设置中核对交易模式和 API Key。');
  if(data && Date.now()-data.updated>150000)notices.push('数据已超过 150 秒未更新。');
  if(data?.pending)notices.push('项目成交已更新，正在等待币安净收益流水。');
  if(data?.sync_warning)notices.push('账本同步异常，部分流水可能缺失。');
  $('warning').textContent=notices.join(' ');
  $('warning').hidden=!notices.length;
  $('stamp').className=notices.length?'':'fresh';
  $('mode').textContent=data?.mode==='live'?'币安实盘':data?.mode==='demo'?'币安 Demo':'币安合约';
  $('mode').className=data?.mode==='live'?'live':'';
  $('stamp').textContent=data?.end?'账本截至 '+dateAt(data.end).slice(5)+' 北京时间':'等待数据';
  $('content').hidden=!data?.configured;
  if(!data?.configured){stats=null;active=[];return;}
  const now=Math.max(Date.now(),data.updated),from=coverage(now),symbol=$('symbol').value;
  const matches=r=>(!symbol||r.symbol===symbol)&&r.t>=from&&r.t<=now;
  const events=data.events.filter(matches);
  active=data.orders.filter(matches);
  stats=ledger(events);
  const {wins,losses,priced,n,rate}=results(active);
  money('net',events.length?stats.sum:null);
  $('avg').textContent='USDT · '+events.length+' 条账户流水';
  $('count').textContent=n+' 单';
  $('breakEven').textContent=(priced-wins-losses)+' 保本 · '+(n-priced)+' 未计价';
  $('win').textContent=rate;
  $('wl').textContent=wins+' 盈 · '+losses+' 亏';
  $('dd').textContent=events.length?amount(stats.dd,false):'—';
  for(const k of ['realized','commission','funding'])money(k,events.length?stats[k]:null);
  $('fees').hidden=!data.other_assets?.length;
  $('fees').textContent=data.other_assets?.length?'未折算为 USDT 的资产未计入汇总，包括 '+data.other_assets.join('、')+'。':'';
  plot();drawGroups(events,active);drawTrades();
}
function render(){
  draw();
  paintTick();
  document.dispatchEvent(new Event('profit:render'));
}
function validate(d){
  if(!d||d.error||d.version!==1||!validTime(d.updated)||typeof d.configured!=='boolean')return false;
  if(!d.configured)return true;
  const item=r=>r&&typeof r.symbol==='string'&&validTime(r.t);
  return ['live','demo'].includes(d.mode)&&Array.isArray(d.events)&&Array.isArray(d.orders)&&
    (!d.other_assets||Array.isArray(d.other_assets))&&
    d.events.every(r=>item(r)&&[r.realized,r.commission,r.funding].every(Number.isFinite))&&
    d.orders.every(r=>item(r)&&(r.net===null||Number.isFinite(r.net)));
}
async function refresh(){
  if(loading)return;
  loading=true;
  try{
    const res=await fetch('/static/api/profit.json',{cache:'no-store',signal:AbortSignal.timeout(10000)});
    if(!res.ok){if([401,403].includes(res.status))data=null;throw Error();}
    const d=await res.json();
    if(!validate(d)){if(d?.error)data=null;throw Error();}
    if(d.configured)for(const items of [d.orders,d.events])items.sort((a,b)=>a.t-b.t);
    if(d.mode!==data?.mode)page=0;
    data=d;updateSymbols();failed=false;

  }catch{ failed=true; }
  finally{loading=false;render();}
}
$('symbol').onchange=()=>{page=0;render()};
for(const btn of document.querySelectorAll('[data-period]')){
  btn.onclick=()=>{
    for(const b of $('periods').children)b.setAttribute('aria-pressed',b===btn?'true':'false');
    period=btn.dataset.period;page=0;render();
  };
}
$('next').onclick=()=>{page++;drawTrades()};
$('prev').onclick=()=>{page--;drawTrades()};
window.addEventListener('resize',plot);
function updateSymbols(){
  const select=$('symbol'),choice=select.value;
  const pos=pulse?.rev===data?.rev&&pulse?.mode===data?.mode?pulse?.account?.positions||[]:[];
  const symbols=data?.configured?[...new Set([...data.events,...data.orders,...pos].map(r=>r.symbol).filter(Boolean))].sort():[];
  if(symbols.join()===[...select.options].slice(1).map(o=>o.value).join())return false;
  select.replaceChildren(new Option('全部品种',''),...symbols.map(s=>new Option(s,s)));
  if(symbols.includes(choice))select.value=choice;
  if(choice!==select.value)page=0;
  return true;
}
function paintTick(){
  if(!window.drawPulse)return;
  const now=Date.now(),symbol=$('symbol').value,mode=data?.mode;
  const a=pulse?.account;
  if(!data?.configured||!stats||!a||pulse?.mode!==mode||!pulse.configured||pulse.rev!==data.rev){
    window.drawPulse({status:tickError?'stale':'loading',now,period,symbol,mode});
    return;
  }
  const asOf=a.as_of;
  const positions=a.positions.filter(p=>!symbol||p.symbol===symbol);
  const stale=tickError||pulse.account_error||!validTime(asOf)||now-asOf>12000||
    !validTime(pulse.updated)||now-pulse.updated>6000||pulse.updated-asOf>12000||
    !validTime(data.end)||now-data.end>120000||failed||positions.some(p=>!Number.isFinite(p.pnl));
  const pending=!!(pulse.pending||data.pending||data.latest_fill>asOf);
  const streaming=!!positions.length&&positions.every(p=>p.stream);
  const tick=positions.length?Math.min(...positions.map(p=>p.mark_at||asOf)):asOf;
  const floating=round(positions.reduce((s,p)=>s+p.pnl,0));
  const net=validTime(data.end)?stats.sum:null;
  const status=stale?'stale':pending?'pending':'live';
  window.drawPulse({status,mode,symbol,period,net,floating,total:status==='live'?round(net+floating):null,
    asOf,tick,now,positions,pending,streaming});
}
async function poll(){
  if(waiting||document.hidden)return;
  waiting=true;
  try{
    const r=await fetch('/static/api/pulse.json',{cache:'no-store',signal:AbortSignal.timeout(3600)});
    if(!r.ok){if([401,403].includes(r.status)){pulse=null;data=null;render()}throw Error();}
    const obj=await r.json();
    if(obj.error||obj.version!==1||!validTime(obj.updated)||!obj.rev&&obj.configured||
        obj.account&&!Array.isArray(obj.account.positions))throw Error();
    tickError=false;
    pulse=obj;
    if(!obj.configured||obj.mode!==data?.mode||obj.rev!==data?.rev){
      if(data?.configured&&(!obj.configured||obj.mode!==data.mode)){data=null;render();}
      paintTick();
      if(!data||obj.configured||obj.mode!==data.mode||data.configured)await refresh();
    }else if(updateSymbols())render();
  }catch{tickError=true;}
  finally{
    waiting=false;paintTick();document.dispatchEvent(new Event('profit:pulse'));
  }
}
function resume(){if(!document.hidden){refresh();poll()}}
document.addEventListener('visibilitychange',resume);
window.addEventListener('pageshow',event=>{if(event.persisted)resume()});
setInterval(()=>{if(!document.hidden)paintTick()},1000);
setInterval(poll,1000);
setInterval(()=>{if(!document.hidden)refresh()},30000);
resume();
})();
