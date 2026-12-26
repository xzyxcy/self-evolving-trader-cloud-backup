"""New entries only. No network I/O or position management here."""
import math

def reject(side, entry, stop, target, final, atr, cycle, low, high, cost_bps,
           *, minimum=3., cap=.15):
    if (side not in ('buy','sell') or not all(math.isfinite(x) and x>0
            for x in (entry,stop,target,final,atr,low,high)) or high<=low
            or not math.isfinite(cost_bps) or cost_bps<0 or not cycle):
        return "行情、交易参数或成本数据不可用"
    d=1 if side=='buy' else -1
    risk=d*(entry-stop)
    reward=d*(target-entry)
    eps=1e-10*max(entry,1.)
    if risk<=0 or d*(final-target)<-eps or reward<=0:
        return "方向与保护价格不一致"
    if reward+eps<minimum*atr:
        return f"第一目标不足 {minimum:g} ATR"
    if reward+eps<risk:
        return "第一目标低于 1R"
    if cycle=='震荡区间':
        edge=high if d==1 else low
        if d*(edge-target)<-eps:
            return f"震荡区间盈利空间不足，第一目标越过近20根边界 {edge:g}"
    fraction=entry*cost_bps/10000/risk
    if fraction>cap+1e-10:
        return f"预计往返成本 {fraction:.3f}R 超过 {cap:g}R"
    return ""
