"""Six isolated entry simulations on closed 1m Demo candles. No I/O."""
import math
from decimal import Decimal, ROUND_FLOOR,ROUND_CEILING
from collections import Counter
ROUTES=('original','closer02','closer04','dynamic','extend','skip')
ALT=ROUTES[1:4]
RULES={'version':1,'wait':6,'hold':80,'extra':3,'change':[3,5],'min_atr':3.,'cost_cap':.15,
       'min_stop':.005,'min_sl_atr':2.5,'max_sl_atr':10.,'tp_fraction':.5,'card_min':.5,'vote_min':.25}
def sign(x):return 1 if x['side']=='buy' else -1
def rounding(px,tick,up):
    t=Decimal(str(tick))
    return float((Decimal(str(px))/t).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*t)
def move(x,p,spot,amount):
    # Round toward the old price, never beyond 80% or across the market.
    side=sign(x)*(1 if x['kind']=='limit' else -1)
    if (spot-p)*side<=0:return None
    dist=min(abs(spot-p)*.8,amount*x['atr'])
    q=rounding(round(p+side*dist,12),x['tick'],side<0)
    return q if (q-p)*side>0 and (spot-q)*side>0 else None
def guard(x,p):
    r=x['rules']
    if x['kind']=='stop' and x['cycle']=='震荡区间':return '震荡区间排除突破单'
    if not p:return '按价格精度无有效改动'
    a=x['atr'];d=sign(x);risk=(p-x['sl'])*d;reward=(x['tp1']-p)*d
    if risk<=0 or d*(x['tp2']-x['tp1'])<0:return '方向或退出价无效'
    if risk+1e-9<p*r['min_stop'] or risk+x['tick']+1e-9<a*r['min_sl_atr'] or risk>a*r['max_sl_atr']+1e-9:return '止损距离越界'
    if reward+1e-9<a*r['min_atr']:return '第一目标不足 3 ATR'
    if reward+1e-9<risk:return '第一目标不足 1R'
    if p*x['cost']/10000>risk*r['cost_cap']+1e-9:return '成本超过 0.15R'
    return ''
def sizing(x,p):
    if not x.get('qty'):return None
    q=x['qty']*min(abs(x['entry']-x['sl'])/abs(p-x['sl']),x['entry']/p)
    return rounding(round(q,11),x['lot'],False)
