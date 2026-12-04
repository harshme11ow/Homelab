import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lab_tools import LabTools
from mission_execution import EventCollector, ExecutionBlocked, ManagedProcess, private_path
from mission_protocol import API, MissionError, safe_text
from mission_queue import MissionStore
from mission_worker import Worker
from server import DashboardServer


BASE = 'a' * 40
URL = 'https://example.test/fixtures/mission.git'
ADMIN = 'local-test-administrator-key-' + 'a' * 32


def random_id():
    return uuid.uuid4().hex


def project(workers, base=BASE):
    return {'id': 'fixture', 'name': 'Fixture', 'url': URL, 'branch': 'main', 'base': base,
            'allowed': workers}


def submission(**kwargs):
    return {'request_id': random_id(), 'project': 'fixture', 'title': 'Test mission',
            'prompt': 'Create one verification file.', 'confirm': True, **kwargs}


def announce(store, worker):
    return store.heartbeat(worker, {'auth': 'mock', 'ready': True, 'projects': ['fixture']})


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.now = 1796310000.0
        self.store = MissionStore(self.path, allow_mock=True, clock=lambda: self.now)
        self.first = self.store.admin_worker({'id': 'desktop', 'action': 'enroll', 'name': 'Desktop'}, 'test')['credential']
        self.second = self.store.admin_worker({'id': 'laptop', 'action': 'enroll', 'name': 'Laptop'}, 'test')['credential']
        self.store.project(project(['desktop', 'laptop']), 'test')

    def claim(self, credential=None):
        credential = credential or self.first
        announce(self.store, credential)
        return self.store.claim(credential, {'nonce': random_id()})['mission']

    def test_invalid_and_rotated_worker_credentials(self):
        with self.assertRaises(MissionError) as caught:
            announce(self.store, 'desktop.' + 'z' * 43)
        self.assertEqual(caught.exception.status, 401)
        replacement = self.store.admin_worker({'id': 'desktop', 'action': 'rotate'}, 'test')['credential']
        with self.assertRaises(MissionError):
            announce(self.store, self.first)
        self.assertTrue(announce(self.store, replacement)['registered'])

    def test_submission_idempotency_and_atomic_claim(self):
        body = submission()
        task = self.store.submit(body, 'test')
        self.assertEqual(self.store.submit(body, 'test'), task)
        with ThreadPoolExecutor(2) as executor:
            claimed = list(executor.map(self.claim, (self.first, self.second)))
        self.assertEqual(sum(item is not None for item in claimed), 1)
        self.assertEqual(sum(1 for row in self.store.detail(task['id'])['attempts']), 1)

    def test_worker_project_permissions_and_pause(self):
        self.store.project(project(['laptop']), 'test')
        self.store.submit(submission(), 'test')
        self.assertIsNone(self.claim())
        self.store.queue({'paused': True}, 'test')
        self.assertIsNone(self.claim(self.second))
        self.store.queue({'paused': False}, 'test')
        self.assertIsNotNone(self.claim(self.second))

    def test_lost_assignment_response_returns_same_attempt(self):
        self.store.submit(submission(), 'test')
        announce(self.store, self.first)
        nonce = random_id()
        original = self.store.claim(self.first, {'nonce': nonce})['mission']
        repeat = self.store.claim(self.first, {'nonce': nonce})['mission']
        self.assertEqual(original['attempt'], repeat['attempt'])
        self.assertIsNone(self.store.claim(self.first, {'nonce': random_id()})['mission'])

    def test_scheduled_draft_and_pinned_repository(self):
        scheduled = int(self.now + 300)
        key = self.store.submit(submission(scheduled=scheduled, draft=True), 'test')['id']
        self.store.action(key, {'action': 'dispatch', 'confirm': True}, 'test')
        self.store.project(project(['desktop'], 'b' * 40), 'test')
        self.assertIsNone(self.claim())
        self.now += 301
        self.assertEqual(self.claim()['base'], BASE)

    def test_lease_expiry_requires_retry_and_fences_old_worker(self):
        task = self.store.submit(submission(), 'test')['id']
        old = self.claim()
        fields = {'id': task, 'attempt': old['attempt']}
        self.now += 50
        self.assertIsNone(self.claim(self.second))
        self.assertEqual(self.store.detail(task)['mission']['state'], 'interrupted')
        with self.assertRaises(MissionError):
            self.store.worker_update(self.first, 'renew', fields)
        with self.assertRaises(MissionError):
            self.store.action(task, {'action': 'retry'}, 'test')
        self.store.action(task, {'action': 'retry', 'confirm': True}, 'test')
        next_attempt = self.claim(self.second)
        self.assertNotEqual(old['attempt'], next_attempt['attempt'])
        with self.assertRaises(MissionError):
            self.store.worker_update(self.first, 'events', {**fields, 'events': []})

    def test_cancel_acknowledgment_and_duplicate_final_report(self):
        task = self.store.submit(submission(), 'test')['id']
        assignment = self.claim()
        fields = {'id': task, 'attempt': assignment['attempt']}
        self.store.action(task, {'action': 'cancel'}, 'test')
        self.assertTrue(self.store.worker_update(self.first, 'renew', fields)['cancel'])
        payload = {**fields, 'receipt': random_id(), 'outcome': 'cancelled'}
        first = self.store.worker_update(self.first, 'finish', payload)
        self.assertEqual(first, self.store.worker_update(self.first, 'finish', payload))
        self.assertEqual(first['state'], 'cancelled')

    def test_events_approval_and_history_survive_controller_restart(self):
        task = self.store.submit(submission(), 'test')['id']
        assignment = self.claim()
        fields = {'id': task, 'attempt': assignment['attempt']}
        self.store.worker_update(self.first, 'progress', {**fields, 'state': 'preparing'})
        self.store.worker_update(self.first, 'progress', {**fields, 'state': 'running'})
        event = {'id': random_id(), 'kind': 'warning', 'message': 'password=synthetic-private-value'}
        for _ in range(2):
            self.store.worker_update(self.first, 'events', {**fields, 'events': [event]})
        result = self.store.worker_update(self.first, 'finish', {
            **fields, 'receipt': random_id(), 'outcome': 'completed', 'exit_code': 0, 'summary': 'Done',
            'raw_sha256': hashlib.sha256(b'diff').hexdigest(), 'files':['fixture.txt'], 'demo': True})
        self.assertEqual(result['state'], 'awaiting_review')
        restarted = MissionStore(self.path, allow_mock=True, clock=lambda: self.now)
        history = restarted.detail(task)
        self.assertEqual(len([event for event in history['events'] if event['kind'] == 'warning']), 1)
        self.assertNotIn('synthetic-private-value', json.dumps(history))
        self.assertEqual(restarted.overview()['workers'][0]['status'], 'Offline')
        with self.assertRaises(MissionError):
            restarted.action(task, {'action': 'approve', 'attempt': assignment['attempt'], 'digest': 'c' * 64}, 'test')
        restarted.action(task, {'action': 'approve', 'attempt': assignment['attempt'], 'digest': result['digest']}, 'test')
        self.assertEqual(restarted.detail(task)['mission']['state'], 'completed')


