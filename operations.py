"""Operations history and notifications stored alongside the existing telemetry."""

import datetime as dt
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from service_inventory import MANAGED, Inventory, command


RETENTION = 30 * 86400
WINDOWS_TASKS = ('HomeLab Backup', 'HomeLab Health Alerts', 'HomeLab Mission Control Sync',
                 'HomeLab Shared Projects Sync')
WINDOWS_STATES = ('disabled', 'queued', 'ready', 'running', 'unknown', 'unavailable')
LEVEL = {'info': 0, 'warning': 1, 'error': 2, 'critical': 3}
DEFAULTS = {'backup_grace_minutes': 45, 'windows_stale_minutes': 10, 'cooldown_minutes': 45,
            'rss_warning_mib': 160, 'cpu_warning_percent': 90, 'consecutive_checks': 3,
            'desktop_minimum': 'warning', 'severity': {}}
FAILURES = {'core-dump', 'exit-code', 'failure', 'oom-kill', 'resources', 'signal',
            'start-limit-hit', 'timeout', 'watchdog'}


def number(value):
    return value if type(value) in (int, float) and 0 <= value < 2 ** 63 else None


def event(conn, key, at, source, level, message, subject=None):
    conn.execute('INSERT OR IGNORE INTO operation_events VALUES (?, ?, ?, ?, ?, ?)',
                 (key, at, source, level, message, subject))


def schedule(now, verified, grace):
    eastern = ZoneInfo('America/New_York')
    local = dt.datetime.fromtimestamp(now, eastern)
    day = local.replace(hour=4, minute=15, second=0, microsecond=0)
    if day.timestamp() > now:
        day -= dt.timedelta(days=1)
    next_due = (day + dt.timedelta(days=1)).timestamp()
    missed = []
    if verified:
        for days in range(30):
            due = (day - dt.timedelta(days=days)).timestamp()
            if due <= verified:
                break
            if now >= due + 60 * grace:
                missed.append(due)
    return {'due': day.timestamp(), 'next_due': next_due, 'catch_up_due': bool(missed),
            'missed_slots': missed, 'verified_age': max(0, now - verified) if verified else None}


def clean_windows(report):
    if not isinstance(report, dict) or not isinstance(report.get('tasks'), list):
        raise ValueError('Expected a Windows task snapshot')
    tasks = []
    seen = set()
    for task in report['tasks'][:len(WINDOWS_TASKS)]:
        if not isinstance(task, dict) or task.get('name') not in WINDOWS_TASKS or task['name'] in seen:
            continue
        name = task['name']
        seen.add(name)
        state = task.get('state')
        tasks.append({'id': f'windows:{name}', 'name': name, 'scope': 'windows', 'kind': 'task',
                      'state': state if state in WINDOWS_STATES else 'unknown',
                      **{key: number(task.get(key)) for key in ('last', 'next', 'duration', 'missed', 'code')}})
    return {'received': time.time(), 'tasks': tasks}


def receive_windows(state):
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise ValueError('Windows task snapshot exceeds the limit')
    report = clean_windows(json.loads(raw))
    with tempfile.NamedTemporaryFile('w', dir=state, delete=False, encoding='utf-8') as stream:
        pending = Path(stream.name)
        try:
            json.dump(report, stream, allow_nan=False)
            stream.close()
            pending.replace(state / 'windows-operations.json')
        finally:
            pending.unlink(missing_ok=True)


