import argparse
import hmac
import json
import logging
import os
import shutil
import signal
import sqlite3
import stat
import threading
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from lab_tools import FileDropError, LabTools, UI_PAGES
from mission_control import PREFIX as MISSION_PREFIX, TELEMETRY_ROUTE as MISSION_TELEMETRY, MissionControl, encode
from mission_http import dispatch as mission_dispatch
from mission_protocol import API as MISSIONS_API, PAGE as MISSIONS_PAGE
from mission_queue import MissionStore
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
    '/lab.js': ('lab.js', 'text/javascript; charset=utf-8'),
    '/site.js': ('site.js', 'text/javascript; charset=utf-8'),
    '/sw.js': ('sw.js', 'text/javascript; charset=utf-8'),
    '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json'),
    '/offline.html': ('offline.html', 'text/html; charset=utf-8'),
    '/favicon-192.png': ('favicon-192.png', 'image/png'),
    '/favicon-512.png': ('favicon-512.png', 'image/png'),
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

    def __init__(self, port, apps, telemetry, mission=None, download_dir=None, lab=None, missions=None, missions_dev=False):
        self.apps = apps
        self.telemetry = telemetry
        self.mission = mission
        self.lab = lab
        self.missions = missions
        self.missions_dev = missions_dev
        self.origin = os.environ.get('HOMELAB_ORIGIN', '').rstrip('/')
        self.admin_login = os.environ.get('HOMELAB_ADMIN_LOGIN', '').casefold()
        self.slots = threading.BoundedSemaphore(20)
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
        if missions:
            for route, filename, mime in (
                    (MISSIONS_PAGE, 'missions.html', 'text/html; charset=utf-8'),
                    ('/mission-v2.js', 'mission-v2.js', 'text/javascript; charset=utf-8'),
                    ('/mission-v2.css', 'mission-v2.css', 'text/css; charset=utf-8')):
                self.assets[route] = ((WEB / filename).read_bytes(), mime)
            link = b'<a class="pill" href="/mission-control/orchestration/">Missions</a>'
            if mission:
                for route in (MISSION_PREFIX, MISSION_PREFIX + '/'):
                    content, mime = self.assets[route]
                    self.assets[route] = (content.replace(b'</header>', link + b'</header>', 1), mime)
            page, mime = self.assets['/apps/']
            self.assets['/apps'] = self.assets['/apps/'] = (page.replace(b'<!-- mission-v2-link -->',
                b'<a href="/mission-control/orchestration/"><strong>Mission Control V2</strong>'
                b'<span>Dispatch and review coding missions</span></a>', 1), mime)
        template = (WEB / 'lab.html').read_text(encoding='utf-8')
        for route, (tool, title) in UI_PAGES.items():
            section = 'telemetry' if tool == 'history' else 'apps'
            page = template.replace('{tool}', tool).replace('{title}', escape(title)).replace('{section}', section)
            page = page.replace(f'{{{section}-current}}', ' aria-current="location"')
            page = page.replace('{apps-current}', '').replace('{telemetry-current}', '').encode('utf-8')
            self.assets[route] = self.assets[route.rstrip('/')] = (page, 'text/html; charset=utf-8')
        for url, (body, mime) in tuple(self.assets.items()):
            if mime.startswith('text/html') and url != '/offline.html':
                self.assets[url] = (body.replace(b'</head>',
                    b'<link rel="manifest" href="/manifest.webmanifest">\n'
                    b'  <link rel="apple-touch-icon" href="/favicon-192.png">\n'
                    b'  <script src="/site.js" defer></script>\n</head>', 1), mime)
        super().__init__(('127.0.0.1', port), DashboardHandler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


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
        if path.startswith(MISSIONS_API):
            return mission_dispatch(self)
        if self.server.lab:
            file_prefix = '/file-drop/file/'
            if path.startswith(file_prefix):
                return self.download_file(path[len(file_prefix):])
            lab = self.server.lab
            try:
                query = parse_qs(self.path.partition('?')[2], max_num_fields=12)
            except ValueError:
                return self.json_response({'error': 'Too many query parameters.'}, 400)
            value = lambda key: query.get(key, [''])[0]
            views = {'/api/lab/operations': self.operations, '/api/lab/files': lab.files.listing,
                     '/api/lab/projects': lab.projects, '/api/lab/dns': lab.dns,
                     '/api/lab/summary': lab.ops.summary,
                     '/api/lab/notifications': lambda: lab.ops.notifications(value('delivery') == 'desktop'),
                     '/api/lab/timeline': lambda: lab.ops.timeline(value('severity'), value('source'), value('subject')),
                     '/api/lab/history': lambda: lab.history(7 if query.get('days') == ['7'] else 1)}
            if path in views:
                try:
                    result = views[path]()
                except (OSError, sqlite3.Error):
                    return self.json_response({'error': 'The data is temporarily unavailable.'}, 503)
                return self.json_response(result)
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

        self.respond(body, content_type, status)

    def headers_for(self, status, content_type, size, attachment=None):
        path = self.path.partition('?')[0]
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(size))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        if path == JOB_SCOUT_DOWNLOAD and status == 200:
            self.send_header('Content-Disposition', f'attachment; filename="{JOB_SCOUT_ZIP}"')
        if attachment:
            self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{quote(attachment, safe='')}")
        no_store = content_type.startswith('text/html') or path in ('/sw.js', '/', '/apps', '/apps/', '/telemetry', '/telemetry/', '/api/telemetry',
                            '/downloads', '/downloads/', JOB_SCOUT_DOWNLOAD,
                            MISSION_PREFIX, f'{MISSION_PREFIX}/', MISSION_TELEMETRY)
        self.send_header('Cache-Control', 'no-store' if no_store or attachment or path.startswith('/api/') else 'no-cache')
        style_policy = "style-src 'self' 'unsafe-inline'; " if path in (MISSION_PREFIX, f'{MISSION_PREFIX}/') else ''
        self.send_header(
            'Content-Security-Policy',
            f"default-src 'self'; {style_policy}base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        self.end_headers()

    def respond(self, body, content_type, status=200):
        self.headers_for(status, content_type, len(body))
        if self.command != 'HEAD':
            self.wfile.write(body)

    def json_response(self, payload, status=200):
        self.respond(encode(payload), 'application/json; charset=utf-8', status)

    def download_file(self, key):
        drop = self.server.lab.files
        entry = drop.entry(key)
        if not entry:
            return self.json_response({'error': 'The file is unavailable.'}, 404)
        try:
            fd = os.open(drop.directory / key / 'payload', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_NONBLOCK', 0))
            stream = os.fdopen(fd, 'rb')
        except OSError:
            return self.json_response({'error': 'The file is unavailable.'}, 404)
        with stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != entry['size']:
                return self.json_response({'error': 'The file is unavailable.'}, 404)
            self.headers_for(200, 'application/octet-stream', entry['size'], entry['name'])
            if self.command != 'HEAD':
                shutil.copyfileobj(stream, self.wfile, 256 * 1024)

    def identity(self):
        identities = self.headers.get_all('Tailscale-User-Login', [])
        if len(identities) != 1:
            return ''
        identity = identities[0].strip()
        return identity if 0 < len(identity) <= 160 and all(32 < ord(c) < 127 for c in identity) else ''

    def same_origin(self, action):
        if self.headers.get_all('X-HomeLab-Action') != [action] or self.headers.get('Sec-Fetch-Site') == 'cross-site':
            return False
        try:
            origins = self.headers.get_all('Origin', [])
            if len(origins) != 1:
                return False
            origin = urlsplit(origins[0])
            public = urlsplit(self.server.origin)
        except ValueError:
            return False
        host = self.headers.get('Host', '')
        if self.server.origin:
            return origins[0] == self.server.origin and host == public.netloc and bool(self.identity())
        return (origin.scheme == 'https' and origin.netloc == host) or (
            origin.scheme == 'http' and origin.netloc == host and origin.hostname in ('127.0.0.1', 'localhost'))

    def operations(self):
        data = self.server.lab.operations()
        data['management'] = bool(self.server.admin_login and self.server.origin and
                                  self.identity().casefold() == self.server.admin_login)
        return data

    def management(self):
        lab = self.server.lab
        actor = self.identity()
        if self.same_origin('operations') and self.server.admin_login and actor.casefold() == self.server.admin_login:
            try:
                secret = lab.state / 'operations-admin.key'
                if secret.stat().st_mode & 0o077:
                    raise OSError('Unexpected admin key permissions')
                expected = secret.read_bytes().strip()
                provided = self.headers.get_all('X-HomeLab-Admin', [])
                if len(expected) >= 32 and len(provided) == 1 and hmac.compare_digest(
                        expected, provided[0].encode('latin-1')):
                    return True
            except (OSError, UnicodeError):
                pass
        lab.ops.audit(actor or 'Unidentified request', 'management', 'Administrative request denied.', 'warning')
        return False

    def post_operations(self):
        if not self.management():
            return self.json_response({'error': 'Valid HomeLab administrator credentials are required.'}, 403)
        if self.headers.get('Transfer-Encoding') or self.headers.get('Content-Length', '0') != '0':
            return self.json_response({'error': 'This action accepts an empty request body.'}, 400)
        lab = self.server.lab
        key = unquote(self.path.rsplit('/', 1)[-1])
        if self.path.startswith('/api/lab/manage/restart/'):
            status, detail = lab.ops.restart(key, self.identity())
            return self.json_response({'message' if status == 202 else 'error': detail}, status)
        if len(key) <= 160 and lab.ops.acknowledge(key, self.identity()):
            return self.json_response({'message': 'Alert acknowledged.'})
        return self.json_response({'error': 'There is no active unacknowledged alert with that ID.'}, 404)

    def do_POST(self):
        if self.path.startswith(MISSIONS_API):
            return mission_dispatch(self)
        if self.server.lab and self.path.startswith(('/api/lab/manage/restart/', '/api/lab/manage/ack/')):
            try:
                return self.post_operations()
            except (OSError, sqlite3.Error):
                return self.json_response({'error': 'Operations are temporarily unavailable.'}, 503)
        if not self.server.lab or self.path != '/api/lab/files':
            return self.json_response({'error': 'Not found.'}, 404)
        if not self.same_origin('file-drop'):
            return self.json_response({'error': 'Upload requires the same HomeLab origin.'}, 403)
        try:
            lengths = self.headers.get_all('Content-Length', [])
            names = self.headers.get_all('X-HomeLab-Filename', [])
            if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or len(names) != 1:
                raise ValueError('Expected a single length and file name')
            if not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 10 or len(names[0]) > 720:
                raise ValueError('Invalid file length or name')
            size = int(lengths[0])
            name = unquote(names[0], errors='strict')
        except (ValueError, UnicodeError):
            return self.json_response({'error': 'A file name and size are required.'}, 400)
        try:
            entry = self.server.lab.files.add(self.rfile, size, name)
        except FileDropError as exc:
            return self.json_response({'error': str(exc)}, exc.status)
        except OSError:
            return self.json_response({'error': 'Could not store the file.'}, 503)
        self.json_response(entry, 201)

    def do_DELETE(self):
        prefix = '/api/lab/files/'
        if not self.server.lab or not self.path.startswith(prefix):
            return self.json_response({'error': 'Not found.'}, 404)
        if not self.same_origin('file-drop'):
            return self.json_response({'error': 'Removal requires the same HomeLab origin.'}, 403)
        try:
            self.server.lab.files.remove(self.path[len(prefix):])
        except FileDropError as exc:
            return self.json_response({'error': str(exc)}, exc.status)
        except OSError:
            return self.json_response({'error': 'Could not remove the file.'}, 503)
        try:
            self.server.lab.ops.audit(self.identity() or 'Local request', self.path[len(prefix):], 'File Drop item removed.')
        except (OSError, sqlite3.Error):
            logging.warning('Could not record File Drop removal')
        self.json_response({'removed': True})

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
    lab = LabTools(state_dir, apps['job_scout'])
    missions_dev = os.environ.get('HOMELAB_MISSIONS_DEV') == '1'
    missions = None
    if os.environ.get('HOMELAB_MISSIONS_ENABLED') == '1':
        origin = urlsplit(os.environ.get('HOMELAB_ORIGIN', '').rstrip('/'))
        if (origin.username is not None or not origin.hostname or origin.path or origin.query or origin.fragment or
                (missions_dev and (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.port != args.port))
                or (not missions_dev and (origin.scheme != 'https' or not os.environ.get('HOMELAB_ADMIN_LOGIN')))):
            parser.error('Mission Control requires its exact HTTPS origin and Tailscale admin login, or a loopback development origin')
        try:
            limit = int(os.environ.get('HOMELAB_MISSIONS_DAILY_LIMIT', '12'))
            if not 1 <= limit <= 100:
                raise ValueError()
        except ValueError:
            parser.error('HOMELAB_MISSIONS_DAILY_LIMIT must be between 1 and 100')
        try:
            retention = int(os.environ.get('HOMELAB_MISSIONS_EVENT_RETENTION_DAYS', '30'))
            if not 1 <= retention <= 90:
                raise ValueError()
        except ValueError:
            parser.error('HOMELAB_MISSIONS_EVENT_RETENTION_DAYS must be between 1 and 90')
        missions = MissionStore(state_dir, allow_mock=missions_dev, daily_limit=limit, retention_days=retention)
        lab.ops.notification_source = missions.notifications
    telemetry = Telemetry(state_dir, disk_path, Path(power_file) if power_file else None, observer=lab.record)
    with DashboardServer(args.port, apps, telemetry, mission, state_dir / 'downloads', lab, missions, missions_dev) as server:
        signal.signal(signal.SIGTERM, stop_server)
        telemetry.start()
        lab.start(server.server_port)
        logging.info('HomeLab listening at http://127.0.0.1:%d/', args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            lab.close()
            telemetry.close()


if __name__ == '__main__':
    main()
