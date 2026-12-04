"""HTTP authorization and routing for the separately enabled Mission Control API."""

import hmac
import json
import os
import sqlite3
from urllib.parse import parse_qs, urlsplit

from mission_protocol import API, MAX_BODY, MissionError


def secret_matches(path, supplied, dev=False):
    if len(supplied) != 1 or not 32 <= len(supplied[0]) <= 256:
        return False
    try:
        if path.is_symlink() or (os.name != 'nt' and path.stat().st_mode & 0o077):
            return False
        if os.name == 'nt' and not dev:
            return False
        with path.open('rb') as stream:
            expected = stream.read(260).strip()
        return 32 <= len(expected) <= 256 and hmac.compare_digest(expected, supplied[0].encode('latin-1'))
    except (OSError, UnicodeError):
        return False


def admin(handler, write):
    origin = handler.server.origin
    host = urlsplit(origin).netloc
    if handler.headers.get_all('Host') != [host]:
        raise MissionError(403, 'Mission Control requires its configured origin.')
    if handler.headers.get('Sec-Fetch-Site') == 'cross-site' or (
            write and handler.headers.get_all('Origin') != [origin]):
        raise MissionError(403, 'Mission Control requires a same-origin request.')
    actor = handler.identity()
    if not handler.server.missions_dev and (
            not handler.server.admin_login or actor.casefold() != handler.server.admin_login):
        raise MissionError(403, 'Mission Control requires the configured Tailscale owner.')
    handler.server.missions.limit(('admin', actor), 150)
    if not secret_matches(handler.server.lab.state / 'operations-admin.key',
                          handler.headers.get_all('X-HomeLab-Admin', []), handler.server.missions_dev):
        raise MissionError(403, 'A valid HomeLab administrator key is required.')
    return actor or 'loopback development'


def body(handler):
    lengths = handler.headers.get_all('Content-Length', [])
    if handler.headers.get('Transfer-Encoding') or len(lengths) != 1 or (
            not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 7):
        raise MissionError(400, 'A single JSON request length is required.')
    length = int(lengths[0])
    if not 1 <= length <= MAX_BODY:
        raise MissionError(413, 'Mission Control request exceeds its size limit.')
    if handler.headers.get_content_type() != 'application/json':
        raise MissionError(415, 'Use application/json.')
    try:
        raw = handler.rfile.read(length)
        value = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError, OSError, RecursionError):
        raise MissionError(400, 'Invalid JSON request.') from None
    if len(raw) != length or not isinstance(value, dict):
        raise MissionError(400, 'Expected a complete JSON object.')
    return value


def worker_route(handler, route):
    store = handler.server.missions
    if handler.command != 'POST' or handler.headers.get('Origin') or (
            handler.headers.get_all('Host') != [urlsplit(handler.server.origin).netloc]):
        raise MissionError(403, 'Worker requests require the configured controller origin.')
    headers = handler.headers.get_all('Authorization', [])
    if len(headers) != 1 or not headers[0].startswith('Bearer ') or len(headers[0]) > 140:
        raise MissionError(401, 'Worker credentials are required.')
    credential = headers[0][7:]
    with store.db() as conn:
        row = store.identify(conn, credential)
    store.limit(('worker', row['id']), 90)
    action = route.partition('/')[2]
    if action == 'heartbeat':
        return store.heartbeat(credential, body(handler))
    if action == 'claim':
        return store.claim(credential, body(handler))
    if action == 'cleanup':
        return store.cleanup_allowed(credential, body(handler))
    if action in ('progress', 'events', 'renew', 'finish'):
        return store.worker_update(credential, action, body(handler))
    raise MissionError(404, 'Worker route not found.')


def dispatch(handler):
    store = handler.server.missions
    if not store:
        return handler.json_response({'error': 'Mission Control orchestration is disabled.'}, 404)
    path, _, query = handler.path.partition('?')
    route = path[len(API):]
    try:
        store.limit('http', 350)
        if route.startswith('worker/'):
            payload = worker_route(handler, route)
        elif handler.command in ('GET', 'HEAD'):
            admin(handler, write=False)
            args = parse_qs(query, max_num_fields=3)
            if route == 'overview':
                before = args.get('before', [None])[0]
                cursor = float(before) if before is not None else None
                if cursor is not None and not 0 < cursor < 1e15:
                    raise MissionError(400, 'Invalid history cursor.')
                payload = store.overview(cursor)
            elif route.startswith('mission/'):
                after = int(args.get('after', ['0'])[0])
                if not 0 <= after < 2 ** 63:
                    raise MissionError(400, 'Invalid event cursor.')
                payload = store.detail(route.partition('/')[2], after, args.get('result', ['1'])[0] == '1')
            elif route == 'usage':
                payload = store.usage_report(args.get('by', ['worker'])[0])
            else:
                raise MissionError(404, 'Mission Control route not found.')
        else:
            actor = admin(handler, write=True)
            posted = body(handler)
            if route == 'missions':
                payload = store.submit(posted, actor)
            elif route.startswith('mission/'):
                payload = store.action(route.partition('/')[2], posted, actor)
            elif route == 'workers':
                payload = store.admin_worker(posted, actor)
            elif route == 'projects':
                payload = store.project(posted, actor)
            elif route == 'queue':
                payload = store.queue(posted, actor)
            else:
                raise MissionError(404, 'Mission Control route not found.')
        handler.json_response(payload)
    except MissionError as error:
        handler.json_response({'error': str(error)}, error.status)
    except (TypeError, ValueError, OverflowError):
        handler.json_response({'error': 'Invalid Mission Control request.'}, 400)
    except (OSError, sqlite3.Error):
        handler.json_response({'error': 'Mission Control is temporarily unavailable.'}, 503)
