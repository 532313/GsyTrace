"""Local bounded IPC for the persistent RK3576 text classifier."""
import json
import os
import socket
import struct
import subprocess
import time
from pathlib import Path


class QwenPipe:
    def __init__(self, worker, model, *, startup_timeout=12, request_timeout=5):
        self.worker, self.model = Path(worker), Path(model)
        self.startup_timeout, self.request_timeout = startup_timeout, request_timeout
        self.proc = self.sock = None

    @classmethod
    def from_environment(cls):
        root = Path(__file__).resolve().parents[1]
        model, _ = json.loads((root / 'm5/rk3576.lock.json').read_text())['files']['language']
        runtime = Path(os.environ.get('GSY_CARE_QWEN_RUNTIME', '/opt/gsytrace/care-qwen-runtime'))
        return cls(runtime / 'gsy-care-qwen', runtime / model)

    def read(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('local Qwen reply timed out')
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(size - len(data))
            except socket.timeout as error:
                raise TimeoutError('local Qwen reply timed out') from error
            if not chunk:
                raise OSError('local Qwen worker exited')
            data.extend(chunk)
        return data

    def reply(self, deadline):
        size, = struct.unpack('!I', self.read(4, deadline))
        if size > 128:
            raise ValueError('local Qwen reply is too long')
        return self.read(size, deadline).decode('utf-8')

    def warmup(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                if self.sock is not None:
                    return
                raise TimeoutError('previous local Qwen worker is still stopping')
            self.close()
        parent, child = socket.socketpair()
        self.sock = parent
        environment = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
                       'LD_LIBRARY_PATH': str(self.worker.parent)}
        try:
            with child:
                self.proc = subprocess.Popen(
                    [self.worker, self.model, str(child.fileno())],
                    pass_fds=(child.fileno(),), env=environment,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            if self.reply(time.monotonic() + self.startup_timeout) != 'ready':
                raise ValueError('invalid local Qwen handshake')
        except (OSError, ValueError, subprocess.SubprocessError):
            self.close()
            raise

    def __call__(self, system, observation):
        encoded = [text.encode('utf-8') for text in (system, observation)]
        if any(not 1 <= len(text) <= 4096 or b'\0' in text for text in encoded):
            raise ValueError('invalid local Qwen request')
        self.warmup()
        deadline = time.monotonic() + self.request_timeout
        self.sock.settimeout(self.request_timeout)
        request = b''.join(struct.pack('!I', len(text)) + text for text in encoded)
        try:
            try:
                self.sock.sendall(request)
            except socket.timeout as error:
                raise TimeoutError('local Qwen request timed out') from error
            return self.reply(deadline)
        except (OSError, ValueError):
            self.close()
            raise

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                # A driver-stalled process may be slow to exit even after SIGKILL.
                # Keep its handle so a new one cannot be started while it owns NPU resources.
                return
            self.proc = None
