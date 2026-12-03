import argparse
import json
import logging
import os
import signal
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from mission_control import PREFIX as MISSION_PREFIX, TELEMETRY_ROUTE as MISSION_TELEMETRY, MissionControl, encode
from telemetry import Telemetry


WEB = Path(__file__).resolve().parent / 'web'
JOB_SCOUT_ZIP = 'JobScout-Fill.zip'
JOB_SCOUT_DOWNLOAD = '/downloads/jobscout-fill.zip'
ASSETS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/apps/': ('apps.html', 'text/html; charset=utf-8'),
    '/telemetry/': ('telemetry.html', 'text/html; charset=utf-8'),
    '/downloads/': ('downloads.html', 'text/html; charset=utf-8'),
    '/favicon.png': ('favicon.png', 'image/png'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/board.js': ('board.js', 'text/javascript; charset=utf-8'),
    '/dm-sans.woff2': ('dm-sans.woff2', 'font/woff2'),
    '/ibm-plex-mono.woff2': ('ibm-plex-mono.woff2', 'font/woff2'),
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


def app_link(element_id, title, url):
    if not url:
        return '<span class="app-state">Link not configured</span>'
    local = urlsplit(url).hostname in ('127.0.0.1', 'localhost', '::1')
    label = 'Open locally' if local else 'Open'
    description = f'Open {title} on this computer' if local else f'Open {title}'
    return (
        f'<a class="text-link app-link" id="{element_id}" href="{escape(url)}" '
        f'aria-label="{escape(description)}">{label}</a>'
    )


class DashboardServer(ThreadingHTTPServer):
    request_queue_size = 16

    def __init__(self, port, apps, telemetry, mission=None, download_dir=None):
        self.apps = apps
        self.telemetry = telemetry
        self.mission = mission
        self.assets = {
            url: ((WEB / filename).read_bytes(), content_type)
            for url, (filename, content_type) in ASSETS.items()
        }
        cards = (WEB / 'applications.html').read_text(encoding='utf-8')
        cards = cards.replace('<!-- job-scout-link -->', app_link('job-scout', 'Job Scout', apps['job_scout']))
        cards = cards.replace('<!-- mission-control-link -->', app_link('mission-control', 'Mission Control', apps['mission_control']))
        for url, heading in (('/', 'h3'), ('/apps/', 'h2')):
            page, content_type = self.assets[url]
            card_markup = cards.replace('<app-heading>', f'<{heading}>').replace('</app-heading>', f'</{heading}>')
            self.assets[url] = (page.replace(b'<!-- application-cards -->', card_markup.encode('utf-8')), content_type)
        self.assets['/apps'] = self.assets['/apps/']
        self.assets['/telemetry'] = self.assets['/telemetry/']
        action = b'<p class="app-state">Download unavailable</p>'
        if download_dir is not None:
            try:
                package = (download_dir / JOB_SCOUT_ZIP).read_bytes()
            except FileNotFoundError:
                pass
            except OSError as error:
                logging.warning('JobScout Fill package could not be loaded (%s)', type(error).__name__)
            else:
                self.assets[JOB_SCOUT_DOWNLOAD] = (package, 'application/zip')
                action = f'<a class="primary-link" href="{JOB_SCOUT_DOWNLOAD}" download>Download ZIP</a>'.encode('utf-8')
        page, content_type = self.assets['/downloads/']
        self.assets['/downloads/'] = (page.replace(b'<!-- job-scout-download -->', action), content_type)
        self.assets['/downloads'] = self.assets['/downloads/']
        if mission:
            self.assets.update(mission.assets)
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
        elif path == MISSION_TELEMETRY and self.server.mission:
            body = encode(self.server.mission.snapshot())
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
        if path == JOB_SCOUT_DOWNLOAD and status == 200:
            self.send_header('Content-Disposition', f'attachment; filename="{JOB_SCOUT_ZIP}"')
        no_store = path in ('/', '/apps', '/apps/', '/telemetry', '/telemetry/', '/api/telemetry',
                            '/downloads', '/downloads/', JOB_SCOUT_DOWNLOAD,
                            MISSION_PREFIX, f'{MISSION_PREFIX}/', MISSION_TELEMETRY)
        self.send_header('Cache-Control', 'no-store' if no_store else 'no-cache')
        style_policy = "style-src 'self' 'unsafe-inline'; " if path in (MISSION_PREFIX, f'{MISSION_PREFIX}/') else ''
        self.send_header(
            'Content-Security-Policy',
            f"default-src 'self'; {style_policy}base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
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

    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    state_dir = Path(os.environ.get('HOMELAB_STATE_DIR', '.homelab'))
    mission = None
    if (state_dir / 'mission-control-web').is_dir():
        try:
            mission = MissionControl(state_dir)
        except (OSError, ValueError) as error:
            logging.warning('Mission Control assets could not be loaded (%s)', type(error).__name__)
    try:
        apps = {
            'job_scout': app_url('JOB_SCOUT_URL', ''),
            'mission_control': app_url('MISSION_CONTROL_URL', f'{MISSION_PREFIX}/' if mission else ''),
        }
    except ValueError as error:
        parser.error(str(error))

    disk_path = Path(os.environ.get('HOMELAB_DISK_PATH', '/'))
    power_file = os.environ.get('HOMELAB_POWER_FILE')
    telemetry = Telemetry(state_dir, disk_path, Path(power_file) if power_file else None)
    with DashboardServer(args.port, apps, telemetry, mission, state_dir / 'downloads') as server:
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
