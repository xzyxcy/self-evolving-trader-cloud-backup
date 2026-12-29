"""Portable observer. Runs in a separate container without private API clients."""
from contextlib import closing
import fcntl
import os
from pathlib import Path
import re
import sqlite3
import time

import sources
import worker


def active():
    try:
        file = worker.MODE
        info = sources.read(file)
        marker = info.get("pin")
        if (0 <= time.time() - file.stat().st_mtime <= 90 and info.get("mode") == "demo"
                and isinstance(marker, str) and re.fullmatch("[0-9a-f]{64}", marker)):
            return marker
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def ready():
    if not sources.DB.is_file():
        return False
    with closing(sqlite3.connect(sources.DB.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' "
                          "AND name IN ('jobs','fills','demo_intents')").fetchone()[0] == 3


def observe(marker):
    worker.STATE = Path("/state") / marker
    worker.OUT = Path("/out") / marker / "summary.json"
    worker.STATE.mkdir(exist_ok=True)
    worker.OUT.parent.mkdir(exist_ok=True)
    with (worker.STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        source = worker.STATE / "seed.json"
        if not source.exists():
            worker.publish(source, dict(captured=int(time.time()), orders={}, pin=marker))
        seed = sources.read(source)
        if seed["pin"] != marker:
            raise ValueError("account mismatch")
        settings = worker.STATE / "settings.json"
        if not settings.exists():
            worker.publish(settings, dict(ENTRY_LEARNING=True, ENTRY_REFERENCE=False))
        sources.BIRTH = seed["captured"]
        with closing(sqlite3.connect(worker.STATE / "lab.sqlite3")) as db:
            worker.setup(db)
            cases = worker.load(db)
            cache = {}
            while active() == marker:
                if ready():
                    worker.cycle(db, seed, cases, cache)
                else:
                    worker.publish(worker.OUT, worker.public(cases, [], int(time.time()),
                                   ["等待本机首笔 Demo 委托回执。"], True))
                time.sleep(12)


if __name__ == "__main__":
    print("Waiting for a configured Demo account")
    while True:
        try:
            current = active()
            if current:
                observe(current)
        except Exception as exc:
            print("Observer retry:", type(exc).__name__)
        time.sleep(5)
