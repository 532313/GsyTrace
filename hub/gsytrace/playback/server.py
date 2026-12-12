"""Serve the care API and recorded event clips from the Hub."""
import argparse
import json
import os
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from gsytrace.care.events import database_busy
from gsytrace.care.http import CareAPI


class HubServer(ThreadingHTTPServer):
    care = None
    next_care_tick = 0

    def service_actions(self):
        super().service_actions()
        now = time.monotonic()
        if self.care is not None and now >= self.next_care_tick:
            self.next_care_tick = now + 1
            try:
                # Never wait for a writer on the accept loop. Retry on the next tick.
                self.care.store.expire(timeout=0)
            except sqlite3.Error as error:
                if not database_busy(error):
                    print("CARE_TIMER_ERROR", str(error), flush=True)


def single_byte_range(header, size):
    """Return [start, stop), or None to serve the full file for unsupported ranges."""
    match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', header.strip(), re.IGNORECASE)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if first:
        start = int(first)
        stop = min(int(last) + 1, size) if last else size
    else:
        start = max(0, size - int(last))
        stop = size
    if start >= stop:
        raise ValueError("Unsatisfiable byte range")
    return start, stop


class ClipHandler(BaseHTTPRequestHandler):
    disable_nagle_algorithm = True

    def log_request(self, code='-', size='-'):
        # Continuous frames and telemetry are counted, without high-rate journal writes.
        if self.path in ('/api/care/frame', '/api/care/stream', '/api/care/clips') and code in (200, 202):
            return
        super().log_request(code, size)

    def response_headers(self, status, content_type, length, extra_headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src data:; media-src 'self' blob:; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        for key, value in extra_headers:
            self.send_header(key, value)
        self.end_headers()

    def respond(self, status, payload, content_type):
        self.response_headers(status, content_type, len(payload))
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def respond_file(self, stream, content_type):
        size = os.fstat(stream.fileno()).st_size
        headers = [('Accept-Ranges', 'bytes')]
        requested = self.headers.get_all('Range', [])
        selected = None
        # With no ETag or Last-Modified validator, If-Range requires a full response.
        if len(requested) == 1 and 'If-Range' not in self.headers:
            try:
                selected = single_byte_range(requested[0], size)
            except ValueError:
                headers.append(('Content-Range', f'bytes */{size}'))
                self.response_headers(416, content_type, 0, headers)
                return
        start, stop = selected if selected is not None else (0, size)
        if selected is not None:
            headers.append(('Content-Range', f'bytes {start}-{stop - 1}/{size}'))
        stream.seek(start)
        remaining = stop - start
        # Bound each write; a slow reader can keep making progress beyond 20 seconds.
        self.connection.settimeout(20)
        try:
            self.response_headers(206 if selected is not None else 200, content_type, remaining, headers)
            while remaining:
                block = stream.read(min(remaining, 64 * 1024))
                if not block:
                    return
                self.wfile.write(block)
                remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def respond_json(self, status, value):
        self.respond(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def web_host(self):
        host = self.headers.get_all("Host", [])
        address, port = self.connection.getsockname()[:2]
        allowed = {f"{address}:{port}"}
        if address == "127.0.0.1":
            allowed.add(f"localhost:{port}")
        if port == 80:
            allowed.update(name.removesuffix(":80") for name in tuple(allowed))
        return host[0] if len(host) == 1 and host[0] in allowed else None

    def do_GET(self):
        if self.path == "/healthz":
            if not self.web_host():
                self.respond_json(403, {"error": "Open the page using the Hub address."})
            elif self.server.care is None:
                self.respond_json(503, {"ok": False})
            else:
                self.respond_json(200, {"ok": True})
            return
        self.serve_care()

    def do_POST(self):
        self.serve_care()

    def serve_care(self):
        if self.server.care is None or not self.server.care.serve(self):
            self.send_error(404)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18878)
    cfg = parser.parse_args()
    with HubServer((cfg.host, cfg.port), ClipHandler) as server:
        try:
            server.care = CareAPI.from_environment()
        except ValueError as error:
            parser.error(str(error))
        print("LISTEN", server.server_address, flush=True)
        try:
            server.serve_forever()
        finally:
            if server.care.live is not None:
                server.care.live.close()


if __name__ == "__main__":
    main()
