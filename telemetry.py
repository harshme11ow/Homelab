import json
import logging
import math
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from pi_details import PiDetails


SAMPLE_SECONDS = 5
HISTORY_SECONDS = 300
CHECKPOINT_SECONDS = 60
PROC = Path('/proc')
SYS = Path('/sys')


def read_text(path):
    try:
        return path.read_text(encoding='utf-8').strip('\0\r\n ')
    except (OSError, UnicodeError):
        return ''


def read_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, TypeError):
        return None


def cpu_ticks(text):
    fields = text.partition('\n')[0].split()
    if len(fields) < 9 or fields[0] != 'cpu':
        return None
    try:
        ticks = [int(field) for field in fields[1:9]]
    except ValueError:
        return None
    # Linux already includes guest time in the user and nice counters.
    return sum(ticks), ticks[3] + ticks[4]


def cpu_percent(previous, current):
    if previous is None or current is None:
        return None
    total = current[0] - previous[0]
    idle = current[1] - previous[1]
    if total <= 0:
        return None
    return round(100 * (total - min(max(idle, 0), total)) / total, 1)


def memory_counters(text):
    return {key: int(value) * 1024 for key, value in re.findall(r'^([A-Za-z_()]+):\s+(\d+) kB$', text, re.MULTILINE)}


def memory_usage(text):
    values = memory_counters(text)
    total = values.get('MemTotal', 0)
    if not total or 'MemAvailable' not in values:
        return None
    available = min(values['MemAvailable'], total)
    return {'used': total - available, 'total': total}


def storage_usage(path):
    try:
        disk = shutil.disk_usage(path)
        if disk.total <= 0:
            return None
        return {'used': disk.used, 'total': disk.total, 'path': str(path)}
    except OSError:
        return None


def rail_power(text):
    readings = re.findall(r'^\s*(\w+)_([AV])\s+\w+\(\d+\)=([\d.]+)[AV]\s*$', text, re.MULTILINE)
    current = {rail: float(value) for rail, unit, value in readings if unit == 'A'}
    voltage = {rail: float(value) for rail, unit, value in readings if unit == 'V'}
    matched = current.keys() & voltage.keys()
    return sum(current[rail] * voltage[rail] for rail in matched) if matched else None


class Runtime:
    def __init__(self, path):
        self.path = path
        self.boot_id = ''
        self.completed = 0
        self.uptime = 0
        self.longest = 0
        self.last_write = -math.inf
        try:
            previous = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(previous, dict):
                self.boot_id = str(previous.get('boot_id', ''))
                self.completed = read_number(previous.get('completed')) or 0
                self.uptime = read_number(previous.get('uptime')) or 0
                self.longest = read_number(previous.get('longest')) or 0
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logging.warning('Could not read runtime history from %s', path)

    def observe(self, boot_id, uptime):
        if self.boot_id != boot_id:
            self.completed += self.uptime
            self.uptime = 0
            self.boot_id = boot_id
        self.uptime = max(self.uptime, uptime)
        self.longest = max(self.longest, self.uptime)
        self.checkpoint()
        return {
            'current_seconds': uptime,
            'total_seconds': self.completed + self.uptime,
            'peak_seconds': self.longest,
        }

    def checkpoint(self, force=False):
        now = time.monotonic()
        if not self.boot_id or (not force and now - self.last_write < CHECKPOINT_SECONDS):
            return
        self.last_write = now
        data = {
            'boot_id': self.boot_id, 'completed': self.completed,
            'uptime': self.uptime, 'longest': self.longest,
        }
        temporary = self.path.with_suffix('.tmp')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(data), encoding='utf-8')
            temporary.replace(self.path)
        except OSError as error:
            logging.warning('Could not save runtime history: %s', error)


class Telemetry:
    def __init__(self, state_dir, disk_path, power_file, observer=None):
        self.runtime = Runtime(state_dir / 'runtime.json')
        self.disk_path = disk_path
        self.power_file = power_file
        self.observer = observer
        self.boot_id = read_text(PROC / 'sys/kernel/random/boot_id')
        self.model = read_text(PROC / 'device-tree/model')
        self.host = socket.gethostname()
        self.vcgencmd = shutil.which('vcgencmd') if 'Raspberry Pi 5' in self.model else None
        self.previous_cpu = None
        self.cpu_history = deque(maxlen=HISTORY_SECONDS // SAMPLE_SECONDS)
        self.temperature_history = deque(maxlen=HISTORY_SECONDS // SAMPLE_SECONDS)
        self.details = PiDetails(PROC, SYS, read_text, self.model, HISTORY_SECONDS // SAMPLE_SECONDS)
        self.latest = self.sample()
        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self.run, name='telemetry')

    def power(self):
        if self.power_file:
            reading = read_number(read_text(self.power_file))
            if reading is not None:
                return {'watts': round(reading / 1_000_000, 2), 'source': 'meter'}
        if self.vcgencmd:
            try:
                result = subprocess.run(
                    [self.vcgencmd, 'pmic_read_adc'], capture_output=True,
                    text=True, timeout=1.5, check=True,
                )
                watts = rail_power(result.stdout)
                if watts is not None:
                    return {'watts': round(watts, 2), 'source': 'pi5_rails'}
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        return None

    def sample(self):
        stat = read_text(PROC / 'stat')
        ticks = cpu_ticks(stat)
        cpu = cpu_percent(self.previous_cpu, ticks)
        self.previous_cpu = ticks
        self.cpu_history.append(cpu)
        uptime = read_number(read_text(PROC / 'uptime').partition(' ')[0])
        runtime = None
        if uptime is not None:
            runtime = self.runtime.observe(self.boot_id, uptime) if self.boot_id else {'current_seconds': uptime}
        millidegrees = read_number(read_text(SYS / 'class/thermal/thermal_zone0/temp'))
        temperature = round(millidegrees / 1000, 1) if millidegrees is not None else None
        self.temperature_history.append(temperature)
        meminfo = read_text(PROC / 'meminfo')
        details = self.details.sample(stat, memory_counters(meminfo)) if uptime is not None else None
        sample = {
            'host': self.host,
            'model': self.model,
            'available': uptime is not None,
            'sampled_at': time.time(),
            'interval': SAMPLE_SECONDS,
            'cpu_percent': cpu,
            'cpu_history': list(self.cpu_history),
            'history_seconds': HISTORY_SECONDS,
            'memory': memory_usage(meminfo),
            'storage': storage_usage(self.disk_path) if uptime is not None else None,
            'temperature_c': temperature,
            'temperature_history': list(self.temperature_history),
            'runtime': runtime,
            'power': self.power(),
            'details': details,
        }
        if self.observer and sample['available']:
            try:
                self.observer(sample, self.boot_id)
            except (OSError, sqlite3.Error):
                logging.warning('Could not record HomeLab telemetry history')
        return sample

    def run(self):
        while not self.stop_event.wait(SAMPLE_SECONDS):
            self.latest = self.sample()

    def start(self):
        self.worker.start()

    def close(self):
        self.stop_event.set()
        self.worker.join()
        uptime = read_number(read_text(PROC / 'uptime').partition(' ')[0])
        if self.boot_id and uptime is not None:
            self.runtime.observe(self.boot_id, uptime)
        self.runtime.checkpoint(force=True)
