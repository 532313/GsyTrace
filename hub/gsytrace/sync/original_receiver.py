import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from websockets.exceptions import ConnectionClosed


CHUNK_BYTES = 65536
IO_TIMEOUT = 30
DEVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
KEY = "device_id = ? AND session_id = ? AND track = ? AND seq = ?"


def connect(path):
    db = sqlite3.connect(path, timeout=2.0)
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init_originals(db_path):
    with closing(connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS original_jobs (
                device_id  TEXT NOT NULL,
                session_id TEXT NOT NULL,
                track      TEXT NOT NULL,
                seq        INTEGER NOT NULL,
                status     TEXT NOT NULL CHECK (status IN ('pending', 'ready', 'error')),
                error      TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (device_id, session_id, track, seq),
                FOREIGN KEY (device_id, session_id, track, seq)
                    REFERENCES segments (device_id, session_id, track, seq)
            )
        """)


def cache_paths(cache_root, key):
    device, session_id, track, seq = key
    if (not DEVICE.fullmatch(device) or not UUID.fullmatch(session_id)
            or track not in ("video", "audio") or not 0 <= seq < 2**32):
        raise ValueError("invalid device, session, track, or seq")
    ext = "mp4" if track == "video" else "wav"
    final = cache_root / device / session_id / f"{track}-{seq:06d}.{ext}"
    return final, final.with_name(final.name + ".part")


def file_size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def matches_manifest(path, size, digest):
    if file_size(path) != size:
        return False
    sha = hashlib.sha256()
    with path.open("rb") as media:
        for block in iter(lambda: media.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest() == digest


def set_job(db_path, key, status, error=""):
    with closing(connect(db_path)) as db, db:
        db.execute(f"UPDATE original_jobs SET status = ?, error = ? WHERE {KEY}",
                   (status, error) + key)


def next_job(db_path, device):
    with closing(connect(db_path)) as db:
        return db.execute("""
            SELECT j.device_id, j.session_id, j.track, j.seq, s.bytes, s.sha256
            FROM original_jobs j
            JOIN segments s USING (device_id, session_id, track, seq)
            WHERE j.device_id = ? AND j.status = 'pending'
            ORDER BY j.rowid LIMIT 1
        """, (device,)).fetchone()


async def send(ws, kind, **fields):
    await ws.send(json.dumps({"v": 1, "type": kind, **fields}))


class TransferError(Exception):
    pass


async def receive(ws, request_id):
    raw = await asyncio.wait_for(ws.recv(), timeout=IO_TIMEOUT)
    if isinstance(raw, bytes):
        return raw
    try:
        message = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise TransferError("invalid JSON frame") from error
    if (not isinstance(message, dict) or type(message.get("v")) is not int
            or message["v"] != 1 or message.get("id") != request_id):
        raise TransferError("invalid transfer envelope")
    if message.get("type") == "original.error":
        reason = message.get("reason", "edge reported failure")
        raise TransferError(str(reason)[:160])
    return message


async def expect(ws, request_id, kind, offset):
    message = await receive(ws, request_id)
    if (not isinstance(message, dict) or message.get("type") != kind
            or type(message.get("offset")) is not int or message["offset"] != offset):
        raise TransferError(f"expected {kind} at offset {offset}")


class OriginalReceiver:
    def __init__(self, db_path, cache_root, drop_once_after=None):
        self.db_path = db_path
        self.cache_root = cache_root
        self.drop_once_after = drop_once_after or 0
        self.active_devices = set()

    async def handle(self, ws, device):
        if device in self.active_devices:
            await ws.close(code=1013, reason="device already connected")
            return
        self.active_devices.add(device)
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while asyncio.get_running_loop().time() < deadline:
                job = next_job(self.db_path, device)
                if job is not None:
                    await self.transfer(ws, tuple(job[:4]), job[4], job[5])
                    return
                await asyncio.sleep(0.5)
            await send(ws, "original.idle")
        except ConnectionClosed:
            pass
        except (OSError, sqlite3.Error) as error:
            print(f"ORIGINAL_HUB_ERROR device_id={device} reason={error}", flush=True)
            await ws.close(code=1011, reason="original storage failed")
        finally:
            self.active_devices.remove(device)

    async def transfer(self, ws, key, total, digest):
        device, session_id, track, seq = key
        request_id = f"{session_id}:{track}:{seq}"
        label = f"device_id={device} id={request_id}"
        final, partial = cache_paths(self.cache_root, key)
        if await asyncio.to_thread(matches_manifest, final, total, digest):
            partial.unlink(missing_ok=True)
            set_job(self.db_path, key, "ready")
            print(f"ORIGINAL_CACHE_HIT {label} bytes={total}", flush=True)
            await send(ws, "original.idle")
            return

        partial.parent.mkdir(parents=True, exist_ok=True)
        offset = file_size(partial)
        if offset > total:
            partial.unlink()
            offset = 0

        print(f"ORIGINAL_REQUEST {label} offset={offset} bytes={total}", flush=True)
        try:
            await send(ws, "original.request", id=request_id, session_id=session_id,
                       track=track, seq=seq, offset=offset, bytes=total, sha256=digest)
            await expect(ws, request_id, "original.begin", offset)
            with partial.open("ab", buffering=0) as output:
                while offset < total:
                    frame = await receive(ws, request_id)
                    if (not isinstance(frame, bytes) or len(frame) < 9
                            or len(frame) - 8 > min(CHUNK_BYTES, total - offset)
                            or int.from_bytes(frame[:8], "big") != offset):
                        raise TransferError(f"invalid chunk at offset {offset}")
                    data = frame[8:]
                    if output.write(data) != len(data):
                        os.ftruncate(output.fileno(), offset)
                        raise OSError("short write to partial file")
                    await asyncio.to_thread(os.fsync, output.fileno())
                    offset += len(data)
                    if (self.drop_once_after and track == "video"
                            and self.drop_once_after <= offset < total):
                        self.drop_once_after = 0
                        print(f"ORIGINAL_INJECT_DROP {label} offset={offset} "
                              f"partial_bytes={file_size(partial)} "
                              f"final_exists={str(final.exists()).lower()}", flush=True)
                        await ws.close(code=1012, reason="test transfer disconnect")
                        return
                    await send(ws, "original.chunk_ack", id=request_id, offset=offset)
            await expect(ws, request_id, "original.end", total)
            if not await asyncio.to_thread(matches_manifest, partial, total, digest):
                raise TransferError("assembled original has incorrect length or SHA-256")
            os.replace(partial, final)
            directory_fd = os.open(final.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                await asyncio.to_thread(os.fsync, directory_fd)
            finally:
                os.close(directory_fd)
            set_job(self.db_path, key, "ready")
            print(f"ORIGINAL_READY {label} bytes={total} sha256={digest}", flush=True)
            await send(ws, "original.ack", id=request_id, offset=total)
        except (ConnectionClosed, asyncio.TimeoutError):
            print(f"ORIGINAL_INTERRUPTED {label} offset={offset}", flush=True)
            await ws.close(code=1013, reason="retry original transfer")
        except TransferError as error:
            partial.unlink(missing_ok=True)
            set_job(self.db_path, key, "error", str(error))
            print(f"ORIGINAL_REJECT {label} reason={error}", flush=True)
            await ws.close(code=1008, reason="original transfer rejected")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("action", choices=("request", "status"))
    parser.add_argument("device_id")
    parser.add_argument("session_id")
    parser.add_argument("track", choices=("video", "audio"))
    parser.add_argument("seq", type=int)
    args = parser.parse_args()
    key = (args.device_id, args.session_id, args.track, args.seq)
    try:
        final, partial = cache_paths(args.cache, key)
        if not args.db.is_file():
            raise ValueError("database does not exist; start the Hub and send the manifest")
        with closing(connect(args.db)) as db, db:
            segment = db.execute(f"SELECT bytes, sha256 FROM segments WHERE {KEY}",
                                 key).fetchone()
            if segment is None:
                raise ValueError("segment not in the manifest database")
            if args.action == "request":
                cached = matches_manifest(final, *segment)
                state = "ready" if cached else "pending"
                db.execute("""
                    INSERT INTO original_jobs (device_id, session_id, track, seq, status)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (device_id, session_id, track, seq) DO UPDATE SET
                        status = excluded.status, error = ''
                """, key + (state,))
                print(f"{'CACHE_HIT' if cached else 'QUEUED'} file={final}")
            status = db.execute(f"SELECT status, error FROM original_jobs WHERE {KEY}",
                                key).fetchone()
        state, error = status if status is not None else ("unqueued", "")
        print(f"status={state} partial_bytes={file_size(partial)} "
              f"bytes={segment[0]} sha256={segment[1]} file={final}")
        if error:
            print(f"error={error}")
        return 0 if state != "error" else 1
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"ORIGINAL_CLI_ERROR {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
