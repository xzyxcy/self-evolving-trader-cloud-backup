// Current positions have their own time base. They never add to ledger totals.
(() => {
  const root=document.getElementById('accountExtras');
  if(!root)return;
  const fmt=(v,sign=false)=>Number.isFinite(v)?(sign&&v>0?'+':'')+v.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2}):'—';
  const time=t=>new Date(t).toLocaleTimeString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'});
  const style=document.createElement('style');
  style.textContent='#accountExtras{margin-bottom:14px}#accountExtras summary{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px;cursor:pointer;list-style:none;font-weight:600}#accountExtras summary::-webkit-details-marker{display:none}#accountExtras summary:after{content:"展开 ›";color:var(--mint);margin-left:auto;font-size:14px}#accountExtras details[open] summary:after{content:"收起 ⌃"}#accountExtras summary b{font:600 17px var(--mono)}#accountExtras .acrow{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(143px,100%),1fr));gap:12px;border-top:1px solid var(--line);margin-top:14px;padding:14px 0 4px}#accountExtras .acrow b{display:block;font:600 16px var(--mono);overflow-wrap:anywhere;margin-top:4px}#accountExtras .acnote{margin-top:12px;font-size:13px;color:var(--muted)}#accountExtras figure{margin:10px 0 0;color:var(--muted);font-size:13px}#accountExtras svg{display:block;width:100%;height:80px;margin:8px 0}#accountExtras .stale{color:#ffc877}@media(max-width:560px){#accountExtras .acrow{grid-template-columns:1fr 1fr}#accountExtras summary{font-size:14px;gap:6px 9px}#accountExtras summary b{font-size:15px}#accountExtras summary small{order:5;width:100%}}';
  document.head.append(style);
  root.innerHTML='<details class="card"><summary><span></span><b></b><small></small></summary><div class="acbody"></div></details>';
  const details=root.firstChild, body=details.lastChild;
  let snap=null,loading=false,failed=false;
  const el=(parent,tag,text,cls='')=>{const n=document.createElement(tag);n.textContent=text;n.className=cls;parent.append(n);return n};
  const tone=v=>v>0?'pos':v<0?'neg':'';
  function row(items){
    const line=el(body,'div','','acrow');
    for(const [name,value,amount] of items){
      const cell=el(line,'div','');
      el(cell,'small',name);el(cell,'b',value,tone(amount));
    }
  }
  function chart(points){
    if(points.length<2)return;
    const fig=el(body,'figure',''),left=points[0][0],right=points[points.length-1][0];
    const vals=points.map(p=>p[1]),min=Math.min(...vals),max=Math.max(...vals);
    el(fig,'figcaption','近 24 小时全账户权益（含浮动） · '+fmt(min)+' 至 '+fmt(max)+' USDT');
    const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg');
    svg.setAttribute('viewBox','0 0 800 80');svg.setAttribute('preserveAspectRatio','none');
    svg.setAttribute('role','img');svg.setAttribute('aria-label','账户权益变化');
    const path=document.createElementNS(ns,'path');
    const d=points.map(([t,v],i)=>((!i||t-points[i-1][0]>600000)?'M':'L')+(2+796*(t-left)/Math.max(1,right-left)).toFixed(1)+' '+(min===max?40:75-70*(v-min)/(max-min)).toFixed(1)).join(' ');
    path.setAttribute('d',d);path.setAttribute('fill','none');path.setAttribute('stroke','#5eead4');path.setAttribute('stroke-width','2');path.setAttribute('vector-effect','non-scaling-stroke');svg.append(path);fig.append(svg);
    el(fig,'small',time(left)+' — '+time(right)+' · 断线表示采样中断');
  }
  function paint(){
    const ctx=window.profitReport?.()||{},data=ctx.data,q=ctx.pulse,a=q?.account;
    if(!data?.configured||!a||q.mode!==data.mode||q.rev!==data.rev){root.hidden=true;return}
    const [title,val,status]=details.firstChild.children;
    const bal=a.balance||{}, stale=q.account_error||Date.now()-a.as_of>12000;
    title.textContent='账户权益';
    val.textContent=fmt(bal.totalMarginBalance)+' USDT';
    status.textContent=stale?'快照已延迟':time(a.as_of)+' · 全账户快照';
    status.className=stale?'stale':'';
    root.hidden=false;
    if(!details.open)return;
    body.replaceChildren();
    row([['合约钱包余额',fmt(bal.totalWalletBalance)],['可用余额',fmt(bal.availableBalance)],['快照浮动',fmt(bal.totalUnrealizedProfit,true),bal.totalUnrealizedProfit]]);
    if(snap?.mode===data.mode&&snap?.coverage_start===data.start)chart((snap.equity_curve||[]).filter(q=>Array.isArray(q)&&q.length===2&&q.every(Number.isFinite)));
    if(failed)el(body,'p','权益曲线读取失败','acnote');
  }
  async function load(){
    if(loading||document.hidden||!details.open)return;
    loading=true;
    try{
      const r=await fetch('/api/assets',{cache:'no-store',signal:AbortSignal.timeout(8500)});
      if(!r.ok)throw Error();
      snap=await r.json(); failed=false;
    }catch{failed=true;snap=null}
    finally{loading=false;paint()}
  }
  details.addEventListener('toggle',()=>{paint();load()});
  document.addEventListener('profit:render',paint);
  document.addEventListener('profit:pulse',paint);
  document.addEventListener('visibilitychange',load);setInterval(load,30000);
})();
