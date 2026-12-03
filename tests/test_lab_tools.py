import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from lab_tools import FILE_LIMIT, FileDropError, LabTools


class LabToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lab = LabTools(self.root, 'https://example.test')

    def test_file_drop_preserves_bytes_and_recovers_interrupted_uploads(self):
        drop = self.lab.files
        with self.assertRaises(FileDropError):
            drop.add(io.BytesIO(b'a'), 3, 'incomplete.txt')
        with self.assertRaises(FileDropError):
            drop.add(io.BytesIO(), 0, '../outside')
        with self.assertRaises(FileDropError):
            drop.add(io.BytesIO(), FILE_LIMIT + 1, 'oversized.txt')
        self.assertEqual(list(drop.directory.iterdir()), [])
        entry = drop.add(io.BytesIO(b'abc'), 3, 'français.txt')
        self.assertEqual(drop.listing()['used'], 3)
        self.assertEqual((drop.directory / entry['id'] / 'payload').read_bytes(), b'abc')
        drop.remove(entry['id'])
        self.assertEqual(drop.listing()['files'], [])

    def test_history_tracks_gaps_and_flags_across_service_restarts(self):
        now = int(time.time()) // 60 * 60 - 180
        sample = {'sampled_at': now, 'cpu_percent': 24, 'temperature_c': 48,
                  'memory': {'used': 25, 'total': 100}, 'storage': {'used': 10, 'total': 100},
                  'details': {'cpu': {'load': [0.3], 'throttling': {'current': ['Undervoltage']}}}}
        self.lab.record(sample, 'before')
        restored = LabTools(self.root, None)
        restored.record({**sample, 'sampled_at': now + 120}, 'after')
        history = restored.history(1)
        self.assertEqual([row[0] for row in history['points']], [now, now + 120])
        self.assertEqual(history['points'][0][1:], (48, 24, 0.3, 25, 10))
        self.assertEqual([row[1] for row in history['events']].count('Reboot'), 1)
        self.assertEqual([row[2] for row in history['events']].count('Undervoltage'), 2)
        self.assertTrue(restored.history(7)['points'])

    def test_checks_distinguish_paused_scan_and_reported_failure(self):
        with patch('lab_tools.fetch_json', return_value={'auto': False, 'last_result': None}):
            self.assertEqual(self.lab.scout_check()[0], 'paused')
        with patch('lab_tools.fetch_json', return_value={'auto': True, 'last_result': {'success': False}}):
            self.assertEqual(self.lab.scout_check()[0], 'fail')
        self.assertEqual(self.lab.mission_check()[0], 'waiting')
        (self.root / 'mission-control.json').write_text('{}', encoding='utf-8')
        self.assertEqual(self.lab.mission_check()[0], 'ok')
