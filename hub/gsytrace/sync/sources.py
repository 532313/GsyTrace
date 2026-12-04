"""Read synchronized manifests and validate the cached originals."""
import argparse
import hashlib
import re
import sqlite3
import sys
import wave
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


@dataclass(frozen=True)
class Source:
    device: str
    session_id: str
    boot_id: str
    track: str
    seq: int
    file: str
    path: Path
    sha256: str
    started_us: int
    start_us: int
    end_us: int

    @property
    def relative_start_us(self):
        return self.start_us - self.started_us

    @property
    def relative_end_us(self):
        return self.end_us - self.started_us


def connect_readonly(db):
    uri = Path(db).resolve().as_uri() + '?mode=ro'
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def manifest(db, device, sid, track):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', device) or str(UUID(sid)) != sid:
        raise ValueError('invalid device or session ID')
    if track not in ('audio', 'video'):
        raise ValueError('unsupported track')
    with closing(connect_readonly(db)) as con:
        con.execute('BEGIN')
        session = con.execute('''SELECT boot_id, started_us, state, version FROM sessions
                                 WHERE device_id=? AND session_id=?''', (device, sid)).fetchone()
        if session is None or session['state'] != 'complete' or session['version'] != 1:
            raise ValueError(f'{sid}: need a complete synchronized version 1 recording')
        rows = con.execute('''SELECT s.seq, s.file, s.start_us, s.end_us, s.bytes, s.sha256,
                                     j.status, j.error
                              FROM segments s LEFT JOIN original_jobs j
                              USING (device_id, session_id, track, seq)
                              WHERE s.device_id=? AND s.session_id=? AND s.track=?
                              ORDER BY s.seq''', (device, sid, track)).fetchall()
    if not rows:
        raise ValueError(f'{sid}: no {track} segments')
    for seq, row in enumerate(rows):
        ext = 'wav' if track == 'audio' else 'mp4'
        if (row['seq'] != seq or row['file'] != f'{track}-{seq:06}.{ext}'
                or row['start_us'] >= row['end_us'] or row['bytes'] <= 0):
            raise ValueError(f'{sid}: unexpected {track} manifest entry at sequence {seq}')
    return session, rows


def sequences(db, device, sid, track):
    _, rows = manifest(db, device, sid, track)
    return [row['seq'] for row in rows]


def check_wav(path, duration_us):
    with wave.open(str(path), 'rb') as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, 16000, 'NONE'):
            raise ValueError(f'{path.name}: expected mono 16 kHz PCM16 WAV')
        frames = wav.getnframes()
        # The recorder rounds absolute sample times down to integer microseconds.
        if frames == 0 or abs(frames * 1000000 - duration_us * 16000) > 16000:
            raise ValueError(f'{path.name}: WAV duration differs from manifest')
        remaining = frames * 2
        while remaining > 0:
            chunk = wav.readframes(min(32768, (remaining + 1) // 2))
            if not chunk:
                raise ValueError(f'{path.name}: truncated PCM data')
            remaining -= len(chunk)


def verified_sources(db, cache, device, sid, track):
    session, rows = manifest(db, device, sid, track)
    cache = Path(cache).resolve()
    result = []
    for row in rows:
        state = row['status'] or 'unqueued'
        if state != 'ready':
            raise ValueError(f"{sid} {row['file']}: transfer status={state} {row['error'] or ''}".rstrip())
        path = (cache / device / sid / row['file']).resolve()
        if cache not in path.parents or not path.is_file():
            raise ValueError(f'{row["file"]}: missing original or path outside cache')
        if path.stat().st_size != row['bytes']:
            raise ValueError(f'{path.name}: byte count differs from manifest')
        digest = hashlib.sha256()
        with path.open('rb') as media:
            for chunk in iter(lambda: media.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != row['sha256']:
            raise ValueError(f'{path.name}: SHA-256 differs from manifest')
        if track == 'audio':
            check_wav(path, row['end_us'] - row['start_us'])
        result.append(Source(device, sid, session['boot_id'], track, row['seq'], row['file'],
                             path, row['sha256'], session['started_us'], row['start_us'], row['end_us']))
    return result


def audio_sources(db, cache, device, sid):
    return verified_sources(db, cache, device, sid, 'audio')


def video_sources(db, cache, device, sid):
    return verified_sources(db, cache, device, sid, 'video')


def overlapping_videos(db, device, sid, start_us, end_us):
    if start_us >= end_us:
        raise ValueError('empty source interval')
    with closing(connect_readonly(db)) as con:
        rows = con.execute('''SELECT seq, file, sha256, start_us, end_us FROM segments
                              WHERE device_id=? AND session_id=? AND track='video'
                              AND start_us < ? AND end_us > ? ORDER BY start_us, seq''',
                           (device, sid, end_us, start_us)).fetchall()
    return [dict(row) for row in rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['seqs', 'check'])
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--device', required=True)
    parser.add_argument('--sid', required=True)
    parser.add_argument('--track', choices=['audio', 'video'], default='audio')
    parser.add_argument('--cache', type=Path)
    args = parser.parse_args()
    if args.action == 'seqs':
        for seq in sequences(args.db, args.device, args.sid, args.track):
            print(seq)
    else:
        if args.cache is None:
            parser.error('check requires --cache')
        for item in verified_sources(args.db, args.cache, args.device, args.sid, args.track):
            print(f'OK {item.file} {item.relative_start_us}..{item.relative_end_us} us sha256={item.sha256}')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, EOFError, sqlite3.Error, wave.Error) as exc:
        sys.exit(f'SOURCE_ERROR {exc}')
