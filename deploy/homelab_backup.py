"""Create verified Restic backups of HomeLab from a second computer."""

import argparse
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from base64 import urlsafe_b64encode
from contextlib import closing
from pathlib import Path


STATE = '.local/state/homelab'
PROJECT = 'projects/homelab'
JOB_SNAPSHOT = Path('/var/lib/homelab-job-scout-export/jobs.sqlite3')
MAX_SNAPSHOT_AGE = 48 * 3600
STATUS_NAME = 'backup-status.json'
ARCHIVE_NAME = 'homelab.tar'
SETTINGS_FILES = {'runtime.json', 'server.env', 'operations.env', 'operations-settings.json'}
SOURCE_TYPES = {'.py', '.js', '.html', '.css', '.png', '.woff2', '.ps1', '.service', '.sh',
                '.example', '.txt', '.md', '.webmanifest'}


def collect(archive, source, name):
    if not source.is_file() or source.is_symlink():
        return False
    with source.open('rb') as stream:
        info = tarfile.TarInfo(name)
        details = os.fstat(stream.fileno())
        info.size = details.st_size
        info.mtime = int(details.st_mtime)
        info.mode = 0o600
        archive.addfile(info, stream)
    return True


def export_bundle(output, device_home):
    project = device_home / PROJECT
    state = device_home / STATE
    with tarfile.open(mode='w|', fileobj=output) as archive:
        if not collect(archive, project / 'server.py', f'{PROJECT}/server.py'):
            raise RuntimeError('HomeLab source unavailable')
        for folder in (project, project / 'web', project / 'deploy', project / 'licenses', project / 'docs'):
            for source in sorted(folder.glob('*')):
                if source.name != 'server.py' and source.suffix in SOURCE_TYPES:
                    collect(archive, source, source.relative_to(device_home).as_posix())
        for folder in (state / 'downloads', state / 'mission-control-web'):
            if not folder.is_symlink():
                for source in sorted(folder.glob('*')):
                    collect(archive, source, source.relative_to(device_home).as_posix())
        for folder in (state, device_home / '.config/homelab'):
            for filename in sorted(SETTINGS_FILES):
                source = folder / filename
                collect(archive, source, source.relative_to(device_home).as_posix())
        try:
            if JOB_SNAPSHOT.is_file() and time.time() - JOB_SNAPSHOT.stat().st_mtime <= MAX_SNAPSHOT_AGE:
                collect(archive, JOB_SNAPSHOT, 'job-scout/jobs.sqlite3')
        except PermissionError:
            pass


def write_status(path, status):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(status, stream, allow_nan=False)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def status_from(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def verify_bundle(data):
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
        if not archive.getmember(f'{PROJECT}/server.py').isfile():
            raise ValueError('HomeLab settings were not restored')
        if 'job-scout/jobs.sqlite3' not in archive.getnames():
            return False
        snapshot = archive.extractfile('job-scout/jobs.sqlite3')
        if snapshot is None:
            raise ValueError('Job Scout database absent from restore')
        with snapshot, tempfile.NamedTemporaryFile(suffix='.sqlite3', delete=False) as target:
            location = Path(target.name)
            shutil.copyfileobj(snapshot, target)
        try:
            with closing(sqlite3.connect(location.as_uri() + '?mode=ro&immutable=1', uri=True)) as database:
                if database.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('Restored Job Scout database did not pass integrity verification')
        finally:
            location.unlink(missing_ok=True)
        return True


def backup(target, repository_dir, executable):
    repository_dir.mkdir(parents=True, exist_ok=True)
    repository = repository_dir / 'repository'
    password = repository_dir / 'repository-password'
    status_path = repository_dir / STATUS_NAME
    status = status_from(status_path)
    status.update(last_attempt=time.time(), destination='Windows')
    if not password.is_file():
        if (repository / 'config').exists():
            raise RuntimeError('Existing repository needs its original password file')
        with password.open('x', encoding='ascii') as stream:
            stream.write(secrets.token_urlsafe(48) + '\n')

    def run(*args, input=None):
        return subprocess.run(args, input=input, capture_output=True, check=True, timeout=300,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout

    ssh = ('ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8', target)
    restic = (str(executable), '-r', str(repository), '--password-file', str(password))
    error = None
    try:
        if not (repository / 'config').is_file():
            run(*restic, 'init')
        original = run(*ssh, f'python3 -B ~/{PROJECT}/deploy/homelab_backup.py export')
        if not original:
            raise ValueError('The Pi returned an empty backup')
        result = run(*restic, '--json', 'backup', '--stdin', '--stdin-filename', ARCHIVE_NAME,
                     '--tag', 'homelab', input=original)
        snapshot = next(item['snapshot_id'] for line in result.splitlines()
                        if (item := json.loads(line)).get('message_type') == 'summary')
        restored = run(*restic, 'dump', snapshot, '/' + ARCHIVE_NAME)
        if hashlib.sha256(restored).digest() != hashlib.sha256(original).digest():
            raise ValueError('Restored content differed from the source archive')
        includes_job_scout = verify_bundle(restored)
        status.update(state='ready' if includes_job_scout else 'partial', last_success=time.time(),
                      last_verified_restore=time.time(), includes_job_scout=includes_job_scout, snapshot_id=snapshot,
                      message=('HomeLab and Job Scout restored and verified.' if includes_job_scout else
                               'HomeLab restore verified. The Pi has no recent readable Job Scout database export.'))
    except (OSError, ValueError, StopIteration, KeyError, subprocess.SubprocessError, tarfile.TarError, sqlite3.Error) as failure:
        error = failure
        status.update(state='error', message=f'Backup or verification failed ({type(failure).__name__}).')

    status['last_finished'] = time.time()
    write_status(status_path, status)
    payload = urlsafe_b64encode(json.dumps(status).encode('utf-8')).decode('ascii')
    run(*ssh, f'python3 -B ~/{PROJECT}/deploy/homelab_backup.py status {payload}')
    print(status['message'])
    if error is not None:
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('export')
    status_command = actions.add_parser('status')
    status_command.add_argument('payload')
    pull = actions.add_parser('pull')
    pull.add_argument('--target', required=True)
    pull.add_argument('--repository-dir', type=Path, required=True)
    pull.add_argument('--restic', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'export':
        export_bundle(sys.stdout.buffer, Path.home())
        return 0
    if args.action == 'status':
        from base64 import urlsafe_b64decode
        value = json.loads(urlsafe_b64decode(args.payload))
        write_status(Path.home() / STATE / STATUS_NAME, value)
        return 0
    if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9._@-]*', args.target):
        parser.error('Use a verified SSH alias or user@host')
    return backup(args.target, args.repository_dir.resolve(), args.restic.resolve())


if __name__ == '__main__':
    raise SystemExit(main())
