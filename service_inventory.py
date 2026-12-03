"""Bounded systemd and Linux process accounting for the operations dashboard."""

import datetime as dt
import json
import os
import re
import subprocess
import time
from pathlib import Path
from zoneinfo import ZoneInfo


SYSTEMD_ENV = {**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC', 'SYSTEMD_COLORS': '0',
               'SYSTEMD_PAGER': 'cat'}
UNIT = re.compile(r'[\w.@:\\-]{1,170}\.(?:service|timer)\Z', re.ASCII)
DATE = r'[A-Z][a-z]{2} \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC'
TIMER_LINE = re.compile(rf'^({DATE}|-)\s+.*?\s+({DATE}|-)\s+.*?\s+(\S+\.timer)\s+(\S+)\s*$')
PROPERTIES = ('Id,LoadState,ActiveState,SubState,Result,ControlGroup,CPUUsageNSec,'
              'MemoryCurrent,MemoryPeak,NRestarts,ExecMainStartTimestamp,ExecMainExitTimestamp,'
              'ActiveEnterTimestamp,LastTriggerUSec,NextElapseUSecRealtime,Unit,InvocationID')
MAX_UNITS = 256
MANAGED = {'user:homelab-syncthing.service': 'homelab-syncthing.service',
           'user:homelab.service': 'homelab.service'}
PIHOLE_CRON = re.compile(r'\bpihole\s+(updateGravity|updatechecker)(\s+reboot)?\b')
PIHOLE_JOBS = {
    'updateGravity': 'Pi-hole gravity refresh',
    'updatechecker': 'Pi-hole update check',
    'updatechecker reboot': 'Pi-hole update check at boot',
}


def natural(value):
    try:
        number = int(value)
        return number if 0 <= number < 2 ** 63 else None
    except (TypeError, ValueError):
        return None


def stamp(value):
    if not value or value == '-':
        return None
    if value.startswith('@'):
        return natural(value[1:])
    try:
        return dt.datetime.strptime(value, '%a %Y-%m-%d %H:%M:%S UTC').replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def command(*args, timeout=5):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          env=SYSTEMD_ENV).stdout


def unit_properties(text):
    for block in text.strip().split('\n\n'):
        info = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if UNIT.fullmatch(info.get('Id', '')) and info.get('LoadState') == 'loaded':
            yield info


def processes():
    result = {}
    if not Path('/proc/1/stat').exists():
        return result
    page = os.sysconf('SC_PAGE_SIZE')
    for path in Path('/proc').iterdir():
        if not path.name.isdecimal():
            continue
        try:
            stat = (path / 'stat').read_text().rsplit(')', 1)[1].split()
            group = (path / 'cgroup').read_text().split('0::', 1)[1].strip()
            result[int(path.name)] = (int(stat[1]), group, max(0, int(stat[21])) * page,
                                      int(stat[11]) + int(stat[12]), int(stat[19]))
        except (OSError, ValueError, IndexError):
            continue
    return result


def vscode_members(snapshot):
    roots = set()
    for pid in snapshot:
        try:
            path = Path('/proc') / str(pid) / 'cmdline'
            with path.open('rb') as stream:
                args = stream.read(4096).split(b'\0')[:2]
            if any(arg.startswith(b'/') and b'/.vscode-server' in arg and
                   (b'/node' in arg or b'/server-main.js' in arg or b'/code-server' in arg)
                   for arg in args):
                roots.add(pid)
        except OSError:
            continue
    result = set(roots)
    for pid in snapshot:
        parent = pid
        for _ in range(24):
            if parent in roots:
                result.add(pid)
                break
            parent = snapshot.get(parent, (0,))[0]
            if parent <= 1:
                break
    return result


def cron_key(text):
    match = PIHOLE_CRON.search(text)
    return ' '.join(part.strip() for part in match.groups() if part) if match else None


