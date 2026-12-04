#!/bin/sh
set -eu
version=${1:?usage: check_edge.sh VERSION [SESSION_ID]}
session=${2:-}
dir=$(readlink -f /opt/gsytrace/current)
[ "$(basename "$dir")" = "$version" ]
set -- $(cat "$dir/RELEASE")
[ "$("$dir/bin/gsy-recorder-ctl" --version)" = "$1+$2" ]
echo "active=$dir commit=$2"
"$dir/rv-app" status
(cd "$dir"; sha256sum -c FILES.sha256)
if [ -n "$session" ]; then
    case "$session" in *[!0-9a-f-]*) exit 2 ;; esac
    cd "/mnt/sdcard/gsytrace-m2/$session"
    sha256sum session.json segments.jsonl video-*.mp4 audio-*.wav
fi
