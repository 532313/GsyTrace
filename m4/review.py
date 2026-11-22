"""校正一个会话，或把选定会话连同原声导出为离线 HTML。"""
import argparse
import base64
import hashlib
import html
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit

STYLE = """
body{max-width:55rem;margin:2rem auto;padding:0 1rem;font:17px/1.55 system-ui;color:#24343c}
article{border-top:1px solid #cad4d6;padding:1rem 0} textarea{width:96%;font:inherit}
code{overflow-wrap:anywhere} audio{max-width:100%} button{padding:.4rem .9rem}
.transcript{white-space:pre-wrap} .source{font-size:.9rem;color:#43595f}
"""
esc = html.escape


def page(title, content):
    return (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{esc(title)}</title><style>{STYLE}</style>'
            f'<body><h1>{esc(title)}</h1>{content}</body></html>').encode("utf-8")


def stamp(ms):
    minutes, remainder = divmod(abs(ms), 60000)
    sign = "-" if ms < 0 else ""
    return f"{sign}{minutes:02d}:{remainder // 1000:02d}.{remainder % 1000:03d}"


def load_session(db, sid):
    attempt = db.execute("SELECT * FROM attempts WHERE session_id=?", (sid,)).fetchone()
    if attempt is None:
        raise ValueError(f"会话尚未转录 {sid}")
    notes = db.execute(
        "SELECT * FROM notes WHERE session_id=? ORDER BY start_ms,seq", (sid,)
    ).fetchall()
    if not notes:
        raise ValueError(f"会话没有可校正的音频分片 {sid}")
    return attempt, notes


