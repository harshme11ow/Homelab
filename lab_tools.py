import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from operations import Operations


MIB = 1024 ** 2
FILE_LIMIT = 64 * MIB
DROP_LIMIT = 1024 * MIB
CHUNK = 256 * 1024
FILE_ID = re.compile(r'[a-f0-9]{32}\Z')
UI_PAGES = {
    '/operations/': ('operations', 'Operations'),
    '/telemetry/history/': ('history', 'Telemetry History'),
    '/file-drop/': ('files', 'Private File Drop'),
    '/project-folder/': ('projects', 'Shared Project Folder'),
    '/dns-filtering/': ('dns', 'DNS Filtering'),
}


def read_json(path):
    try:
        with path.open('rb') as stream:
            obj = json.loads(stream.read(MIB))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def fetch_json(url, headers=None):
    with urlopen(Request(url, headers=headers or {}), timeout=4) as response:
        return json.loads(response.read(MIB))


class FileDropError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class FileDrop:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.Lock()

    def entry(self, key):
        if not FILE_ID.fullmatch(key):
            return None
        folder = self.directory / key
        metadata = folder / 'metadata.json'
        payload = folder / 'payload'
        if folder.is_symlink() or metadata.is_symlink() or payload.is_symlink():
            return None
        record = read_json(metadata)
        size = record.get('size')
        if (record.get('id') != key or type(size) is not int or not 0 <= size <= FILE_LIMIT or
                not isinstance(record.get('name'), str) or not isinstance(record.get('added'), (int, float))):
            return None
        return record

    def listing(self):
        files = [entry for path in self.directory.iterdir() if (entry := self.entry(path.name))]
        return {'files': sorted(files, key=lambda entry: entry['added'], reverse=True),
                'used': sum(entry['size'] for entry in files), 'limit': DROP_LIMIT, 'file_limit': FILE_LIMIT}

    def add(self, stream, size, name):
        if not name or name in ('.', '..') or len(name.encode('utf-8')) > 240 or any(c in '/\\' or ord(c) < 32 or ord(c) == 127 for c in name):
            raise FileDropError(400, 'Choose a file with a valid name.')
        if not 0 <= size <= FILE_LIMIT:
            raise FileDropError(413, 'This file is over the 64 MiB limit.')
        if not self.lock.acquire(blocking=False):
            raise FileDropError(409, 'The file drop is busy. Try again shortly.')
        try:
            if self.listing()['used'] + size > DROP_LIMIT or shutil.disk_usage(self.directory).free < size + 128 * MIB:
                raise FileDropError(507, 'The file drop has insufficient space.')
            key = uuid.uuid4().hex
            digest = hashlib.sha256()
            with tempfile.TemporaryDirectory(dir=self.directory, prefix='.incoming-') as staging:
                folder = Path(staging)
                with (folder / 'payload').open('wb') as file:
                    remaining = size
                    while remaining:
                        block = stream.read(min(remaining, CHUNK))
                        if not block:
                            raise FileDropError(400, 'Upload ended before the entire file arrived.')
                        file.write(block)
                        digest.update(block)
                        remaining -= len(block)
                entry = {'id': key, 'name': name, 'size': size, 'added': time.time(), 'sha256': digest.hexdigest()}
                (folder / 'metadata.json').write_text(json.dumps(entry), encoding='utf-8')
                folder.rename(self.directory / key)
            return entry
        finally:
            self.lock.release()

    def remove(self, key):
        with self.lock:
            if not self.entry(key):
                raise FileDropError(404, 'The file is unavailable.')
            directory = self.directory / key
            archived = self.directory / ('.removed-' + key)
            directory.rename(archived)
            (archived / 'payload').unlink()
            (archived / 'metadata.json').unlink()
            archived.rmdir()


