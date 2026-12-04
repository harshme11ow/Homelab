"""Worker-local Git isolation, Codex JSONL adapter, and process containment."""

import ctypes
import hashlib
import json
import os
import queue
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from mission_protocol import COMMIT, MAX_DIFF, MODEL, TICKET, match, safe_text, usage_fields


class ExecutionBlocked(RuntimeError):
    pass


def private_path(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts:
        raise ExecutionBlocked('Use absolute local paths without parent traversal.')
    try:
        for part in (*reversed(path.parents), path):
            metadata = part.lstat()
            if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & 0x400:
                raise ExecutionBlocked('Symbolic links and Windows reparse points are outside the local allowlist.')
        return path.resolve(strict=True)
    except OSError as error:
        raise ExecutionBlocked('A configured local path is unavailable.') from error


def child_environment(codex_home=None):
    keys = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'TMPDIR',
            'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'HOME', 'LOCALAPPDATA', 'APPDATA',
            'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMW6432', 'NUMBER_OF_PROCESSORS', 'LANG'}
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               GIT_LFS_SKIP_SMUDGE='1', GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1')
    if codex_home:
        env['CODEX_HOME'] = str(codex_home)
    return env


def git(exe, cwd, *options, limit=512 * 1024, digest=False):
    # Keep untrusted output off the terminal and out of in-memory pipe buffers.
    with tempfile.TemporaryFile() as output:
        result = subprocess.run([str(exe), '-c', 'core.hooksPath=' + str(cwd / '.git' / 'mission-no-hooks'),
                                 '-c', 'protocol.file.allow=always', '-C', str(cwd), *options],
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                env=child_environment(), timeout=25, check=False)
        if result.returncode:
            raise ExecutionBlocked(f'Git {options[0]} failed. Check the local repository and pinned commit.')
        size = output.tell()
        output.seek(0)
        prefix = output.read(limit)
        if digest:
            hasher = hashlib.sha256(prefix)
            for chunk in iter(lambda: output.read(65536), b''):
                hasher.update(chunk)
            return prefix, size > limit, hasher.hexdigest()
        if size > limit:
            raise ExecutionBlocked(f'Git {options[0]} output exceeded the worker limit.')
        return prefix


def validate_tree(content):
    for entry in content.split(b'\0'):
        mode, sep, name = entry.partition(b'\t')
        if not sep:
            continue
        path = name.decode('utf-8', 'replace').lower()
        folders = set(path.split('/'))
        if mode.startswith((b'120000 ', b'160000 ')) or (
                path == '.gitmodules' or '.codex' in folders or '.mcp.json' in folders):
            raise ExecutionBlocked('The approved commit contains a symlink, submodule, or repository agent configuration.')


