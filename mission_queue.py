"""Durable, fenced Mission Control queue. This module never runs tasks."""

import contextlib
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
import uuid
from urllib.parse import urlsplit

from mission_protocol import (COMMIT, EFFORTS, HASH, ID, LEASE_SECONDS, MAX_DIFF, MODEL, MODES,
                              ONLINE_SECONDS, TICKET, MissionError, compact, integer, match,
                              safe_text, text, usage_fields)


SCHEMA = """
CREATE TABLE IF NOT EXISTS workers (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, paused INTEGER NOT NULL DEFAULT 0,
  registered REAL NOT NULL, last_seen REAL);
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, url TEXT NOT NULL,
  branch TEXT NOT NULL, base TEXT NOT NULL, allowed TEXT NOT NULL, model TEXT NOT NULL,
  instructions TEXT NOT NULL, restrictions TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS missions (
  id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, project TEXT NOT NULL REFERENCES projects(id),
  title TEXT NOT NULL, prompt TEXT NOT NULL, state TEXT NOT NULL, base TEXT NOT NULL,
  options TEXT NOT NULL, priority INTEGER NOT NULL, preferred TEXT, scheduled REAL NOT NULL,
  created REAL NOT NULL, updated REAL NOT NULL, parent TEXT REFERENCES missions(id),
  current_attempt TEXT, archived INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS dispatch_queue ON missions(state, priority DESC, scheduled, created);
CREATE INDEX IF NOT EXISTS mission_history ON missions(updated DESC, id);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, mission TEXT NOT NULL REFERENCES missions(id), worker TEXT NOT NULL REFERENCES workers(id),
  nonce TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, started REAL,
  lease REAL NOT NULL, finished REAL, exit_code INTEGER, result TEXT, digest TEXT, decision TEXT,
  UNIQUE(worker, nonce));
CREATE INDEX IF NOT EXISTS attempts_mission ON attempts(mission, created DESC);
CREATE INDEX IF NOT EXISTS attempts_created ON attempts(created);
CREATE INDEX IF NOT EXISTS attempts_finished ON attempts(finished);
CREATE INDEX IF NOT EXISTS live_leases ON attempts(state, lease, worker);
CREATE TABLE IF NOT EXISTS mission_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, mission TEXT NOT NULL REFERENCES missions(id),
  attempt TEXT, dedup TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL,
  UNIQUE(mission, dedup));
CREATE INDEX IF NOT EXISTS mission_event_cursor ON mission_events(mission, seq);
CREATE INDEX IF NOT EXISTS mission_event_retention ON mission_events(at);
CREATE TABLE IF NOT EXISTS mission_settings (
  id INTEGER PRIMARY KEY CHECK (id=1), paused INTEGER NOT NULL, rate_until REAL NOT NULL);
INSERT OR IGNORE INTO mission_settings VALUES (1,0,0);
CREATE TABLE IF NOT EXISTS mission_audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor TEXT NOT NULL,
  action TEXT NOT NULL, subject TEXT NOT NULL);
"""
ACTIVE = ('assigned', 'preparing', 'running', 'testing', 'cancel_requested')
RETRYABLE = ('failed', 'blocked', 'interrupted', 'cancelled')
FINAL = ('completed', 'failed', 'blocked', 'cancelled', 'interrupted', 'rejected')
WORKER_EVENTS = ('workspace', 'agent', 'tool', 'file', 'test', 'warning', 'error')
PROGRESS = {'assigned': ('preparing',), 'preparing': ('running',), 'running': ('testing',), 'testing': ()}
MAX_EVENTS = 300
STORED_EVENTS = 30000


def uid():
    return uuid.uuid4().hex


def flag(body, key, default=False):
    value = body.get(key, default)
    if type(value) is not bool:
        raise MissionError(400, f'Invalid {key}.')
    return value


def choice(value, choices, name):
    if value not in choices:
        raise MissionError(400, f'Invalid {name}.')
    return value


def options(body, project):
    model = body.get('model') or project['model']
    if model:
        match(model, MODEL, 'model')
    branch = body.get('branch_label') or ''
    if branch:
        match(branch, ID, 'branch label')
    return {'mode': choice(body.get('mode', 'development'), MODES, 'mode'), 'model': model,
            'effort': choice(body.get('effort', ''), EFFORTS, 'reasoning effort'),
            'runtime': integer(body.get('runtime', 600), 10, 3600, 'maximum runtime'),
            'tests': flag(body, 'tests'), 'review': flag(body, 'review', True),
            'notify': flag(body, 'notify', True), 'branch_label': branch}


