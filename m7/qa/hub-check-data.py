"""Check the same real M4 session and byte-for-byte playback after each switch."""
import argparse
import hashlib
import json
import sqlite3
import struct
import time
import urllib.request
from pathlib import Path
from contextlib import closing

p = argparse.ArgumentParser()
p.add_argument("version")
p.add_argument("--host", default="192.168.1.62")
p.add_argument("--port", type=int, default=18878)
opt = p.parse_args()
root = Path("/opt/gsytrace/current").resolve()
state = Path("/var/lib/gsytrace")
sid = "e548eb03-3b2b-4ff3-8f11-4105cd6c3490"
if root.name != opt.version:
    raise ValueError(root)
print("active", root, (root/"RELEASE").read_text().strip(), flush=True)
deadline = time.monotonic() + 90
with closing(sqlite3.connect(f"file:{state}/hub.db?mode=ro", uri=True)) as db:
    while True:
        session = db.execute("SELECT device_id,session_id,boot_id,state,started_us,ended_us "
                             "FROM sessions WHERE device_id=? AND session_id=?", ("rv1106-01",sid)).fetchone()
        if session and session[3] == "complete":
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(sid)
        time.sleep(1)
    rows = db.execute("SELECT track,seq,file,start_us,end_us,bytes,sha256 FROM segments "
                      "WHERE device_id=? AND session_id=? ORDER BY track,seq", ("rv1106-01",sid)).fetchall()
    if not rows or db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise ValueError("manifest or database")
    digest = hashlib.sha256(json.dumps([session,rows],separators=(",",":")).encode()).hexdigest()
    print("manifest",len(rows),digest,flush=True)
with urllib.request.urlopen(f"http://{opt.host}:{opt.port}/clip",timeout=150) as response:
    blob=response.read()
header=struct.unpack_from("<4sIIIIIQ",blob)
if header != (b"GSY6",160,90,16000,80,10,22000000) or len(blob)!=2560672:
    raise ValueError("clip header/length")
print("clip",len(blob),hashlib.sha256(blob).hexdigest())
for track,seq,name,begin,end,length,expected in rows:
    if seq != 2 or track not in ("video","audio"):
        continue
    path=state/"cache"/"rv1106-01"/sid/name
    if path.stat().st_size != length or hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
        raise ValueError(name)
    print("original",name,length,expected)
