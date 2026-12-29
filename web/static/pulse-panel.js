(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const panel = byId('rtPanel'), list = byId('rtPositions');
  const periods = {all:'已覆盖时段',day:'今日',month:'本月',year:'本年'};
  const labels = {live:'实时更新',snapshot:'快照更新',pending:'成交待入账',stale:'数据已过期',loading:'同步中'};
  const compactNotice = window.matchMedia('(max-width: 540px)');
  const valid = Number.isFinite;
  const zone = 8 * 3600000;
  function time(value, now) {
    if (!valid(value) || value <= 0 || value > 8640000000000) return '—';
    const iso = new Date(value+zone).toISOString();
    return (Math.floor((now+zone)/86400000) === Math.floor((value+zone)/86400000)
      ? '' : iso.slice(5,10)+' ') + iso.slice(11,19);
  }
  function text(node,value) {
    if (node.textContent !== value) node.textContent = value;
  }
  function usd(node,value) {
    const n = valid(value) ? Number(value.toFixed(8)) : null;
    const dp = n && Math.abs(n)<0.01 ? Math.min(8,Math.ceil(-Math.log10(Math.abs(n)))+1) : 2;
    text(node,n === null ? '—' : (n>0?'+':'')+n.toFixed(dp));
    node.classList.toggle('pos',n>0);
    node.classList.toggle('neg',n<0);
  }
  function message(id, value) {
    const node=byId(id);
    text(node,value);
    node.hidden=!value;
  }
  function newRow(){
    const row=document.createElement('div');
    row.className='rt-row';
    row.innerHTML='<div class="rt-market"><b></b><span></span></div>'+
      '<div class="rt-size"><small>剩仓数量</small><b></b></div>'+
      '<div class="rt-mark"><small>标记价 <time></time></small><b></b></div>'+
      '<div class="rt-booked"><small>已落袋 · 费前</small><b></b></div>'+
      '<div class="rt-pnl"><small>当前浮盈</small><b></b></div>';
    list.append(row);
    return row;
  }
  function position(row,pos,now) {
    const [market,qty,mark,booked,pnl]=row.children;
    text(market.firstElementChild,pos.symbol || '—');
    text(market.lastElementChild,pos.side==='long'?'多':pos.side==='short'?'空':'—');
    market.lastElementChild.className=pos.side==='long'?'pos':pos.side==='short'?'neg':'';
    text(qty.lastElementChild,valid(pos.quantity)?String(Math.abs(pos.quantity)):'—');
    text(mark.lastElementChild,valid(pos.mark)?String(pos.mark):'—');
    text(mark.querySelector('time'),time(pos.mark_at,now));
    usd(booked.lastElementChild,pos.booked);
    usd(pnl.lastElementChild,pos.pnl);
  }
  window.drawPulse = function drawPulse({
    status='loading',symbol,period='all',net,floating,total,asOf,tick,now=Date.now(),
    positions=[],pending=false,streaming=false
  }={}) {
    const state=status==='stale'?'stale':pending||status==='pending'?'pending':
      status==='live'?(streaming?'live':'snapshot'):'loading';
    const ready=state==='live'||state==='snapshot';
    const rows=Array.isArray(positions)&&state!=='loading'?positions:[];
    const scope=periods[period]||periods.all;
    panel.dataset.state=state;
    text(byId('rtStatus'),labels[state]);
    text(byId('rtTick'),time(tick,now));
    text(byId('rtAsOf'),time(asOf,now));
    text(byId('rtScope'),scope+'已结算净额');
    usd(byId('rtTotal'),ready?total:null);
    usd(byId('rtNet'),net);
    usd(byId('rtFloating'),state==='loading'?null:floating);
    const hints=compactNotice.matches?{
      pending:'核对中，暂不合计',
      stale:'上次持仓，暂不合计',
      snapshot:'推送恢复后自动切回实时更新',
      loading:'正在同步流水和持仓…'
    }:{
      pending:'新成交正在核对仓位与账本。已平部分待入账，暂不合计。',
      stale:'数据已过期，暂不合计。下方持仓为最近一次同步结果。',
      snapshot:'当前使用账户快照，行情推送恢复后自动切回实时更新。',
      loading:'正在同步账户流水和持仓…'
    };
    message('rtNotice',hints[state]||'');
    text(byId('rtFormula'),(symbol?symbol+' · ':'')+scope+'净流水 + 当前全部浮盈。浮盈从开仓起计算，合计不代表期间权益变化。');
    while(list.childElementCount>rows.length)list.lastElementChild.remove();
    rows.forEach((p,i)=>position(list.children[i]||newRow(),p,now));
    message('rtEmpty',ready&&!rows.length?(symbol?symbol+' 暂无持仓':'当前暂无持仓'):'');
    byId('rtBookedNote').hidden=!rows.length;
  };
})();