def worker_metadata(body):
    out = {key: safe_text(body.get(key), 120) for key in ('hostname', 'os', 'cpu_name', 'cli_version', 'error')}
    out['auth'] = choice(body.get('auth', 'unavailable'), ('chatgpt', 'unavailable', 'mock'), 'authentication mode')
    out['ready'] = flag(body, 'ready')
    out['demo'] = out['auth'] == 'mock'
    out['projects'] = ([value for value in body['projects'][:80] if isinstance(value, str) and ID.fullmatch(value)]
                       if isinstance(body.get('projects'), list) else [])
    for key in ('ram_total', 'ram_available', 'storage_free', 'cpu_percent', 'ram_percent'):
        value = body.get(key)
        out[key] = value if type(value) in (int, float) and 0 <= value < 2 ** 53 else None
    return out


class MissionStore:
    def __init__(self, state, allow_mock=False, daily_limit=12, clock=time.time, retention_days=30):
        self.path = state / 'mission-control-v2.sqlite3'
        self.allow_mock, self.daily_limit, self.clock = allow_mock, daily_limit, clock
        self.event_retention = retention_days * 86400
        self.beats = {}
        self.memory_lock = threading.Lock()
        self.limits = {}
        self.last_maintenance = 0
        with self.db() as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise ValueError('Unsupported Mission Control database version')
            conn.execute('PRAGMA journal_mode=WAL')
            if version == 0:
                conn.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nPRAGMA user_version=1; COMMIT;')

    @contextlib.contextmanager
    def db(self, write=False):
        conn = sqlite3.connect(self.path, timeout=4)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA synchronous=NORMAL')
        try:
            with conn:
                if write:
                    conn.execute('BEGIN IMMEDIATE')
                yield conn
        finally:
            conn.close()

    def limit(self, key, maximum):
        slot = int(time.monotonic() // 30)
        with self.memory_lock:
            if len(self.limits) > 256:
                self.limits = {item: value for item, value in self.limits.items() if value[0] == slot}
            previous, count = self.limits.get(key, (slot, 0))
            count = count if previous == slot else 0
            if count >= maximum or (key not in self.limits and len(self.limits) >= 512):
                raise MissionError(429, 'Too many Mission Control requests. Try again shortly.')
            self.limits[key] = (slot, count + 1)

    def audit(self, conn, actor, action, subject):
        conn.execute('INSERT INTO mission_audit(at,actor,action,subject) VALUES (?,?,?,?)',
                     (self.clock(), safe_text(actor, 160), action, subject))

    def log(self, conn, mission, kind, message, attempt=None, dedup=None):
        conn.execute('''INSERT OR IGNORE INTO mission_events(mission,attempt,dedup,at,kind,message)
                        VALUES (?,?,?,?,?,?)''',
                     (mission, attempt, dedup or uid(), self.clock(), kind, safe_text(message, 1500)))

    def advance(self, conn, mission, attempt, status, message):
        now = self.clock()
        conn.execute('UPDATE missions SET state=?,updated=? WHERE id=?', (status, now, mission))
        if attempt:
            conn.execute('UPDATE attempts SET state=? WHERE id=?', (status, attempt))
            if status not in ACTIVE:
                conn.execute('UPDATE attempts SET finished=COALESCE(finished,?) WHERE id=?', (now, attempt))
        self.log(conn, mission, 'state', message, attempt)

    def expires(self, conn, now):
        expired = conn.execute('''SELECT a.id,a.mission FROM attempts a JOIN missions m ON m.current_attempt=a.id
            WHERE a.finished IS NULL AND a.lease <= ?''', (now,)).fetchall()
        for row in expired:
            self.advance(conn, row['mission'], row['id'], 'interrupted',
                         'Worker lease expired. Confirm the old process stopped before retrying.')

    def maintain(self):
        now = self.clock()
        with self.db() as conn:
            expired = conn.execute('SELECT 1 FROM attempts WHERE finished IS NULL AND lease <= ? LIMIT 1', (now,)).fetchone()
        prune = now - self.last_maintenance > 3600
        if expired or prune:
            with self.db(True) as conn:
                self.expires(conn, now)
                if prune:
                    conn.execute('DELETE FROM mission_events WHERE at < ?', (now - self.event_retention,))
                    conn.execute('DELETE FROM mission_events WHERE seq IN (SELECT seq FROM mission_events ORDER BY seq DESC LIMIT -1 OFFSET ?)',
                                 (STORED_EVENTS,))
                    conn.execute('DELETE FROM mission_audit WHERE seq IN (SELECT seq FROM mission_audit ORDER BY seq DESC LIMIT -1 OFFSET 3000)')
                    self.last_maintenance = now

    def admin_worker(self, body, actor):
        worker = match(body.get('id'), ID, 'worker ID')
        action = choice(body.get('action'), ('enroll', 'rotate', 'revoke', 'pause', 'resume',
                                              'disable', 'enable'), 'worker action')
        token = secrets.token_urlsafe(32) if action in ('enroll', 'rotate') else None
        with self.db(True) as conn:
            existing = conn.execute('SELECT * FROM workers WHERE id=?', (worker,)).fetchone()
            if action == 'enroll':
                if existing:
                    raise MissionError(409, 'This worker identity is already registered.')
                name = text(body.get('name'), 96, 'worker name')
                conn.execute('INSERT INTO workers(id,name,token_hash,registered) VALUES (?,?,?,?)',
                             (worker, name, hashlib.sha256(token.encode()).hexdigest(), self.clock()))
            elif not existing:
                raise MissionError(404, 'Unknown worker.')
            elif token:
                conn.execute('UPDATE workers SET token_hash=?,enabled=1,last_seen=NULL WHERE id=?',
                             (hashlib.sha256(token.encode()).hexdigest(), worker))
            elif action == 'revoke':
                conn.execute("UPDATE workers SET token_hash='',enabled=0 WHERE id=?", (worker,))
            else:
                column = 'paused' if action in ('pause', 'resume') else 'enabled'
                conn.execute(f'UPDATE workers SET {column}=? WHERE id=?', (int(action in ('pause', 'enable')), worker))
            self.audit(conn, actor, 'worker:' + action, worker)
        if action in ('enroll', 'rotate', 'revoke'):
            with self.memory_lock:
                self.beats.pop(worker, None)
        return {'id': worker, **({'credential': f'{worker}.{token}'} if token else {})}

    def project(self, body, actor):
        key = match(body.get('id'), ID, 'project ID')
        url = text(body.get('url'), 350, 'repository URL')
        try:
            parts = urlsplit(url)
            if (parts.scheme != 'https' or not parts.hostname or parts.username is not None or
                    not parts.path.strip('/') or parts.query or parts.fragment or
                    '\\' in url or any(c.isspace() for c in url)):
                raise ValueError()
        except ValueError:
            raise MissionError(400, 'Use an HTTPS repository URL without credentials.') from None
        base = match(body.get('base'), COMMIT, 'base commit')
        allowed = body.get('allowed')
        if not isinstance(allowed, list) or not 1 <= len(allowed) <= 24:
            raise MissionError(400, 'Choose at least one registered worker.')
        allowed = sorted({match(worker, ID, 'worker ID') for worker in allowed})
        branch = text(body.get('branch', 'main'), 120, 'default branch')
        if branch.startswith('-') or '..' in branch or any(char.isspace() for char in branch):
            raise MissionError(400, 'Invalid default branch.')
        model = body.get('model') or ''
        if model:
            match(model, MODEL, 'default model')
        record = (key, text(body.get('name'), 96, 'project name'), text(body.get('description', ''), 1024, 'description', False),
                  url, branch, base, compact(allowed), model,
                  text(body.get('instructions', ''), 2000, 'build and test instructions', False),
                  text(body.get('restrictions', ''), 2000, 'repository restrictions', False))
        with self.db(True) as conn:
            workers = {row[0] for row in conn.execute('SELECT id FROM workers')}
            if not set(allowed) <= workers:
                raise MissionError(400, 'A selected worker is unregistered.')
            conn.execute('''INSERT INTO projects VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,description=excluded.description,url=excluded.url,
                branch=excluded.branch,base=excluded.base,allowed=excluded.allowed,model=excluded.model,
                instructions=excluded.instructions,restrictions=excluded.restrictions''', record)
            self.audit(conn, actor, 'project:save', key)
        return {'id': key}

    def submit(self, body, actor):
        request = match(body.get('request_id'), TICKET, 'submission ID')
        project = match(body.get('project'), ID, 'project')
        title = text(body.get('title'), 160, 'mission title')
        prompt = text(body.get('prompt'), 16000, 'mission prompt')
        now = self.clock()
        scheduled = body.get('scheduled') or int(now)
        integer(scheduled, int(now) - 86400, int(now) + 366 * 86400, 'scheduled time')
        priority = integer(body.get('priority', 1), 0, 3, 'priority')
        preferred = body.get('preferred') or None
        if preferred:
            match(preferred, ID, 'preferred worker')
        draft = flag(body, 'draft')
        if not draft and not flag(body, 'confirm'):
            raise MissionError(400, 'Confirm dispatch or save a draft.')
        with self.db(True) as conn:
            if existing := conn.execute('SELECT id FROM missions WHERE request_id=?', (request,)).fetchone():
                return {'id': existing['id']}
            config = conn.execute('SELECT * FROM projects WHERE id=?', (project,)).fetchone()
            if not config or (preferred and preferred not in json.loads(config['allowed'])):
                raise MissionError(400, 'The project or worker assignment is not approved.')
            active_count = conn.execute("SELECT count(*) FROM missions WHERE archived=0 AND state IN ('draft','queued','awaiting_review')").fetchone()[0]
            if active_count >= 120:
                raise MissionError(409, 'The review and dispatch queue is full.')
            key = uid()
            pinned = {**options(body, config), **{field: config[field] for field in ('url', 'instructions', 'restrictions')}}
            conn.execute('''INSERT INTO missions
                (id,request_id,project,title,prompt,state,base,options,priority,preferred,scheduled,created,updated)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (key, request, project, title, prompt, 'draft' if draft else 'queued', config['base'],
                          compact(pinned), priority, preferred, scheduled, now, now))
            self.log(conn, key, 'state', 'Draft saved.' if draft else 'Mission submitted.')
            self.audit(conn, actor, 'mission:submit', key)
        return {'id': key}

    def action(self, key, body, actor):
        match(key, TICKET, 'mission ID')
        action = choice(body.get('action'), ('dispatch', 'cancel', 'retry', 'duplicate', 'archive', 'approve',
                                              'reject', 'revision'), 'mission action')
        now = self.clock()
        with self.db(True) as conn:
            self.expires(conn, now)
            row = conn.execute('SELECT * FROM missions WHERE id=?', (key,)).fetchone()
            if not row:
                raise MissionError(404, 'Mission not found.')
            state, attempt = row['state'], row['current_attempt']
            if row['archived'] and action != 'duplicate':
                raise MissionError(409, 'Archived missions are read-only.')
            response = {'id': key}
            if action == 'dispatch' and state == 'draft' and flag(body, 'confirm'):
                self.advance(conn, key, None, 'queued', 'Dispatch confirmed.')
            elif action == 'cancel' and state in ('draft', 'queued', *ACTIVE):
                if state != 'cancel_requested':
                    self.advance(conn, key, attempt if state in ACTIVE else None,
                                 'cancel_requested' if state in ACTIVE else 'cancelled',
                                 'Cancellation requested.' if state in ACTIVE else 'Mission cancelled.')
            elif action == 'retry' and state in RETRYABLE and flag(body, 'confirm'):
                tried = conn.execute('SELECT count(*) FROM attempts WHERE mission=?', (key,)).fetchone()[0]
                if tried >= 3:
                    raise MissionError(409, 'This mission reached its three-attempt limit.')
                conn.execute('UPDATE missions SET current_attempt=NULL,scheduled=? WHERE id=?', (now, key))
                self.advance(conn, key, None, 'queued', 'A new execution attempt was explicitly authorized.')
            elif action in ('duplicate', 'revision') and (action == 'duplicate' or state == 'awaiting_review'):
                if action == 'revision':
                    target = conn.execute('SELECT digest FROM attempts WHERE id=?', (attempt,)).fetchone()
                    if body.get('attempt') != attempt or not target or body.get('digest') != target['digest']:
                        raise MissionError(409, 'Reload and review the current result before requesting revisions.')
                notes = text(body.get('notes', ''), 3000, 'revision notes', action == 'revision')
                prompt = row['prompt'] if not notes else text(row['prompt'] + '\n\nRevision request:\n' + notes,
                                                               16000, 'revised mission prompt')
                new = uid()
                conn.execute('''INSERT INTO missions
                    (id,request_id,project,title,prompt,state,base,options,priority,preferred,scheduled,created,updated,parent)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                             (new, uid(), row['project'], row['title'], prompt, 'draft', row['base'], row['options'],
                              row['priority'], row['preferred'], now, now, now, key))
                self.log(conn, new, 'state', 'Draft derived from an existing mission.')
                if action == 'revision':
                    self.advance(conn, key, attempt, 'rejected', 'Revision requested. A separate draft is available.')
                response = {'id': new}
            elif action in ('approve', 'reject') and state == 'awaiting_review':
                reviewed = match(body.get('digest'), HASH, 'review digest')
                target = conn.execute('SELECT digest FROM attempts WHERE id=?', (attempt,)).fetchone()
                if body.get('attempt') != attempt or not target or target['digest'] != reviewed:
                    raise MissionError(409, 'Reload and review the current result before making a decision.')
                conn.execute('UPDATE attempts SET decision=? WHERE id=?', (action, attempt))
                self.advance(conn, key, attempt, 'completed' if action == 'approve' else 'rejected',
                             'Result approved for local review history.' if action == 'approve' else 'Result rejected.')
            elif action == 'archive' and state in FINAL:
                conn.execute('UPDATE missions SET archived=1,updated=? WHERE id=?', (now, key))
                self.log(conn, key, 'state', 'Mission archived.')
            else:
                raise MissionError(409, 'This action is unavailable in the current mission state.')
            self.audit(conn, actor, 'mission:' + action, key)
        return response

    def queue(self, body, actor):
        paused = flag(body, 'paused')
        with self.db(True) as conn:
            conn.execute('UPDATE mission_settings SET paused=? WHERE id=1', (paused,))
            self.audit(conn, actor, 'queue:pause' if paused else 'queue:resume', 'queue')
        return {'paused': paused}

    def identify(self, conn, credential):
        worker, separator, token = credential.partition('.')
        if not separator or not ID.fullmatch(worker) or not 40 <= len(token) <= 80:
            raise MissionError(401, 'Invalid worker credential.')
        row = conn.execute('SELECT * FROM workers WHERE id=?', (worker,)).fetchone()
        if not row or not row['token_hash'] or not hmac.compare_digest(
                row['token_hash'], hashlib.sha256(token.encode()).hexdigest()):
            raise MissionError(401, 'Invalid worker credential.')
        return row

    def heartbeat(self, credential, body):
        data, now = worker_metadata(body), self.clock()
        if data['demo'] and not self.allow_mock:
            raise MissionError(403, 'Deterministic workers are available only in development.')
        with self.db() as conn:
            row = self.identify(conn, credential)
        worker = row['id']
        with self.memory_lock:
            self.beats[worker] = (now, data)
        if not row['last_seen'] or now - row['last_seen'] >= 300:
            with self.db(True) as conn:
                self.identify(conn, credential)
                conn.execute('UPDATE workers SET last_seen=? WHERE id=?', (now, worker))
        return {'registered': True, 'accepting': bool(row['enabled'] and not row['paused'])}

    def assignment(self, task, attempt, now):
        pinned = json.loads(task['options'])
        return {'id': task['id'], 'attempt': attempt, 'project': task['project'], 'base': task['base'],
                'url': pinned.pop('url'), 'title': task['title'], 'prompt': task['prompt'],
                'instructions': pinned.pop('instructions'), 'restrictions': pinned.pop('restrictions'),
                'options': pinned, 'lease_seconds': LEASE_SECONDS,
                'assigned_at': now}

    def claim(self, credential, body):
        nonce = match(body.get('nonce'), TICKET, 'claim request ID')
        now = self.clock()
        with self.db() as conn:
            worker = self.identify(conn, credential)
        worker_id = worker['id']
        with self.memory_lock:
            seen, metadata = self.beats.get(worker_id, (0, {}))
        if now - seen >= ONLINE_SECONDS or not metadata.get('ready') or not metadata.get('projects'):
            return {'mission': None}
        with self.db(True) as conn:
            worker = self.identify(conn, credential)
            self.expires(conn, now)
            outstanding = conn.execute('SELECT * FROM attempts WHERE worker=? AND finished IS NULL', (worker_id,)).fetchone()
            if outstanding:
                if nonce == outstanding['nonce'] and outstanding['state'] == 'assigned':
                    task = conn.execute('SELECT * FROM missions WHERE id=?', (outstanding['mission'],)).fetchone()
                    result = self.assignment(task, outstanding['id'], outstanding['created'])
                    result['lease_seconds'] = max(0, int(outstanding['lease'] - now))
                    return {'mission': result}
                return {'mission': None}
            if conn.execute('SELECT 1 FROM attempts WHERE worker=? AND nonce=?', (worker_id, nonce)).fetchone():
                return {'mission': None}
            settings = conn.execute('SELECT * FROM mission_settings WHERE id=1').fetchone()
            if not worker['enabled'] or worker['paused'] or settings['paused'] or settings['rate_until'] > now:
                return {'mission': None}
            if conn.execute('SELECT count(*) FROM attempts WHERE created>?', (now - 86400,)).fetchone()[0] >= self.daily_limit:
                return {'mission': None}
            candidates = conn.execute('''SELECT m.*,p.allowed FROM missions m JOIN projects p ON p.id=m.project
                WHERE m.archived=0 AND m.state='queued' AND m.scheduled<=? AND (m.preferred IS NULL OR m.preferred=?)
                ORDER BY m.priority DESC,m.scheduled,m.created LIMIT 120''', (now, worker_id))
            task = next((row for row in candidates if row['project'] in metadata['projects'] and
                         worker_id in json.loads(row['allowed'])), None)
            if not task:
                return {'mission': None}
            attempt = uid()
            conn.execute('INSERT INTO attempts(id,mission,worker,nonce,state,created,lease) VALUES (?,?,?,?,?,?,?)',
                         (attempt, task['id'], worker_id, nonce, 'assigned', now, now + LEASE_SECONDS))
            conn.execute('UPDATE missions SET current_attempt=? WHERE id=?', (attempt, task['id']))
            self.advance(conn, task['id'], attempt, 'assigned', f'Mission assigned to {worker["name"]}.')
            return {'mission': self.assignment(task, attempt, now)}

    def worker_update(self, credential, action, body):
        mission = match(body.get('id'), TICKET, 'mission ID')
        attempt = match(body.get('attempt'), TICKET, 'attempt ID')
        now = self.clock()
        with self.db(True) as conn:
            worker = self.identify(conn, credential)
            row = conn.execute('''SELECT a.*,m.current_attempt,m.options FROM attempts a JOIN missions m ON m.id=a.mission
                                  WHERE a.id=? AND a.mission=? AND a.worker=?''', (attempt, mission, worker['id'])).fetchone()
            if not row or row['current_attempt'] != attempt:
                raise MissionError(409, 'This worker does not hold the current attempt.')
            if action == 'finish' and row['digest'] and row['state'] != 'interrupted':
                # A finish whose HTTP response was lost can be replayed safely.
                if body.get('receipt') == json.loads(row['result']).get('receipt'):
                    return {'state': row['state'], 'digest': row['digest']}
            if row['state'] not in ACTIVE or row['lease'] <= now:
                raise MissionError(409, 'The assignment is no longer live.')
            if action == 'renew':
                conn.execute('UPDATE attempts SET lease=? WHERE id=?', (now + LEASE_SECONDS, attempt))
                with self.memory_lock:
                    if worker['id'] in self.beats:
                        self.beats[worker['id']] = (now, self.beats[worker['id']][1])
                return {'lease_seconds': LEASE_SECONDS, 'cancel': row['state'] == 'cancel_requested'}
            if action == 'progress':
                progress = body.get('state')
                if progress == row['state']:
                    return {'state': progress}
                if progress not in PROGRESS.get(row['state'], ()):
                    raise MissionError(409, 'Cannot enter that execution state.')
                if progress == 'running':
                    conn.execute('UPDATE attempts SET started=? WHERE id=?', (now, attempt))
                self.advance(conn, mission, attempt, progress, {
                    'preparing': 'Preparing the isolated workspace.', 'running': 'Agent started.',
                    'testing': 'Collecting test evidence.'}[progress])
                return {'state': progress}
            if action == 'events':
                batch = body.get('events')
                if not isinstance(batch, list) or len(batch) > 24:
                    raise MissionError(400, 'Invalid execution event batch.')
                for item in batch:
                    if not isinstance(item, dict):
                        raise MissionError(400, 'Invalid execution event.')
                    identifier = match(item.get('id'), TICKET, 'event ID')
                    kind = choice(item.get('kind'), WORKER_EVENTS, 'event kind')
                    self.log(conn, mission, kind, item.get('message'), attempt, attempt + ':' + identifier)
                conn.execute('''DELETE FROM mission_events WHERE seq IN
                    (SELECT seq FROM mission_events WHERE mission=? AND attempt=? AND kind!='state'
                    ORDER BY seq DESC LIMIT -1 OFFSET ?)''', (mission, attempt, MAX_EVENTS))
                return {'accepted': True}
            return self.finish(conn, row, body, now)

    def cleanup_allowed(self, credential, body):
        mission = match(body.get('id'), TICKET, 'mission ID')
        attempt = match(body.get('attempt'), TICKET, 'attempt ID')
        with self.db() as conn:
            worker = self.identify(conn, credential)
            row = conn.execute('''SELECT a.finished,a.decision,m.archived,m.state FROM attempts a
                JOIN missions m ON m.id=a.mission WHERE a.id=? AND a.mission=? AND a.worker=?''',
                               (attempt, mission, worker['id'])).fetchone()
        return {'allowed': bool(row and row['finished'] and
                                (row['decision'] == 'approve' or (row['archived'] and row['state'] in FINAL)))}

    def finish(self, conn, row, body, now):
        receipt = match(body.get('receipt'), TICKET, 'completion receipt')
        outcome = choice(body.get('outcome'), ('completed', 'failed', 'blocked', 'cancelled'), 'outcome')
        code = body.get('exit_code')
        if code is not None:
            code = integer(code, -(2 ** 31), 2 ** 32 - 1, 'exit code')
        if row['state'] == 'cancel_requested':
            outcome = 'cancelled'
        config = json.loads(row['options'])
        if outcome == 'completed':
            if row['state'] not in ('running', 'testing') or code != 0 or not body.get('summary'):
                raise MissionError(400, 'A successful execution requires a running attempt, exit code zero, and a final result.')
            if config['mode'] == 'development' or config['review']:
                outcome = 'awaiting_review'
        session = body.get('session') or ''
        if session:
            match(session, MODEL, 'CLI session ID')
        raw_hash = body.get('raw_sha256') or ''
        if raw_hash:
            match(raw_hash, HASH, 'original diff digest')
        if outcome == 'awaiting_review' and config['mode'] == 'development' and not raw_hash:
            raise MissionError(400, 'A development result requires a verified local diff digest.')
        files = body.get('files', [])
        if not isinstance(files, list) or len(files) > 100:
            raise MissionError(400, 'Invalid changed files.')
        if outcome == 'awaiting_review' and config['mode'] == 'development' and not any(
                isinstance(item, str) and item.strip() for item in files):
            raise MissionError(400, 'A development result requires observed file changes.')
        result = {'receipt': receipt, 'outcome': outcome, 'summary': safe_text(body.get('summary'), 12000),
                  'patch': safe_text(body.get('patch'), MAX_DIFF), 'raw_sha256': raw_hash,
                  'diff_truncated': flag(body, 'diff_truncated'), 'session': session,
                  'branch': safe_text(body.get('branch'), 100), 'stats': safe_text(body.get('stats'), 1300),
                  'files': [safe_text(item, 240) for item in files], 'usage': usage_fields(body.get('usage')),
                  'tests': safe_text(body.get('tests'), 1300), 'error': safe_text(body.get('error'), 600),
                  'demo': flag(body, 'demo')}
        if result['demo'] and not self.allow_mock:
            raise MissionError(403, 'Demo results are unavailable on this controller.')
        payload = compact(result)
        digest = hashlib.sha256(compact([row['id'], payload]).encode()).hexdigest()
        conn.execute('UPDATE attempts SET result=?,digest=?,exit_code=? WHERE id=?',
                     (payload, digest, code, row['id']))
        if flag(body, 'rate_limited'):
            conn.execute('UPDATE mission_settings SET rate_until=MAX(rate_until,?) WHERE id=1', (now + 900,))
        self.advance(conn, row['mission'], row['id'], outcome, {
            'awaiting_review': 'Result is ready for human review.', 'completed': 'Mission completed.',
            'failed': 'Execution failed. Review the recorded result.', 'blocked': 'Execution was blocked.',
            'cancelled': 'Worker confirmed cancellation.'}[outcome])
        return {'state': outcome, 'digest': digest}

    def overview(self, before=None):
        self.maintain()
        now = self.clock()
        with self.db() as conn:
            projects = [dict(row, allowed=json.loads(row['allowed'])) for row in conn.execute('SELECT * FROM projects ORDER BY name')]
            worker_rows = list(conn.execute('''SELECT id,name,enabled,paused,registered,last_seen,
                token_hash != '' AS credential_active FROM workers ORDER BY name'''))
            active = {row['worker']: row['mission'] for row in conn.execute('SELECT worker,mission FROM attempts WHERE finished IS NULL')}
            rows = [dict(row) for row in conn.execute('''SELECT id,title,project,state,base,created,updated,scheduled,
                priority,preferred,archived,current_attempt FROM missions WHERE updated < ? ORDER BY updated DESC LIMIT 41''',
                                                     (before if before is not None else 1e15,))]
            counts = dict(conn.execute('SELECT state,count(*) FROM missions WHERE archived=0 GROUP BY state'))
            settings = dict(conn.execute('SELECT paused,rate_until FROM mission_settings WHERE id=1').fetchone())
            usage = dict(conn.execute('''SELECT SUM(json_extract(result,'$.usage.input_tokens')) AS input_tokens,
                SUM(json_extract(result,'$.usage.output_tokens')) AS output_tokens
                FROM attempts WHERE finished>=? AND json_extract(result,'$.demo')=0''',
                                     (now - 30 * 86400,)).fetchone())
        with self.memory_lock:
            seen = self.beats.copy()
        workers = []
        for row in worker_rows:
            stamp, metadata = seen.get(row['id'], (row['last_seen'], {}))
            online = stamp is not None and now - stamp < ONLINE_SECONDS and bool(metadata)
            status = ('Unregistered' if not row['credential_active'] else 'Paused' if row['paused'] or not row['enabled']
                      else 'Offline' if not online else 'Degraded' if not metadata.get('ready')
                      else 'Online — Busy' if row['id'] in active else 'Online — Idle')
            workers.append({**dict(row), **metadata, 'status': status, 'online': online, 'last_seen': stamp,
                            'mission': active.get(row['id']), 'max_concurrency': 1})
        return {'workers': workers, 'projects': projects, 'missions': rows[:40], 'counts': counts, 'queue': settings,
                'usage': usage,
                'next': rows[39]['updated'] if len(rows) > 40 else None}

    def usage_report(self, dimension):
        group = {'worker': 'a.worker', 'project': 'm.project',
                 'model': "COALESCE(NULLIF(json_extract(m.options,'$.model'),''),'CLI default')"}.get(dimension)
        if not group:
            raise MissionError(400, 'Choose worker, project, or model for usage grouping.')
        with self.db() as conn:
            rows = conn.execute(f"""SELECT {group} AS label, COUNT(*) AS attempts,
                SUM(a.state IN ('failed','blocked','interrupted')) AS failed,
                SUM(CASE WHEN a.started IS NOT NULL THEN MAX(0, a.finished-a.started) END) AS seconds,
                SUM(json_extract(a.result,'$.usage.input_tokens')) AS input_tokens,
                SUM(json_extract(a.result,'$.usage.cached_input_tokens')) AS cached_input_tokens,
                SUM(json_extract(a.result,'$.usage.output_tokens')) AS output_tokens
                FROM attempts a JOIN missions m ON m.id=a.mission WHERE a.finished>=?
                AND COALESCE(json_extract(a.result,'$.demo'),0)=0
                GROUP BY {group} ORDER BY label LIMIT 100""", (self.clock() - 30 * 86400,)).fetchall()
        return [dict(row) for row in rows]

    def detail(self, key, after=0, include_result=True):
        match(key, TICKET, 'mission ID')
        self.maintain()
        with self.db() as conn:
            row = conn.execute('SELECT * FROM missions WHERE id=?', (key,)).fetchone()
            if not row:
                raise MissionError(404, 'Mission not found.')
            task = dict(row, options=json.loads(row['options']))
            attempts = []
            for attempt in conn.execute('''SELECT id,worker,state,created,started,finished,exit_code,
                                            CASE WHEN ? THEN result ELSE NULL END AS result,digest,decision
                                            FROM attempts WHERE mission=? ORDER BY created DESC''', (include_result, key)):
                attempts.append(dict(attempt, result=json.loads(attempt['result']) if attempt['result'] else None))
            events = [dict(event) for event in conn.execute('''SELECT seq,attempt,at,kind,message FROM mission_events
                WHERE mission=? AND seq>? ORDER BY seq LIMIT 80''', (key, after))]
        return {'mission': task, 'attempts': attempts, 'events': events,
                'event_cursor': events[-1]['seq'] if events else after}

    def notifications(self):
        self.maintain()
        now = self.clock()
        with self.db() as conn:
            rows = conn.execute("""SELECT id,title,state,options FROM missions WHERE archived=0 AND updated>=?
                AND state IN ('awaiting_review','completed','failed','blocked','interrupted') ORDER BY updated DESC LIMIT 30""",
                                (now - 86400,)).fetchall()
            dispatch = conn.execute('SELECT paused,rate_until FROM mission_settings WHERE id=1').fetchone()
            waiting = conn.execute("""SELECT m.project,m.preferred,p.allowed FROM missions m JOIN projects p ON p.id=m.project
                WHERE m.archived=0 AND m.state='queued' AND m.scheduled<=? ORDER BY m.created LIMIT 120""",
                                   (now - 120,)).fetchall()
            ready = {row['id'] for row in conn.execute("SELECT id FROM workers WHERE enabled AND NOT paused AND token_hash!=''")}
        conditions = {'mission:' + row['id'] + ':' + row['state']:
                      ('error' if row['state'] in ('failed', 'blocked', 'interrupted') else 'info',
                       'Mission ' + row['state'].replace('_', ' ') + ': ' + safe_text(row['title'], 100))
                      for row in rows if json.loads(row['options'])['notify']}
        if dispatch['rate_until'] > now:
            conditions['mission:rate-limit'] = ('warning', 'Mission dispatch is cooling down after a provider rate limit.')
        with self.memory_lock:
            fresh = {key: metadata for key, (stamp, metadata) in self.beats.items()
                     if now - stamp < ONLINE_SECONDS and key in ready}
        for worker, metadata in fresh.items():
            if metadata['auth'] == 'unavailable':
                conditions[f'mission:auth:{worker}'] = ('warning', f'Mission worker {worker} needs Codex authentication.')
        if waiting and not dispatch['paused'] and dispatch['rate_until'] <= now and not any(
                (not row['preferred'] or row['preferred'] == worker) and worker in json.loads(row['allowed']) and
                metadata.get('ready') and row['project'] in metadata.get('projects', ())
                for row in waiting for worker, metadata in fresh.items()):
            conditions['mission:queue-blocked'] = ('warning', 'Queued missions are waiting for an eligible online worker.')
        return conditions
