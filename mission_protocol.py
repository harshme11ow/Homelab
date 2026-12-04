"""Small, shared validation and redaction rules for Mission Control V2."""

import json
import re


API = '/api/mission-control/v2/'
PAGE = '/mission-control/orchestration/'
MAX_BODY = 512 * 1024
MAX_DIFF = 96 * 1024
LEASE_SECONDS = 45
HEARTBEAT_SECONDS = 10
ONLINE_SECONDS = 30
MODES = ('analysis', 'development', 'review', 'maintenance')
EFFORTS = ('', 'minimal', 'low', 'medium', 'high', 'xhigh')
ID = re.compile(r'[a-z][a-z0-9-]{0,47}\Z')
TICKET = re.compile(r'[a-f0-9]{32}\Z')
COMMIT = re.compile(r'(?:[a-f0-9]{40}|[a-f0-9]{64})\Z')
HASH = re.compile(r'[a-f0-9]{64}\Z')
MODEL = re.compile(r'[A-Za-z0-9._-]{1,64}\Z')

ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
SECRET_PATTERNS = (
    re.compile(r'(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|'
               r'tskey-[A-Za-z0-9_-]{12,}|xox[baprs]-[A-Za-z0-9-]{12,})\b'),
    re.compile(r'(?i)\bBearer[ \t]+[^\s,;"]+'),
    re.compile(r'(?i)(?:["\']?(?:[A-Za-z0-9_]*?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|'
               r'password|secret|credential|authorization|cookie))["\']?)[ \t]*[:=][ \t]*'
               r'(?:"[^"\n]*"|\'[^\'\n]*\'|[^\s,;]+)'),
    re.compile(r'-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----[\s\S]*?'
               r'(?:-----END (?:[A-Z0-9 ]* )?PRIVATE KEY-----|\Z)'),
    re.compile(r'(?i)https?://[^\s/@:]+:[^\s/@]+@'),
)


class MissionError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def safe_text(value, limit):
    if not isinstance(value, str):
        return ''
    value = ANSI.sub('', value)
    for pattern in SECRET_PATTERNS:
        value = pattern.sub('[REDACTED]', value)
    value = ''.join(character for character in value if character in ('\n', '\t') or
                    (character.isprintable() and ord(character) != 127))
    return value.encode('utf-8', 'replace')[:limit].decode('utf-8', 'ignore')


def match(value, pattern, field):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise MissionError(400, f'Invalid {field}.')
    return value


def text(value, limit, field, required=True):
    if not isinstance(value, str) or len(value.encode('utf-8', 'replace')) > limit or (
            required and not value.strip()):
        raise MissionError(400, f'Invalid {field}.')
    return value.strip()


def integer(value, minimum, maximum, field):
    if type(value) is not int or not minimum <= value <= maximum:
        raise MissionError(400, f'Invalid {field}.')
    return value


def usage_fields(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ('input_tokens', 'cached_input_tokens',
                                       'output_tokens', 'reasoning_output_tokens')
            if type(value.get(key)) is int and 0 <= value[key] <= 10 ** 9}
