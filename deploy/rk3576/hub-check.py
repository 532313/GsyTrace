"""Wait for the local care HTTP endpoint during release activation."""
import json
import os
import time
from urllib.request import ProxyHandler, build_opener


def main():
    host = os.getenv("HOST", "0.0.0.0")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    url = f"http://{host}:{os.getenv('PLAY_PORT', '18878')}/healthz"
    client = build_opener(ProxyHandler({}))
    for attempt in range(15):
        try:
            with client.open(url, timeout=2) as response:
                if json.load(response) != {"ok": True}:
                    raise ValueError("unexpected health response")
            print("Care HTTP service ready")
            return
        except (OSError, ValueError):
            if attempt == 14:
                raise
            time.sleep(1)


if __name__ == "__main__":
    main()
