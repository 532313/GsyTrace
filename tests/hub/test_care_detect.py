"""Tests for the local sample-video diagnostic."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from gsytrace.care.detect import main
from gsytrace.care.events import CareStore


class SampleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_file_cli_is_preview_only_and_explicit_emit_is_idempotent(self):
        base = self.root
        clip = base/'sample.mp4'
        clip.write_bytes(b'synthetic test input')
        executable = base/'pose'
        executable.write_text('#!/bin/sh\ncat "$2"\n')
        executable.chmod(0o700)
        fixture = base/'frames.jsonl'
        fixture.write_text('{"t_ms": 1875, "width": 640, "height": 360, "people": []}\n')
        preview_db = base/'preview.db'
        command = ['gsytrace.care.detect','--video',str(clip),'--pose',str(executable),
                   '--model',str(fixture),'--care-db',str(preview_db)]
        def run(*extra):
            output = io.StringIO()
            with patch.object(sys, 'argv', [*command, *extra]), redirect_stdout(output), \
                 patch('gsytrace.care.detect.analyse_frames', return_value={'decision': 'fall', 'at_ms': 1875}):
                main()
            return json.loads(output.getvalue())
        result = run()
        self.assertEqual(result['decision'],'fall')
        self.assertFalse(preview_db.exists())
        first = run('--emit')
        second = run('--emit')
        self.assertEqual(first['event_id'],second['event_id'])
        self.assertEqual(CareStore(preview_db).board()['id'],first['event_id'])
