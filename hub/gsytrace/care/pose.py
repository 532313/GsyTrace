"""Connection to the persistent C++ JPEG-to-keypoints worker on RK3576."""
import json
import os
import socket
import struct
import subprocess
from pathlib import Path

POSE_RUNTIME = Path('/opt/gsytrace/edgefall-pose-runtime')


def pose_paths():
    return (os.environ.get('GSY_EDGEFALL_POSE', str(POSE_RUNTIME / 'gsy-pose')),
            os.environ.get('GSY_EDGEFALL_MODEL', str(POSE_RUNTIME / 'model.rknn')))


class PosePipe:
    def __init__(self, executable, model):
        self.command = [executable, '--model', model, '--jpeg-stream']
        self.proc = self.sock = self.reader = None

    def __call__(self, jpeg):
        if self.proc is None:
            parent, child = socket.socketpair()
            self.sock = parent
            self.sock.settimeout(3)
            with child:
                self.proc = subprocess.Popen(self.command, stdin=child, stdout=child)
            self.reader = parent.makefile('rb')
        self.sock.sendall(struct.pack('!I', len(jpeg)) + jpeg)
        line = self.reader.readline(256 * 1024)
        if not line.endswith(b'\n'):
            raise ValueError('incomplete pose result')
        return json.loads(line)

    def close(self):
        if self.reader:
            self.reader.close()
        if self.sock:
            self.sock.close()
        if self.proc:
            self.proc.kill()
            self.proc.wait()
        self.proc = self.sock = self.reader = None
