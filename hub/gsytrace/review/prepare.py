"""从同步服务获取原片，把一轮尝试和它的来源时间一起写入复盘库。"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import wave

from gsytrace.models.asr import DEFAULT_CONFIG, SenseVoice
from gsytrace.sync.sources import audio_sources, overlapping_videos, sequences, video_sources

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    session_id TEXT PRIMARY KEY, label TEXT NOT NULL, mode TEXT NOT NULL,
    device_id TEXT NOT NULL, boot_id TEXT NOT NULL, started_us INTEGER NOT NULL,
    source_fingerprint TEXT NOT NULL, asr_revision TEXT NOT NULL, vad_revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    session_id TEXT NOT NULL REFERENCES attempts, seq INTEGER NOT NULL,
    path TEXT NOT NULL, sha256 TEXT NOT NULL, cache_file TEXT NOT NULL,
    start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    raw_text TEXT NOT NULL, corrected_text TEXT, revision INTEGER NOT NULL DEFAULT 0,
    operation TEXT NOT NULL DEFAULT '', observation TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(session_id,seq)
);
CREATE TABLE IF NOT EXISTS evidence (
    session_id TEXT NOT NULL, audio_seq INTEGER NOT NULL, video_seq INTEGER NOT NULL,
    path TEXT NOT NULL, sha256 TEXT NOT NULL, cache_file TEXT NOT NULL,
    start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    PRIMARY KEY(session_id,audio_seq,video_seq),
    FOREIGN KEY(session_id,audio_seq) REFERENCES notes(session_id,seq)
);
"""

def fetch(args):
    receiver = [str(args.receiver)] if args.receiver else ["-m", "gsytrace.sync.original_receiver"]
    for track in ("audio", "video"):
        for seq in sequences(args.manifest_db, args.device, args.sid, track):
            def call(action):
                cmd = [args.python, "-B", *receiver, "--db", args.manifest_db, "--cache", args.cache,
                       action, args.device, args.sid, track, str(seq)]
                return subprocess.check_output(cmd, text=True)

            # 同一个 fetch 中每片只排队一次；重复操作先看任务，正在传的继续等。
            try:
                status = call("status")
            except subprocess.CalledProcessError as error:
                if error.returncode != 1:  # 原片接收器用 1 表示上一次原片任务为 error
                    raise
                status = ""
            if not status.startswith("status=pending "):
                print(call("request").strip(), flush=True)
            deadline = time.monotonic() + 180
            while True:
                status = call("status")
                if status.startswith("status=ready "):
                    print("READY", track, seq, flush=True)
                    break
                if time.monotonic() >= deadline:
                    raise ValueError(f"{track} {seq} 等待超时；检查 RV 的 originals 连接后重跑 fetch")
                time.sleep(1)

def split_roles(text):
    """只归类有明确口述提示的分句。其他词仍完整保存在 raw_text。"""
    fields = {"operation": [], "observation": []}
    # 逗号常是 ASR 给“观察，纸面朝上”添的标点，保留同一句里的类别。
    for sentence in re.split(r"[。！？!?；;\n]+", text):
        role = None
        for clause in re.split(r"[，,]+", sentence):
            clause = clause.strip()
            match = re.match(r"^(操作|观察|结果)(?:\s*[：:]\s*(.*)|\s*)$", clause)
            if match:
                role = "operation" if match[1] == "操作" else "observation"
                clause = (match[2] or "").strip()
            elif clause.startswith(("我把", "我将", "我先", "我拿", "我放", "我移")):
                role = "operation"
            elif clause.startswith(("我看到", "我看见", "我听到", "我观察到", "观察不到")):
                role = "observation"
            if role and clause:
                fields[role].append(clause)
    return tuple("。".join(fields[key]) for key in ("operation", "observation"))

def fingerprint(items):
    rows = [(s.track, s.seq, s.file, str(s.path), s.sha256, s.start_us, s.end_us,
             s.started_us, s.boot_id) for s in items]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()

def known(db, args, digest):
    row = db.execute("SELECT device_id,label,mode,source_fingerprint FROM attempts WHERE session_id=?",
                     (args.sid,)).fetchone()
    if row is None:
        return False
    if tuple(row) != (args.device, args.label, args.mode, digest):
        raise ValueError("该会话已经导入，但来源、缓存目录、标题或模式与首次导入不同")
    return True