def path(x,route,bars,until):
    """All times UTC seconds. A minute candle is observed only at its close."""
    d=sign(x);p=x['entry'];start=x['start'];r=x['rules']
    row=dict(route=route,price=p,changes=[],status='等待成交',r=None)
    def done(label,t,value=None):
        row.update(status=label,end=t,r=value)
        return row
    if route=='skip':
        row['price']=None
        return done('不参与',start,0.)
    stop=x['kind']=='stop'
    if route in ('closer02','closer04'):
        p=move(x,p,x['spot'],.2 if route=='closer02' else .4)
        row['price']=p
    def check():
        reason=guard(x,p)
        if reason:return reason
        row['size']=sizing(x,p)
        if row['size'] is not None and (row['size']<x['minimum'] or row['size']*p<x['notional']-1e-9):return '数量或名义金额不足'
        return ''
    why=check()
    if why:
        row['reason']=why
        return done('风控排除',start)
    wait=(x['expires']+r['extra']*x['sec'] if route=='extend' else x.get('cancel_at',x['expires']))
    row['expiry']=wait
    fill=None;half=False;sl=x['sl'];tp1=x['tp1'];tp2=x['tp2'];fraction=r['tp_fraction']
    def close(t,px,reason):
        avg=tp1*fraction+px*(1-fraction) if half else px
        risk=abs(fill-sl)
        units=row.get('size')
        # Freeze all-in expected friction from this signal, not today's fee setting.
        drag=fill*x['cost']/10000
        pnl=(avg-fill)*d-drag
        row.update(exit=px,gross_r=round((avg-fill)*d/risk,6),cost_r=round(drag/risk,6),
                   risk=round(risk,9),risk_u=round(risk*units,6) if units else None,
                   net_u=round(pnl*units,6) if units else None)
        return done(reason,t,round(pnl/risk,6))
    cursor=start//60*60
    while cursor+60<=until:
        t=cursor;cursor+=60
        if fill is None and t>=wait:return done('未成交',wait,0.)
        if t not in bars:return done('行情缺口',t)
        o,h,l,c=bars[t]
        if not (all(math.isfinite(z)and z>0 for z in (o,h,l,c)) and l<=min(o,c)<=max(o,c)<=h):return done('行情缺口',t)
        lo,hi=(l,h) if d==1 else (h,l)
        if fill is None:
            touched=(hi-p)*d>=0 if stop else (lo-p)*d<=0
            if t<start or cursor>wait:
                if touched:return done('首分钟顺序不明' if t<start else '撤单分钟顺序不明',cursor)
                continue
            if touched and not stop and (lo-p)*d==0:
                return done('触价未穿透',cursor)
            if touched:
                fill=(max(o,p) if d==1 else min(o,p)) if stop else p
                if guard(x,fill):
                    row['reason']='跳空后超出原风控'
                    return done('执行不确定',cursor)
                row.update(filled=cursor,basis=fill,status='持仓推演')
                if stop and (lo-sl)*d<=0 or not stop and (hi-tp1)*d>=0:
                    return done('同分钟顺序不明',cursor)
            elif cursor>=wait:
                return done('未成交',cursor,0.)
            elif route=='dynamic' and cursor-x['signal'] in [n*x['sec'] for n in r['change']]:
                q=move(x,p,c,.2)
                row['changes'].append(dict(at=cursor,price=q))
                p=q;row['price']=q
                why=check()
                if why:
                    row['reason']=why
                    return done('风控排除',cursor)
                continue
            else:continue
        protect=fill if half else sl
        target=tp2 if half else tp1
        down=(lo-protect)*d<=0
        up=(hi-target)*d>=0
        if down and up:return done('同分钟顺序不明',cursor)
        if down:
            px=protect if (o-protect)*d>=0 else o
            return close(cursor,px,'保本退出' if half and px==fill else '止损')
        if up:
            if half:return close(cursor,tp2,'双目标')
            if (lo-fill)*d<=0:return done('同分钟顺序不明',cursor)
            half=True;row['partial']=cursor;row['status']='已模拟减半'
            if (hi-tp2)*d>=0:return close(cursor,tp2,'双目标')
        if cursor>=row['filled']+r['hold']*x['sec']:return close(cursor,c,'持有到期')
    return row

