"""Opt-in Demo selector. Only the owner's independently reviewed snapshot is an input.
The existing mixed library is never opened. No promotions, writes to cards, or model calls.
"""
from __future__ import annotations
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import math
import os
import re
import time
from . import cards as old, config as C, data as D, entry_policy, llm, rules
from .market_facts import check_entry_guardrails

NOTE = ("【自产历史数据·正反配对】比例不代表胜率。正例核对条件，反例识别失效风险。"
        "不得照搬亏损操作或历史价位。仅结构案例不能推断方向。按当前已收盘行情和原纪律独立判断，允许观望。")
HEADER = "【历史案例：按动作相对不动的模拟净差评估，不把整局盈亏归给单步。旧例贡献未知；各步净差不可相加，也不保证重现。】\n"
END = "【配对案例结束】"
MARK = "[自产#"
EMPTY = (NOTE, END, MARK, HEADER, "[例1 ")
FIELDS = ("action", "side", "entry", "sl", "tp1", "tp2")


class Rejected(RuntimeError):
    pass


def sha(x):
    if not isinstance(x, bytes):
        x = json.dumps(x, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(x).hexdigest()


def finite(v):
    return type(v) in (float, int) and math.isfinite(v)


def read_file(root, name):
    p = root / name
    if p.resolve() != p or p.stat().st_size > 32 * 1024 * 1024:
        raise Rejected("来源路径异常或文件过大")
    return p.read_bytes()


@dataclass(frozen=True)
class Query:
    owner: str
    symbol: str
    interval: str
    cycle: str
    stage: str
    t: int
    start: int
    episode: str
    facts: dict
    context: dict
    streak: int = 1
    from_range: bool = False
    max_total: int = 12
    max_win: int = 6
    max_loss: int = 6
    max_own: int = 12
    max_bytes: int = 24000
    structural: bool = False


def revocations(path):
    values = json.loads(read_file(path.parent,path.name))
    if not isinstance(values,list) or not all(isinstance(x,str) for x in values):
        raise Rejected("撤销列表无效")
    return set(values)


def validate_snapshot(doc, owner, strict):
    if doc.get("version") != 1 or doc.get("owner") != owner or not isinstance(doc.get("rows"),list):
        raise Rejected("审核库无法验证")
    if strict or "digest" in doc:
        if (doc.get("rules") != "demo-episode-v1" or
                doc.get("digest") != sha({k:v for k,v in doc.items() if k!="digest"})):
            raise Rejected("审核库摘要不一致")
    return doc


def read_snapshot(path, owner):
    return validate_snapshot(json.loads(read_file(path.parent,path.name)),owner,True)


def evidence(row, q, root, *, publication_check=True):
    """Join the two audit decisions to the same sealed content and the closed episode."""
    c = row["card"]
    m = c["meta"]
    ep = m["episode"]
    if (row.get("origin") != "self" or row.get("owner") != q.owner or
            row.get("strategy") != "cloud-p0" or not re.fullmatch(r"live_(?:m\d+_)?\d+", ep)):
        return "source"
    if (not isinstance(row.get("trade"),str) or not isinstance(c.get("card_id"),str)
            or not c["card_id"].strip() or not row["trade"].strip()):
        return "untraceable"
    if (row.get("revoked") is not False or row.get("applied") is not True or
            row.get("filled") is not True or not row.get("trade") or not c.get("card_id")):
        return "unsettled_or_revoked"
    r1, r2 = row.get("review") or {}, row.get("second") or {}
    binding = sha({k:v for k,v in row.items() if k not in ("review", "second")})
    if (str(r1.get("by")).strip().casefold() == str(r2.get("by")).strip().casefold()
            or any(not isinstance(a.get("by"),str) or not a["by"].strip() or a.get("status") != "approved"
            or a.get("sha256") != binding for a in (r1,r2))):
        return "missing_review"
    start, end = m["real_time_start"], m["end_time"]
    times = [start, m["decision_time"], end, row["settled_at"], r1["at"], r2["at"], row["published"]]
    ordered = r1["at"] < r2["at"]
    if "at_ns" in r1 or "at_ns" in r2:
        ordered = (all(type(r.get("at_ns")) is int and r["at_ns"]//1_000_000_000 == r["at"]
                       for r in (r1,r2)) and r1["at_ns"] < r2["at_ns"])
    if (any(type(t) is not int or t <= 0 for t in times) or sorted(times) != times or
            r1["at"] <= row["settled_at"] or not ordered or (publication_check and row["published"] >= q.t) or end >= min(q.t, q.start) or
            not finite(row["expires"]) or row["expires"] <= max(q.t, int(time.time())) or
            ep == q.episode or not D.is_train(start) or not D.is_train(end) or old._overlaps(c, q.start)):
        return "time"
    if not (c["cycle"] == q.cycle in C.CYCLES and row["stage"] == q.stage and
            row["high_interval"] == C.TF_PAIR[q.interval] and
            all(old._card_tag(c,k) == v and c.get(k,v) == v for k,v in
                (("symbol",q.symbol),("interval",q.interval),("source","binance")))):
        return "scene"
    raw = read_file(root, "episodes_live/"+ep+".json")
    if sha(raw) != row.get("episode_sha256"):
        return "episode_hash"
    e = json.loads(raw)
    if (e.get("episode_id") != ep or e.get("symbol") != q.symbol or
            e.get("meta",{}).get("interval") != q.interval or e["meta"].get("source") != "binance_live"
            or e.get("real_time_start") != start or e["meta"].get("forced_key_rotation")
            or not finite(e.get("result_R")) or not finite(c["result"].get("R"))
            or round(e["result_R"],4) != c["result"]["R"] or not e.get("outcome")
            or e["outcome"] != c["result"].get("outcome")):
        return "settlement"
    steps = e["steps"]
    matches = [s for s in steps if s.get("bar_index") == m["bar_index"] and
               (s.get("extra") or {}).get("applied") is True and s.get("decision")]
    if (len(matches) != 1 or not any((s.get("decision") or {}).get("action") == "filled" for s in steps)
            or max(s["t"] for s in steps if "bar_index" in s) + C.TF_SECONDS[q.interval] > end):
        return "untraceable"
    step = matches[0]
    d = c["decision"]
    trace = step["extra"].get("trace") or {}
    phrases = {"open":"空仓，无挂单。", "pending":"挂单: ", "manage":"持仓: "}
    if ("【当前持仓/挂单状态】\n"+phrases[q.stage] not in trace.get("user","")
            or step["t"]+C.TF_SECONDS[q.interval] != m["decision_time"]
            or not row.get("original") or llm.extract_json(trace["raw_output"]) != row["original"]
            or any(step["decision"].get(k) != d[k] or row["executed"].get(k) != d[k] for k in FIELDS)
            or step["extra"].get("counterfactual") != c.get("counterfactual")):
        return "action_evidence"
    if d["action"] in ("place_stop","place_limit"):
        # A later fill after a cancel/replacement is not a fill of this order.
        after=steps[steps.index(step)+1:]
        first=next((s for s in after if (s.get("decision") or {}).get("action")=="filled"
                    or (s.get("extra") or {}).get("applied") is True),None)
        if (not first or first["decision"]["action"]!="filled" or
                (first.get("position") or {}).get("side")!=d["side"]):
            return "unfilled_entry"
    return ""


def eligible_action(row, q):
    c = row["card"]
    d = c["decision"]
    a, side = d["action"], d["side"]
    if q.stage == "manage":
        return a == "modify" and C.ALLOW_MODIFY
    if a == "cancel":
        return q.stage == "pending"
    if (a not in ("place_limit","place_stop") or side not in ("buy","sell") or
            old._is_dirty_for_decide(c)):
        return False
    p = c.get("pa_facts") or {}
    h = q.facts
    if not (p.get("valid") and p.get("htf_available") and h.get("valid") and h.get("htf_available")):
        return False
    if (not finite(row.get("costs_bps")) or row["costs_bps"]<0 or
            p.get("htf_dir") not in ("bull","bear","flat") or h.get("htf_dir") not in ("bull","bear","flat")):
        return False
    if C.GUARD_REQUIRE_HTF_EMA and h["htf_dir"] == ("bear" if side=="buy" else "bull"):
        return False
    if a=="place_stop" and q.from_range and q.streak<C.GUARD_CYCLE_CONFIRM_BARS:
        return False
    entry, sl, first, last = (d[k] for k in FIELDS[2:])
    if not all(finite(n) and n>0 for n in (entry,sl,first,last,p["atr"])):
        return False
    # Recheck the old setup on its own scale and the live directional constraints
    # on the current scale. No historical absolute price is used as a live order.
    if not finite(h.get("atr")) or h["atr"]<=0 or not finite(p.get("atr")) or p["atr"]<=0:
        return False
    live_entry=h["close"]+(entry-p["close"])*h["atr"]/p["atr"]
    live_sl=live_entry+(sl-entry)*h["atr"]/p["atr"]
    if not 0<live_entry or not 0<live_sl or check_entry_guardrails(
            a,side,live_entry,live_sl,q.cycle,h,cycle_streak=q.streak,prev_was_range=q.from_range):
        return False
    if check_entry_guardrails(a,side,entry,sl,q.cycle,p,cost_bps_roundtrip=row["costs_bps"]):
        return False
    try:
        prices = rules.enforce(side,entry,sl,first,last,atr=p["atr"],cycle=q.cycle)
    except rules.RuleError:
        return False
    return tuple(prices)==(sl,first,last) and not entry_policy.reject(
        side,entry,sl,first,last,p["atr"],q.cycle,p["low_20"],p["high_20"],
        row["costs_bps"],minimum=max(3.,C.MIN_TP1_ATR))


def rank(c, query, t):
    credit = int(old.action_credit(c) is not None)
    mag = math.log1p(min(abs(old.selection_score(c)),10.))
    rec = old._recency_weight(c,t)
    if not query:
        return (credit, mag*rec)
    f = old.features(c.get("market_context"),c.get("pa_facts"))
    return (.60*(old.similarity(query,f) if f else 0.) + .25*mag/2.4 + .15*rec + .08*credit,)


def unique(items, reasons):
    # Transitive components, even if different records share different keys.
    parent = list(range(len(items)))
    keys = {}
    def find(i):
        while parent[i]!=i:
            parent[i]=parent[parent[i]]
            i=parent[i]
        return i
    for i,(_,_,_,_,row) in enumerate(items):
        c=row["card"]
        m=c["meta"]
        ids=[("id",c["card_id"]),("episode",m["episode"]),("trade",row["trade"]),
             ("window",c["symbol"],m["real_time_start"])]
        if c.get("bars") and c.get("h1_bars"):
            ids.append(("bars",sha([c["bars"],c["h1_bars"]])))
        for key in ids:
            if key[-1]:
                parent[find(i)]=find(keys.setdefault(key,i))
    groups=defaultdict(list)
    for i,item in enumerate(items):
        groups[find(i)].append(item)
    out=[]
    for group in groups.values():
        if len({(v[1],v[2]) for v in group})!=1:
            reasons["label_conflict"]+=len(group)
        else:
            out.append(group[0])
            reasons["duplicate"]+=len(group)-1
    return out


def render(row, basis, sign, kind):
    c=row["card"]
    pa=c["pa_facts"]
    # Only bounded, typed data, never raw historical prompts or instructions.
    f={k:pa[k] for k in ("ema_cross_20","overlap_5","sig_bar_range_atr","vol_expand_ratio")}
    if not all(finite(v) for v in f.values()):
        raise ValueError("invalid facts")
    tag="正例" if sign>0 else "反例"
    label="动作改善" if sign>0 else "动作恶化"
    if basis=="episode":
        label="整局结果，动作贡献未知"
    if kind=="structure":
        label="仅结构比较"
        vols=[float(b.split(",")[5]) for b in c["bars"].split(";") if b]
        if not vols or any(not finite(v) or v<0 for v in vols) or not sum(vols):
            raise ValueError("invalid history")
        f["相对量"]=round(vols[-1]*len(vols)/sum(vols),4)
    else:
        d=c["decision"]
        if d["side"] not in ("buy","sell","") or not all(finite(d[k]) for k in FIELDS[2:]):
            raise ValueError("invalid price")
        f["当时动作"]={k:d[k] for k in FIELDS}
        f["动作ΔR" if basis=="delta" else "整局R"]=old.selection_score(c)
        f["整局R"]=c["result"]["R"]
        f["当时方向"]=pa["htf_dir"] if pa["htf_dir"] in ("bull","bear","flat") else "flat"
    return f"{MARK}{sha([c['card_id'],sha(c)])[:20]} {tag} {label}] "+json.dumps(f,ensure_ascii=False,separators=(',',':'),allow_nan=False)


def best(items, cap, budget):
    # Among maximum-cardinality solutions choose the lexicographically best
    # original rank sequence. Check the cheapest feasible suffix at each step.
    costs=[len(x[5].encode())+1 for x in items]
    suffix=[None]*(len(items)+1)
    suffix[-1]={1:[],-1:[]}
    for i in range(len(items)-1,-1,-1):
        s=items[i][1]
        suffix[i]={**suffix[i+1],s:sorted(suffix[i+1][s]+[costs[i]])[:cap]}
    def fits(i,need,left):
        return all(len(suffix[i][s])>=n for s,n in need.items()) and sum(
            sum(suffix[i][s][:n])for s,n in need.items())<=left
    for count in range(cap,0,-1):
        need={1:count,-1:count}
        if not fits(0,need,budget):
            continue
        taken=[]
        for i,x in enumerate(items):
            s=x[1]
            if need[s] and fits(i+1,{**need,s:need[s]-1},budget-costs[i]):
                need[s]-=1
                budget-=costs[i]
                taken.append(x)
        assert not any(need.values())
        return taken
    return []


def select(root, q, seen=False):
    cap=min(6, C.CARDS_PER_SIDE,q.max_win,q.max_loss,q.max_total//2,q.max_own//2)
    report=dict(scope=sha(q.owner)[:12],stage=q.stage,symbol=q.symbol,tf=q.interval,
                high=C.TF_PAIR[q.interval],cycle=q.cycle,t=q.t,source="self",
                kind="none",n=0,total=0,before=[0,0],eligible=[0,0],unique=[0,0],
                counts={"self":0,"author":0,"replay":0},fingerprint=None,reasons=Counter())
    reasons=report["reasons"]
    if cap<=0 or q.max_bytes<=0:
        reasons["disabled"]=1
        return "",report
    name="knowledge/paired/"+sha(q.owner)+"/approved.json"
    try:
        raw=read_file(root,name)
    except FileNotFoundError:
        if seen:
            raise Rejected("已用审核库消失")
        reasons["unconfigured"]=1
        return "",report
    report["fingerprint"]=sha(raw)
    strict=(root/"data"/"paired_audit"/"ENABLED").is_file()
    doc=validate_snapshot(json.loads(raw),q.owner,strict)
    if strict:
        status=root/"data"/"paired_audit"/(sha(q.owner)+".status.json")
        if status.exists() and json.loads(read_file(status.parent,status.name)).get("ok") is not True:
            raise Rejected("后台审核故障")
    revoked=(root/name).with_name("revoked.json")
    deny=revocations(revoked) if revoked.exists() else set()
    rows=doc["rows"]
    report["total"]=len(rows)
    items=[]
    query=old.features(q.context,q.facts)
    for row in rows:
        try:
            c=row["card"]
            if row.get("origin")!="self" or row.get("owner")!=q.owner:
                reasons["source"]+=1
                continue
            if c.get("card_id") in deny:
                reasons["revoked"]+=1
                continue
            v=old.selection_score(c)
            if not finite(v) or C.CARD_LOSS_R<=v<=C.CARD_WIN_R:
                reasons["neutral"]+=1
                continue
            sign=1 if v>C.CARD_WIN_R else -1
            report["before"][sign<0]+=1
            why=evidence(row,q,root)
            if why:
                reasons[why]+=1
                continue
            basis="delta" if old.action_credit(c) is not None else "episode"
            if (basis=="delta" and abs(v)<C.CARD_MIN_ABS_DELTA_R) or (
                    basis=="episode" and (c.get("fmt",2)>=3 or (c.get("counterfactual") or {}).get("delta_R") is not None)):
                reasons["weak_or_invalid"]+=1
                continue
            if eligible_action(row,q):
                kind="action"
            elif q.structural and q.stage=="open" and c["decision"]["action"] in ("place_limit","place_stop"):
                kind="structure"
            else:
                reasons["action"]+=1
                continue
            report["eligible"][sign<0]+=1
            items.append((rank(c,query,q.start),sign,basis,kind,row))
        except (ValueError,KeyError,TypeError,IndexError,AttributeError,OverflowError,OSError):
            reasons["invalid"]+=1
    items.sort(key=lambda i:sha(i[4]))
    items.sort(key=lambda i:i[0],reverse=True)
    groups=defaultdict(list)
    for i,x in enumerate(unique(items,reasons)):
        try:
            line=render(x[4],x[2],x[1],x[3])
        except (ValueError,KeyError,TypeError,IndexError,AttributeError):
            reasons["render"]+=1
            continue
        report["unique"][x[1]<0]+=1
        groups[x[3],x[2]].append((i,*x[1:],line))
    for kind in ("action","structure"):
        budget=q.max_bytes-len((NOTE+"\n"+END).encode())
        options=[best(groups[kind,b],cap,budget)for b in ("delta","episode")]
        chosen=min(options,key=lambda xs:(-len(xs),[x[0] for x in xs]))
        if not chosen:
            continue
        lines=[x[5] for x in chosen]
        n=len(lines)//2
        text="\n".join([NOTE,*lines,END])
        if (not 0<n<=cap or len(text.encode())>q.max_bytes or len(set(lines))!=2*n or
                any(sum(x[1]==s for x in chosen)!=n for s in (1,-1))):
            raise Rejected("配对结果异常")
        report.update(kind=kind,basis=chosen[0][2],n=n)
        report["counts"]["self"]=2*n
        return text,report
    reasons["no_pair_or_budget"]+=1
    return "",report


class Pairing:
    """Per engine. No shared candidate or rendered-text cache. Recheck every send."""
    def __init__(self, engine):
        self.engine=engine
        self.root=C.ROOT.resolve()
        self.owner=engine._shadow_owner()
        if not self.owner:
            raise Rejected("没有确定的账户范围")
        self.marker=self.root/"data"/"paired_audit"/(sha(self.owner)+".seen")
        self.seen=self.marker.is_file()
        self.expected=None

    def log(self,status):
        record={**self.report,"decision":self.decision,"seq":self.seq,"status":status}
        directory=self.root/"data"/"paired_audit"
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        file=directory/"checks.jsonl"
        if file.resolve()!=file:
            raise Rejected("诊断目录无效")
        fd=os.open(file,os.O_APPEND|os.O_CREAT|os.O_WRONLY,0o600)
        try:
            os.write(fd,(json.dumps(record,ensure_ascii=False,sort_keys=True)+"\n").encode())
        finally:
            os.close(fd)

    def current(self):
        e=self.engine
        q=self.query
        if (e._shadow_owner()!=self.owner or e.symbol!=q.symbol or e.interval!=q.interval or
                e.source!="binance" or e.runner.episode_id!=q.episode or
                C.TF_PAIR[q.interval]!=e.high_interval or C.TF_SECONDS[q.interval]!=C.BASE_TF_SEC or
                os.getenv("SET_PAIRED_CARDS")!="1"):
            raise Rejected("账户、品种、开关或周期变化")
        return select(self.root,q,self.seen or self.marker.is_file())

    def prepare(self,ai,ctx,state,cycle,mode,facts,reset):
        e=self.engine
        stage="manage" if state.position else "pending" if state.pending else "open"
        now=int(ctx.time.iloc[-1])+C.BASE_TF_SEC
        self.query=Query(self.owner,e.symbol,e.interval,cycle,stage,now,ai.around_time,
                         e.runner.episode_id,dict(facts),dict(ai.market_context or {}),
                         ai.cycle_streak,ai.prev_was_range,
                         max_total=int(os.getenv("SET_PAIR_TOTAL","12")),
                         max_win=int(os.getenv("SET_PAIR_WIN","6")),
                         max_loss=int(os.getenv("SET_PAIR_LOSS","6")),
                         max_own=int(os.getenv("SET_PAIR_SELF","12")),
                         max_bytes=int(os.getenv("SET_PAIR_BYTES","24000")))
        self.decision=sha([self.owner,e.symbol,e.interval,e.runner.episode_id,now,stage])[:20]
        self.seq=0
        self.text=None
        self.report=dict(symbol=e.symbol,stage=stage,t=now)
        try:
            if now>time.time():
                raise Rejected("未收盘")
            self.text,self.report=self.current()
            self.log("prepared")
            if not self.seen and self.report["fingerprint"] is not None:
                if self.marker.resolve()!=self.marker:
                    raise Rejected("来源状态路径无效")
                self.marker.touch(mode=0o600,exist_ok=True)
                self.seen=True
        except Exception as exc:
            self.log("source_failure")
            raise Rejected("自产卡校验失败，已阻止发送") from exc
        # Mirror only the anchor refresh schedule; original card text is neither
        # read nor stored. The mixed library signature uses stat(), not file I/O.
        key=(cycle,mode,ai._card_lib_sig(cycle))
        prev=ai._card_cache
        ttl=C.card_cache_bars_for()
        hit=(not reset and ttl>0 and prev and prev["provider"] is ai.card_provider
             and prev["key"]==key and prev["bars"]<ttl)
        ai._card_cache=dict(provider=ai.card_provider,key=key,text="",bars=prev["bars"]+1 if hit else 1)
        return self.text,not hit

    @contextmanager
    def request(self,system,user):
        self.expected=[{"role":"system","content":system},{"role":"user","content":user}]
        token=llm._card_gate.set(self)
        try:
            yield
        finally:
            llm._card_gate.reset(token)
            self.expected=None

    def verify(self,body):
        self.seq+=1
        try:
            messages=json.loads(body)["messages"]
            if not self.expected or messages!=self.expected:
                raise Rejected("消息内容变化")
            current,summary=self.current()
            if current!=self.text or summary!=self.report:
                raise Rejected("入选资格发生变化")
            rest=messages[1]["content"]
            if current:
                prefix=HEADER+current+"\n\n"
                if not rest.startswith(prefix):
                    raise Rejected("经验卡片段缺失、重复或不完整")
                rest=rest[len(prefix):]
                for ln in current.splitlines()[1:-1]:
                    if body.count(ln.split(" ")[0].encode())!=1:
                        raise Rejected("卡片标识不唯一")
            if any(mark in messages[0]["content"] or mark in rest for mark in EMPTY):
                raise Rejected("经验卡片段外检测到残留")
            self.log("verified")
        except Exception as exc:
            self.log("blocked")
            raise Rejected("经验卡发送校验失败") from exc
