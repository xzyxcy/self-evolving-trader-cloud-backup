"""Atomic local configuration, encrypted when a deployment key is provided."""
import json, os, tempfile
from pathlib import Path

def cipher():
    from cryptography.fernet import Fernet
    path = os.getenv("TRADER_CONFIG_KEY_FILE")
    if not path:
        raise RuntimeError("未挂载配置密钥")
    return Fernet(Path(path).read_bytes().strip())

def read(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "sealed_v1" in data:
        decoded = json.loads(cipher().decrypt(data["sealed_v1"].encode("ascii")))
        if decoded["file"] != path.name:
            raise RuntimeError("配置文件不匹配")
        return decoded["data"]
    return data

def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.getenv("TRADER_CONFIG_KEY_FILE"):
        raw = json.dumps({"file":path.name,"data":data}).encode()
        data = {"sealed_v1":cipher().encrypt(raw).decode("ascii")}
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cfg-",suffix=".json")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(data,f,ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)