class Workspace:
    def __init__(self, root, source, git_exe, mission):
        self.source, self.git = private_path(source['path']), git_exe
        self.base = match(mission['base'], COMMIT, 'base commit')
        attempt = match(mission['attempt'], TICKET, 'attempt ID')
        identifier = match(mission['id'], TICKET, 'mission ID')
        self.root = private_path(root)
        if self.root == self.source or self.root in self.source.parents or self.source in self.root.parents:
            raise ExecutionBlocked('The task directory must be separate from the active repository.')
        if source['url'] != mission['url']:
            raise ExecutionBlocked('The configured repository URL does not match the assignment.')
        actual = git(self.git, self.source, 'rev-parse', '--show-toplevel').decode('utf-8').strip()
        if private_path(actual) != self.source:
            raise ExecutionBlocked('The approved path must be the root of its Git checkout.')
        origin = git(self.git, self.source, 'remote', 'get-url', 'origin').decode('utf-8').strip()
        if origin != source['url']:
            raise ExecutionBlocked('The local origin differs from the approved repository URL.')
        tree = git(self.git, self.source, 'ls-tree', '-r', '-z', self.base, limit=4 * 1024 * 1024)
        validate_tree(tree)
        self.directory = self.root / attempt
        self.directory.mkdir(mode=0o700, exist_ok=False)
        self.path = self.directory / 'checkout'
        self.path.mkdir(mode=0o700)
        self.branch = f'mission/{identifier[:10]}-{attempt[:8]}'
        if label := mission['options']['branch_label']:
            self.branch += '-' + label
        git(self.git, self.path, 'init', '--template=', '--object-format=' + ('sha256' if len(self.base) == 64 else 'sha1'))
        git(self.git, self.path, 'fetch', '--no-tags', '--no-recurse-submodules', '--depth=1', '--',
            str(self.source), self.base)
        git(self.git, self.path, 'switch', '-c', self.branch, self.base)
        self.git_config = (self.path / '.git' / 'config').read_bytes()
        (self.directory / 'mission.json').write_text(json.dumps({'id': identifier, 'attempt': attempt,
                                                                 'branch': self.branch, 'base': self.base}), encoding='utf-8')

    def changes(self):
        private_path(self.path / '.git' / 'config')
        if (self.path / '.git' / 'config').read_bytes() != self.git_config:
            raise ExecutionBlocked('The isolated Git configuration changed during execution.')
        for folder, directories, files in os.walk(self.path, followlinks=False):
            directories[:] = [name for name in directories if name != '.git']
            for name in (*directories, *files):
                path = Path(folder) / name
                item = path.lstat()
                if stat.S_ISLNK(item.st_mode) or getattr(item, 'st_file_attributes', 0) & 0x400:
                    raise ExecutionBlocked('The workspace contains a new symbolic link or reparse point.')
        head = git(self.git, self.path, 'rev-parse', 'HEAD').decode().strip()
        branch = git(self.git, self.path, 'branch', '--show-current').decode().strip()
        if head != self.base or branch != self.branch:
            raise ExecutionBlocked('The agent changed Git history. The isolated checkout was retained.')
        git(self.git, self.path, 'add', '--all', '--', '.')
        common = ('diff', '--cached', '--no-ext-diff', '--no-textconv', '--no-color')
        names = git(self.git, self.path, *common, '--name-only', '-z', self.base)
        stats = git(self.git, self.path, *common, '--stat', self.base).decode('utf-8', 'replace')
        patch, truncated, digest = git(self.git, self.path, *common, self.base, limit=MAX_DIFF, digest=True)
        files = [name.decode('utf-8', 'replace') for name in names.split(b'\0') if name]
        return {'patch': safe_text(patch.decode('utf-8', 'replace'), MAX_DIFF), 'raw_sha256': digest,
                'diff_truncated': truncated or len(files) > 100, 'files': [safe_text(name, 240) for name in files[:100]],
                'stats': safe_text(stats, 1300), 'branch': self.branch}


