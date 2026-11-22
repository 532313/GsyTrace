import argparse
import asyncio
import json
import re
import sqlite3
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed
from original_receiver import OriginalReceiver, init_originals
from store import ManifestConflict, init_db, store_manifest

DEVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
SESSION_KEYS = {"version", "session_id", "boot_id", "state", "started_us", "ended_us"}
SEGMENT_KEYS = {"track", "seq", "file", "start_us", "end_us", "bytes", "sha256"}


def uint(value, maximum=(1 << 63) - 1):
    return type(value) is int and 0 <= value <= maximum


def valid_string(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_manifest(message):
    if (
        not isinstance(message, dict)
        or message.keys() != {"v", "type", "session", "segments"}
        or type(message["v"]) is not int
        or message["v"] != 1
        or message["type"] != "manifest.put"
    ):
        raise ValueError("invalid manifest envelope")

    session = message["session"]
    if (
        not isinstance(session, dict)
        or session.keys() != SESSION_KEYS
        or type(session["version"]) is not int
        or session["version"] != 1
        or session["state"] != "complete"
        or not valid_string(UUID, session["session_id"])
        or not valid_string(UUID, session["boot_id"])
        or not uint(session["started_us"])
        or not uint(session["ended_us"])
        or not 0 < session["started_us"] <= session["ended_us"]
    ):
        raise ValueError("invalid session")

    segments = message["segments"]
    if not isinstance(segments, list) or not segments:
        raise ValueError("segments must be a non-empty array")

    seen = set()
    for row in segments:
        if not isinstance(row, dict) or row.keys() != SEGMENT_KEYS:
            raise ValueError("invalid segment fields")
        track = row["track"]
        seq = row["seq"]
        if track not in ("video", "audio") or not uint(seq, (1 << 32) - 1):
            raise ValueError("invalid track or seq")
        ext = "mp4" if track == "video" else "wav"
        if (
            row["file"] != f"{track}-{seq:06d}.{ext}"
            or not uint(row["start_us"])
            or not uint(row["end_us"])
            or row["start_us"] >= row["end_us"]
            or not uint(row["bytes"])
            or row["bytes"] == 0
            or not valid_string(SHA256, row["sha256"])
        ):
            raise ValueError("invalid segment data")
        if (track, seq) in seen:
            raise ValueError("duplicate track and seq")
        seen.add((track, seq))

    return session, segments


async def receive_manifest(ws, device, db_path):
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=5)
        if not isinstance(raw, str):
            raise ValueError("manifest must be a text message")
        session, segments = validate_manifest(json.loads(raw))
    except ConnectionClosed:
        return
    except (TimeoutError, ValueError, RecursionError) as error:
        print(f"MANIFEST_REJECT device_id={device} reason={error}", flush=True)
        await ws.close(code=1008, reason="invalid or missing manifest")
        return

    session_id = session["session_id"]
    try:
        result = await asyncio.to_thread(
            store_manifest, db_path, device, session, segments
        )
    except ManifestConflict:
        print(f"MANIFEST_CONFLICT device_id={device} session_id={session_id}", flush=True)
        await ws.close(code=1008, reason="manifest conflict")
        return
    except sqlite3.Error as error:
        print(f"MANIFEST_DB_ERROR device_id={device} session_id={session_id} "
              f"reason={error}", flush=True)
        await ws.close(code=1011, reason="SQLite write failed")
        return

    count = len(segments)
    print(f"MANIFEST_COMMITTED device_id={device} session_id={session_id} "
          f"segments={count} result={result}", flush=True)
    try:
        await ws.send(json.dumps({
            "v": 1,
            "type": "manifest.ack",
            "device_id": device,
            "session_id": session_id,
            "segment_count": count,
            "result": result,
        }))
    except ConnectionClosed:
        print(f"MANIFEST_ACK_INTERRUPTED session_id={session_id}", flush=True)

async def handle(ws, db_path, originals):
    route = ws.request.path
    if route not in ("/sync", "/originals"):
        await ws.close(code=1008, reason="use /sync or /originals")
        return

    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=5)
        if not isinstance(raw, str):
            await ws.close(code=1003, reason="text hello required")
            return
        message = json.loads(raw)
    except json.JSONDecodeError:
        await ws.close(code=1008, reason="invalid JSON")
        return
    except TimeoutError:
        await ws.close(code=1008, reason="hello timeout")
        return
    except ConnectionClosed:
        return

    if (
        not isinstance(message, dict)
        or message.keys() != {"v", "type", "device_id"}
        or type(message["v"]) is not int
        or message["v"] != 1
        or message["type"] != "hello"
        or not isinstance(message["device_id"], str)
        or not DEVICE.fullmatch(message["device_id"])
    ):
        await ws.close(code=1008, reason="invalid hello")
        return

    device = message["device_id"]
    print(f"HELLO device_id={device}", flush=True)
    await ws.send(json.dumps({"v": 1, "type": "hello_ack", "device_id": device}))
    if route == "/originals":
        await originals.handle(ws, device)
    else:
        await receive_manifest(ws, device, db_path)

async def main(host, port, db_path, cache_root, drop_once_after):
    db_path = db_path.resolve()
    init_db(db_path)
    init_originals(db_path)
    originals = OriginalReceiver(db_path, cache_root.resolve(), drop_once_after)

    async def handler(ws):
        await handle(ws, db_path, originals)

    async with serve(handler, host, port, max_size=64 * 1024 + 8, compression=None):
        print(f"LISTEN ws://{host}:{port}/sync "
              f"originals=ws://{host}:{port}/originals db={db_path}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--db", type=Path,
                        default=Path(__file__).resolve().parent / "state" / "m3.sqlite3")
    parser.add_argument("--cache", type=Path,
                        default=Path(__file__).resolve().parent / "cache")
    parser.add_argument("--drop-once-after", type=int, default=0)
    args = parser.parse_args()
    if args.drop_once_after < 0:
        parser.error("--drop-once-after must be nonnegative")
    try:
        asyncio.run(main(args.host, args.port, args.db, args.cache, args.drop_once_after))
    except KeyboardInterrupt:
        pass
