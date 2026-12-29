"""Initialize a fresh local installation, then start the dashboard."""
import json
import os
from pathlib import Path
import sys
from cryptography.fernet import Fernet

root = Path("/app")
key = Path(os.environ["TRADER_CONFIG_KEY_FILE"])
if not key.exists():
    encrypted = any('"sealed_v1"' in f.read_text() for f in
                    (root/"web/.model_cfg.json", root/"web/.trading_config.json") if f.exists())
    if encrypted:
        raise SystemExit("Existing encrypted settings require this installation's original key volume.")
    key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        f.write(Fernet.generate_key())
Fernet(key.read_bytes().strip())
settings = root / "web/.multi_settings.json"
if not settings.exists() and not (root/"web/.live_settings.json").exists():
    settings.write_text(json.dumps(dict(active="m1", next_id=2, markets=[
        dict(id="m1", symbol="BTCUSDT", source="binance", interval="15m", paused=True)])))
if os.environ.get("SET_PAIRED_CARDS") == "1":
    marker = root / "data/paired_audit/ENABLED"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch(exist_ok=True)
os.execv(sys.executable, [sys.executable, "-m", "web.server"])
