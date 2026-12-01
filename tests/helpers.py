"""Shared test setup: a temporary data folder, a fake token, and a fake Telegram.

No test touches the real ~/.local/share/tg-bridge, ~/Documents/tg.txt or Telegram.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src')
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import inbox  # noqa: E402
import listener  # noqa: E402
import sender  # noqa: E402
import tgapi  # noqa: E402

FAKE_TOKEN = '123456:FAKE-test-token-abcdefghijklmnop'
OWNER = 4242


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeTelegram:
    """Stands in for urllib.request.urlopen. Records each request and answers like the Bot API."""

    def __init__(self, updates=None):
        self.requests = []
        self.updates = list(updates or [])
        self.next_id = 1000

    def method_calls(self, method):
        return [r for r in self.requests if r['method'] == method]

    def __call__(self, req, timeout=None):
        url = req.full_url if hasattr(req, 'full_url') else req
        body = req.data if hasattr(req, 'data') else None
        method = url.rsplit('/', 1)[-1]
        ctype = req.get_header('Content-type') if hasattr(req, 'get_header') else ''
        params = {}
        if body and ctype and ctype.startswith('application/x-www-form-urlencoded'):
            from urllib.parse import parse_qsl
            params = dict(parse_qsl(body.decode()))
        elif body and ctype and ctype.startswith('application/json'):
            params = json.loads(body.decode())
        self.requests.append({'url': url, 'method': method, 'params': params, 'body': body or b''})
        if '/file/bot' in url:
            return FakeResponse(b'voice-bytes')
        if method == 'getUpdates':
            offset = int(params.get('offset') or 0)
            result = [u for u in self.updates if u['update_id'] >= offset]
            return FakeResponse(json.dumps({'ok': True, 'result': result}).encode())
        if method == 'getFile':
            return FakeResponse(json.dumps({'ok': True, 'result': {
                'file_id': 'x', 'file_path': 'voice/file_7.oga', 'file_size': 11}}).encode())
        self.next_id += 1
        return FakeResponse(json.dumps({'ok': True, 'result': {'message_id': self.next_id}}).encode())


class BridgeTest(unittest.TestCase):
    """Points every data path at a temporary folder and fakes Telegram for the whole test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='tg-bridge-test-')
        base = self.tmp
        patches = [
            mock.patch.object(inbox, 'BASE_DIR', base),
            mock.patch.object(inbox, 'INBOX_DIR', os.path.join(base, 'inbox')),
            mock.patch.object(inbox, 'CLAUDE_SESSION_PATH', os.path.join(base, 'active_session_claude.json')),
            mock.patch.object(listener, 'BASE_DIR', base),
            mock.patch.object(listener, 'IMAGES_DIR', os.path.join(base, 'images')),
            mock.patch.object(listener, 'FILES_DIR', os.path.join(base, 'files')),
            mock.patch.object(listener, 'SESSION_PATH', os.path.join(base, 'active_session.json')),
            mock.patch.object(listener, 'MESSAGE_MAP_PATH', os.path.join(base, 'message_map.json')),
            mock.patch.object(listener, 'OFFSET_PATH', os.path.join(base, 'offset')),
            mock.patch.object(sender, 'BASE_DIR', base),
            mock.patch.object(sender, 'SESSION_PATH', os.path.join(base, 'active_session.json')),
            mock.patch.object(sender, 'MESSAGE_MAP_PATH', os.path.join(base, 'message_map.json')),
            mock.patch.object(sender, 'REPORTS_PATH', os.path.join(base, 'reports.jsonl')),
            mock.patch.object(sender, 'STATUS_URL_PATH', os.path.join(base, 'status_url')),
            mock.patch.object(tgapi, 'CRED_PATH', os.path.join(base, 'tg.txt')),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.telegram = FakeTelegram()
        p = mock.patch('urllib.request.urlopen', side_effect=self.telegram)
        p.start()
        self.addCleanup(p.stop)
        # every subprocess call is recorded and does nothing
        self.subprocess_calls = []

        def fake_run(cmd, *a, **kw):
            self.subprocess_calls.append(list(cmd))
            return mock.Mock(returncode=0, stdout='', stderr='')

        def fake_popen(cmd, *a, **kw):
            self.subprocess_calls.append(list(cmd))
            return mock.Mock(returncode=0, stdout=None, stderr=None, poll=lambda: 0, wait=lambda *x: 0)

        for target, fake in (('subprocess.run', fake_run), ('subprocess.Popen', fake_popen)):
            p = mock.patch(target, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        p = mock.patch.object(listener, 'log')
        p.start()
        self.addCleanup(p.stop)
        # quiet stderr from the code under test
        p = mock.patch('sys.stderr', new_callable=io.StringIO)
        self.stderr = p.start()
        self.addCleanup(p.stop)

    def sent_texts(self):
        return [r['params'].get('text', '') for r in self.telegram.method_calls('sendMessage')]


def message(text=None, message_id=7, **extra):
    m = {'message_id': message_id, 'date': 1700000000, 'from': {'id': OWNER},
         'chat': {'id': OWNER, 'type': 'private'}}
    if text is not None:
        m['text'] = text
    m.update(extra)
    return m


def update(update_id, msg, edited=False):
    return {'update_id': update_id, ('edited_message' if edited else 'message'): msg}


CLAUDE_SESSION = {'kind': 'claude', 'claude_pid': 31337, 'claude_create_time': 1.0,
                  'cwd': '/home/x/Projects/website', 'sender_cwd': '/home/x/Projects/website-wt/fix-a',
                  'title': 'website', 'timestamp': 1.0}
