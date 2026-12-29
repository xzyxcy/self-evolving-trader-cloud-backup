'use strict';
const $=id=>document.getElementById(id);
let doc,tab='review',limit=20,stamp='',busy=false;
const mobile=new URLSearchParams(location.search).get('from')==='mobile'||(document.referrer.startsWith(location.origin+'/static/profit.html?')&&new URL(document.referrer).searchParams.get('from')==='mobile');
if(mobile){$('home').href='/mobile/';$('profit').href='../profit.html?from=mobile'}
const routeNames={original:'原挂价',closer02:'靠近 0.2 ATR',closer04:'靠近 0.4 ATR',dynamic:'动态改价',extend:'多等 3 根',skip:'不参与'};
const esc=v=>String(v??'').replace(/[<>&"']/g,c=>({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;',"'":'&#39;'}[c]));
const num=(v,n=5)=>v==null?'—':String(+Number(v).toFixed(n));
const fmt=(v,n=2)=>v==null?'—':(v>0?'+':'')+Number(v).toFixed(n);
const pnl=(v,r=true)=>v==null?'—':`<b class="${v>0?'pos':v<0?'neg':''}">${fmt(v)}${r?'R':''}</b>`;
const time=(s,full=false)=>s?new Date((s+28800)*1000).toISOString().slice(5,full?19:16).replace('T',' '):'—';
const pill=(t,cls='')=>`<span class="badge ${cls}">${esc(t)}</span>`;
const opts=(id,first,list)=>{
 const el=$(id),prev=el.value;
 el.replaceChildren(new Option(first,''),...Array.from(new Set(list)).sort().map(v=>new Option(v,v)));
 el.value=Array.from(el.options).some(o=>o.value===prev)?prev:'';
};
function routeTable(x){
 const heads=['入场选择','影子价格','模拟结果','净 R','相对原单','估算 USDT'];
 const base=x.routes?.[0]?.r;
 return '<div class="table"><div class="tr th">'+heads.map(a=>'<span>'+a+'</span>').join('')+'</div>'+
 (x.routes||[]).map(r=>{
  const info=[];
  if(r.changes.length)info.push(...r.changes.map(m=>time(m.at)+' 改至 '+num(m.price)));
  if(r.filled)info.push(time(r.filled)+' 触发');
  if(r.partial)info.push(time(r.partial)+' 减半');
  if(r.exit!=null)info.push(time(r.end)+' 退出 '+num(r.exit));
  if(r.size)info.push('数量 '+num(r.size,8));
  if(r.risk_u!=null)info.push('风险 '+num(r.risk_u,3)+' U');
  if(r.reason)info.push(r.reason);
  const cells=[routeNames[r.route],num(r.basis??r.price),esc(r.status),pnl(r.r),r.route==='original'||r.r==null||base==null?'—':pnl(r.r-base),pnl(r.net_u??(r.r===0?0:null),false)];
  return `<div class="tr ${x.review.key===r.route?'active':''}">${cells.map((s,i)=>`<div class="cell"><span>${heads[i]}</span>${i<3?'<b>'+s+'</b>':s}</div>`).join('')}${info.length?'<div class="hint">'+esc(info.join(' · '))+'</div>':''}</div>`
 }).join('')+'</div>';
}
function detail(x){
 const card=doc.cards.find(c=>c.n===x.n);
 const facts=[['原挂价',x.entry],['止损',x.sl],['目标一',x.tp1],['目标二',x.tp2],['信号 ATR',x.atr],['委托量',x.qty]];
 const b=x.bps;
 const basis=x.average==null?'':'，均价 '+num(x.average,7)+'，首次成交 '+time(x.fill_time,true);
 const status=x.review.why|| (x.review.key?`研究方案为「${routeNames[x.review.key]}」，相对原单 ${fmt(x.review.delta)}R。${x.backfill?'仅供历史核对。':'后续将用独立机会验证。'}`:'正在等待回执或影子路线结束。');
 return `<p class="why">${esc(status)}</p>
 ${card?.votes.length?'<p class="why">验证记录（按卡片方向计算净差）　'+card.votes.map(([n,d])=>'#'+n+' '+fmt(d)+'R').join('　')+'</p>':''}
 <div class="facts">${facts.map(([k,v])=>`<div><span>${k}</span><b>${num(v,6)}</b></div>`).join('')}</div>
 <div class="plotTitle"><b>Demo 行情 · ${esc(x.iv)} 聚合</b><span class="hint">${time(x.start)} 至 ${time(x.chartEnd)}</span></div>
 <div class="plot" data-chart="${esc(x.chart||'')}"></div>
 <p class="hint">Demo 回执　${esc(x.actual)}，成交数量 ${num(x.filled,8)}${basis}。原定到期 ${time(x.expires)}${x.cancel_at?(x.cancel_seen?'，发现撤单于 ':'，提前结束 ')+time(x.cancel_at):''}。</p>
 ${routeTable(x)}
 <p class="hint">费用估算共 ${num(x.cost,2)} 个基点，含双边手续费 ${num(2*b.taker,2)}、点差 ${num(b.spread,2)}、滑点 ${num(b.slippage,2)}、资金费 ${num(b.funding,2)}。首尾 K 线可能仅覆盖部分时段。</p>`;
}
function draw(el,x,cs){
 if(!cs.length)return;
 const w=Math.max(280,el.clientWidth),h=w<600?212:238,pad=14,right=w<600?88:115;
 const prices=[['原价',x.entry,'#92c4ff'],['止损',x.sl,'#ff829a'],['TP1',x.tp1,'#5fe2c3'],['TP2',x.tp2,'#5fe2c3']];
 const lo=Math.min(...cs.map(c=>c[3]),...prices.map(p=>p[1])),hi=Math.max(...cs.map(c=>c[2]),...prices.map(p=>p[1]));
 const dx=(w-right-12)/cs.length,project=v=>pad+(hi-v)/(hi-lo||1)*(h-pad*2);
 let svg=`<svg role="img" aria-label="原挂价、止损、目标与 Demo 行情" viewBox="0 0 ${w} ${h}">`;
 cs.forEach(([t,o,m,l,c],i)=>{
  const px=6+(i+.5)*dx,color=c>=o?'#3ed2af':'#ef758b',y=project(o),end=project(c);
  svg+=`<g stroke="${color}"><title>${time(t)}　开 ${o}　高 ${m}　低 ${l}　收 ${c}</title><path d="M${px} ${project(m)}V${project(l)}"/><path stroke-width="${Math.max(1,Math.min(10,dx*.66))}" d="M${px} ${y}V${end===y?y+.8:end}"/></g>`;
 });
 prices.sort((a,b)=>b[1]-a[1]);
 let prev=-30;
 prices.forEach(([label,value,color],i)=>{
  const y=project(value),ty=Math.min(h-9-17*(3-i),Math.max(y,prev+17));prev=ty;
  svg+=`<path stroke="${color}" stroke-opacity=".64" stroke-dasharray="4 4" d="M0 ${y}H${w-right}L${w-right+5} ${ty}"/><text x="${w-right+6}" y="${ty+4}" fill="${color}" font-size="${w<600?11:13}">${label} ${num(value,3)}</text>`;
 });
 el.innerHTML=svg+'</svg>';
}
async function chart(el,x){
 const file=el.dataset.chart;
 if(!/^k-[a-f0-9]{24}\.json$/.test(file)){el.textContent='等待分钟行情';return}
 try{
 const res=await fetch('data/'+file+'?v='+x.chartEnd,{cache:'no-store'});
 if(!res.ok)throw Error();
 const cs=await res.json();
 if(!Array.isArray(cs)||!cs.every(a=>a.length===6&&a.every(Number.isFinite)))throw Error();
 if(el.isConnected)draw(el,x,cs)
 }catch{el.textContent='图表暂时不可用'}
}
function summary(x,c){
 const r=x.review;
 const mode=c?c.rating:r.label;
 return `<summary><div class="lead">
 <div class="names"><b>${esc(x.symbol)}</b><span class="side ${x.side==='buy'?'up':'down'}">${x.side==='buy'?'多':'空'} · ${x.kind==='limit'?'限价':'突破'}</span>${pill(x.cycle)}</div>
 <div class="tags">${pill(mode,r.key?'good':r.label==='数据不足'?'warn':'')}${c?pill(r.label):''}${r.key?pnl(r.delta):''}</div></div>
 <div class="foot"><span>#${x.n} · ${time(x.start)} · ${x.backfill?'历史回放':'上线后'} · ${esc(x.iv)}</span><span>原挂 ${num(x.entry)}　·　${esc(x.actual)}　›</span></div>
 ${c?`<div class="vote">${routeNames[c.key]} · 支持 ${c.yes}　反对 ${c.no}　中性 ${c.flat}　覆盖 ${c.days} 天　累计验证 ${fmt(c.score)}R</div>`:''}</summary>`;
}
function render(){
 if(!doc)return;
 const opened=new Set([...document.querySelectorAll('#rows details[open]')].map(d=>+d.dataset.n));
 const cards=new Map(doc.cards.map(c=>[c.n,c])),rows=doc.rows;
 const review=x=>!!x.finished;
 const settled=rows.filter(review).length;
 const stats=[['已收录',rows.length,'历史回放 '+rows.filter(x=>x.backfill).length+' 笔'],['已结束',settled,'含观察及数据不足'],['正在跟踪',rows.length-settled,'含等待对账'],['入场经验卡',cards.size,'待人工评估 '+doc.cards.filter(c=>c.rating==='待人工评估').length+' 张']];
 $('stats').innerHTML=stats.map(([title,n,sub])=>`<div class="stat"><span>${title}</span><strong>${n}</strong><em>${sub}</em></div>`).join('');
 const group=rows.filter(x=>tab==='cards'?cards.has(x.n):tab==='tracking'?!review(x):review(x));
 opts('symbol','全部品种',rows.map(x=>x.symbol));opts('label','全部结论',group.map(x=>x.review.label));
 const filtered=group.filter(x=>(!$('symbol').value||x.symbol===$('symbol').value)&&(!$('label').value||x.review.label===$('label').value)&&(!$('range').value||x.backfill===($('range').value==='history')));
 $('desc').textContent='筛选结果 '+filtered.length+' 条　·　'+({review:'展开查看六种挂法。净差以原挂价为基准，仅供复盘。',tracking:'影子路线独立跟踪，不代表账户仍有持仓。',cards:'仅用上线后的独立样本验证，达标仍需人工评估。'})[tab];
 const nodes=filtered.slice(0,limit).map(x=>{
  const el=document.createElement('details');el.dataset.n=x.n;
  el.innerHTML=summary(x,cards.get(x.n))+'<div class="detail"></div>';
  el.ontoggle=()=>{if(el.open){el.querySelector('.detail').innerHTML=detail(x);chart(el.querySelector('.plot'),x)}};
  el.open=opened.has(x.n);return el;
 });
 $('rows').replaceChildren(...nodes);
 if(!filtered.length)$('rows').innerHTML='<div class="empty">'+(tab==='cards'&&!cards.size?'<b>还没有符合条件的入场经验</b>历史回放不发卡。上线后的挂单将按相同规则完成对照。':'<b>暂无匹配的记录</b>请切换筛选条件或稍后查看。')+'</div>';
 $('more').hidden=filtered.length<=limit;
 const m=$('missing');m.hidden=!doc.missing.length;
 m.firstElementChild.textContent='未纳入复盘的记录（'+doc.missing.length+'）';
 m.lastElementChild.innerHTML=doc.missing.map(v=>`<p>${esc(v.symbol)}　${time(v.start)}　${esc(v.why)}</p>`).join('');
}
async function refresh(){
 if(busy||document.hidden)return;
 busy=true;
 try{
 const r=await fetch('data/summary.json',{cache:'no-store'});if(!r.ok)throw Error();
 const j=await r.json(),next=JSON.stringify([j.rows,j.cards,j.missing]);
 doc=j;$('stamp').textContent='更新 '+time(j.updated,true).slice(-8);
 $('learning').textContent=j.learning?'仅复盘 · 运行中':'暂停采集';
 const issues=[...j.issues];if(Date.now()/1000-j.updated>120)issues.push('数据延迟，显示上次快照');
 $('note').textContent=issues.join('　');$('note').hidden=!issues.length;
 if(stamp!==next){render();stamp=next}
 }catch{$('note').textContent='暂时无法读取复盘数据，稍后自动重试。';$('note').hidden=false}
 finally{busy=false}
}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{
 tab=b.dataset.tab;document.querySelectorAll('nav button').forEach(t=>t.setAttribute('aria-pressed',String(t===b)));
 $('label').value='';limit=20;render();
});
['symbol','label','range'].forEach(k=>$(k).onchange=()=>{limit=20;render()});
$('more').onclick=()=>{limit+=20;render()};
document.addEventListener('visibilitychange',refresh);
refresh();setInterval(refresh,20000);