def classify(x,rows):
    a={r['route']:r for r in rows}
    def result(label,reason='',key=None):
        out=dict(label=label,why=reason)
        if key:
            delta=round(a[key]['r']-a['original']['r'],6)
            out.update(key=key,delta=delta,stance='主动' if label in ('错过盈利','撤单过早') else '谨慎')
        return out
    if set(a)!=set(ROUTES) or len(rows)!=6:return result('数据不足','分支不完整')
    if any(not r.get('end') for r in rows):return result('跟踪中')
    base=a['original'];ext=a['extend']
    if not x.get('terminal'):return result('等待对账')
    if x.get('problem'):return result('只观察',x['problem'])
    if x.get('actual')=='部分成交':return result('只观察','部分成交不能按全量模拟发卡')
    if x.get('actual') not in ('未成交','全成交'):return result('数据不足','原单回报不足')
    if any(r['r'] is None and r['status']!='风控排除' or r['r'] is not None and not math.isfinite(r['r']) for r in rows):
        return result('数据不足','行情缺口或触价顺序无法确认')
    if base['r'] is None or ext['r'] is None:return result('只观察','原结构未通过复核')
    if bool(base.get('filled'))!=(x['actual']=='全成交'):return result('只观察','原方案与 Demo 成交不一致')
    if base.get('filled') and (not x.get('fill_time') or not 0<base['filled']-x['fill_time']<=60):
        return result('只观察','原方案与回报时间不一致')
    threshold=x['rules']['card_min']
    if not base.get('filled') and ext.get('filled') and abs(ext['r'])>=threshold:
        return result('撤单过早' if ext['r']>0 else '正确撤单','', 'extend')
    distinct={}
    for k in ALT:
        v=a[k]
        if v['r'] is not None and v.get('filled') and v['price']!=base['price']:
            other=distinct.get(v['price'])
            if other and other['r']!=v['r']:return result('只观察','相同价格在不同时点结果不同')
            distinct.setdefault(v['price'],v)
    if len(distinct)<2:return result('只观察','不足两个不同的有效改价')
    diff=lambda v:v['r']-base['r']
    good=[v for v in distinct.values() if diff(v)>=threshold]
    bad=[v for v in distinct.values() if diff(v)<=-threshold]
    if not base.get('filled'):
        if len(good)>=2 and not bad:return result('错过盈利','',good[0]['route'])
        if len(bad)>=2 and not good:return result('避开亏损','',bad[0]['route'])
    elif base['r']>0 and len(bad)>=2 and not good:return result('原价更优','',bad[0]['route'])
    elif base['r']<=-threshold and all(v.get('filled') and v['r']<=-threshold for v in (a[k] for k in ALT) if v['r'] is not None):
        return result('不宜参与','','skip')
    return result('只观察','差异不足或方向不一致')

def similar(a,b):
    if any(a[k]!=b[k] for k in ('symbol','iv','side','kind','cycle','rules')):return False
    def f(x):
        risk=abs(x['entry']-x['sl'])
        return (abs(x['entry']-x['spot'])/x['atr'],risk/x['atr'],x['entry']*x['cost']/10000/risk)
    return all(abs(z-y)<=cap for z,y,cap in zip(f(a),f(b),(.5,1.,.05)))
def rating(c):
    y,n,v=c['yes'],c['no'],c['score']
    if n-y>=6:return '归档'
    if n-y>=3:return '暂停'
    if n and (n>=y or v<=0):return '有争议'
    if y>=20 and y>=3*n and v>=1 and c['days']>=10:return '待人工评估'
    return '有支持' if y else '新案例'
def evidence(cases):
    # Recompute from immutable results. Only opportunities born after source completion.
    ordered=sorted(cases,key=lambda a:(a['start'],a['id']))
    cards=[]
    for x in ordered:
        outcome=x['review']
        if not outcome.get('key') or x.get('backfill'):continue
        k=outcome['key']
        c=dict(id=x['id'],key=k,yes=0,no=0,flat=0,score=0.,days=0,votes=[])
        until=x['finished'];seen=set()
        for z in ordered:
            if z['start']<=until or z.get('backfill') or not similar(x,z):continue
            if z['review']['label'] in ('跟踪中','等待对账'):break
            until=max(until,z['finished'])
            if z['review'].get('why') not in ('','差异不足或方向不一致','不足两个不同的有效改价'):continue
            routes={r['route']:r for r in z['routes']}
            if routes[k]['r'] is None or k=='dynamic' and not routes[k]['changes']:continue
            delta=(routes[k]['r']-routes['original']['r'])*(1 if outcome['delta']>0 else -1)
            c['votes'].append([z['id'],round(delta,6)])
            c['score']=round(c['score']+delta,6)
            if abs(round(delta,6))<x['rules']['vote_min']:c['flat']+=1
            else:
                c['yes' if delta>0 else 'no']+=1
                seen.add((z['start']+28800)//86400)
            if c['no']-c['yes']>=6:break
        c['days']=len(seen);c['rating']=rating(c)
        cards.append(c)
    return cards