def media_bytes(note):
    data = Path(note["cache_file"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != note["sha256"]:
        raise ValueError(f'缓存原片的 SHA-256 与清单不一致 {note["path"]}')
    return data


def pictures(db, sid, audio_seq, editing):
    videos = db.execute(
        "SELECT * FROM evidence WHERE session_id=? AND audio_seq=? ORDER BY start_ms,video_seq",
        (sid, audio_seq))
    items = []
    for v in videos:
        link = ""
        if editing and v["cache_file"] and Path(v["cache_file"]).is_file():
            link = f' <a href="/video/{v["video_seq"]}" target="_blank" rel="noopener">播放该 MP4</a>'
        items.append(f'<li>{stamp(v["start_ms"])} – {stamp(v["end_ms"])} · '
                     f'<code>{esc(v["path"])}</code>{link}<br>'
                     f'SHA-256 <code>{esc(v["sha256"])}</code></li>')
    if not items:
        return "<p>本音频区间没有相交的视频分片。</p>"
    return '<div class="source">同一时段的现场画面<ul>' + ''.join(items) + '</ul></div>'


def session_view(db, sid, token=None):
    attempt, notes = load_session(db, sid)
    mode = {"normal": "操作并口述", "spoken_only": "仅口述操作"}[attempt["mode"]]
    parts = [f'<section><h2>{esc(attempt["label"])}</h2><p>{mode} · '
             f'会话 <code>{esc(sid)}</code></p>',
             f'<p class="source">设备 <code>{esc(attempt["device_id"])}</code> · '
             f'启动编号 <code>{esc(attempt["boot_id"])}</code><br>'
             f'SenseVoice 版本 <code>{esc(attempt["asr_revision"])}</code> · '
             f'VAD 版本 <code>{esc(attempt["vad_revision"])}</code></p>',
             '<p>时间范围来自 M2 音频分片，以录制开始为零点。回听后再确认具体词句。</p>']
    for n in notes:
        seq, raw, corrected = n["seq"], n["raw_text"], n["corrected_text"]
        url = (f'/audio/{seq}' if token else
               'data:audio/wav;base64,' + base64.b64encode(media_bytes(n)).decode("ascii"))
        parts.append(f'<article id="n{seq}"><h3>音频分片 {seq} · '
                     f'{stamp(n["start_ms"])} – {stamp(n["end_ms"])}</h3>'
                     f'<p class="source">原片 <code>{esc(n["path"])}</code><br>'
                     f'SHA-256 <code>{esc(n["sha256"])}</code></p>'
                     f'<audio controls preload="none" src="{url}"></audio>'
                     f'<p>SenseVoice 原文</p><p class="transcript">{esc(raw) or "（空）"}</p>')
        current = raw if corrected is None else corrected
        state = "待人工核对" if corrected is None else f'人工已确认 · 版本 {n["revision"]}'
        if token:
            parts.append(f'<form method="post" action="/save/{seq}" accept-charset="UTF-8">'
                         f'<input type="hidden" name="token" value="{token}">'
                         f'<input type="hidden" name="revision" value="{n["revision"]}">'
                         f'<label>校正文稿（{state}）<br>'
                         f'<textarea name="text" rows="3">\n{esc(current)}</textarea></label><br>'
                         f'<label>操作<br><textarea name="operation" rows="2">\n'
                         f'{esc(n["operation"])}</textarea></label><br>'
                         f'<label>观察（录音未提及时留空）<br>'
                         f'<textarea name="observation" rows="2" placeholder="未记录">\n'
                         f'{esc(n["observation"])}</textarea></label><br>'
                         f'<button>保存此分片</button></form>')
        else:
            parts.append(f'<p>复盘文稿（{state}）</p>'
                         f'<p class="transcript">{esc(current) or "（空）"}</p>')
            for field, label in (("operation", "操作"), ("observation", "观察")):
                parts.append(f'<p class="transcript"><b>{label}</b>　{esc(n[field]) or "未记录"}</p>')
        parts.append(pictures(db, sid, seq, bool(token)))
        parts.append("</article>")
    return "".join(parts) + "</section>"


class ReviewHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.db = sqlite3.connect(self.server.db_uri, uri=True)
        self.db.row_factory = sqlite3.Row

    def finish(self):
        try:
            super().finish()
        finally:
            self.db.close()

    def send_bytes(self, code, mime, body):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def message(self, code, text):
        self.send_bytes(code, "text/html; charset=utf-8",
                        page("口述复盘", f'<p>{esc(text)}</p><a href="/">重新打开会话</a>'))

    def do_GET(self):
        path = urlsplit(self.path).path
        srv = self.server
        try:
            if path == "/":
                content = session_view(self.db, srv.sid, srv.token)
                self.send_bytes(200, "text/html; charset=utf-8", page("口述校正", content))
            elif path.startswith(("/audio/", "/video/")):
                kind, seq = path[1:].split("/", 1)
                if not seq.isascii() or not seq.isdigit():
                    return self.message(404, "分片地址无效")
                if kind == "audio":
                    sql = "SELECT * FROM notes WHERE session_id=? AND seq=?"
                    mime = "audio/wav"
                else:
                    sql = "SELECT * FROM evidence WHERE session_id=? AND video_seq=?"
                    mime = "video/mp4"
                source = self.db.execute(sql, (srv.sid, seq)).fetchone()
                if source is None or not source["cache_file"]:
                    return self.message(404, "该原片尚未缓存")
                self.send_bytes(200, mime, media_bytes(source))
            else:
                self.message(404, "页面不存在")
        except (OSError, ValueError, sqlite3.Error) as error:
            self.message(500, str(error))

    def do_POST(self):
        path = urlsplit(self.path).path
        if not (path.startswith("/save/") and path[6:].isascii() and path[6:].isdigit()):
            return self.message(404, "分片地址无效")
        try:
            size = int(self.headers.get("Content-Length", "-1"))
            if not 0 < size <= 65536:
                return self.message(413, "表单为空或过长")
            fields = parse_qs(self.rfile.read(size).decode("utf-8"), keep_blank_values=True,
                              max_num_fields=5, errors="strict")
            for name in ("token", "text", "operation", "observation", "revision"):
                if len(fields.get(name, [])) != 1:
                    raise ValueError("表单字段缺失或重复")
            if fields["token"][0] != self.server.token:
                return self.message(403, "请重新打开本次校正页")
            seq, revision = path[6:], int(fields["revision"][0])
            with self.db as db:
                result = db.execute(
                    "UPDATE notes SET corrected_text=?,operation=?,observation=?,revision=revision+1 "
                    "WHERE session_id=? AND seq=? AND revision=?",
                    (fields["text"][0], fields["operation"][0].strip(),
                     fields["observation"][0].strip(), self.server.sid, seq, revision))
            if result.rowcount != 1:
                return self.message(409, "本页已过期。请先复制你的改字，再打开最新版本核对。")
        except (ValueError, UnicodeError) as error:
            return self.message(400, str(error))
        except sqlite3.Error as error:
            return self.message(500, str(error))
        self.send_response(303)
        self.send_header("Location", f"/#n{seq}")
        self.end_headers()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    actions = ap.add_subparsers(dest="action", required=True)
    serve = actions.add_parser("serve")
    export = actions.add_parser("export")
    for cmd in (serve, export):
        cmd.add_argument("--db", required=True, type=Path)
    serve.add_argument("--session", required=True)
    serve.add_argument("--port", type=int, default=8766)
    export.add_argument("--session", required=True, action="append")
    export.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    mode = "rw" if args.action == "serve" else "ro"
    db_uri = args.db.resolve().as_uri() + "?mode=" + mode
    db = sqlite3.connect(db_uri, uri=True)
    db.row_factory = sqlite3.Row
    try:
        if args.action == "serve":
            load_session(db, args.session)
            with ThreadingHTTPServer(("127.0.0.1", args.port), ReviewHandler) as srv:
                srv.db_uri, srv.sid, srv.token = db_uri, args.session, secrets.token_hex(20)
                print(f"浏览器校正 http://127.0.0.1:{srv.server_port}/   Ctrl+C 停止", flush=True)
                try:
                    srv.serve_forever()
                except KeyboardInterrupt:
                    pass
        else:
            if len(set(args.session)) != len(args.session):
                raise ValueError("导出参数里同一会话出现了两次")
            db.execute("BEGIN")
            content = "".join(session_view(db, sid) for sid in args.session)
            db.rollback()
            report = page("GsyTrace 口述复盘", "<p>原声已内嵌。视频按原片路径、时间和 SHA-256 回查。</p>" + content)
            # 在同一目录写完，最后一次性公开文件名，避免覆盖旧报告。
            with NamedTemporaryFile(dir=args.out.parent, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                try:
                    tmp.write(report)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.link(tmp_path, args.out)
                finally:
                    tmp_path.unlink(missing_ok=True)
            print(f"已导出 {args.out} · {len(args.session)} 次尝试")
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as error:
        sys.exit(str(error))