def ingest(args):
    if args.db.resolve() == args.manifest_db.resolve():
        raise ValueError("复盘库和同步清单库必须使用不同文件")
    if not args.label.strip():
        raise ValueError("请输入尝试名称")
    waves = audio_sources(args.manifest_db, args.cache, args.device, args.sid)
    videos = video_sources(args.manifest_db, args.cache, args.device, args.sid)
    by_seq = {v.seq: v for v in videos}
    digest = fingerprint(waves + videos)
    first = waves[0]
    with closing(sqlite3.connect(args.db, timeout=15)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        if known(db, args, digest):
            print("ALREADY_IMPORTED", args.sid)
            return
        model = SenseVoice(args.config)
        notes, evidence = [], []
        for w in waves:
            text = model.transcribe(w.path)
            operation, observation = split_roles(text)
            notes.append((args.sid, w.seq, w.file, w.sha256, str(w.path),
                          w.relative_start_us // 1000, w.relative_end_us // 1000,
                          text, operation, observation))
            # 使用未取整的单调时钟微秒相交，显示时才换算成毫秒。
            for match in overlapping_videos(args.manifest_db, args.device, args.sid, w.start_us, w.end_us):
                v = by_seq[match["seq"]]
                evidence.append((args.sid, w.seq, v.seq, v.file, v.sha256, str(v.path),
                                 v.relative_start_us // 1000, v.relative_end_us // 1000))
            print("ASR", w.file, repr(text), flush=True)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if known(db, args, digest):
                print("ALREADY_IMPORTED", args.sid)
                return
            db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?)",
                       (args.sid, args.label, args.mode, args.device, first.boot_id,
                        first.started_us, digest, model.revision, model.vad_revision))
            db.executemany("""INSERT INTO notes
                (session_id,seq,path,sha256,cache_file,start_ms,end_ms,raw_text,operation,observation)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", notes)
            db.executemany("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?)", evidence)
        print(f"IMPORTED {args.sid} audio={len(notes)} links={len(evidence)}")

def verify(args):
    if len(set(args.sessions)) != 3:
        raise ValueError("需要三个不同的真实会话 ID，按两次操作带观察、一次仅口述操作排列")
    uri = args.db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("复盘库完整性检查失败")
        for sid, expected in zip(args.sessions, ("normal", "normal", "spoken_only")):
            attempt = db.execute("SELECT mode FROM attempts WHERE session_id=?", (sid,)).fetchone()
            if attempt != (expected,):
                raise ValueError(f"{sid} 未导入或尝试类型不符")
            rows = db.execute("""SELECT seq,raw_text,operation,observation,revision
                                 FROM notes WHERE session_id=?""", (sid,)).fetchall()
            # 每一次都要有真实机器原文，以及人工回听确认过的操作。
            if not any(raw.strip() for _, raw, _, _, _ in rows):
                raise ValueError(f"{sid} 整次转写为空，请回听选定麦克风，补录有口述的新会话")
            if not any(op.strip() and rev > 0 for _, _, op, _, rev in rows):
                raise ValueError(f"{sid} 请在网页回听有操作的分片并保存")
            if expected == "normal" and not any(obs.strip() and rev > 0 for _, _, _, obs, rev in rows):
                raise ValueError(f"{sid} 请回听并确认实际观察")
            if expected == "spoken_only" and any(obs.strip() for _, _, _, obs, _ in rows):
                raise ValueError(f"{sid} 仅口述操作的尝试出现了观察，请回听核对")
            for seq, _, op, obs, _ in rows:
                if (op or obs) and not db.execute(
                    "SELECT 1 FROM evidence WHERE session_id=? AND audio_seq=?", (sid, seq)
                ).fetchone():
                    raise ValueError(f"{sid} 音频 {seq} 缺少同时间的画面来源")
            print(f"OK {sid} {expected} audio={len(rows)}")
    print("PASS 复盘数据检查。另请在 Windows 打开离线报告并回听。")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    pull, add, check = (sub.add_parser(name) for name in ("fetch", "ingest", "verify"))
    for cmd in (pull, add):
        cmd.add_argument("--manifest-db", "--m3", type=Path, required=True)
        cmd.add_argument("--cache", type=Path, required=True)
        cmd.add_argument("--device", default="rv1106-01")
        cmd.add_argument("--sid", required=True)
    pull.add_argument("--receiver", type=Path, help="optional alternative original receiver script")
    pull.add_argument("--python", "--m3-python", default=sys.executable)
    add.add_argument("--db", type=Path, required=True)
    add.add_argument("--label", required=True)
    add.add_argument("--mode", choices=("normal", "spoken_only"), required=True)
    add.add_argument("--config", default=DEFAULT_CONFIG)
    check.add_argument("--db", type=Path, required=True)
    check.add_argument("sessions", nargs=3)
    args = parser.parse_args()
    {"fetch": fetch, "ingest": ingest, "verify": verify}[args.action](args)

if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, sqlite3.Error, ValueError, wave.Error, subprocess.CalledProcessError) as error:
        sys.exit(f"REVIEW_ERROR {error}")