class WorkerTests(unittest.TestCase):
    def test_opaque_and_malformed_events_do_not_leak(self):
        events = []
        collector = EventCollector(lambda *values: events.append(values))
        collector.feed(b'broken json')
        collector.feed(b'{"type":"future.event","content":"private raw text"}')
        collector.feed(b'{"type":"item.completed","item":{"type":"command_execution","command":"password=abc","exit_code":1}}')
        collector.feed(b'{"type":"item.completed","item":{"type":"agent_message","text":"Bearer was-private"}}')
        collector.feed(b'{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}')
        self.assertTrue(collector.completed)
        self.assertEqual(collector.usage, {'input_tokens': 2, 'output_tokens': 3})
        self.assertNotIn('was-private', collector.summary)
        self.assertNotIn('password', json.dumps(events))
        self.assertEqual(safe_text('https://username:password@example.test/path', 500), '[REDACTED]example.test/path')

    def test_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ExecutionBlocked):
                private_path(Path(directory) / '..' / Path(directory).name)

    def test_process_containment_terminates_after_child_starts(self):
        program = 'import time; print("child ready", flush=True); time.sleep(60)'
        process = ManagedProcess([sys.executable, '-c', program], Path.cwd(),
                                 dict(os.environ), '')
        try:
            stream, message = process.lines.get(timeout=10)
            self.assertEqual((stream, message.strip()), ('stdout', b'child ready'))
            self.assertIsNone(process.process.poll())
        finally:
            process.stop()
        self.assertIsNotNone(process.process.poll())


