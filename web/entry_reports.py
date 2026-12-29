"""Publish only a Demo account fingerprint. Never mount any credential into the observer."""
import hashlib
import json
import os
from pathlib import Path
import re
import time

from fastapi.responses import JSONResponse, Response

HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_last = (None, 0.0)


def pin(key):
    mode, owner, project = key
    if mode != "demo" or not owner or not project:
        return None
    return hashlib.sha256(project.encode()).hexdigest()


def signal(key):
    """Called from the background account feed, never from trading callbacks."""
    global _last
    try:
        marker = pin(key)
        now = time.monotonic()
        if _last[0] == marker and now - _last[1] < 15:
            return
        directory = Path(os.environ["ENTRY_SIGNAL_DIR"])
        tmp = directory / ".pulse.tmp"
        tmp.write_text(json.dumps(dict(mode="demo" if marker else "inactive", pin=marker)))
        tmp.replace(directory / "pulse.json")
        _last = marker, now
    except (KeyError, OSError):
        # Expired signals automatically pause collection.
        return


def empty(message):
    return JSONResponse(dict(updated=int(time.time()), learning=False, reference=False,
                             rows=[], cards=[], missing=[], issues=[message]), headers=HEADERS)


def route(filename: str):
    from web.profit import identity
    summary = filename == "summary.json"
    missing = Response(status_code=404, headers=HEADERS)
    if not summary and not re.fullmatch(r"k-[a-f0-9]{24}\.json", filename):
        return missing
    try:
        marker = pin(identity())
        if not marker:
            return empty("配置并选择币安 Demo 后开始记录本机挂单。") if summary else missing
        path = Path(os.environ["ENTRY_REPORT_DIR"]) / marker / filename
        raw = path.read_bytes()
        if pin(identity()) != marker:
            return missing
        return Response(raw, media_type="application/json", headers=HEADERS)
    except (OSError, KeyError, ValueError):
        return empty("等待复盘服务生成本账户的首份记录。") if summary else missing