class EventCollector:
    def __init__(self, publish, expected_test=''):
        self.publish = publish
        self.expected_test = expected_test
        self.session = ''
        self.usage = {}
        self.summary = ''
        self.completed = False
        self.failed = False
        self.error = ''
        self.rate_limited = False
        self.tests = []
        self.errors = 0

    def diagnostic(self, value):
        message = str(value).lower()[:6000]
        if re.search(r'rate limit|usage limit|too many requests|\b429\b', message):
            self.rate_limited = True
            self.error = 'Codex reported a rate or usage limit.'
        elif re.search(r'login|unauthoriz|authentication|\b401\b', message):
            self.error = 'Codex authentication needs attention on the worker.'
        elif re.search(r'sandbox|permission denied|permission escalation|approval required', message):
            self.error = 'Codex reported a sandbox or approval error. Review worker readiness.'

    def feed(self, raw):
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        kind = event.get('type')
        if kind == 'thread.started':
            session = event.get('thread_id')
            if isinstance(session, str) and MODEL.fullmatch(session):
                self.session = session
            self.publish('agent', 'Codex session started.')
        elif kind == 'turn.completed':
            self.completed = True
            self.usage = usage_fields(event.get('usage'))
            self.publish('agent', 'Codex reported a completed turn.')
        elif kind in ('turn.failed', 'error'):
            self.failed |= kind == 'turn.failed'
            self.errors += 1
            self.diagnostic(event.get('error') or event.get('message', ''))
            self.publish('error', self.error or 'Codex reported an execution error.')
        elif kind in ('item.started', 'item.completed'):
            item = event.get('item')
            if not isinstance(item, dict):
                return
            name = item.get('type')
            if name == 'agent_message' and kind == 'item.completed':
                self.summary = safe_text(item.get('text'), 12000)
                self.publish('agent', 'A response from the agent is available.')
            elif name == 'command_execution':
                exit_code = item.get('exit_code')
                if kind == 'item.completed' and type(exit_code) is int:
                    self.publish('tool', f'Command finished with exit code {exit_code}.')
                    command = item.get('command')
                    if self.expected_test and isinstance(command, str) and command.strip() == self.expected_test.strip():
                        note = f'Configured test command observed with exit code {exit_code}.'
                        if len(self.tests) < 12:
                            self.tests.append(note)
                        self.publish('test', note)
                elif kind == 'item.started':
                    self.publish('tool', 'Command started.')
            elif name == 'file_change' and kind == 'item.completed':
                count = len(item['changes']) if isinstance(item.get('changes'), list) else 0
                if item.get('status') in ('failed', 'declined'):
                    self.publish('warning', 'Codex reported a failed file operation.')
                else:
                    self.publish('file', f'Codex reported {count} file change(s).')
            elif name in ('web_search', 'mcp_tool_call') and kind == 'item.completed':
                self.publish('tool', 'Codex reported a tool result.')


class WindowsJob:
    def __init__(self):
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
                        ('flags', wintypes.DWORD), ('min_working', ctypes.c_size_t),
                        ('max_working', ctypes.c_size_t), ('active', wintypes.DWORD),
                        ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD),
                        ('schedule', wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [('basic', Basic), ('io', ctypes.c_ulonglong * 6),
                        ('process_limit', ctypes.c_size_t), ('job_limit', ctypes.c_size_t),
                        ('process_peak', ctypes.c_size_t), ('job_peak', ctypes.c_size_t)]

        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        settings = Extended()
        settings.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.handle or not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(settings),
                                                                      ctypes.sizeof(settings)):
            self.close()
            raise ExecutionBlocked('Could not create a Windows process containment job.')

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ExecutionBlocked('Could not contain the Codex process tree. The agent was not started.')

    def terminate(self):
        if self.handle:
            self.kernel.TerminateJobObject(self.handle, 1)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class ManagedProcess:
    def __init__(self, argv, cwd, env, prompt):
        self.lines = queue.Queue(maxsize=256)
        self.job = WindowsJob() if os.name == 'nt' else None
        gate = 'import os, subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]) if os.read(0, 1) == bytes([1]) else 74)'
        gated = [sys.executable, '-I', '-u', '-c', gate, *argv] if self.job else argv
        try:
            self.process = subprocess.Popen(gated, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, start_new_session=self.job is None)
        except OSError:
            if self.job:
                self.job.close()
            raise
        try:
            if self.job:
                self.job.assign(self.process)
        except ExecutionBlocked:
            self.process.kill()
            self.process.communicate()
            self.job.close()
            raise
        self.readers = [threading.Thread(target=self.read, args=(stream, label), daemon=True)
                        for stream, label in ((self.process.stdout, 'stdout'), (self.process.stderr, 'stderr'))]
        for thread in self.readers:
            thread.start()
        threading.Thread(target=self.write, args=(prompt,), daemon=True).start()

    def read(self, stream, label):
        limit = 128 * 1024
        with stream:
            while line := stream.readline(limit + 1):
                if len(line) > limit:
                    while line and not line.endswith(b'\n'):
                        line = stream.readline(limit + 1)
                    continue
                # Backpressure is local to this task. It never initiates network calls.
                try:
                    self.lines.put((label, line), timeout=0.15)
                except queue.Full:
                    continue

    def write(self, prompt):
        try:
            with self.process.stdin:
                if self.job:
                    self.process.stdin.write(b'\x01')
                self.process.stdin.write(prompt.encode('utf-8'))
        except (BrokenPipeError, OSError):
            pass

    def stop(self):
        if self.job:
            self.job.terminate()
            self.job.close()
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.process.poll() is None:
            self.process.wait(timeout=5)


