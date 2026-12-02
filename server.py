import argparse
import json
import logging
import os
import signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from telemetry import Telemetry


WEB = Path(__file__).resolve().parent / 'web'
ASSETS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/pi-hero.webp': ('pi-hero.webp', 'image/webp'),
}


def app_url(name, default):
    value = os.environ.get(name, default).strip()
    if not value:
        return None
    if '\\' in value or any(character.isspace() for character in value):
        raise ValueError(f'{name} must be an HTTP(S) URL or a root-relative path')
    parsed = urlsplit(value)
    if value.startswith('/') and not value.startswith('//'):
        return value
    if parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None:
        return value
    raise ValueError(f'{name} must be an HTTP(S) URL or a root-relative path')


class DashboardServer(ThreadingHTTPServer):
    request_queue_size = 16

    def __init__(self, port, apps, telemetry):
        self.apps = apps
        self.telemetry = telemetry
        self.assets = {
            url: ((WEB / filename).read_bytes(), content_type)
            for url, (filename, content_type) in ASSETS.items()
        }
        super().__init__(('127.0.0.1', port), DashboardHandler)


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = 'HomeLab'
    sys_version = ''

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.partition('?')[0]
        status = 200
        if path == '/api/telemetry':
            body = json.dumps(
                {'apps': self.server.apps, 'telemetry': self.server.telemetry.latest},
                ensure_ascii=False, separators=(',', ':'),
            ).encode('utf-8')
            content_type = 'application/json; charset=utf-8'
        elif path in self.server.assets:
            body, content_type = self.server.assets[path]
        else:
            status = 404
            body, content_type = b'Not found\n', 'text/plain; charset=utf-8'

        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'no-store' if path in ('/', '/api/telemetry') else 'no-cache')
        self.send_header(
            'Content-Security-Policy',
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def log_request(self, code='-', size='-'):
        if isinstance(code, int) and code >= 500:
            super().log_request(code, size)


def stop_server(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description='Serve the HomeLab dashboard on loopback')
    parser.add_argument('--port', type=int, default=os.environ.get('HOMELAB_PORT', '8787'))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('port must be between 1 and 65535')
    try:
        apps = {
            'job_scout': app_url('JOB_SCOUT_URL', ''),
            'mission_control': app_url('MISSION_CONTROL_URL', 'http://127.0.0.1:8765/'),
        }
    except ValueError as error:
        parser.error(str(error))

    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    state_dir = Path(os.environ.get('HOMELAB_STATE_DIR', '.homelab'))
    disk_path = Path(os.environ.get('HOMELAB_DISK_PATH', '/'))
    power_file = os.environ.get('HOMELAB_POWER_FILE')
    telemetry = Telemetry(state_dir, disk_path, Path(power_file) if power_file else None)
    with DashboardServer(args.port, apps, telemetry) as server:
        signal.signal(signal.SIGTERM, stop_server)
        telemetry.start()
        logging.info('HomeLab listening at http://127.0.0.1:%d/', args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            telemetry.close()


if __name__ == '__main__':
    main()
