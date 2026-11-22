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


def checked_runtime():
    lock = json.loads(LOCK.read_text())
    compatible = Path("/proc/device-tree/compatible").read_bytes().split(b"\0")
    driver = Path("/sys/kernel/debug/rknpu/version").read_text().strip()
    if b"rockchip,rk3576" not in compatible or driver != lock["driver"]:
        raise ValueError(f"unexpected platform or driver: {compatible!r}, {driver}")
    paths = {}
    for name, (filename, expected) in lock["files"].items():
        path = Path(filename).resolve(strict=True)
        if sha256(path) != expected:
            raise ValueError(f"SHA-256 mismatch: {path}")
        paths[name] = path
        print("OK", name, expected, flush=True)
    env = dict(os.environ, LD_LIBRARY_PATH=str(paths["rknn"].parent))
    env.pop("LD_PRELOAD", None)
    deps = subprocess.check_output(["ldd", paths["worker"]], env=env, text=True)
    for key in ("rknn", "rkllm"):
        match = re.search(r"^\s*" + re.escape(paths[key].name) + r" => (\S+)", deps, re.M)
        if not match or Path(match[1]).resolve() != paths[key]:
            raise ValueError(f"worker loads unexpected {key} library")
    print(driver, flush=True)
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
    args = parser.parse_args()
    paths, env = checked_runtime()
    if args.action == "check":
        return
    control = args.out / "control"
    if args.action == "control":
        control.mkdir(parents=True, exist_ok=False)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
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