def cron_next(fields, now, timezone):
    if len(fields) < 5 or fields[2:4] != ['*', '*']:
        return None
    minute, hour = map(natural, fields[:2])
    weekday = natural(fields[4])
    if minute is None or hour is None or minute > 59 or hour > 23:
        return None
    if fields[4] != '*' and (weekday is None or weekday > 7):
        return None
    candidate = dt.datetime.fromtimestamp(now, timezone).replace(hour=hour, minute=minute, second=0, microsecond=0)
    for offset in range(8):
        run = candidate + dt.timedelta(days=offset)
        if run.timestamp() > now and (fields[4] == '*' or (run.weekday() + 1) % 7 == weekday % 7):
            return run.timestamp()
    return None


class Inventory:
    def __init__(self):
        self.previous = {}
        self.previous_processes = {}
        self.sampled = None
        self.enabled = {}
        self.enabled_checked = {}
        self.cron_checked = 0
        self.cron_last = {}

    def pihole_cron(self, now, running):
        try:
            lines = Path('/etc/cron.d/pihole').read_text().splitlines()
            with Path('/etc/localtime').open('rb') as stream:
                timezone = ZoneInfo.from_file(stream)
        except (OSError, ValueError):
            return []
        if now - self.cron_checked >= 300:
            self.cron_checked = now
            try:
                raw = command('journalctl', '-t', 'CRON', '--since', f'@{int(now - 30 * 86400)}',
                              '--grep', 'pihole (updateGravity|updatechecker)', '-n', '60', '--no-pager',
                              '-o', 'json', '--output-fields=MESSAGE')
            except (OSError, subprocess.SubprocessError):
                raw = ''
            for line in raw.splitlines():
                try:
                    item = json.loads(line)
                    message = item.get('MESSAGE', '')
                    event = cron_key(message) if isinstance(message, str) else None
                    at = int(item.get('__REALTIME_TIMESTAMP', '0')) / 1e6
                    if event in PIHOLE_JOBS and at:
                        self.cron_last[event] = max(at, self.cron_last.get(event, 0))
                except (TypeError, ValueError):
                    continue
        rows = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            key = cron_key(line)
            if key in PIHOLE_JOBS:
                fields = line.split()
                boot = fields[0] == '@reboot'
                last = self.cron_last.get(key)
                rows.append({'id': 'cron:' + key, 'name': PIHOLE_JOBS[key], 'scope': 'cron',
                             'kind': 'task', 'state': 'active' if running else 'inactive',
                             'detail': 'At boot' if boot else 'Cron schedule',
                             'last': last, 'triggered': last,
                             'next': None if boot or not running else cron_next(fields[:5], now, timezone)})
        return rows

    def scope(self, scope, snapshot, now, elapsed, counters):
        ctl = ('systemctl', '--no-pager', '--plain', '--no-legend')
        if scope == 'user':
            ctl += ('--user',)
        listed = command(*ctl, 'list-units', '--type=service,timer', '--all')
        units = {parts[0]: {'Id': parts[0], 'ActiveState': parts[2], 'SubState': parts[3]}
                 for line in listed.splitlines() if len(parts := line.split()) >= 4 and
                 UNIT.fullmatch(parts[0]) and parts[1] == 'loaded'}
        if now - self.enabled_checked.get(scope, 0) >= 1800:
            try:
                files = command(*ctl, 'list-unit-files', '--type=service,timer', '--state=enabled', timeout=12)
            except (OSError, subprocess.SubprocessError):
                pass
            else:
                self.enabled[scope] = {parts[0] for line in files.splitlines()
                                       if (parts := line.split()) and UNIT.fullmatch(parts[0]) and '@.' not in parts[0]}
            self.enabled_checked[scope] = now
        for name in self.enabled.get(scope, ()):
            units.setdefault(name, {'Id': name, 'ActiveState': 'inactive', 'SubState': 'unloaded'})
        if not units:
            return []
        timers = {}
        for line in command(*ctl, 'list-timers', '--all').splitlines():
            if match := TIMER_LINE.fullmatch(line.strip()):
                timers[match[3]] = (stamp(match[1]), stamp(match[2]), match[4])
        scheduled = {target for _, _, target in timers.values() if UNIT.fullmatch(target)}
        priority = sorted(name for name in units if name.endswith('.timer') or name in scheduled)
        detailed = (priority + sorted(name for name, entry in units.items() if name not in priority and
                                      entry['ActiveState'] != 'inactive'))[:MAX_UNITS]
        for offset in range(0, len(detailed), 24):
            try:
                output = command(*ctl, '--timestamp=unix', 'show', '--property=' + PROPERTIES,
                                 *detailed[offset:offset + 24])
            except (OSError, subprocess.SubprocessError):
                continue
            units.update((info['Id'], info) for info in unit_properties(output))
        rows = []
        for info in list(units.values())[:MAX_UNITS]:
            name = info['Id']
            key = f'{scope}:{name}'
            timer = name.endswith('.timer')
            next_run, triggered, scheduled_unit = timers.get(name, (None, None, None))
            target_name = info.get('Unit') or scheduled_unit
            target = units.get(target_name, {}) if timer else info
            started = stamp(target.get('ExecMainStartTimestamp')) or stamp(target.get('ActiveEnterTimestamp'))
            ended = stamp(target.get('ExecMainExitTimestamp'))
            if timer:
                next_run = next_run or stamp(info.get('NextElapseUSecRealtime'))
                triggered = triggered or stamp(info.get('LastTriggerUSec'))
            if ended is None and started and target.get('ActiveState') in ('active', 'activating'):
                ended = now
            group = info.get('ControlGroup')
            memory = natural(info.get('MemoryCurrent'))
            method = 'cgroup' if memory is not None else None
            if memory is None and group:
                members = [row[2] for row in snapshot.values()
                           if row[1] == group or row[1].startswith(group + '/')]
                if members:
                    memory, method = sum(members), 'RSS'
            total = natural(info.get('CPUUsageNSec'))
            before = self.previous.get(key)
            cpu = None
            if total is not None and before and total >= before[0] and started == before[1] and elapsed:
                cpu = round(100 * (total - before[0]) / elapsed / 1e9, 1)
            if total is not None and group:
                counters[key] = (total, started)
            rows.append({
                'id': key, 'name': name, 'scope': scope, 'kind': 'timer' if timer else 'service',
                'state': info.get('ActiveState'), 'detail': info.get('SubState'),
                'result': target.get('Result'), 'target': target_name if timer else None,
                'invocation': target.get('InvocationID') if not timer else None,
                'last': started or triggered, 'triggered': triggered, 'next': next_run,
                'duration': round(ended - started, 1) if ended and started and ended >= started else None,
                'cpu': cpu, 'memory': memory, 'memory_method': method,
                'memory_peak': natural(info.get('MemoryPeak')), 'restarts': natural(info.get('NRestarts')),
                'manageable': key in MANAGED and scope == 'user',
            })
        return rows

    def collect(self):
        now, monotonic = time.time(), time.monotonic()
        elapsed = monotonic - self.sampled if self.sampled is not None else None
        elapsed = elapsed if elapsed and elapsed <= 300 else None
        snapshot, counters, rows = processes(), {}, []
        for scope in ('system', 'user'):
            try:
                rows.extend(self.scope(scope, snapshot, now, elapsed, counters))
            except (OSError, subprocess.SubprocessError):
                continue
        rows.extend(self.pihole_cron(now, any(row['id'] == 'system:cron.service' and
                                             row['state'] == 'active' for row in rows)))
        members = vscode_members(snapshot)
        current = {pid: (snapshot[pid][3], snapshot[pid][4]) for pid in members}
        old = self.previous_processes
        deltas = [total - old[pid][0] for pid, (total, start) in current.items()
                  if pid in old and start == old[pid][1] and total >= old[pid][0]]
        cpu = round(100 * sum(deltas) / os.sysconf('SC_CLK_TCK') / elapsed, 1) if deltas and elapsed else None
        rows.append({'id': 'process:vscode', 'name': 'VS Code Server', 'scope': 'process',
                     'kind': 'service', 'state': 'active' if members else 'not observed',
                     'detail': f'{len(members)} processes' if members else None, 'cpu': cpu,
                     'memory': sum(snapshot[pid][2] for pid in members) if members else None,
                     'memory_method': 'RSS' if members else None})
        self.previous, self.previous_processes, self.sampled = counters, current, monotonic
        return rows
