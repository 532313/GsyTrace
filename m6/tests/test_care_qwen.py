import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from care_qwen import QwenPipe


# This process uses the same private socket but no model or board-specific libraries.
WORKER = '''
import socket
import struct
import sys
import time


def reply(sock, content):
    sock.sendall(struct.pack('!I', len(content)) + content)


with socket.socket(fileno=int(sys.argv[2])) as sock, sock.makefile('rb') as request:
    if sys.argv[1].endswith('no-handshake'):
        time.sleep(30)
    reply(sock, b'ready')
    while header := request.read(4):
        size, = struct.unpack('!I', header)
        request.read(size)  # system
        size, = struct.unpack('!I', request.read(4))
        text = request.read(size)
        if text == b'no-reply':
            time.sleep(30)
        if text == b'large-reply':
            sock.sendall(struct.pack('!I', 129))
        else:
            reply(sock, text)
'''


class QwenPipeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'qwen-test'
        path.write_text('#!' + sys.executable + '\n' + WORKER)
        path.chmod(0o700)
        self.worker = path

    def test_reuses_started_worker(self):
        pipe = QwenPipe(self.worker, 'unused')
        self.addCleanup(pipe.close)
        pipe.warmup()
        pid = pipe.proc.pid
        self.assertEqual(pipe('合成系统标注', '数据'), '数据')
        self.assertEqual(pipe('同一进程', '复用'), '复用')
        self.assertEqual(pipe.proc.pid, pid)

    def test_times_out_hard_and_restarts(self):
        pipe = QwenPipe(self.worker, 'unused', request_timeout=0.2)
        self.addCleanup(pipe.close)
        pipe.warmup()
        initial = pipe.proc
        with self.assertRaises(TimeoutError):
            pipe('test only', 'no-reply')
        self.assertIsNotNone(initial.poll())
        self.assertEqual(pipe('test only', 'restarted'), 'restarted')
        self.assertIsNot(pipe.proc, initial)

    def test_startup_and_response_length_are_bounded(self):
        waiting = QwenPipe(self.worker, 'no-handshake', startup_timeout=0.2)
        self.addCleanup(waiting.close)
        with self.assertRaises(TimeoutError):
            waiting.warmup()
        self.assertIsNone(waiting.proc)
        pipe = QwenPipe(self.worker, 'unused')
        self.addCleanup(pipe.close)
        with self.assertRaises(ValueError):
            pipe('test only', 'large-reply')
        self.assertIsNone(pipe.proc)


if __name__ == '__main__':
    unittest.main()
