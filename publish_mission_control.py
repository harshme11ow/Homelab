import argparse
import importlib.util
import logging
import os
import re
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from mission_control import MAX_SNAPSHOT_BYTES, encode, metrics


def load_monitor(location):
    spec = importlib.util.spec_from_file_location('codex_monitor', location)
    if spec is None or spec.loader is None:
        raise ValueError('Supply the Mission Control monitor.py path')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Monitor


def publish(monitor, target):
    snapshot = metrics(monitor.snapshot())
    body = encode(snapshot)
    if len(body) > MAX_SNAPSHOT_BYTES:
        raise ValueError('Mission Control snapshot exceeds the transfer limit')
    subprocess.run([
        'ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
        target, 'python3 -B ~/projects/homelab/mission_control.py',
    ], input=body, capture_output=True, check=True, timeout=20,
       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return len(snapshot['sessions'])


def main():
    parser = argparse.ArgumentParser(description='Send redacted Codex metrics to HomeLab over SSH')
    parser.add_argument('--monitor', required=True, type=Path, help='Existing Mission Control monitor.py')
    parser.add_argument('--target', required=True, help='Verified SSH alias, or user@host')
    parser.add_argument('--codex-home', type=Path, default=Path(os.environ.get('CODEX_HOME', Path.home() / '.codex')))
    parser.add_argument('--once', action='store_true', help='Send one snapshot and exit')
    parser.add_argument('--log', type=Path, help='Write sync status to a rotating local log')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._@-]*', args.target):
        parser.error('Supply a valid SSH alias or user@host')

    handlers = [logging.StreamHandler()] if sys.stderr is not None else []
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(args.log, maxBytes=128 * 1024, backupCount=1, encoding='utf-8'))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=handlers)

    try:
        monitor = load_monitor(args.monitor.resolve())(args.codex_home.expanduser().resolve())
    except (OSError, ValueError, ImportError, AttributeError) as error:
        logging.error('Could not load the local Mission Control collector (%s).', type(error).__name__)
        return 1

    last_count = None
    failure = None
    while True:
        try:
            count = publish(monitor, args.target)
            if count != last_count or failure:
                logging.info('Pi sync active. %d Codex session(s) included.', count)
                last_count = count
            failure = None
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reason = type(error).__name__
            if reason != failure:
                logging.warning('Pi sync failed (%s). Check SSH and the Pi receiver.', reason)
            failure = reason
        if args.once:
            return int(failure is not None)
        time.sleep(15)


if __name__ == '__main__':
    raise SystemExit(main())
