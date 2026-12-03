import datetime as dt
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from deploy.homelab_backup import export_bundle
from lab_tools import LabTools
from operations import clean_windows, schedule
from service_inventory import cron_key, cron_next, stamp, TIMER_LINE, unit_properties


class OperationsTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.lab = LabTools(Path(state.name), None)

    def test_windows_allowlist_and_invalid_values(self):
        report = clean_windows({'tasks': [
            {'name': 'HomeLab Backup', 'state': 'ready', 'duration': -1, 'missed': 2},
            {'name': 'Other scheduled task', 'state': 'ready'},
            {'name': 'HomeLab Backup', 'state': 'ready'},
            {'name': 'HomeLab Mission Control Sync', 'state': 'running', 'duration': 22},
        ]})
        self.assertEqual([row['name'] for row in report['tasks']],
                         ['HomeLab Backup', 'HomeLab Mission Control Sync'])
        self.assertIsNone(report['tasks'][0]['duration'])
        self.assertEqual(report['tasks'][0]['missed'], 2)

    def test_backup_grace_catchup_and_daylight_saving_time(self):
        tz = ZoneInfo('America/New_York')
        verified = dt.datetime(2026, 3, 7, 4, 30, tzinfo=tz).timestamp()
        before = dt.datetime(2026, 3, 8, 4, 35, tzinfo=tz).timestamp()
        after = dt.datetime(2026, 3, 8, 5, 15, tzinfo=tz).timestamp()
        self.assertFalse(schedule(before, verified, 45)['catch_up_due'])
        missed = schedule(after, verified, 45)
        self.assertTrue(missed['catch_up_due'])
        self.assertEqual(len(missed['missed_slots']), 1)
        self.assertEqual(dt.datetime.fromtimestamp(missed['next_due'], tz).hour, 4)
        self.assertFalse(schedule(after + 1, after, 45)['catch_up_due'])

    def test_notifications_deduplicate_and_acknowledgment_rearms_after_recovery(self):
        ops = self.lab.ops
        conditions = {'test': ('error', 'Test condition')}
        now = 1796319999
        with self.lab.db() as conn:
            ops.alert_changes(conn, conditions, now, ops.settings())
            ops.alert_changes(conn, conditions, now + 1, ops.settings())
        with patch('operations.time.time', return_value=now + 2):
            self.assertEqual(len(ops.notifications(desktop=True)), 1)
            self.assertTrue(ops.acknowledge('test', 'test-admin'))
            self.assertEqual(ops.notifications(desktop=True), [])
        with self.lab.db() as conn:
            ops.alert_changes(conn, {}, now + 3, ops.settings())
            ops.alert_changes(conn, conditions, now + 4, ops.settings())
        with patch('operations.time.time', return_value=now + 5):
            self.assertEqual(ops.notifications(desktop=True), [])
            alert = ops.notifications()[0]
            self.assertEqual(alert['opened'], now + 4)
            self.assertIsNone(alert['acknowledged'])
        self.assertEqual(len(ops.timeline(source='Administration')), 1)

    def test_timer_output_and_unloaded_units(self):
        line = 'Thu 2026-12-03 17:10:00 UTC 4min Thu 2026-12-03 17:05:01 UTC 13s ago job-scout-tick.timer job-scout-tick.service'
        next_run, last_run, timer, _ = TIMER_LINE.match(line).groups()
        self.assertEqual(timer, 'job-scout-tick.timer')
        self.assertEqual(stamp(next_run) - stamp(last_run), 299)
        blocks = 'Id=one.service\nLoadState=loaded\n\nId=two.service\nLoadState=not-found\n'
        self.assertEqual([row['Id'] for row in unit_properties(blocks)], ['one.service'])

    def test_pihole_cron_uses_host_time_and_sunday_seven(self):
        timezone = ZoneInfo('America/New_York')
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=timezone).timestamp()
        next_run = cron_next(['58', '4', '*', '*', '7'], now, timezone)
        self.assertEqual(dt.datetime.fromtimestamp(next_run, timezone),
                         dt.datetime(2026, 12, 6, 4, 58, tzinfo=timezone))
        self.assertEqual(cron_key('pihole CMD (pihole updatechecker reboot)'), 'updatechecker reboot')

    def test_unlisted_management_target_does_not_spawn_commands(self):
        with patch('operations.subprocess.run') as runner:
            self.assertEqual(self.lab.ops.restart('system:ssh.service', 'test-admin')[0], 404)
            runner.assert_not_called()

    def test_backup_bundle_contains_required_pwa_assets_and_excludes_admin_secret(self):
        root = self.lab.state
        files = ('projects/homelab/server.py', 'projects/homelab/web/manifest.webmanifest',
                 'projects/homelab/docs/operations.md', '.config/homelab/operations.env',
                 '.local/state/homelab/operations-admin.key')
        for file in files:
            path = root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('test', encoding='utf-8')
        archive = io.BytesIO()
        with patch('deploy.homelab_backup.JOB_SNAPSHOT', root / 'missing-job-snapshot'):
            export_bundle(archive, root)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode='r:') as result:
            for file in files[:4]:
                self.assertIn(file, result.getnames())
            self.assertNotIn(files[4], result.getnames())
