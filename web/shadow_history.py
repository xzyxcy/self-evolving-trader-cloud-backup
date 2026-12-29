"""Private, per-account audit trail for the serial author simulator. Never executes orders."""
from contextlib import closing
from dataclasses import asdict
import gzip
import json
import math
import os
import re
import sqlite3
import time

DB_NAME = "history.sqlite3"
_SECRET = re.compile(
    r"(?i)(?:bearer\s+\S+|(?:api[_-]?key|authorization|secret|password|access_token)"
    r"""["']?\s*[:=]\s*["']?[^"',\s}]+|sk-[a-z0-9_-]{10,}|https?://[^\s]+/hook/[^\s]+)""")
_PRIVATE = re.compile(r"(?i)^(?:.*(?:secret|password|api.?key|authorization|webhook|access_token).*|"
                      r"reasoning(?:_text|_content)?|headers|route|channel|upstream|provider|owner|signature)$")


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items() if not _PRIVATE.match(str(k))}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, str):
        return _SECRET.sub("[已隐去]", value)
    if hasattr(value, "item"):
        return clean(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return None


def pack(value):
    return gzip.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                    default=lambda v: v.item(), allow_nan=False).encode(), compresslevel=4)


def unpack(blob):
    return json.loads(gzip.decompress(blob))


def _connect(root):
    path = root / DB_NAME
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    if path.is_symlink():
        raise OSError("invalid history path")
    return sqlite3.connect(path, timeout=4)


