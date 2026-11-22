"""Run the pinned RK3576 worker and keep model output beside its input."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

LOCK = Path(__file__).with_name("rk3576.lock.json")
CONTROL_PROMPT = ("What is the color and shape of the object in the center, and what color "
                  "is the background? Answer briefly in English.")
FRAME_PROMPT = "用一句中文描述画面前景中最明显的物体及其可见外形。只描述这张静止图像。"


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def runtime_identity(lock):
    compatible = Path("/proc/device-tree/compatible").read_bytes().split(b"\0")
    if b"rockchip,rk3576" not in compatible:
        raise ValueError(f"unexpected platform: {compatible!r}")
    return {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "driver": lock["driver"], "lock_sha256": sha256(LOCK)}


def attest_runtime(lock):
    identity = runtime_identity(lock)
    driver = Path("/sys/kernel/debug/rknpu/version").read_text().strip()
    if driver != lock["driver"]:
        raise ValueError(f"unexpected NPU driver: {driver}")
    return identity


def require_root_owned(path):
    info = path.lstat()
    if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"expected root-owned, read-only-to-users path: {path}")


def model_paths(lock, asset_dir=None):
    paths = {}
    for name, (filename, expected) in lock["files"].items():
        if asset_dir is None:
            path = Path(filename).resolve(strict=True)
        else:
            path = asset_dir / Path(filename).name
            require_root_owned(path)
        if not path.is_file():
            raise ValueError(f"expected runtime file: {path}")
        if sha256(path) != expected:
            raise ValueError(f"SHA-256 mismatch: {path}")
        paths[name] = path
        print("OK", name, expected, flush=True)
    return paths


def checked_runtime(asset_dir=None):
    lock = json.loads(LOCK.read_text())
    if asset_dir is None:
        identity = attest_runtime(lock)
    else:
        asset_dir = Path(asset_dir).resolve(strict=True)
        require_root_owned(asset_dir)
        attestation = asset_dir / "runtime.json"
        require_root_owned(attestation)
        identity = runtime_identity(lock)
        if json.loads(attestation.read_text()) != identity:
            raise ValueError("NPU runtime attestation differs from this boot or release")
    paths = model_paths(lock, asset_dir)
    env = dict(os.environ, LD_LIBRARY_PATH=str(paths["rknn"].parent))
    env.pop("LD_PRELOAD", None)
    deps = subprocess.check_output(["ldd", paths["worker"]], env=env, text=True)
    for key in ("rknn", "rkllm"):
        match = re.search(r"^\s*" + re.escape(paths[key].name) + r" => (\S+)", deps, re.M)
        if not match or Path(match[1]).resolve() != paths[key]:
            raise ValueError(f"worker loads unexpected {key} library")
    print(identity["driver"], flush=True)
    return paths, env


def infer(paths, env, folder, prompt, source=None):
    image = folder / "frame.png"
    request = {"image": str(image.resolve()), "prompt": prompt}
    command = [paths["worker"], "--platform", "rk3576", "--vision", paths["vision"],
               "--language", paths["language"], "--max-context", "2048", "--max-tokens", "64"]
    started = time.monotonic()
    proc = subprocess.run(command, input=json.dumps(request) + "\n", text=True,
                          capture_output=True, timeout=240, env=env, errors="replace")
    (folder / "worker.log").write_text(proc.stderr + "\n--- stdout ---\n" + proc.stdout)
    proc.check_returncode()
    replies = []
    for line in proc.stdout.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("text"), str) and obj["text"].strip():
            replies.append(obj["text"].strip())
    if len(replies) != 1:
        raise ValueError(f"expected one caption; see {folder}/worker.log")
    result = {"kind": "model_caption", "text": replies[0], "prompt": prompt,
              "frame_sha256": sha256(image), "lock_sha256": sha256(LOCK),
              "elapsed_s": round(time.monotonic() - started, 3), "source": source}
    return result


def save_result(folder, result):
    path = folder / "caption.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    temp.replace(path)
    print(path, result["text"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "control", "trials"])
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--asset-dir", type=Path)
    args = parser.parse_args()
    paths, env = checked_runtime(args.asset_dir)
    if args.action == "check":
        return
    control = args.out / "control"
    if args.action == "control":
        control.mkdir(parents=True, exist_ok=False)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "color=white:s=448x448", "-vf",
                        "drawbox=x=112:y=112:w=224:h=224:color=red:t=fill",
                        "-frames:v", "1", "-threads", "1", control / "frame.png"], check=True)
        result = infer(paths, env, control, CONTROL_PROMPT)
        text = result["text"].lower()
        result["control_match"] = bool(re.search(r"\bred square\b", text) and
                                       re.search(r"\bwhite background\b|\bbackground is white\b", text))
        save_result(control, result)
        if not result["control_match"]:
            raise ValueError("control caption needs inspection; see control/frame.png and caption.json")
        return
    gate = json.loads((control / "caption.json").read_text())
    if (gate.get("control_match") is not True or gate.get("prompt") != CONTROL_PROMPT
            or gate["lock_sha256"] != sha256(LOCK)
            or gate["frame_sha256"] != sha256(control / "frame.png")):
        raise ValueError("run control with this lock first")
    for number in (1, 2, 3):
        folder = args.out / f"trial-{number}"
        source = json.loads((folder / "source.json").read_text())
        if source["frame_sha256"] != sha256(folder / "frame.png"):
            raise ValueError(f"{folder}: frame and source disagree")
        save_result(folder, infer(paths, env, folder, FRAME_PROMPT, source))


if __name__ == "__main__":
    main()
