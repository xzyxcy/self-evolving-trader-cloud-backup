/* 两个页面共享行情快照。主图和量图按主周期对齐，大周期单独缩放。 */
(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const candle = b => ({time:b.time, open:b.open, high:b.high, low:b.low, close:b.close});
  const valid = b => b && [b.time,b.open,b.high,b.low,b.close].every(Number.isFinite);
  const nextBar = (b, bars) => valid(b) && (!bars.length || b.time > bars.at(-1).time) ? b : null;
  const signature = bars => JSON.stringify([bars.length, bars[0]?.time, bars.at(-1)]);
  const ema = bars => bars.filter(b => Number.isFinite(b.ema20)).map(b => ({time:b.time, value:b.ema20}));
  function higherLive(d, high, state, current) {
    const latest = nextBar(d.forming_h1, high);
    // 小时行情轮询较慢。只用同一小时内更新的 15 分钟行情补齐未收盘的柱，不改收盘历史。
    if (state.interval !== "15m" || state.high_interval !== "1h" || !current) return latest;
    const t = Math.floor(current.time / 3600) * 3600;
    if (t <= (high.at(-1)?.time ?? -1) || (latest && latest.time > t)) return latest;
    const parts = [...d.m15.slice(-3).filter(b => b.time >= t && b.time < current.time), current];
    const start = latest?.time === t ? latest : null;
    if (!start && (parts[0].time !== t || parts.some((b,i) => b.time !== t + i*900))) return null;
    const first = start || parts[0];
    return {time:t, open:first.open, close:current.close,
            high:Math.max(first.high,...parts.map(b=>b.high)), low:Math.min(first.low,...parts.map(b=>b.low))};
  }

  window.createTraderPanes = function({main, mainC, mainE, high, volume, candleOpts, colors, narrow}) {
    const pad=n=>String(n).padStart(2,"0");
    high.applyOptions({timeScale:{tickMarkFormatter:(t,kind)=>{
      const date=new Date(t*1000);
      // UTC 日界的刻度同时标明当地日期，避免跨天时只重复钟点。
      if (kind<=2) return pad(date.getMonth()+1)+"/"+pad(date.getDate());
      return pad(date.getHours())+":"+pad(date.getMinutes());
    }}});
    const highC = high.addCandlestickSeries(candleOpts);
    const highE = high.addLineSeries({color:colors.ema, lineWidth:2, priceLineVisible:false,
      lastValueVisible:false, crosshairMarkerVisible:false});
    const vol = volume.addHistogramSeries({priceFormat:{type:"volume"},priceLineVisible:false,lastValueVisible:false});
    const cvd = volume.addLineSeries({priceScaleId:"cvd",color:"#38bdf8",lineWidth:2,
      priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:true});
    const volBar = b => ({time:b.time,value:b.vol ?? b.tick_volume ?? 0,
      color:(b.close>=b.open ? colors.up : colors.down)+"99"});
    volume.priceScale("cvd").applyOptions({visible:false,scaleMargins:{top:.10,bottom:.10}});
    volume.applyOptions({handleScroll:false,handleScale:false,
      localization:{priceFormatter:n=> Math.abs(n)>=1e6 ? (n/1e6).toFixed(2)+"M" :
        Math.abs(n)>=1e3 ? (n/1e3).toFixed(2)+"K" : n.toFixed(2)}});
    const all = [mainC, mainE, highC, highE, vol, cvd];
    let baseKey="", highKey="", previousM=null, previousH=null, cvdSum=0, hasDelta=false;
    let baseCount=0, highCount=0, frame=0, needsHighFit=false, needsMainFit=false;
    function setText(id,text) {
      const el=byId(id);
      if (el.textContent!==text) el.textContent=text;
    }
    function sync(r = main.timeScale().getVisibleLogicalRange()) {
      if (r && baseCount && byId("volumeChart").clientWidth) volume.timeScale().setVisibleLogicalRange(r);
    }
    main.timeScale().subscribeVisibleLogicalRangeChange(sync);
    function fit(chart, count, bars, space) {
      chart.timeScale().setVisibleLogicalRange({from:Math.max(0,count-bars),to:count-1+space});
    }
    function layout() {
      if (frame) return;
      frame=requestAnimationFrame(()=>{
        frame=0;
        if (needsMainFit && baseCount && main.timeScale().width() && byId("volumePanel").parentElement.clientWidth) {
          fit(main,baseCount,narrow()?48:150,narrow()?4:14);
          needsMainFit=false;
        }
        if (needsHighFit && highCount && high.timeScale().width() && byId("h1Chart").clientWidth) {
          fit(high,highCount,narrow()?42:108,narrow()?4:8);
          needsHighFit=false;
        }
        sync();
      });
    }
    function latest() { needsMainFit=needsHighFit=true; layout(); }
    function reset() {
      baseKey=highKey=""; previousM=previousH=null;
      cvdSum=baseCount=highCount=0; hasDelta=false;
      all.forEach(series=>series.setData([]));
      setText("h1Status","等待行情"); setText("h1Average",""); setText("volumeTitle","成交量");
      needsMainFit=needsHighFit=true;
    }
    function labels(s) {
      const base=(s.interval||"").toUpperCase();
      setText("baseTag",base); setText("volumeTag",base);
      setText("highTag",(s.high_interval||"").toUpperCase());
    }
    function rows(d,s) {
      labels(s);
      const bars=d.m15, hh=Array.isArray(d.h1)?d.h1:[];
      const m=nextBar(d.forming,bars), h=higherLive(d,hh,s,m);
      const bKey=signature(bars), hKey=signature(hh);
      const reloadM=bKey!==baseKey || (previousM && (previousM.time!==m?.time || (Number.isFinite(previousM.delta) && !Number.isFinite(m?.delta))));
      const reloadH=hKey!==highKey || (previousH && previousH.time!==h?.time);
      const n=bars.length+(m?1:0), k=hh.length+(h?1:0);
      if (!baseCount && n) needsMainFit=true;
      if (!highCount && k) needsHighFit=true;
      baseCount=n; highCount=k;
      if (reloadM) {
        mainC.setData(bars.map(candle)); mainE.setData(ema(bars));
        vol.setData(bars.map(volBar));
        const points=[];
        cvdSum=0;
        for (const b of bars) if (Number.isFinite(b.delta)) points.push({time:b.time,value:cvdSum+=b.delta});
        hasDelta=points.length>0;
        cvd.setData(points);
        baseKey=bKey;
      }
      if (m) {
        mainC.update(candle(m)); vol.update(volBar(m));
        if (Number.isFinite(m.delta)) cvd.update({time:m.time,value:cvdSum+m.delta});
      }
      setText("volumeTitle",hasDelta || Number.isFinite(m?.delta) ? "成交量 · CVD" : "成交量");
      if (reloadH) {
        highC.setData(hh.map(candle)); highE.setData(ema(hh)); highKey=hKey;
      }
      const avg=hh.at(-1)?.ema20;
      let value=avg;
      if (h) {
        highC.update(candle(h));
        if (Number.isFinite(avg)) {
          value=avg+(h.close-avg)*2/21;
          highE.update({time:h.time,value});
        }
      }
      setText("h1Status",h?"形成中":hh.length?"已收盘":"等待行情");
      setText("h1Average",Number.isFinite(value)?value.toFixed(2):"");
      previousM=m; previousH=h;
      if (reloadM || reloadH || needsMainFit || needsHighFit) layout();
      return {current:m, changed:!!reloadM};
    }
    // 图表库会在首次绘制或展开后的下一帧才分配价格轴宽度。
    main.timeScale().subscribeSizeChange(layout);
    high.timeScale().subscribeSizeChange(layout);
    const resize=new ResizeObserver(layout);
    for (const id of ["h1Chart","volumeChart"]) resize.observe(byId(id));
    function remove() {
      resize.disconnect(); cancelAnimationFrame(frame);
      main.timeScale().unsubscribeSizeChange(layout);
      high.timeScale().unsubscribeSizeChange(layout);
      main.timeScale().unsubscribeVisibleLogicalRangeChange(sync);
      high.remove(); volume.remove();
    }
    return {rows,reset,labels,latest,layout,remove};
  };
})();
