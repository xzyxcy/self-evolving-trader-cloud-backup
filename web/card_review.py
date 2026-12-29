"""Local Demo evidence review. Only reads completed episodes, saved cards and the local fills ledger.
No exchange client, network, model or write access to the source records is needed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd
from sim import config as C, data as D, cards, paired_cards as P
from sim.market_facts import compute_market_facts

RULES = "demo-episode-v1"
EP = re.compile(r"live_(?:m\d+_)?\d+")
LOG = logging.getLogger(__name__)


class Ineligible(Exception):
    pass


def require(ok, code):
    if not ok:
        raise Ineligible(code)


def atomic(path, doc):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.resolve() != path:
        raise P.Rejected("审核路径不安全")
    raw = json.dumps(doc, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > 32 * 1024 * 1024:
        raise P.Rejected("审核文件过大")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def source_files(root):
    for directory in ("knowledge/cards", "knowledge/cards/compressed_out", "knowledge/cards_live"):
        for cycle in C.CYCLES:
            path = root / directory / (cycle + ".jsonl")
            if path.is_file():
                if path.resolve() != path:
                    raise P.Rejected("卡库路径异常")
                yield path


def index(root):
    groups, invalid = defaultdict(list), []
    for path in source_files(root):
        with path.open("rb") as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    card = json.loads(line)
                    ep = card["meta"]["episode"]
                    if not EP.fullmatch(ep):
                        continue
                    key = card["card_id"]
                    require(isinstance(key, str) and len(key) < 100, "id")
                    groups[ep].append((card, P.sha(card)))
                except (KeyError, TypeError, ValueError, Ineligible):
                    invalid.append(dict(id=P.sha(line)[:20], status="invalid_record", line=n))
    return groups, invalid


def activity(db, owner, symbol, ep, steps):
    """Require one attributable opening order and an opposite closing volume of exactly its size."""
    tag = "set-open-" + hashlib.sha1(ep.encode()).hexdigest()[:10]
    for s in steps:
        if (s.get("decision") or {}).get("action")=="filled" and (s.get("extra") or {}).get("venue_client_id"):
            import re
            actual=s["extra"]["venue_client_id"]
            require(re.fullmatch(tag+r"-[0-9a-f]{12}",actual), "invalid_limit_client")
            tag=actual
    jobs = db.execute("SELECT ref,algo FROM jobs WHERE owner=? AND symbol=? AND client=? AND kind='开仓'",
                      (owner, symbol, tag)).fetchall()
    require(len(jobs) == 1, "no_matching_demo_order")
    ref, algo = jobs[0]
    if algo:
        ids = {str((s.get("extra") or {}).get("venue_order_id") or "")
               for s in steps if (s.get("decision") or {}).get("action") == "filled"}
        require(len(ids) == 1 and "" not in ids, "no_verified_child")
        ref = ids.pop()
    start = db.execute("SELECT min(ts) FROM fills WHERE owner=? AND symbol=? AND order_id=? AND kind='开仓'",
                       (owner, symbol, ref)).fetchone()[0]
    require(start is not None, "await_receipts")
    rows = db.execute("""SELECT order_id,kind,side,qty,price,ts,trade_id,fee,asset,pnl FROM fills
                WHERE owner=? AND symbol=? AND ts>=? ORDER BY ts,length(trade_id),trade_id""",
                      (owner, symbol, start))
    quantity = closed = notional = fees = profit = Decimal(0)
    opening, receipts = "", []
    for order, kind, side, qty, price, ts, tid, fee, asset, pnl in rows:
        q, px = Decimal(qty), Decimal(price)
        require(q.is_finite() and px.is_finite() and q > 0 and px > 0 and asset == "USDT"
                and side in ("BUY","SELL"), "invalid_receipt")
        if kind == "开仓":
            require(order == ref and not closed and side == (opening or side), "ambiguous_receipts")
            opening = side
            quantity += q
            notional += q * px
        else:
            require(kind in ("部分止盈", "平仓", "保护止损") and opening and side != opening,
                    "ambiguous_receipts")
            closed += q
        fees += Decimal(fee)
        profit += Decimal(pnl)
        receipts.append([tid, order, kind, side, qty, price, ts, fee, pnl])
        if closed >= quantity:
            break
    require(quantity > 0 and closed == quantity, "await_receipts")
    require(fees.is_finite() and profit.is_finite(), "invalid_receipt")
    return dict(trade=P.sha([owner,symbol,ref]), receipt_sha256=P.sha(receipts),
                start=start // 1000, end=ts // 1000, side=opening.lower(),
                entry=float(notional / quantity), qty=float(quantity),
                fee_bps=float(fees * 10000 / notional), pnl_after_fee=float(profit-fees))


def market(c, e, step):
    """Backfill only from timestamped bars which had closed at the original decision."""
    m, interval = c["meta"], c["interval"]
    t = m["decision_time"]
    def frame(name, tf, count):
        dt = C.TF_SECONDS[tf]
        bars = [b for b in e["meta"]["chart"][name] if b["t"] + dt <= t][-count:]
        require(len(bars) == count and bars[-1]["t"]+dt == t//dt*dt and
                all(b["t"]-a["t"] == dt for a,b in zip(bars,bars[1:])), "bar_gap")
        require(all(all(P.finite(b[k]) and b[k] > 0 for k in ("o","h","l","c","ema20"))
                    and b["l"] <= min(b["o"],b["c"]) <= max(b["o"],b["c"]) <= b["h"]
                    for b in bars), "invalid_bars")
        return pd.DataFrame(bars).rename(columns={"o":"open","h":"high","l":"low","c":"close"})
    main = frame("m15", interval, 100)
    high = frame("h1", C.TF_PAIR[interval], 20)
    require(all(abs(a-b) <= .00051 for a,b in zip(step["bar"],main.iloc[-1][["open","high","low","close"]])),
            "decision_bar_mismatch")
    for key, df in (("bars",main),("h1_bars",high)):
        raw = c[key].split(";")
        require(len(raw) == 20, "missing_bars")
        for line, bar in zip(raw,df.tail(20)[["open","high","low","close","ema20"]].values):
            vals = list(map(float, line.split(",")[:5]))
            require(len(vals) == 5 and all(abs(a-b) <= .00551 for a,b in zip(vals,bar)), "bar_mismatch")
    tr = step["extra"]["trace"]
    stored = tr.get("market_facts") or {}
    observed = re.search(r"当前 ATR≈([0-9.]+)", tr["user"])
    main["atr"] = D._atr(main,C.ATR_PERIOD)
    atr = float(main.atr.iloc[-1])
    if stored.get("valid"):
        # Rebuilding a long EMA with a different warmup can change its last
        # decimals. Keep the signal-time record, only if every other fact,
        # the last closed HTF bar, and the direction are corroborated.
        saved = c.get("pa_facts") or {}
        diff = {k for k in set(saved)|set(stored) if stored.get(k) != saved.get(k)}
        require(diff <= {"htf_ema20","htf_dist_atr","htf_slope_atr"}
                and P.finite(stored.get("atr"))
                and abs(stored["atr"]-atr) <= max(.002,atr*.01), "fact_mismatch")
        main["atr"] = stored["atr"]
    else:
        require(observed and abs(float(observed[1])-atr) <= max(.007,atr*.01), "atr_mismatch")
    facts = compute_market_facts(main, high)
    if stored.get("valid"):
        require(stored.get("htf_available") and stored["htf_dir"] == facts["htf_dir"]
                and all(abs(stored[k]-facts[k]) <= .00051 for k in
                        ("close","high_20","low_20","ema20","htf_close"))
                and abs(saved["htf_ema20"]-facts["htf_ema20"]) <= .00051
                and abs(stored["htf_ema20"]-facts["htf_ema20"]) <= max(.00051, facts["htf_close"]*1e-5)
                and ("bull" if stored["htf_close"]>stored["htf_ema20"] else
                     "bear" if stored["htf_close"]<stored["htf_ema20"] else "flat") == stored["htf_dir"],
                "fact_mismatch")
        return stored, "recorded"
    return facts, "closed_chart"


def replay(card, ep, raw_digest, owner):
    """Pass A. Reconcile decision, real action, credit and settlement with the source episode."""
    c = deepcopy(card)
    m, d, tf = c["meta"], c["decision"], c["interval"]
    eid = m["episode"]
    require(c.get("source") == "binance" and ep["meta"]["source"] == "binance_live", "other_market")
    require(ep["episode_id"] == eid and ep["symbol"] == c["symbol"] and ep["meta"]["interval"] == tf
            and ep["real_time_start"] == m["real_time_start"] and c["card_id"] == f"{eid}_b{m['bar_index']}"
            and not ep["meta"].get("forced_key_rotation") and not c.get("revoked"), "source_mismatch")
    require(ep.get("outcome") and P.finite(ep.get("result_R")), "no_settled_trade")
    require(ep["outcome"] == c["result"]["outcome"] and round(ep["result_R"],4) == c["result"]["R"]
            and math.isclose(ep["net_R"],ep["result_R"],abs_tol=1e-7)
            and math.isclose(ep["gross_R"]-ep["cost_R"],ep["result_R"],abs_tol=1e-7), "result_mismatch")
    steps = ep["steps"]
    matches = [s for s in steps if s.get("bar_index") == m["bar_index"] and
               (s.get("extra") or {}).get("applied") is True and s.get("decision")]
    require(len(matches) == 1, "unproven_action")
    step = matches[0]
    extra, dec = step["extra"], step["decision"]
    tr = extra.get("trace") or {}
    require(not extra.get("manual") and tr.get("raw_output") and tr.get("user"), "missing_ai_trace")
    original = P.llm.extract_json(tr["raw_output"])
    require(isinstance(original,dict) and original.get("action") == d["action"]
            and all(dec.get(k) == d[k] for k in P.FIELDS)
            and (dec.get("cycle") if dec.get("cycle") in C.CYCLES else ep["cycle"]) == c["cycle"]
            and (dec.get("market_context") or {}) == (c.get("market_context") or {}), "action_mismatch")
    stage = [k for k,v in {"open":"空仓，无挂单。","pending":"挂单: ","manage":"持仓: "}.items()
             if "【当前持仓/挂单状态】\n"+v in tr["user"]]
    require(len(stage) == 1 and tr["user"].count("【当前持仓/挂单状态】") == 1, "stage_mismatch")
    end = max(max(s["t"] + C.TF_SECONDS[tf] for s in steps if "bar_index" in s),
              max(((s.get("extra") or {}).get("reaction") or {}).get("through",0) for s in steps))
    require(m["end_time"] == end and step["t"]+C.TF_SECONDS[tf] == m["decision_time"]
            and m["real_time_start"] <= m["decision_time"] <= end and D.is_train(end), "time_mismatch")
    require(end < int(time.time()), "await_bar_close")
    cf = extra.get("counterfactual") or {}
    require(cf and c.get("counterfactual") == cf and all(P.finite(cf.get(k)) for k in
            ("action_R","hold_R","delta_R")) and math.isclose(cf["action_R"]-cf["hold_R"],cf["delta_R"],
            abs_tol=1e-8) and cf.get("bars",0)>0, "credit_mismatch")
    score = cards.action_credit(c)
    require(P.finite(score) and abs(score)>=C.CARD_MIN_ABS_DELTA_R and
            (score>C.CARD_WIN_R or score<C.CARD_LOSS_R), "neutral_or_weak")
    if d["action"] in ("place_limit","place_stop"):
        require(original.get("side") == d["side"] and stage[0] != "manage", "entry_direction")
        following = next((s for s in steps[steps.index(step)+1:] if
                          (s.get("decision") or {}).get("action")=="filled" or
                          (s.get("extra") or {}).get("applied") is True), None)
        require(following and following["decision"]["action"] == "filled"
                and following["position"]["side"] == d["side"], "unfilled_or_replaced")
    elif d["action"] == "cancel":
        preceding = next((s for s in reversed(steps[:steps.index(step)]) if "decision" in s),None)
        require(stage[0] == "pending" and not step.get("pending") and preceding
                and preceding.get("pending") and not step.get("position")
                and math.isclose(cf["action_R"],0.,abs_tol=1e-8), "invalid_cancel")
    else:
        require(d["action"] == "modify" and stage[0] == "manage" and C.ALLOW_MODIFY, "disabled_action")
    c["pa_facts"], source = market(c,ep,step)
    b = ep["cost_bps"]
    require(all(P.finite(b[k]) and b[k]>=0 for k in ("commission","spread","slippage")), "invalid_cost")
    cost = b["spread"] + 2*(b["slippage"]+b["commission"])
    estimate = (tr.get("entry_cost_bps") or {}).get("total",0)
    require(P.finite(estimate) and estimate>=0, "invalid_cost")
    return dict(owner=owner, origin="self", strategy="cloud-p0", stage=stage[0],
                high_interval=C.TF_PAIR[tf], card=c, applied=True, executed={k:dec[k] for k in P.FIELDS},
                original=original, costs_bps=max(estimate,cost), revoked=False, expires=2**63-1,
                episode_sha256=raw_digest, source_sha256=P.sha(card), market_basis=source)



def settle(row, ep, db):
    c = row["card"]
    m, steps = c["meta"], ep["steps"]
    a = activity(db,row["owner"],c["symbol"],m["episode"],steps)
    dt = C.TF_SECONDS[c["interval"]]
    require(m["real_time_start"] <= a["start"] <= a["end"] <= m["end_time"] + dt, "receipt_time")
    require(a["end"] < int(time.time()), "await_receipts")
    fills = [s for s in steps if (s.get("decision") or {}).get("action") == "filled"]
    require(len(fills) == 1 and (fills[0].get("position") or {}).get("side") == a["side"], "fill_mismatch")
    if c["decision"]["action"] == "cancel":
        require(a["start"] >= m["decision_time"], "receipt_time")
    position = fills[0]["position"]
    require(abs(fills[0]["t"]-a["start"]) <= 2*dt, "receipt_time")
    if position.get("venue_qty"):
        require(math.isclose(position["venue_qty"], a["qty"], rel_tol=1e-7), "quantity_mismatch")
    if c["decision"]["action"].startswith("place"):
        require(a["start"] >= m["decision_time"] and c["decision"]["side"] == a["side"], "receipt_time")
        require(math.isclose(position["entry"], a["entry"], rel_tol=1e-7), "entry_basis_mismatch")
        require(ep["result_R"] * a["pnl_after_fee"] > 0, "pnl_direction_mismatch")
    return dict(receipts=a, trade=a["trade"], filled=True, settled_at=max(m["end_time"],a["end"]),
                costs_bps=max(row["costs_bps"], a["fee_bps"]))


def second(row, root, db):
    """Pass B. Re-open the episode, verify receipts again, apply current entry rules and test rendering."""
    c = row["card"]
    raw = P.read_file(root, "episodes_live/"+c["meta"]["episode"]+".json")
    require(P.sha(raw) == row["episode_sha256"], "episode_changed")
    ep = json.loads(raw)
    require(all(row[k]==v for k,v in settle(row,ep,db).items()), "settlement_changed")
    q = P.Query(row["owner"], c["symbol"], c["interval"], c["cycle"], row["stage"],
                int(time.time()),int(time.time()),"",c["pa_facts"],c["market_context"])
    require(all(cards._card_tag(c,k)==c[k] for k in ("source","symbol","interval")), "tag_mismatch")
    require(P.eligible_action(row,q), "risk_rules")
    P.render(row,"delta",1 if cards.action_credit(c)>0 else -1,"action")
    return q


def sign(by, stamp, digest):
    return dict(by=by, status="approved", at=stamp//1_000_000_000, at_ns=stamp, sha256=digest)


def audit(root, owner, db_path, *, destination=None):
    root = Path(root).resolve()
    if not re.fullmatch("[0-9a-f]{64}",owner):
        raise P.Rejected("非 Demo 账户")
    target = (destination or root/"knowledge"/"paired"/P.sha(owner))/"approved.json"
    groups, ledger = index(root)
    if ledger:
        raise P.Rejected("卡库存在无法识别的记录，未更新快照")
    prior, withdrawn = {}, set()
    if target.exists():
        previous = P.read_snapshot(target, owner)
        withdrawn.update(v["id"] for v in previous["ledger"] if v["status"]=="revoked_or_expired")
        prior = {v["card"]["card_id"]:v for v in previous["rows"]}
    elif (root/"data"/"paired_audit"/(P.sha(owner)+".seen")).exists():
        raise P.Rejected("已使用的审核库丢失")
    revoked = withdrawn
    denied = target.with_name("revoked.json")
    if denied.exists():
        revoked.update(P.revocations(denied))
    if prior and not groups:
        raise P.Rejected("来源丢失，暂停自动发布")
    counts = Counter(c["card_id"] for group in groups.values() for c,_ in group)
    rows = []
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for eid, group in sorted(groups.items()):
            try:
                raw = P.read_file(root,"episodes_live/"+eid+".json")
                ep, digest = json.loads(raw), P.sha(raw)
                del raw
            except (FileNotFoundError,ValueError,P.Rejected):
                ep = None
            for card, src in group:
                ident = card["card_id"]
                rec = dict(id=ident,source_sha256=src,symbol=card.get("symbol"),stage="replay")
                ledger.append(rec)
                try:
                    require(ep is not None,"missing_episode")
                    require(counts[ident] == 1,"duplicate")
                    old = prior.get(ident)
                    require(ident not in revoked and (not old or
                            (old.get("revoked") is False and old.get("expires",0)>time.time()
                             and all(old[k]["status"]=="approved" for k in ("review","second")))),
                            "revoked_or_expired")
                    row = replay(card,ep,digest,owner)
                    rec["stage"] = "settlement"
                    row.update(settle(row,ep,db))
                    rec["stage"] = "risk"
                    first_ns = time.time_ns()
                    witness = P.sha(row)
                    q = second(row,root,db)
                    second_ns = time.time_ns()
                    if second_ns == first_ns:  # low-resolution Windows wall clock
                        time.sleep(.003)
                        second_ns = time.time_ns()
                    require(second_ns > first_ns and P.sha(row) == witness, "changed_between_reviews")
                    if old and {k:v for k,v in old.items() if k not in ("published","review","second")} == row:
                        row = old
                    else:
                        row["published"] = int(time.time())
                        binding = P.sha(row)
                        row["review"] = sign("local-trace-v1",first_ns,binding)
                        row["second"] = sign("demo-receipts-risk-v1",second_ns,binding)
                    require(not P.evidence(row,q,root,publication_check=False), "selector_evidence")
                    rec.update(status="approved",stage="done",review=row["review"],second=row["second"])
                    rows.append(row)
                except Ineligible as exc:
                    rec["status"] = str(exc)
                except (ValueError, KeyError, IndexError, TypeError, OverflowError, AttributeError,
                        InvalidOperation, ZeroDivisionError, P.Rejected) as exc:
                    rec.update(status="incomplete_evidence",error=type(exc).__name__)
    by_symbol = defaultdict(Counter)
    for a in ledger:
        by_symbol[a.get("symbol") or "unknown"][a["status"]]+=1
    stat = dict(total=len(ledger), approved=len(rows), reasons=Counter(a["status"] for a in ledger),
                symbols=by_symbol, signs=Counter("positive" if cards.action_credit(r["card"])>0 else
                "negative" for r in rows), rebuilt=sum(r["market_basis"]=="closed_chart" for r in rows))
    doc = dict(version=1,rules=RULES,owner=owner,rows=rows,ledger=ledger,stats=stat)
    doc["digest"] = P.sha(doc)
    if not target.exists() or previous != doc:
        atomic(target, doc)
    return dict(stat, digest=doc["digest"])


def stamp(root, owner, db_path):
    def stat(p):
        return (str(p.relative_to(root)), p.stat().st_mtime_ns, p.stat().st_size)
    paths = sorted(source_files(root)) + sorted((root/"episodes_live").glob("live_*.json"))
    denied = root/"knowledge"/"paired"/P.sha(owner)/"revoked.json"
    if denied.is_file():
        paths.append(denied)
    with closing(sqlite3.connect(db_path.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        dbstate = [db.execute(f"SELECT count(*),max(rowid) FROM {t} WHERE owner=?",(owner,)).fetchone()
                   for t in ("jobs","fills")]
    return P.sha([[stat(p) for p in paths],dbstate])


_lock = threading.Lock()
_jobs = {}


def _run(root, owner, event):
    db = root/"data"/"demo_fills.sqlite3"
    directory = root/"data"/"paired_audit"
    key = P.sha(owner)
    signature, result = None, None
    while os.getenv("SET_PAIRED_CARDS") == "1":
        event.clear()
        try:
            current = stamp(root,owner,db)
            if current != signature or (result and result["reasons"].get("await_bar_close")):
                result = audit(root, owner, db)
                signature = current
            atomic(directory/(key+".status.json"),dict(ok=True, updated=int(time.time()),pid=os.getpid(),
                   digest=result["digest"],total=result["total"],approved=result["approved"]))
        except Exception as exc:
            signature = None
            LOG.exception("经验卡后台审核失败，未生成新审核结果")
            try:
                atomic(directory/(key+".status.json"),dict(ok=False,updated=int(time.time()),error=type(exc).__name__))
            except OSError:
                LOG.error("无法写入审核失败状态")
        event.wait(180)


def schedule(owner, *, changed=False):
    """Only enqueue work; never hold up settlement, order management, or model calls."""
    if not owner or os.getenv("SET_PAIRED_CARDS") != "1":
        return
    root = C.ROOT.resolve()
    key = (root,owner)
    with _lock:
        if key not in _jobs or not _jobs[key][0].is_alive():
            event = threading.Event()
            worker = threading.Thread(target=_run,args=(root,owner,event),daemon=True,name="demo-card-review")
            _jobs[key] = worker,event
            worker.start()
        elif changed:
            _jobs[key][1].set()
