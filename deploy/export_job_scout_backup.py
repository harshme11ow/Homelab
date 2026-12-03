"""Export the newest verified daily Job Scout SQLite snapshot."""

import grp
import os
import pwd
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def snapshot_identity(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def approved_snapshot(info, owner):
    return stat.S_ISREG(info.st_mode) and info.st_uid == owner and info.st_nlink == 1


def copy_newest_snapshot(directory, destination, owner):
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(directory_fd).st_uid != owner:
            raise RuntimeError('Unexpected owner of the Job Scout snapshot directory')
        candidates = []
        for name in os.listdir(directory_fd):
            if not (name.startswith('jobs-daily-') and name.endswith('.sqlite3')):
                continue
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if approved_snapshot(info, owner):
                candidates.append((name, info))
        if not candidates:
            raise RuntimeError('No daily Job Scout snapshot is available')
        name, expected = max(candidates, key=lambda item: item[1].st_mtime_ns)
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, dir_fd=directory_fd), 'rb') as source:
            opened = os.fstat(source.fileno())
            if not approved_snapshot(opened, owner) or snapshot_identity(opened) != snapshot_identity(expected):
                raise RuntimeError('The selected Job Scout snapshot changed before copying')
            with destination.open('xb') as snapshot:
                shutil.copyfileobj(source, snapshot)
            if snapshot_identity(os.fstat(source.fileno())) != snapshot_identity(opened):
                raise RuntimeError('The selected Job Scout snapshot changed during copying')
        return opened.st_mtime
    finally:
        os.close(directory_fd)


def main():
    backup_dir = Path('/var/lib/job-scout/backups')
    destination = Path('/var/lib/homelab-job-scout-export')
    group = grp.getgrnam(sys.argv[1]).gr_gid
    owner = pwd.getpwnam('job-scout').pw_uid

    with tempfile.TemporaryDirectory(dir=destination) as working:
        snapshot = Path(working) / 'jobs.sqlite3'
        captured_at = copy_newest_snapshot(backup_dir, snapshot, owner)
        with closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro&immutable=1', uri=True)) as copy:
            if copy.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise RuntimeError('The exported Job Scout database failed verification')
        snapshot.chmod(0o640)
        os.chown(snapshot, 0, group)
        os.utime(snapshot, (captured_at, captured_at))
        snapshot.replace(destination / snapshot.name)


if __name__ == '__main__':
    main()