class LabTools:
    def __init__(self, state, scout_url):
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state = state
        self.scout_url = scout_url
        self.files = FileDrop(state / 'file-drop')
        self.database = state / 'lab-tools.sqlite3'
        self.stop_event = threading.Event()
        self.health = []
        self.checked = None
        self.last_hour = None
        self.last_record = None
        self.last_flags = None
        self.worker = threading.Thread(target=self.check_loop, name='lab-health')
        with self.db() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS samples (minute INTEGER PRIMARY KEY, temperature REAL, cpu REAL,
                    load REAL, memory REAL, storage REAL);
                CREATE TABLE IF NOT EXISTS events (at REAL NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS events_at ON events(at);
                CREATE TABLE IF NOT EXISTS monitor_state (id INTEGER PRIMARY KEY, boot TEXT, flags TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS check_state (name TEXT PRIMARY KEY, state TEXT NOT NULL);
            ''')
        self.ops = Operations(self.state, self.db, read_json)

    @contextlib.contextmanager
    def db(self):
        conn = sqlite3.connect(self.database, timeout=4)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def record(self, sample, boot):
        now = sample['sampled_at']
        minute = int(now) // 60 * 60
        cpu = (sample.get('details') or {}).get('cpu', {})
        firmware = cpu.get('throttling')
        flags = tuple(sorted((firmware or {}).get('current', []))) if firmware is not None else None
        key = (flags, boot)
        if minute == self.last_record and key == self.last_flags:
            return

        def usage(key):
            metric = sample.get(key)
            return 100 * metric['used'] / metric['total'] if metric and metric['total'] else None

        with self.db() as conn:
            previous = conn.execute('SELECT boot, flags FROM monitor_state WHERE id=1').fetchone()
            new_boot = previous and boot and previous[0] and previous[0] != boot
            if new_boot:
                conn.execute('INSERT INTO events VALUES (?, ?, ?)', (now, 'Reboot', 'Raspberry Pi restarted'))
            before = set(json.loads(previous[1])) if previous and not new_boot else set()
            if flags is not None:
                conn.executemany('INSERT INTO events VALUES (?, ?, ?)',
                                 [(now, 'Firmware', flag) for flag in sorted(set(flags) - before)])
            current = before if flags is None else flags
            conn.execute('INSERT OR REPLACE INTO monitor_state VALUES (1, ?, ?)',
                         (boot or (previous[0] if previous else None), json.dumps(sorted(current))))
            if minute != self.last_record:
                load = next(iter(cpu.get('load', [])), None)
                conn.execute('INSERT OR IGNORE INTO samples VALUES (?, ?, ?, ?, ?, ?)',
                             (minute, sample.get('temperature_c'), sample.get('cpu_percent'), load,
                              usage('memory'), usage('storage')))
            hour = minute // 3600
            if hour != self.last_hour:
                conn.execute('DELETE FROM samples WHERE minute < ?', (minute - 8 * 86400,))
                conn.execute('DELETE FROM events WHERE at < ?', (minute - 30 * 86400,))
        self.last_hour = hour
        self.last_record, self.last_flags = minute, key

    def history(self, days):
        step = 60 if days == 1 else 300
        end = int(time.time()) // step * step
        start = end - days * 86400
        with self.db() as conn:
            points = conn.execute('''SELECT minute / ? * ? AS bucket, AVG(temperature), AVG(cpu), AVG(load),
                AVG(memory), AVG(storage) FROM samples WHERE minute >= ? GROUP BY bucket ORDER BY bucket''',
                                  (step, step, start)).fetchall()
            events = conn.execute('SELECT at, kind, message FROM events WHERE at >= ? ORDER BY at DESC LIMIT 100', (start,)).fetchall()
        return {'start': start, 'end': end, 'step': step, 'points': points, 'events': events}

    def scout_check(self):
        if not self.scout_url or not self.scout_url.startswith(('http://', 'https://')):
            return 'waiting', 'Job Scout URL is unavailable.', None
        scan = fetch_json(self.scout_url.rstrip('/') + '/scan/status')
        stamp = scan.get('last_refresh')
        updated = dt.datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp() if stamp else None
        last = scan.get('last_result') or {}
        if last.get('success') is False:
            return 'fail', 'The most recent scan reported a failure.', updated
        if not scan.get('auto'):
            return 'paused', 'Automatic scans are paused.', updated
        limit = max(900, 2 * float(scan.get('interval_minutes') or 60) * 60)
        if updated is None or time.time() - updated > limit:
            return 'fail', 'A successful scan is overdue.', updated
        return 'ok', 'Scan results are current.', updated

    def mission_check(self):
        try:
            stamp = (self.state / 'mission-control.json').stat().st_mtime
        except FileNotFoundError:
            return 'waiting', 'Waiting for the first snapshot.', None
        if time.time() - stamp > 90:
            return 'fail', 'The Windows collector has stopped sending snapshots.', stamp
        return 'ok', 'The feed is current.', stamp

    def downloads_check(self, port):
        url = f'http://127.0.0.1:{port}/downloads/jobscout-fill.zip'
        with urlopen(url, timeout=4) as response:
            if response.headers.get_content_type() != 'application/zip' or response.read(4) != b'PK\x03\x04':
                return 'fail', 'The download response is invalid.', None
        return 'ok', 'The extension ZIP is reachable.', time.time()

    def check_loop(self):
        while not self.stop_event.is_set():
            results = []
            for name, check in (('Job Scout', self.scout_check), ('Mission Control', self.mission_check),
                                ('JobScout Extension', lambda: self.downloads_check(self.port))):
                try:
                    state, detail, source = check()
                except (OSError, ValueError, TypeError, AttributeError, URLError):
                    state, detail, source = 'fail', 'The service could not be reached.', None
                results.append({'name': name, 'state': state, 'detail': detail, 'source_at': source})
            now = time.time()
            try:
                with self.db() as conn:
                    last = dict(conn.execute('SELECT name, state FROM check_state'))
                    for result in results:
                        name, state = result['name'], result['state']
                        if state == last.get(name):
                            continue
                        conn.execute('INSERT OR REPLACE INTO check_state VALUES (?, ?)', (name, state))
                        if state == 'fail' or last.get(name) == 'fail':
                            conn.execute('INSERT INTO events VALUES (?, ?, ?)', (now, 'Service', f'{name}: {result["detail"]}'))
            except sqlite3.Error:
                pass
            self.health, self.checked = results, now
            try:
                self.ops.refresh(results)
            except (OSError, ValueError, sqlite3.Error):
                logging.warning('HomeLab operations could not refresh')
            self.stop_event.wait(60)

    def operations(self):
        with self.db() as conn:
            changes = conn.execute("SELECT at, message FROM events WHERE kind = 'Service' ORDER BY at DESC LIMIT 12").fetchall()
        return {'checked': self.checked, 'checks': self.health, 'changes': changes,
                'backup': self.ops.backup(), 'inventory': self.ops.rows,
                'inventory_checked': self.ops.sampled, 'windows_reported': self.ops.windows_at}

    def projects(self):
        try:
            config = ET.parse(self.state / 'syncthing/config.xml').getroot()
            key = config.findtext('./gui/apikey')
            if not key:
                return {'available': False}
            base = 'http://127.0.0.1:8384/rest/'
            headers = {'X-API-Key': key}
            folder = fetch_json(base + 'db/status?folder=homelab-projects', headers)
            peers = fetch_json(base + 'system/connections', headers).get('connections', {})
            return {'available': True, 'state': folder.get('state'), 'files': folder.get('localFiles'),
                    'bytes': folder.get('localBytes'), 'pending': folder.get('needFiles'),
                    'peers': sum(bool(peer.get('connected')) for peer in peers.values())}
        except (OSError, ValueError, ET.ParseError, AttributeError):
            return {'available': False}

    def dns(self):
        status = read_json(self.state / 'dns-status.json')
        return {key: status[key] for key in ('available', 'address', 'admin_url') if key in status}

    def start(self, port):
        self.port = port
        self.worker.start()

    def close(self):
        self.stop_event.set()
        self.worker.join(timeout=13)
