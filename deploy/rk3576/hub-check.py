"""Require a sync handshake and a working HTTP handler before accepting a release."""
import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
from websockets.legacy.client import connect


async def ready():
    host = os.getenv("HOST", "192.168.1.62")
    async with connect(f"ws://{host}:{os.getenv('SYNC_PORT','18865')}/sync", open_timeout=2) as sock:
        await sock.send(json.dumps({"v": 1, "type": "hello", "device_id": "release-check"}))
        reply = json.loads(await asyncio.wait_for(sock.recv(), 2))
        if reply != {"v": 1, "type": "hello_ack", "device_id": "release-check"}:
            raise ValueError("unexpected hello_ack")
    # Check routing without fetching footage or needing a connected Edge.
    url = f"http://{host}:{os.getenv('PLAY_PORT','18878')}/api/sessions"
    with urllib.request.urlopen(url, timeout=2) as response:
        catalog = json.load(response)
    if not isinstance(catalog.get("sessions"), list) or not isinstance(catalog.get("selected"), dict):
        raise ValueError("unexpected playback catalog")


async def main():
    for n in range(15):
        try:
            await ready()
            print("Sync hello_ack and playback HTTP route ready")
            return
        except (OSError, ValueError, asyncio.TimeoutError) as exc:
            if n == 14:
                raise
            await asyncio.sleep(1)


asyncio.run(main())
