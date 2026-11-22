#!/bin/bash
# Run from an empty, private acceptance directory that contains this m6/ directory.
set -euo pipefail
HERE=$(pwd -P)
M3=${M3:-/root/gsytrace-m34}
M4=${M4:-/root/gsytrace-m4/accept.j9KuiI}
READER=${READER:-/root/gsytrace-m4/m4}
P=${P:-/root/gsytrace-m3/.venv/bin/python}
HOST=${HOST:-192.168.1.62}
SID=${SID:-e548eb03-3b2b-4ff3-8f11-4105cd6c3490}
test -f "$HERE/m6/hub.py"
# An existing output directory is useful evidence from a previous run.
mkdir warm cold
"$P" - "$HERE" "$M3" "$M4" "$SID" <<'PY'
import sqlite3,sys
from pathlib import Path
from contextlib import closing
work,m3,m4=map(Path,sys.argv[1:4])
sys.path.insert(0,str(m3))
from store import init_db
from original_receiver import init_originals
src=(m4/'hub.sqlite3').resolve().as_uri()+'?mode=ro'
for mode in ('warm','cold'):
    dest=work/mode/'hub.db'
    init_db(dest)
    init_originals(dest)
    with closing(sqlite3.connect(dest, uri=True)) as db, db:
        db.execute("ATTACH DATABASE ? AS old",(src,))
        for table in ('sessions','segments'):
            db.execute(f"INSERT INTO main.{table} SELECT * FROM old.{table} WHERE device_id=? AND session_id=?",('rv1106-01',sys.argv[4]))
        assert db.execute("SELECT count(*) FROM main.sessions").fetchone()[0]==1
PY
pids=()
stop_lab() {
    for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
    wait || true
}
trap stop_lab EXIT
trap 'exit 0' TERM INT
"$P" -u "$M3/hub.py" --host "$HOST" --port 18769 --db cold/hub.db --cache "$HERE/cold/cache" >cold/m3.log 2>&1 &
pids+=("$!")
serve() {
    local mode=$1 port=$2 cache=$3
    "$P" -u m6/hub.py --host "$HOST" --port "$port" --db "$HERE/$mode/hub.db" --cache "$cache" \
        --sid "$SID" --m3 "$M3" --m4 "$READER" --audit "$HERE/$mode/clip.json" >"$mode/play.log" 2>&1 &
    pids+=("$!")
}
serve warm 18778 "$M4/cache"
serve cold 18779 "$HERE/cold/cache"
sleep 1
for pid in "${pids[@]}"; do kill -0 "$pid"; done
echo "READY warm=18778 cold=18779 originals=18769"
# All three are lab-owned children. Stop the group if any one exits.
wait -n
