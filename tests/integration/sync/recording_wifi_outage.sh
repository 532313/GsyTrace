#!/bin/sh
set -eu

hub=${1:?usage: sh recording_wifi_outage.sh HUB_HOST WATCH_LOG WATCH_PID}
sd=/mnt/sdcard/gsytrace-m2
release=${GSYTRACE_RELEASE_DIR:-/opt/gsytrace/current}
watch_log=${2:?missing WATCH_LOG}
watch_pid=${3:?missing WATCH_PID}
case "$watch_pid" in ''|*[!0-9]*|0|1) exit 2 ;; esac
[ -f "$watch_log" ] && kill -0 "$watch_pid"
[ -x "$release/bin/gsy-recorder" ]

fail() { echo "FAIL $*" >&2; exit 1; }
wifi_state() { wpa_cli -i wlan0 status | sed -n 's/^wpa_state=//p'; }

set -f
set -- ${SSH_CONNECTION:-}
set +f
[ "$#" -eq 4 ] || fail "run over SSH through the USB network interface"
case " $(ip route get "$1" from "$3") " in
  *' dev usb0 '*) ;;
  *) fail "SSH must use usb0" ;;
esac
case " $(ip route get "$hub") " in
  *' dev wlan0 '*) ;;
  *) fail "Hub must be reachable via wlan0" ;;
esac
[ "$(wifi_state)" = COMPLETED ] || fail "wlan0 is not associated"
if pidof gsy-recorder >/dev/null 2>&1; then
    fail "another gsy-recorder is running"
fi

log_parent=${GSYTRACE_TEST_EVIDENCE_PARENT:-/tmp}
out=$(mktemp -d "$log_parent/gsytrace-wifi-outage.XXXXXX")
echo "evidence_dir=$out"
note() { printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*" | tee -a "$out/events.log"; }

needs_reconnect=0
reconnect() {
    wpa_cli -i wlan0 reconnect | grep -qx OK || return 1
    needs_reconnect=0
}
cleanup() {
    if [ "$needs_reconnect" -eq 1 ]; then
        reconnect || echo "Run: wpa_cli -i wlan0 reconnect" >&2
    fi
}
trap cleanup 0
trap 'exit 130' INT
trap 'exit 143' HUP TERM

export LD_LIBRARY_PATH=/oem/usr/lib:/oem/lib
"$release/bin/gsy-recorder" record --seconds 30 --mic 0 >"$out/record.log" 2>&1 &
rec_pid=$!
for i in $(seq 1 15); do
    grep -q 'START mono_ms=' "$out/record.log" && break
    kill -0 "$rec_pid" 2>/dev/null || fail "recorder exited; see $out/record.log"
    sleep 1
done
grep -q 'START mono_ms=' "$out/record.log" || fail "recorder did not start; see $out/record.log"
note "RECORDING_STARTED"

needs_reconnect=1
wpa_cli -i wlan0 disconnect | grep -qx OK || fail "Wi-Fi disconnect rejected"
for i in $(seq 1 5); do
    [ "$(wifi_state)" = DISCONNECTED ] && break
    sleep 1
done
[ "$(wifi_state)" = DISCONNECTED ] || fail "wlan0 did not disconnect"
note "WIFI_DISCONNECTED"

for i in $(seq 1 50); do
    kill -0 "$rec_pid" 2>/dev/null || break
    sleep 1
done
if kill -0 "$rec_pid" 2>/dev/null; then
    kill -INT "$rec_pid" 2>/dev/null || true
    fail "recorder did not finalize in time; see $out/record.log"
fi
wait "$rec_pid" || fail "recording failed; see $out/record.log"
session_dir=$(sed -n 's/^session_dir=//p' "$out/record.log" | tail -n 1)
case "$session_dir" in "$sd"/*) ;; *) fail "unexpected session directory" ;; esac
sid=${session_dir##*/}
[ "$(wifi_state)" = DISCONNECTED ] || fail "wlan0 recovered before recording completed"
grep -Eq '"state"[[:space:]]*:[[:space:]]*"complete"' "$session_dir/session.json" ||
    fail "session did not finalize"
grep -q 'video_exit=0' "$out/record.log" || fail "video did not stop cleanly"
grep -q 'audio_exit=0' "$out/record.log" || fail "audio did not stop cleanly"
note "LOCAL_COMPLETE sid=$sid segments=$(wc -l <"$session_dir/segments.jsonl") wifi=DISCONNECTED"

for i in $(seq 1 35); do
    [ "$(wifi_state)" = DISCONNECTED ] || fail "wlan0 recovered before the retry"
    kill -0 "$watch_pid" || fail "watch process exited"
    grep -qF "MANIFEST_RETRY session_id=$sid " "$watch_log" && break
    sleep 1
done
grep -F "MANIFEST_RETRY session_id=$sid " "$watch_log" || fail "no retry for this session"
if grep -qF "MANIFEST_ACK session_id=$sid " "$watch_log"; then
    fail "unexpected ACK during outage"
fi

reconnect || fail "Wi-Fi reconnect rejected"
route=
for i in $(seq 1 35); do
    if [ "$(wifi_state)" = COMPLETED ]; then
        route=$(ip route get "$hub" 2>/dev/null || true)
        case " $route " in *' dev wlan0 '*) break ;; esac
    fi
    sleep 1
done
[ "$(wifi_state)" = COMPLETED ] || fail "wlan0 did not re-associate"
case " $route " in
  *' dev wlan0 '*) ;;
  *) fail "Hub route via wlan0 did not return within 35 seconds" ;;
esac
note "WIFI_RECONNECTED watch_pid=$watch_pid"
printf '%s\n' "$route"

for i in $(seq 1 45); do
    kill -0 "$watch_pid" || fail "watch process exited"
    grep -F "MANIFEST_ACK session_id=$sid " "$watch_log" | grep -q ' result=stored$' && break
    sleep 1
done
grep -F "MANIFEST_ACK session_id=$sid " "$watch_log" | grep ' result=stored$' ||
    fail "no stored ACK after reconnection"
note "PASS recording_outage sid=$sid session_dir=$session_dir watch_pid=$watch_pid"