class Operations:
    def __init__(self, state, database, read_json):
        self.state, self.db, self.read_json = state, database, read_json
        self.inventory = Inventory()
        self.rows = []
        self.windows_at = None
        self.sampled = None
        self.last_prune = 0
        self.last_peaks = 0
        self.last_journal = 0
        self.counters = {}
        self.peaks = {}
        self.failures = {}
        self.pending_timers = {}
        self.admin_lock = threading.Lock()
        self.last_actions = {}
        self.notification_source = None
        with self.db() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS operation_events (
                    key TEXT PRIMARY KEY, at REAL NOT NULL, source TEXT NOT NULL,
                    severity TEXT NOT NULL, message TEXT NOT NULL, subject TEXT);
                CREATE INDEX IF NOT EXISTS operations_by_time ON operation_events(at);
                CREATE TABLE IF NOT EXISTS operation_peaks (
                    subject TEXT PRIMARY KEY, cpu REAL, rss INTEGER, memory INTEGER, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS operation_alerts (
                    key TEXT PRIMARY KEY, opened REAL NOT NULL, changed REAL NOT NULL, active INTEGER NOT NULL,
                    acknowledged REAL, severity TEXT NOT NULL, message TEXT NOT NULL, deliver_after REAL NOT NULL);
            ''')
            self.peaks = {key: (cpu, rss, memory) for key, cpu, rss, memory in
                          conn.execute('SELECT subject, cpu, rss, memory FROM operation_peaks')}

    def settings(self):
        config = self.read_json(self.state / 'operations-settings.json')
        values = dict(DEFAULTS)
        ranges = {'backup_grace_minutes': (5, 1440), 'windows_stale_minutes': (5, 1440),
                  'cooldown_minutes': (1, 1440), 'rss_warning_mib': (32, 4096),
                  'cpu_warning_percent': (5, 400), 'consecutive_checks': (1, 20)}
        for key, (low, high) in ranges.items():
            value = number(config.get(key))
            if value is not None and low <= value <= high:
                values[key] = value
        if isinstance(config.get('desktop_minimum'), str) and config['desktop_minimum'] in LEVEL:
            values['desktop_minimum'] = config['desktop_minimum']
        if isinstance(config.get('severity'), dict):
            values['severity'] = {key: level for key, level in config['severity'].items()
                                  if isinstance(level, str) and level in LEVEL}
        return values

    def backup(self, now=None, config=None):
        now = time.time() if now is None else now
        config = config or self.settings()
        result = self.read_json(self.state / 'backup-status.json')
        verified = number(result.get('last_verified_restore'))
        history = schedule(now, verified, config['backup_grace_minutes'])
        if not verified and now > history['due'] + 60 * config['backup_grace_minutes']:
            history.update(catch_up_due=True, missed_slots=[history['due']])
        if number(result.get('last_attempt')) and number(result.get('last_finished')):
            result['duration'] = max(0, result['last_finished'] - result['last_attempt'])
        return {**result, **history}

    def timeline(self, severity='', source='', subject='', limit=75):
        with self.db() as conn:
            results = conn.execute('''
                SELECT at, source, severity, message, subject FROM (
                    SELECT at, source, severity, message, subject FROM operation_events
                    UNION ALL
                    SELECT at, CASE kind WHEN 'Service' THEN 'Health check' ELSE 'System' END,
                        CASE WHEN kind='Firmware' OR (kind='Service' AND message NOT LIKE '%current.%')
                             THEN 'warning' ELSE 'info' END, message, NULL FROM events
                ) WHERE (?='' OR severity=?) AND (?='' OR source=?) AND (?='' OR subject=?)
                ORDER BY at DESC LIMIT ?
            ''', (severity, severity, source, source, subject, subject, min(100, max(1, limit)))).fetchall()
        return [dict(zip(('at', 'source', 'severity', 'message', 'subject'), row)) for row in results]

    def audit(self, actor, action, message, severity='info'):
        at = time.time()
        # Rate-limit repeated denials without dropping a successful action.
        key = f'audit:{actor}:{action}:{message}:{int(at // 60) if severity == "warning" else time.time_ns()}'
        with self.db() as conn:
            event(conn, key, at, 'Administration', severity, f'{actor}: {message}', action)

    def restart(self, key, actor):
        unit = MANAGED.get(key)
        if not unit or key not in {row['id'] for row in self.rows}:
            return 404, 'This service is outside the management allowlist.'
        with self.admin_lock:
            if time.monotonic() - self.last_actions.get(key, -math.inf) < 60:
                return 429, 'Wait a minute before requesting another restart.'
            self.last_actions[key] = time.monotonic()
            self.audit(actor, key, f'Restart requested for {unit}.')
            if unit == 'homelab.service':
                args = ('systemd-run', '--user', '--quiet', '--collect', '--on-active=3s',
                        '/usr/bin/systemctl', '--user', 'restart', unit)
            else:
                args = ('systemctl', '--user', 'restart', '--no-block', unit)
            try:
                result = subprocess.run(args, capture_output=True, timeout=8, check=False)
                accepted = result.returncode == 0
            except (OSError, subprocess.SubprocessError):
                accepted = False
            message = f'Restart {"queued" if accepted else "failed"} for {unit}.'
            self.audit(actor, key, message, 'info' if accepted else 'error')
            return (202 if accepted else 503), message

    def notifications(self, desktop=False):
        now = time.time()
        minimum = LEVEL[self.settings()['desktop_minimum']] if desktop else 0
        with self.db() as conn:
            rows = conn.execute('''SELECT key, opened, changed, active, acknowledged, severity, message, deliver_after
                FROM operation_alerts WHERE active OR changed >= ? ORDER BY active DESC, changed DESC LIMIT 80''',
                                (now - 7 * 86400,)).fetchall()
        return [dict(zip(('id', 'opened', 'changed', 'active', 'acknowledged', 'severity', 'message', 'deliver_after'),
                         row)) for row in rows
                if not desktop or (row[3] and not row[4] and LEVEL[row[5]] >= minimum and row[7] <= now)]

    def acknowledge(self, key, actor):
        with self.db() as conn:
            if not conn.execute('UPDATE operation_alerts SET acknowledged=? WHERE key=? AND active AND acknowledged IS NULL',
                                (time.time(), key)).rowcount:
                return False
        self.audit(actor, key, f'Acknowledged alert {key}.')
        return True

    def summary(self):
        active = [row for row in self.notifications() if row['active'] and not row['acknowledged']]
        active.sort(key=lambda row: (LEVEL[row['severity']], row['opened']), reverse=True)
        return {'sampled': self.sampled, 'count': len(active), 'severity': active[0]['severity'] if active else None,
                'alerts': active[:3]}

    def alert_changes(self, conn, conditions, now, config):
        old = {key: (active, deliver) for key, active, deliver in
               conn.execute('SELECT key, active, deliver_after FROM operation_alerts')}
        for key, (severity, message) in conditions.items():
            severity = config['severity'].get(key, severity)
            active, deliver = old.get(key, (False, 0))
            if not active:
                conn.execute('''INSERT OR REPLACE INTO operation_alerts VALUES (?, ?, ?, 1, NULL, ?, ?, ?)''',
                             (key, now, now, severity, message, max(now, deliver + config['cooldown_minutes'] * 60)))
        for key, (active, _) in old.items():
            if active and key not in conditions:
                conn.execute('UPDATE operation_alerts SET changed=?, active=0 WHERE key=?', (now, key))

    def journal(self, now):
        since = self.last_journal or now - 86400
        if self.last_journal and now - self.last_journal < 120:
            return []
        try:
            output = command('journalctl', '--no-pager', '--since', f'@{int(since)}', '-k', '-p', 'warning',
                             '-n', '60', '-o', 'json', '--output-fields=MESSAGE,PRIORITY')
        except (OSError, subprocess.SubprocessError):
            return []
        entries = []
        signals = (
            (r'out of memory|oom.kill', 'Kernel reported an out-of-memory condition.'),
            (r'under.voltage|undervoltage', 'Kernel reported undervoltage.'),
            (r'mmc.*(?:error|timeout)|I/O error', 'Kernel reported a storage I/O warning.'),
            (r'overheat|thermal thrott', 'Kernel reported a thermal warning.'),
        )
        for line in output.splitlines():
            try:
                row = json.loads(line)
                at = int(row.get('__REALTIME_TIMESTAMP', '0')) / 1e6
                message = row.get('MESSAGE', '')
                label = next((label for pattern, label in signals if isinstance(message, str) and
                              re.search(pattern, message, re.IGNORECASE)), None)
                if at and label:
                    entries.append((f'kernel:{at}', at, 'System', 'warning', label, None))
            except (TypeError, ValueError):
                continue
        try:
            failures = command('journalctl', '--no-pager', '--since', f'@{int(since)}', '-n', '100',
                               '-o', 'json', '--output-fields=UNIT,USER_UNIT,INVOCATION_ID',
                               'MESSAGE_ID=be02cf6855d2428ba40df7e9d022f03d', '_COMM=systemd')
        except (OSError, subprocess.SubprocessError):
            failures = ''
        for line in failures.splitlines():
            try:
                row = json.loads(line)
                unit = row.get('USER_UNIT') or row.get('UNIT')
                invocation = row.get('INVOCATION_ID', '')
                at = int(row.get('__REALTIME_TIMESTAMP', '0')) / 1e6
                if unit and re.fullmatch(r'[a-zA-Z0-9_.@:\\-]{1,180}\.service', unit) and at:
                    key = ('user:' if row.get('USER_UNIT') else 'system:') + unit
                    entries.append((f'failed:{key}:{invocation or at}', at, 'Execution', 'error',
                                    f'{unit} reported a failed execution.', key))
            except (TypeError, ValueError):
                continue
        self.last_journal = now
        return entries

    def note_units(self, conn, rows, now):
        previous = {row['id']: row for row in self.rows}
        for row in rows:
            key = row['id']
            old = previous.get(key, {})
            state, result, code = row['state'], row.get('result'), row.get('code')
            failed = state == 'failed' or result in FAILURES or (
                row['scope'] == 'windows' and state == 'ready' and row.get('last') and code not in
                (None, 0, 267009, 267011))
            was_failed = self.failures.get(key)
            if failed and (not was_failed or old.get('last') != row.get('last')):
                at = row.get('last') or now
                event(conn, f'failed:{key}:{row.get("invocation") or at}', now, 'Execution', 'error',
                      f'{row["name"]} reported a failed execution.', key)
            if was_failed and not failed and state in ('active', 'ready', 'running'):
                event(conn, f'recovered:{key}:{now}', now, 'Execution', 'info', f'{row["name"]} recovered.', key)
            self.failures[key] = failed
            if row['kind'] == 'service' and state == 'active' and old.get('last') and (
                    row.get('last') or 0) > old['last']:
                event(conn, f'restart:{key}:{row["last"]}', row['last'], 'Execution', 'info',
                      f'{row["name"]} restarted.', key)
            if (row['kind'] == 'timer' or row['scope'] == 'cron') and state == 'active':
                due = self.pending_timers.get(key) or old.get('next') or row.get('next')
                if due and (row.get('triggered') or 0) >= due - 2:
                    due = row.get('next')
                grace = 420 if row['scope'] == 'cron' else 120
                if due and due + grace < now:
                    event(conn, f'missed:{key}:{due}', due, 'Execution', 'warning',
                          f'{row["name"]} passed its observed due time without triggering.', key)
                    due = row.get('next') if (row.get('next') or 0) > now else None
                self.pending_timers[key] = due
            if row.get('missed') is not None and old.get('missed') is not None and row['missed'] > old['missed']:
                event(conn, f'missed:{key}:{row["missed"]}:{int(now // 60)}', now, 'Execution', 'warning',
                      f'{row["name"]} reported additional missed executions.', key)

    def refresh(self, checks):
        now, config = time.time(), self.settings()
        inventory = self.inventory.collect()
        windows = self.read_json(self.state / 'windows-operations.json')
        windows_at = number(windows.get('received'))
        stale = windows_at is None or now - windows_at > config['windows_stale_minutes'] * 60
        windows_rows = windows.get('tasks') or [{'id': f'windows:{name}', 'name': name, 'scope': 'windows',
                       'kind': 'task', 'state': 'unknown'} for name in WINDOWS_TASKS]
        backup = self.backup(now, config)
        for row in windows_rows:
            row['stale'] = stale
            if row['name'] == 'HomeLab Backup':
                row['next'] = row.get('next') or backup['next_due']
                row['duration'] = row.get('duration') or backup.get('duration')
        rows = inventory + windows_rows
        conditions = {'check:' + row['name']: ('error', f'{row["name"]}: {row["detail"]}')
                      for row in checks if row['state'] == 'fail'}
        if self.notification_source is not None:
            try:
                conditions.update(self.notification_source())
            except (OSError, sqlite3.Error):
                conditions['mission:notifications'] = ('warning', 'Mission Control notifications are unavailable.')
        if backup['catch_up_due']:
            conditions['backup:overdue'] = ('error', 'A scheduled HomeLab backup has no verified restore.')
        if backup.get('state') in ('error', 'partial'):
            conditions['backup:status'] = ('error' if backup['state'] == 'error' else 'warning',
                                           'Last HomeLab backup failed or omitted the Job Scout database.')
        if stale:
            conditions['windows:stale'] = ('warning', 'Windows task status has not refreshed.')
        if not any(row['scope'] == 'system' for row in inventory):
            conditions['systemd:unavailable'] = ('warning', 'Systemd status is unavailable.')
        for row in inventory:
            key = row['id']
            cpu, rss, memory = self.peaks.get(key, (None, None, None))
            observed = (row.get('cpu'), row.get('memory') if row.get('memory_method') == 'RSS' else None,
                        row.get('memory_peak') or (row.get('memory') if row.get('memory_method') == 'cgroup' else None))
            peak = tuple(max((value for value in pair if value is not None), default=None)
                         for pair in zip((cpu, rss, memory), observed))
            if any(value is not None for value in peak):
                self.peaks[key] = peak
            row['cpu_peak'] = peak[0]
            row['memory_peak'] = peak[1] if row.get('memory_method') == 'RSS' else peak[2]
            if key in MANAGED or key in ('system:job-scout.service', 'system:pihole-FTL.service',
                                         'system:tailscaled.service', 'process:vscode'):
                if row['state'] == 'failed':
                    conditions['unit:' + key] = ('error', f'{row["name"]} is failed.')
                high = (row.get('cpu') or 0) >= config['cpu_warning_percent'] or (
                    row.get('memory') or 0) >= config['rss_warning_mib'] * 1024 ** 2
                self.counters[key] = self.counters.get(key, 0) + 1 if high else 0
                if self.counters[key] >= config['consecutive_checks']:
                    conditions['resource:' + key] = ('warning', f'{row["name"]} exceeded its resource threshold.')
        entries = self.journal(now)
        with self.db() as conn:
            for entry in entries:
                event(conn, *entry)
            self.note_units(conn, rows, now)
            for due in backup['missed_slots']:
                event(conn, f'backup-due:{due}', due, 'Backup', 'warning', 'Scheduled backup missed its verification window.')
            if verified := number(backup.get('last_verified_restore')):
                event(conn, f'backup-ok:{verified}', verified, 'Backup', 'info', 'Off-Pi restore verified.')
            if backup.get('state') in ('error', 'partial') and (at := number(backup.get('last_attempt'))):
                event(conn, f'backup-error:{at}', at, 'Backup', 'warning' if backup['state'] == 'partial' else 'error',
                      'Backup was incomplete or failed verification.')
            for check in checks:
                if check['name'] == 'Job Scout' and (at := check.get('source_at')):
                    event(conn, f'scout:{at}:{check["state"] == "fail"}', at, 'Job Scout', 'warning' if check['state'] == 'fail' else 'info',
                          'Job Scout reported a scan failure.' if check['state'] == 'fail' else 'Job Scout refreshed its listings.')
            self.alert_changes(conn, conditions, now, config)
            if now - self.last_peaks > 900:
                conn.executemany('''INSERT INTO operation_peaks VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(subject) DO UPDATE SET cpu=excluded.cpu, rss=excluded.rss,
                    memory=excluded.memory, at=excluded.at
                    WHERE cpu IS NOT excluded.cpu OR rss IS NOT excluded.rss OR memory IS NOT excluded.memory''',
                                 [(row['id'], *self.peaks[row['id']], now) for row in inventory
                                  if row['id'] in self.peaks])
                self.last_peaks = now
            if now - self.last_prune > 3600:
                conn.execute('DELETE FROM operation_events WHERE at < ?', (now - RETENTION,))
                conn.execute('DELETE FROM operation_events WHERE key IN (SELECT key FROM operation_events ORDER BY at DESC LIMIT -1 OFFSET 5000)')
                conn.execute('DELETE FROM operation_alerts WHERE NOT active AND changed < ?', (now - RETENTION,))
                self.last_prune = now
            counts = dict(conn.execute("""SELECT subject, COUNT(*) FROM operation_events
                WHERE source='Execution' AND severity='error' GROUP BY subject"""))
            missed = dict(conn.execute("""SELECT subject, COUNT(*) FROM operation_events
                WHERE key LIKE 'missed:%' GROUP BY subject"""))
            restarts = dict(conn.execute("""SELECT subject, COUNT(*) FROM operation_events
                WHERE key LIKE 'restart:%' GROUP BY subject"""))
        for row in rows:
            subject = f'{row["scope"]}:{row["target"]}' if row.get('target') else row['id']
            row['failure_subject'] = subject
            row['failures'] = counts.get(subject, 0)
            row['observed_misses'] = missed.get(row['id'], 0)
            row['observed_restarts'] = restarts.get(row['id'], 0)
            row.pop('invocation', None)
        self.rows, self.windows_at, self.sampled = rows, windows_at, now


if __name__ == '__main__':
    state = Path.home() / '.local/state/homelab'
    if sys.argv[1:] == ['receive-windows']:
        receive_windows(state)
    elif sys.argv[1:] == ['record-deployment']:
        at = time.time()
        with sqlite3.connect(state / 'lab-tools.sqlite3', timeout=4) as conn:
            event(conn, f'deployment:{at}', at, 'Deployment', 'info', 'Verified HomeLab upgrade deployed.')
    else:
        raise SystemExit('Expected receive-windows or record-deployment')
