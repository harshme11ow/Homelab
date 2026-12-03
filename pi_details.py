import math
import os
import platform
import re
import shutil
import subprocess
import time
from collections import deque


def integer(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def numeric(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def scaled(value, divisor):
    number = numeric(value)
    return round(number / divisor, 1) if number is not None else None


def counters(text):
    return {parts[0]: integer(parts[1]) for line in text.splitlines() if len(parts := line.split()) >= 2}


def difference(current, previous, seconds):
    if seconds and seconds > 0 and current is not None and previous is not None and current >= previous:
        return round((current - previous) / seconds)
    return None


class Throughput:
    def __init__(self, history_size):
        self.history_size = history_size
        self.previous = {}
        self.histories = {}

    def sample(self, records, seconds):
        previous, histories = self.previous, self.histories
        self.previous, self.histories = {}, {}
        for record in records:
            name = record['name']
            old = previous.get(name, {})
            rates = [difference(record[key], old.get(key), seconds) for key in ('bytes_in', 'bytes_out')]
            history = histories.get(name, deque(maxlen=self.history_size))
            history.append(rates)
            self.previous[name] = record.copy()
            self.histories[name] = history
            record['rate_in'], record['rate_out'] = rates
            record['history'] = list(history)
            if 'io_ms' in record:
                active_ms = difference(record['io_ms'], old.get('io_ms'), seconds)
                record['busy_percent'] = min(100, active_ms / 10) if active_ms is not None else None
        return records


class PiDetails:
    def __init__(self, proc, sys, read, model, history_size):
        self.proc = proc
        self.sys = sys
        self.read = read
        self.net_rates = Throughput(history_size)
        self.disk_rates = Throughput(history_size)
        self.last_sample = None
        self.last_service_check = -math.inf
        self.service_cache = []
        self.vcgencmd = shutil.which('vcgencmd') if 'Raspberry Pi' in model else None
        self.systemctl = shutil.which('systemctl')
        self.release = None

    def cpu_policies(self):
        policies = []
        for policy in sorted((self.sys / 'devices/system/cpu/cpufreq').glob('policy*')):
            policies.append({
                'policy': policy.name,
                'cpus': self.read(policy / 'affected_cpus'),
                'governor': self.read(policy / 'scaling_governor'),
                'mhz': scaled(self.read(policy / 'scaling_cur_freq'), 1000),
                'min_mhz': scaled(self.read(policy / 'scaling_min_freq'), 1000),
                'max_mhz': scaled(self.read(policy / 'scaling_max_freq'), 1000),
            })
        return policies

    def sensors(self):
        readings = []
        for zone in sorted((self.sys / 'class/thermal').glob('thermal_zone*')):
            value = scaled(self.read(zone / 'temp'), 1000)
            if value is not None:
                readings.append({'device': zone.name, 'label': self.read(zone / 'type'), 'value': value, 'unit': '°C'})
        for hwmon in sorted((self.sys / 'class/hwmon').glob('hwmon*')):
            device = self.read(hwmon / 'name') or hwmon.name
            for sensor in sorted(hwmon.glob('*_input')):
                label, _, _ = sensor.name.partition('_')
                if not label.startswith(('fan', 'temp')):
                    continue
                fan = label.startswith('fan')
                value = scaled(self.read(sensor), 1 if fan else 1000)
                if value is not None:
                    readings.append({'device': device, 'label': self.read(hwmon / f'{label}_label') or label,
                                     'value': value, 'unit': 'RPM' if fan else '°C'})
        return readings

    def throttling(self):
        if not self.vcgencmd:
            return None
        try:
            output = subprocess.check_output([self.vcgencmd, 'get_throttled'], text=True, stderr=subprocess.DEVNULL, timeout=1.2)
            mask = int(output.strip().partition('=')[2], 16)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        flags = ('Undervoltage', 'Frequency capped', 'Throttled', 'Soft temperature limit')
        return {
            'mask': f'0x{mask:x}',
            'current': [label for bit, label in enumerate(flags) if mask & (1 << bit)],
            'since_boot': [label for bit, label in enumerate(flags) if mask & (1 << (bit + 16))],
        }

    def filesystems(self):
        if not hasattr(os, 'statvfs'):
            return []
        filesystems = []
        for line in self.read(self.proc / 'self/mountinfo').splitlines():
            left, _, right = line.partition(' - ')
            fields, extra = left.split(), right.split()
            if len(fields) < 6 or len(extra) < 2:
                continue
            root, mount = fields[3:5]
            kind, device = extra[:2]
            # Check the root and full local block-device mounts, not network
            # filesystems or bind mounts of individual paths.
            if mount != '/' and (root != '/' or not device.startswith('/dev/')):
                continue
            mount = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), mount)
            try:
                stats = os.statvfs(mount)
            except OSError:
                continue
            if stats.f_blocks:
                filesystems.append({
                    'mount': mount, 'type': kind, 'device': device, 'readonly': 'ro' in fields[5].split(','),
                    'total': stats.f_blocks * stats.f_frsize,
                    'used': (stats.f_blocks - stats.f_bfree) * stats.f_frsize,
                    'available': stats.f_bavail * stats.f_frsize,
                    'inodes': stats.f_files or None, 'inodes_free': stats.f_ffree if stats.f_files else None,
                })
        return sorted(filesystems, key=lambda fs: fs['mount'])

    def disk_devices(self):
        devices = []
        for device in sorted((self.sys / 'block').glob('*')):
            if device.name.startswith(('loop', 'ram')):
                continue
            raw = self.read(device / 'stat').split()
            if len(raw) < 11 or not all(value.isdecimal() for value in raw[:11]):
                continue
            row = list(map(int, raw[:11]))
            sectors = integer(self.read(device / 'size'))
            # Linux reports these counters in 512-byte sectors.
            devices.append({
                'name': device.name, 'capacity': sectors * 512 if sectors is not None else None,
                'bytes_in': row[2] * 512, 'bytes_out': row[6] * 512, 'reads': row[0], 'writes': row[4],
                'in_flight': row[8], 'io_ms': row[9],
            })
        return devices

    def interfaces(self):
        interfaces = []
        for line in self.read(self.proc / 'net/dev').splitlines():
            name, _, fields = line.partition(':')
            name, raw = name.strip(), fields.split()
            if not name or len(raw) < 16 or not all(value.isdecimal() for value in raw[:16]):
                continue
            row = list(map(int, raw[:16]))
            interface = self.sys / 'class/net' / name
            speed = integer(self.read(interface / 'speed'))
            interfaces.append({
                'name': name, 'state': self.read(interface / 'operstate'),
                'speed_mbps': speed if speed is not None and speed > 0 else None,
                'mtu': integer(self.read(interface / 'mtu')),
                'bytes_in': row[0], 'bytes_out': row[8], 'packets_in': row[1], 'packets_out': row[9],
                'errors_in': row[2], 'errors_out': row[10], 'drops_in': row[3], 'drops_out': row[11],
            })
        return interfaces

    def pressure(self):
        rows = []
        for resource in ('cpu', 'memory', 'io'):
            for line in self.read(self.proc / 'pressure' / resource).splitlines():
                kind, _, data = line.partition(' ')
                averages = dict(pair.split('=', 1) for pair in data.split() if '=' in pair)
                rows.append({'resource': resource, 'kind': kind,
                             **{key: numeric(averages.get(key)) for key in ('avg10', 'avg60', 'avg300')}})
        return rows

    def services(self, now):
        if not self.systemctl or now - self.last_service_check < 30:
            return self.service_cache
        self.last_service_check = now
        records = {}
        properties = '--property=Id,LoadState,ActiveState,SubState,TasksCurrent,MemoryCurrent'
        for units in (
            ('homelab.service', 'job-scout.service', 'tailscaled.service', 'pihole-FTL.service'),
            ('--user', 'homelab.service', 'homelab-syncthing.service'),
        ):
            try:
                output = subprocess.run([self.systemctl, 'show', properties, *units],
                                        capture_output=True, text=True, timeout=1.2).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            for block in output.strip().split('\n\n'):
                info = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
                if info.get('Id') and info.get('LoadState') == 'loaded':
                    records[info['Id']] = {'name': info['Id'], 'state': info.get('ActiveState'),
                                           'substate': info.get('SubState'), 'tasks': integer(info.get('TasksCurrent')),
                                           'memory': integer(info.get('MemoryCurrent'))}
        self.service_cache = list(records.values())
        return self.service_cache

    def sample(self, stat, meminfo):
        now = time.monotonic()
        seconds = now - self.last_sample if self.last_sample is not None else None
        self.last_sample = now
        if self.release is None:
            try:
                self.release = platform.freedesktop_os_release().get('PRETTY_NAME')
            except OSError:
                self.release = ''
        load = self.read(self.proc / 'loadavg').split()
        workload = counters(stat)
        vm = counters(self.read(self.proc / 'vmstat'))
        handles = self.read(self.proc / 'sys/fs/file-nr').split()
        return {
            'cpu': {
                'cores': len(re.findall(r'^cpu\d+\s', stat, re.MULTILINE)) or None,
                'load': [numeric(value) for value in load[:3]],
                'policies': self.cpu_policies(), 'sensors': self.sensors(), 'throttling': self.throttling(),
            },
            'memory': {
                **{key: meminfo.get(key) for key in ('MemAvailable', 'MemFree', 'Cached', 'Buffers', 'Shmem',
                                                     'SReclaimable', 'SwapTotal', 'SwapFree', 'Dirty')},
                **{key: vm.get(key) for key in ('pgfault', 'pgmajfault', 'pswpin', 'pswpout', 'oom_kill')},
            },
            'filesystems': self.filesystems(),
            'disks': self.disk_rates.sample(self.disk_devices(), seconds),
            'network': self.net_rates.sample(self.interfaces(), seconds),
            'system': {
                'os': self.release, 'kernel': platform.release(), 'architecture': platform.machine(),
                'boot_time': workload.get('btime'), 'tasks': integer(load[3].partition('/')[2]) if len(load) > 3 else None,
                'running': workload.get('procs_running'), 'blocked': workload.get('procs_blocked'),
                'context_switches': workload.get('ctxt'), 'interrupts': workload.get('intr'),
                'forks': workload.get('processes'), 'allocated_handles': integer(handles[0]) if handles else None,
                'max_handles': integer(handles[2]) if len(handles) > 2 else None,
                'entropy_bits': integer(self.read(self.proc / 'sys/kernel/random/entropy_avail')),
                'pressure': self.pressure(), 'services': self.services(now),
            },
        }
