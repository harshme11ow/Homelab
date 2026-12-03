import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path


PREFIX = '/mission-control'
TELEMETRY_ROUTE = f'{PREFIX}/api/telemetry'
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
STALE_SECONDS = 90
SOURCE_LABEL = 'Windows Codex collector via Tailscale'

SNAPSHOT_FIELDS = {
    'scope': (dict,),
    'warnings': (list,),
    'sessions': (list,),
    'total': (dict, type(None)),
    'rate': (dict, type(None)),
    'events': (list,),
    'session_events': (dict,),
    'series': (list,),
    'session_series': (dict,),
}


def metrics(snapshot):
    # Monitor.snapshot already redacts events. Its source field is a local
    # filesystem path, so only the dashboard's metrics are copied here.
    if not isinstance(snapshot, dict) or snapshot.get('demo'):
        raise ValueError('Expected a live Mission Control snapshot')
    if any(key not in snapshot or not isinstance(snapshot[key], kinds) for key, kinds in SNAPSHOT_FIELDS.items()):
        raise ValueError('Invalid Mission Control snapshot')
    return {key: snapshot[key] for key in SNAPSHOT_FIELDS}


def encode(snapshot):
    return json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def read_snapshot(stream):
    body = stream.read(MAX_SNAPSHOT_BYTES + 1)
    if len(body) > MAX_SNAPSHOT_BYTES:
        raise ValueError('Mission Control snapshot is too large')
    return metrics(json.loads(body))


def receive(state_dir, stream):
    body = encode(read_snapshot(stream))
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = state_dir / 'mission-control.json'
    try:
        with target.open('rb') as current:
            if current.read(MAX_SNAPSHOT_BYTES + 1) == body:
                os.utime(target)
                return
    except FileNotFoundError:
        pass

    with tempfile.NamedTemporaryFile(dir=state_dir, delete=False) as staged:
        pending = Path(staged.name)
        try:
            staged.write(body)
            staged.close()
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError('Installed Mission Control assets have an unsupported layout')
    return source.replace(old, new, 1)


def load_assets(directory):
    page = (directory / 'index.html').read_text(encoding='utf-8')
    script = (directory / 'app.js').read_text(encoding='utf-8')
    for filename in ('styles.css', 'app.js', 'favicon.png'):
        page = replace_once(page, f'"/{filename}"', f'"{PREFIX}/{filename}"')
    page = page.replace('LOCAL SYSTEM', 'TAILNET SYSTEM').replace('Scanning local records…', 'Waiting for source data…')

    script = replace_once(script, 'fetch("/api/telemetry",', f'fetch("{TELEMETRY_ROUTE}",')
    script = replace_once(script, 'else if(d.demo){$("connection")', '''else if(d.sync_status !== "live"){
    const label = d.sync_status === "stale" ? "FEED STALE" : "WAITING FOR FEED";
    for(const id of ["connection", "stream-state"]){
      $(id).className = id === "connection" ? "pill offline" : "pill offline small";
      $(id).textContent = label;
    }
  }
  else if(d.demo){$("connection")''')
    script = script.replace('LOCAL ONLINE', 'TAILNET ONLINE').replace('local logs · max', 'source logs · max')
    script = replace_once(script,
        'if(!d.demo&&!d.sessions.length) messages.push("No readable local sessions yet. Run a Codex task in VS Code, or launch with --codex-home pointing at the correct Codex home.");',
        'if(d.sync_status === "live" && !d.sessions.length) messages.push("No readable Codex sessions on the source computer yet.");',
    )
    script = script.replace('Could not refresh local telemetry. Make sure the Mission Control launcher is still running. Previous values, if present, are stale.',
                            'Could not refresh from the Pi. Previous values, if present, are stale.')
    script = replace_once(script, 'setInterval(()=>fetchData(),2000);', 'setInterval(()=>fetchData(),5000);')
    html = (page.encode('utf-8'), 'text/html; charset=utf-8')
    return {
        PREFIX: html,
        f'{PREFIX}/': html,
        f'{PREFIX}/app.js': (script.encode('utf-8'), 'text/javascript; charset=utf-8'),
        f'{PREFIX}/styles.css': ((directory / 'styles.css').read_bytes(), 'text/css; charset=utf-8'),
        f'{PREFIX}/favicon.png': ((directory / 'favicon.png').read_bytes(), 'image/png'),
    }


class MissionControl:
    def __init__(self, state_dir):
        self.assets = load_assets(state_dir / 'mission-control-web')
        self.snapshot_path = state_dir / 'mission-control.json'

    def snapshot(self):
        try:
            with self.snapshot_path.open('rb') as stream:
                data = read_snapshot(stream)
                received = os.fstat(stream.fileno()).st_mtime
        except (ValueError, OSError):
            return {
                'now': time.time(), 'demo': False, 'source': SOURCE_LABEL, 'sync_status': 'waiting',
                'scope': {'scanned': 0, 'available': 0, 'max_sessions': 60},
                'warnings': ['Waiting for the Windows Codex collector to send its first snapshot.'],
                'sessions': [], 'total': None, 'rate': None, 'events': [], 'session_events': {},
                'series': [], 'session_series': {},
            }

        stale = time.time() - received > STALE_SECONDS
        if stale:
            data['warnings'].insert(0, 'The Windows collector has stopped syncing. Showing the last received snapshot.')
        return dict(data, now=received, demo=False, source=SOURCE_LABEL, sync_status='stale' if stale else 'live')


def main():
    parser = argparse.ArgumentParser(description='Receive a redacted Mission Control snapshot over SSH')
    parser.add_argument('--state-dir', type=Path, default=Path.home() / '.local/state/homelab')
    args = parser.parse_args()
    try:
        receive(args.state_dir, sys.stdin.buffer)
    except (OSError, ValueError):
        parser.exit(1, 'Mission Control could not store the telemetry snapshot.\n')


if __name__ == '__main__':
    main()
