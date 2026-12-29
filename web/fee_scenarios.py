"""Per-contract round-trip cost examples. Never consumed by execution or accounting."""
import json
import math
import os
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

from sim.config import ROOT

STORE = ROOT / "data" / "fee_scenarios.json"
_LOCK = threading.Lock()
# Percent points, not fractional rates. The client uses these same limits.
LIMITS = {
    "maker": [0, 10], "taker": [0, 10],
    "entry_slip": [0, 100], "exit_slip": [0, 100],
    "funding": [-100, 100], "settlements": [0, 1000],
    "notional": [0.01, 1_000_000_000], "stop_pct": [0.000001, 100],
}
CHOICES = {"direction": ("long", "short"), "entry": ("maker", "taker"), "exit": ("maker", "taker")}


class Conflict(Exception):
    pass


def defaults(symbol):
    # Illustrative starting points only. Never fetched from a trading account.
    tradfi = symbol in {"XAUUSDT", "NVDAUSDT", "QQQUSDT"}
    return dict(maker=0 if tradfi else 0.02, taker=0.04 if tradfi else 0.05,
                entry_slip=0, exit_slip=0.02, funding=0, settlements=1,
                notional=1000, stop_pct=1, direction="long", entry="taker", exit="taker")


def validate(values):
    if not isinstance(values, dict) or values.keys() != LIMITS.keys() | CHOICES.keys():
        raise ValueError
    for field, (lo, hi) in LIMITS.items():
        n = values[field]
        if type(n) not in (int, float) or not lo <= n <= hi or not math.isfinite(n):
            raise ValueError
        if field == "settlements" and not float(n).is_integer():
            raise ValueError
    for field, options in CHOICES.items():
        if values[field] not in options:
            raise ValueError


def _load():
    try:
        data = json.loads(STORE.read_bytes())
        if not isinstance(data, dict):
            raise ValueError
        for record in data.values():
            if (not isinstance(record, dict) or set(record) != {"revision", "values"}
                    or not isinstance(record["revision"], str) or not record["revision"]):
                raise ValueError
            validate(record["values"])
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError) as exc:
        raise OSError("invalid fee scenario store") from exc


def _write(data):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STORE.parent, prefix=".fees-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STORE)
    finally:
        Path(tmp).unlink(missing_ok=True)


def scenario(symbol, *, update=None):
    with _LOCK:
        data = _load()
        sample = defaults(symbol)
        record = data.get(symbol, dict(revision="", values=sample))
        if update is not None:
            if not isinstance(update, dict) or set(update) != {"revision", "values"}:
                raise ValueError
            validate(update["values"])
            if update["revision"] != record["revision"]:
                raise Conflict
            record = dict(revision=uuid4().hex, values=update["values"])
            data[symbol] = record
            _write(data)
        return dict(symbol=symbol, defaults=sample, limits=LIMITS, **record)