def prepare(root, key, saved, path, write):
    """Repair the old checkpoint after interruption between the SQLite commit and rename."""
    with closing(_connect(root)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS events(
              id INTEGER PRIMARY KEY, scope TEXT NOT NULL, stamp INTEGER NOT NULL,
              episode TEXT NOT NULL, kind TEXT NOT NULL, action TEXT NOT NULL,
              title TEXT NOT NULL, body BLOB NOT NULL,
              UNIQUE(scope,stamp,episode,kind));
            CREATE INDEX IF NOT EXISTS by_scope ON events(scope,id DESC);
            CREATE INDEX IF NOT EXISTS by_episode ON events(scope,episode,id DESC);
            CREATE TABLE IF NOT EXISTS heads(scope TEXT PRIMARY KEY, cursor INTEGER, snapshot BLOB);
        """)
        head = db.execute("SELECT cursor,snapshot FROM heads WHERE scope=?", (key,)).fetchone()
        if head and (not saved or head[0] > saved["cursor"]):
            saved = unpack(head[1])
            write(path, saved)
        if saved and (not head or saved["cursor"] > head[0]):
            # Before installation only summaries and the current episode's stripped steps survive.
            for t in saved["public"].get("recent", []):
                _insert(db, key, dict(close=t["t"], episode="legacy_"+str(t["t"]), kind="legacy",
                                       action="settled", title="旧成交摘要 · "+t["outcome"], trade=t))
            r = saved.get("runner") or {}
            ep = r.get("ep") or {}
            if ep.get("steps"):
                _insert(db, key, dict(close=saved["public"]["close"], episode=ep["episode_id"],
                        kind="partial", action="checkpoint", title="上线前未结束局 · 仅保留当时快照",
                        plan=r["plan"], steps=ep["steps"], after=r["state"]))
            _head(db, key, saved)
    return saved


def _insert(db, key, record):
    d = clean(record)
    db.execute("""INSERT INTO events(scope,stamp,episode,kind,action,title,body)
                  VALUES(?,?,?,?,?,?,?) ON CONFLICT(scope,stamp,episode,kind) DO NOTHING""",
               (key, d["close"], d["episode"], d["kind"], d["action"], d["title"], pack(d)))


def _head(db, key, snapshot):
    db.execute("INSERT OR REPLACE INTO heads VALUES(?,?,?)",
               (key, snapshot["cursor"], pack(snapshot)))


def commit(root, key, events, snapshot):
    with closing(_connect(root)) as db, db:
        for row in events:
            _insert(db, key, row)
        if snapshot is not None:
            _head(db, key, snapshot)


def record(r, frame, higher, symbol, interval, seconds, high_seconds, *, begin, gap, records):
    """Observe one feed without changing prompts, model settings or the runner's memory."""
    from author1225 import config as C
    bar = frame.iloc[-1]
    stamp = int(bar.time)
    close = stamp + seconds
    ai = r.decider
    before = asdict(r.state)
    steps = len(r.ep.steps) if r.ep else 0
    prev_calls = ai.usage.get("calls", 0)
    calls = []
    original = ai._chat
    def traced(system, user, max_tokens, phase="decide", *, diagnostics=None):
        call = dict(phase=phase, system=system, user=user)
        calls.append(call)
        try:
            result = original(system, user, max_tokens, phase, diagnostics=diagnostics)
            call["raw_output"] = result[0]
            call["usage"] = {k: v for k, v in (result[1] or {}).items()
                             if k in ("prompt_tokens", "completion_tokens", "total_tokens")}
            return result
        except Exception as err:
            call["error"] = type(err).__name__
            raise
    ai._chat = traced
    failure = ""
    try:
        if begin:
            r.begin(frame, len(frame)-1)
        else:
            r.feed(frame, len(frame)-1)
    except Exception as err:
        failure = type(err).__name__
        raise
    finally:
        ai._chat = original
        trace = ai.last_trace or {}
        additions = []
        for step in (r.ep.steps[steps:] if r.ep else []):
            extra = {k: v for k, v in (step.get("extra") or {}).items() if k != "trace"}
            additions.append(dict(step, extra=extra))
        decision = next((s["decision"] for s in reversed(additions) if s.get("decision")), {})
        action = decision.get("action") or ("plan" if begin else r.phase)
        outcome = r.ep.outcome if r.done and r.ep else ""
        kind = "error" if failure else "settled" if r.done else "plan" if begin else "bar"
        reason = decision.get("reason") or (r.plan.reason if r.plan and (calls or begin) else "")
        blocked = trace.get("guardrail_blocked") or []
        if not blocked and reason.startswith(("[规则拒单]", "[规则拦截]", "[硬拦截")):
            blocked = [reason]
        high = higher[higher.time + high_seconds <= close]
        names = ["time", "open", "high", "low", "close", "atr", "ema20", "tick_volume"]
        def data(row):
            return {k: row[k] for k in names if k in row}
        event = dict(version=1, episode=r.episode_id, close=close, captured=int(time.time()),
                     symbol=symbol, interval=interval, kind=kind, action=action, phase=r.phase,
                     gap=gap, candle=data(bar), higher=data(high.iloc[-1]) if len(high) else None,
                     before=before, after=asdict(r.state), plan=asdict(r.plan) if r.plan else None,
                     skip_left=r.skip_left, steps=additions, decision=decision, reason=reason,
                     title=failure or outcome or reason[:95] or r.phase, error=failure,
                     model=getattr(ai,"last_model",""), calls=calls,
                     trace={k: trace[k] for k in ("phase","raw_output","market_facts",
                             "market_context","attempts","cards_text") if k in trace},
                     risk=dict(blocked=blocked, min_tp1_atr=C.MIN_TP1_ATR,
                         cost_cap_r=C.GUARD_MAX_EST_COST_R,
                         roundtrip_bps=C.SPREAD_BPS+2*(C.SLIPPAGE_BPS+C.COMMISSION_BPS)),
                     call_count=ai.usage.get("calls", 0)-prev_calls)
        if blocked and not failure:
            event["kind"]="blocked"
        if failure:
            event["episode"] += ":failed:" + str(time.time_ns())
        if r.done and r.ep:
            event["exit"] = dict(outcome=outcome, gross_R=r.ep.gross_R, net_R=r.ep.net_R,
                                 bars=r.step, last_close=float(bar["close"]))
        records.append(event)


def query(root, key, *, row_id=0, before=0, episode="", scope="all", limit=25):
    path = root / DB_NAME
    if not path.is_file():
        return None if row_id else dict(rows=[], more=False)
    if path.is_symlink():
        raise OSError("invalid history path")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
        if row_id:
            row = db.execute("SELECT body FROM events WHERE scope=? AND id=?", (key,row_id)).fetchone()
            return unpack(row[0]) if row else None
        args = [key]
        sql = "SELECT id,stamp,episode,kind,action,title FROM events WHERE scope=?"
        if before:
            sql += " AND id<?"
            args.append(before)
        if episode:
            sql += " AND episode=?"
            args.append(episode)
        if scope == "trades":
            sql += " AND (kind IN ('settled','legacy') OR action IN ('filled','place_limit','place_stop','cancel','tp1_partial','auto_exit'))"
        if scope == "signals":
            sql += " AND (kind IN ('plan','error','settled','blocked') OR action NOT IN ('waiting','skipping','hold','engaged'))"
        rows = db.execute(sql+" ORDER BY id DESC LIMIT ?", [*args,limit+1]).fetchall()
        return dict(rows=[dict(zip(("id","close","episode","kind","action","title"),r))
                          for r in rows[:limit]],more=len(rows)>limit)