def codex_probe(exe, env, check_help=True):
    def probe(*args):
        return subprocess.run([str(exe), *args], env=env, capture_output=True, text=True, errors='replace',
                              timeout=12, stdin=subprocess.DEVNULL, check=False)

    version = probe('--version')
    account = probe('login', 'status')
    cli = safe_text(version.stdout.strip().splitlines()[0], 120) if version.stdout.strip() else ''
    if version.returncode or not cli.startswith('codex-cli '):
        raise ExecutionBlocked('The configured command is not a compatible Codex CLI.')
    if account.returncode or 'logged in using chatgpt' not in (account.stdout + account.stderr).lower():
        raise ExecutionBlocked('Sign into Codex with ChatGPT on this worker.')
    if check_help:
        help_text = probe('exec', '--help').stdout
        global_help = probe('--help').stdout
        if not all(flag in help_text for flag in ('--json', '--ignore-user-config', '--sandbox', '--cd', '--ephemeral')) or (
                '--ask-for-approval' not in global_help):
            raise ExecutionBlocked('This Codex CLI lacks the required non-interactive safety flags.')
    return cli


def sandbox_environment():
    args = ['-c', 'shell_environment_policy.inherit="none"']
    if os.name == 'nt':
        required = ','.join(f'{name}={json.dumps(os.environ[name])}' for name in ('SystemRoot', 'SystemDrive'))
        args.extend(('-c', f'shell_environment_policy.set={{{required}}}'))
    return args


def verify_windows_sandbox(exe, root, mode, env):
    if os.name != 'nt':
        return
    with tempfile.TemporaryDirectory(dir=root, prefix='sandbox-probe-') as path:
        directory = Path(path)
        command = Path(os.environ['SystemRoot']) / 'System32' / 'cmd.exe'
        args = [str(exe), '-c', 'windows.sandbox=' + json.dumps(mode), '-c', 'sandbox_workspace_write.network_access=false',
                *sandbox_environment(), 'sandbox', '--include-managed-config', '--cd', str(directory),
                '--permission-profile', ':workspace', '--', str(command), '/d', '/c', 'echo ready>probe.txt']
        process = ManagedProcess(args, directory, env, '')
        try:
            if process.process.wait(timeout=15) != 0 or not (directory / 'probe.txt').is_file():
                raise ExecutionBlocked(f'The configured Windows {mode} sandbox could not write its isolated probe.')
        finally:
            process.stop()


def codex_arguments(exe, workspace, options, windows_sandbox):
    sandbox = 'workspace-write' if options['mode'] == 'development' else 'read-only'
    args = [str(exe), '--ask-for-approval', 'never', 'exec', '--json', '--color', 'never',
            '--sandbox', sandbox, '--ignore-user-config', '--ephemeral', '--disable', 'hooks',
            '-c', 'mcp_servers={}', '-c', 'sandbox_workspace_write.network_access=false',
            '-c', 'sandbox_workspace_write.writable_roots=[]', *sandbox_environment(),
            '--cd', str(workspace)]
    if os.name == 'nt':
        args.extend(('-c', 'windows.sandbox=' + json.dumps(windows_sandbox)))
    if options['model']:
        args.extend(('--model', options['model']))
    if options['effort']:
        args.extend(('-c', 'model_reasoning_effort=' + json.dumps(options['effort'])))
    return [*args, '-']