class HttpLifecycleTests(unittest.TestCase):
    def test_authenticated_worker_continues_through_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, work, source = (root / item for item in ('state', 'work', 'repository'))
            for path in (state, work, source):
                path.mkdir()
            secret = state / 'operations-admin.key'
            secret.write_text(ADMIN, encoding='ascii')
            secret.chmod(0o600)
            git = shutil.which('git')

            def fixture_git(*args):
                return subprocess.check_output([git, '-C', str(source), *args], stderr=subprocess.PIPE, text=True).strip()

            fixture_git('init', '-b', 'main')
            fixture_git('config', 'user.email', 'fixture@example.test')
            fixture_git('config', 'user.name', 'Fixture')
            fixture_git('remote', 'add', 'origin', URL)
            (source / 'readme.txt').write_text('initial\n')
            fixture_git('add', 'readme.txt')
            fixture_git('commit', '-m', 'fixture')
            (source / 'readme.txt').write_text('uncommitted user change\n')
            original = fixture_git('status', '--porcelain')

            lab = LabTools(state, None)
            store = MissionStore(state, allow_mock=True)
            with DashboardServer(0, {'job_scout': None, 'mission_control': None}, SimpleNamespace(latest={}),
                                 lab=lab, missions=store, missions_dev=True) as server:
                port = server.server_port
                origin = f'http://127.0.0.1:{port}'
                server.origin = origin
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()

                def request(route, data=None, admin=True, same_origin=True):
                    headers = {'X-HomeLab-Admin': ADMIN} if admin else {}
                    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
                    try:
                        if data is not None:
                            headers.update({'Origin': origin if same_origin else 'https://outside.example',
                                            'Content-Type': 'application/json'})
                        connection.request('POST' if data is not None else 'GET', API + route,
                                           json.dumps(data) if data is not None else None, headers)
                        response = connection.getresponse()
                        return response.status, json.load(response)
                    finally:
                        connection.close()

                try:
                    self.assertEqual(request('overview', admin=False)[0], 403)
                    self.assertEqual(request('workers', {}, same_origin=False)[0], 403)
                    status, enrolled = request('workers', {'id': 'desktop', 'name': 'Desktop', 'action': 'enroll'})
                    self.assertEqual(status, 200)
                    self.assertEqual(request('projects', project(['desktop'], fixture_git('rev-parse', 'HEAD')))[0], 200)
                    status, mission = request('missions', submission())
                    self.assertEqual(status, 200)
                    worker = Worker({'work_root': str(work), 'controller': origin, 'min_available_ram_mib': 0,
                                     'min_free_mib': 0, 'projects': {'fixture': {'path': str(source), 'url': URL}}},
                                    True, enrolled['credential'])
                    worker.heartbeat()
                    self.assertTrue(request('overview')[1]['workers'][0]['online'])
                    send = worker.client.send

                    def lose_finish_response(action, payload):
                        response = send(action, payload)
                        if action == 'finish':
                            raise OSError('Lost response after the controller committed the result')
                        return response

                    with patch.object(worker.client, 'send', side_effect=lose_finish_response):
                        self.assertEqual(worker.run(once=True), 0)
                    status, result = request('mission/' + mission['id'])
                    self.assertEqual(status, 200)
                    self.assertEqual(result['mission']['state'], 'awaiting_review')
                    attempt = result['attempts'][0]
                    pending = work / attempt['id'] / 'pending-result.json'
                    self.assertTrue(pending.is_file())
                    replacement = Worker(worker.config, True, enrolled['credential'])
                    replacement.report_pending()
                    self.assertFalse(pending.exists())
                    self.assertEqual(request('mission/' + mission['id'])[1]['attempts'][0]['digest'], attempt['digest'])
                    self.assertIn('mission-verification.txt', attempt['result']['patch'])
                    self.assertTrue(result['events'])
                    self.assertEqual(fixture_git('status', '--porcelain'), original)
                    self.assertEqual((source / 'readme.txt').read_text(), 'uncommitted user change\n')
                    self.assertFalse((source / 'mission-verification.txt').exists())
                    with self.assertRaises(ExecutionBlocked):
                        worker.cleanup(attempt['id'])
                    self.assertEqual(request('mission/' + mission['id'], {'action': 'approve', 'attempt': attempt['id'],
                                                                       'digest': attempt['digest']})[0], 200)
                    worker.cleanup(attempt['id'])
                    self.assertFalse((work / attempt['id']).exists())
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
            self.assertEqual(MissionStore(state, allow_mock=True).detail(mission['id'])['mission']['state'], 'completed')
