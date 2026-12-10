"""Verify locked model assets and RK3576 runtime prerequisites."""
import hashlib
from pathlib import Path

LOCK = Path(__file__).with_name("rk3576.lock.json")
DEFAULT_ASSETS = Path("/opt/gsytrace/vlm-runtime")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def attest_runtime(lock):
    compatible = Path("/proc/device-tree/compatible").read_bytes().split(b"\0")
    if b"rockchip,rk3576" not in compatible:
        raise ValueError(f"unexpected platform: {compatible!r}")
    driver = Path("/sys/kernel/debug/rknpu/version").read_text().strip()
    if driver != lock["driver"]:
        raise ValueError(f"unexpected NPU driver: {driver}")


def require_root_owned(path):
    info = path.lstat()
    if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"expected root-owned, read-only-to-users path: {path}")
