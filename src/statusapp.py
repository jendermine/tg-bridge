#!/usr/bin/env python3
"""tg-bridge status page: a Telegram Mini App served from this machine.

Serves one page on 127.0.0.1 and exposes it through a Cloudflare quick tunnel.
The page shows the newest checklist file and the latest `tg-bridge report`
messages. Data is returned only to the Telegram user in ~/Documents/tg.txt:
the page sends Telegram's signed initData and the server verifies it with the
bot token (HMAC-SHA-256, as described in core.telegram.org/bots/webapps).

The tunnel address changes whenever the tunnel restarts, so on each start the
bot's menu button for the owner's chat is pointed at the new address.
"""
import glob
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sender

BASE_DIR = sender.BASE_DIR
CONFIG_PATH = os.path.join(BASE_DIR, 'status.json')
URL_PATH = os.path.join(BASE_DIR, 'status_url')
REPORTS_PATH = os.path.join(BASE_DIR, 'reports.jsonl')
PAGE_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'statusapp.html')
PORT = int(os.environ.get('TG_STATUS_PORT', '8377'))
MAX_AUTH_AGE = 24 * 3600
TUNNEL_RE = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')

STATE_OF = {' ': 'todo', '~': 'doing', 'x': 'done', 'X': 'done', '?': 'ask', '!': 'blocked'}


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def newest_checklist():
    pattern = load_config().get('checklist_glob')
    if not pattern:
        return None
    files = [p for p in glob.glob(os.path.expanduser(pattern)) if os.path.isfile(p)]
    return max(files, key=os.path.getmtime) if files else None


def parse_checklist(path):
    title, sections, log, current = None, [], [], None
    in_log = False
    with open(path, encoding='utf-8') as f:
        for raw in f:
            line = raw.rstrip('\n')
            if line.startswith('# ') and title is None:
                title = line[2:].strip()
            elif line.startswith('## '):
                name = line[3:].strip()
                in_log = name.lower() == 'log'
                if not in_log:
                    current = {'title': name, 'items': []}
                    sections.append(current)
            elif in_log:
                if line.startswith('- '):
                    log.append(line[2:].strip())
            else:
                m = re.match(r'\s*- \[(.)\] (.+)', line)
                if m and current is not None:
                    current['items'].append({'state': STATE_OF.get(m.group(1), 'todo'), 'text': m.group(2).strip()})
    return {'title': title or os.path.basename(path), 'sections': sections, 'log': log[-12:][::-1],
            'updated': int(os.path.getmtime(path))}


def recent_reports(limit=8):
    try:
        with open(REPORTS_PATH, encoding='utf-8') as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out[::-1]


def build_status():
    path = newest_checklist()
    data = {'now': int(time.time()), 'reports': recent_reports(), 'checklist': None, 'working': working_now()}
    if path:
        try:
            data['checklist'] = parse_checklist(path)
        except Exception as e:
            data['error'] = f"could not read the checklist: {type(e).__name__}"
    return data


def verify_init_data(init_data, token, owner_id, now=None):
    """True only for unexpired initData signed by Telegram for this bot and opened by the owner."""
    if not init_data or len(init_data) > 8192:
        return False
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    fields = dict(pairs)
    given = fields.pop('hash', None)
    if not given or len(fields) != len(pairs) - 1:
        return False
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        return False
    try:
        age = (now or time.time()) - int(fields.get('auth_date', '0'))
        user_id = int(json.loads(fields.get('user', '{}')).get('id', 0))
    except (ValueError, AttributeError):
        return False
    return 0 <= age <= MAX_AUTH_AGE and user_id == owner_id


PIN_PATH = os.path.join(BASE_DIR, 'status_pin.json')
_work_cache = {'at': 0, 'rows': []}


def _git(path, *args):
    try:
        out = subprocess.run(['git', '-C', path] + list(args), capture_output=True, text=True, timeout=20)
        return out.stdout if out.returncode == 0 else ''
    except Exception:
        return ''


def working_now(max_age=24 * 3600):
    """Worktrees of the configured repos that hold unmerged work touched in the last day."""
    now = time.time()
    if now - _work_cache['at'] < 120:
        return _work_cache['rows']
    cfg = load_config()
    labels = cfg.get('labels', {})
    rows = []
    for repo in cfg.get('repos', []):
        repo = os.path.expanduser(repo)
        trees = [l[9:] for l in _git(repo, 'worktree', 'list', '--porcelain').splitlines() if l.startswith('worktree ')]
        for tree in trees:
            if os.path.realpath(tree) == os.path.realpath(repo):
                continue
            dirty = [l[3:].split(' -> ')[-1].strip('"') for l in _git(tree, 'status', '--porcelain').splitlines()]
            ahead = int(_git(tree, 'rev-list', '--count', 'main..HEAD').strip() or 0)
            if not dirty and not ahead:
                continue
            last = int(_git(tree, 'log', '-1', '--format=%ct').strip() or 0) if ahead else 0
            for rel in dirty[:400]:
                try:
                    last = max(last, int(os.path.getmtime(os.path.join(tree, rel))))
                except OSError:
                    pass
            if now - last > max_age:
                continue
            name = os.path.basename(tree)
            rows.append({'name': labels.get(name, name), 'files': len(dirty), 'commits': ahead, 'last': last})
    rows.sort(key=lambda r: -r['last'])
    _work_cache.update(at=now, rows=rows)
    return rows


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def _age(seconds):
    if seconds < 600:
        return "active now"
    if seconds < 5400:
        return f"quiet for {int(seconds // 300) * 5} min"
    return f"quiet for {int(seconds // 3600)} h"


def summary_lines(status):
    """(headline, plain lines) shared by the pinned message and the regular progress report."""
    c = status.get('checklist')
    items = [i for s in c['sections'] for i in s['items']] if c else []
    count = {k: sum(1 for i in items if i['state'] == k) for k in ('done', 'doing', 'todo', 'ask', 'blocked')}
    need = [i['text'] for i in items if i['state'] in ('ask', 'blocked')]
    total = len(items)
    if need:
        head = "One thing needs you" if len(need) == 1 else f"{len(need)} things need you"
    elif total and count['done'] == total:
        head = f"All {total} done"
    else:
        head = f"{count['done']} of {total} done"
    lines = [("Checklist", f"{count['done']} of {total} done, {count['doing']} in progress, {count['todo']} not started")]
    for text in need[:5]:
        lines.append(("Needs you", re.sub(r'[`*]', '', text)[:160]))
    for row in status.get('working', [])[:6]:
        bits = []
        if row['commits']:
            bits.append(_plural(row['commits'], 'commit', 'commits'))
        if row['files']:
            bits.append(_plural(row['files'], 'file changed', 'files changed'))
        lines.append((row['name'], f"{', '.join(bits)}, {_age(status['now'] - row['last'])}"))
    return head, lines


def pinned_text(status):
    head, lines = summary_lines(status)
    out = [f"<b>{sender.html.escape(head)}</b>"]
    for label, value in lines:
        out.append("")
        out.append(f"<b>{sender.html.escape(label)}</b>")
        out.append(sender.html.escape(value))
    return "\n".join(out)


def bot_result(token, method, payload):
    """Like bot_call but returns the result object, or None."""
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
            return data.get('result') if data.get('ok') else None
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode()).get('description', '')
        except Exception:
            desc = ''
        if 'not modified' not in desc:
            sys.stderr.write(f"Telegram {method} refused: {e.code} {desc[:80]}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"Telegram {method} failed: {type(e).__name__}\n")
        return None


def keep_pinned(token, owner_id, stop):
    """One pinned message that always shows the current state, edited in place without a
    notification, plus a progress report at most every `heartbeat_minutes` when something moved."""
    try:
        with open(PIN_PATH) as f:
            state = json.load(f)
    except Exception:
        state = {}
    while not stop.wait(20 if not state.get('message_id') else 60):
        try:
            status = build_status()
            if not status.get('checklist'):
                continue
            text = pinned_text(status)
            stamp = time.strftime('%H:%M')
            markup = sender.status_button()
            key = text + (markup['inline_keyboard'][0][0]['web_app']['url'] if markup else '')
            if key != state.get('key'):
                body = {'chat_id': owner_id, 'text': f"{text}\n\n<i>Updated {stamp}</i>", 'parse_mode': 'HTML'}
                if markup:
                    body['reply_markup'] = markup
                done = False
                if state.get('message_id'):
                    done = bot_result(token, 'editMessageText', dict(body, message_id=state['message_id'])) is not None
                if not done:
                    sent = bot_result(token, 'sendMessage', dict(body, disable_notification=True))
                    if sent:
                        state['message_id'] = sent['message_id']
                        bot_call(token, 'pinChatMessage', {'chat_id': owner_id, 'message_id': sent['message_id'],
                                                           'disable_notification': True})
                        done = True
                if done:
                    state['key'] = key
            minutes = load_config().get('heartbeat_minutes', 30)
            if minutes and text != state.get('beat_text') and time.time() - state.get('beat_at', 0) >= minutes * 60:
                if state.get('beat_text') is not None:
                    head, lines = summary_lines(status)
                    subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.realpath(__file__)), 'sender.py'),
                                    '--report', '--quiet', '--no-record', '--no-header', f"Progress: {head}"] +
                                   [f"{label}={value}" for label, value in lines], timeout=40)
                state['beat_text'], state['beat_at'] = text, time.time()
            with open(PIN_PATH, 'w') as f:
                json.dump(state, f)
        except Exception as e:
            sys.stderr.write(f"pinned status error: {type(e).__name__}: {e}\n")


class Handler(BaseHTTPRequestHandler):
    server_version = "tg-bridge-status"
    sys_version = ""
    token = None
    owner_id = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Robots-Tag', 'noindex')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/':
            try:
                with open(PAGE_PATH, 'rb') as f:
                    self._send(200, f.read(), 'text/html; charset=utf-8')
            except OSError:
                self._send(500, b'page missing', 'text/plain')
        elif path == '/api/status':
            if not verify_init_data(self.headers.get('X-Tg-Init-Data', ''), self.token, self.owner_id):
                self._send(401, b'{"error":"open this page from the bot in Telegram"}', 'application/json')
                return
            self._send(200, json.dumps(build_status()).encode(), 'application/json')
        else:
            self._send(404, b'not found', 'text/plain')


def bot_call(token, method, payload):
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode()).get('ok', False)
        except urllib.error.HTTPError as e:
            sys.stderr.write(f"Telegram {method} refused: {e.code}\n")
            return False
        except Exception as e:
            sys.stderr.write(f"Telegram {method} failed ({type(e).__name__}), try {attempt + 1}\n")
            time.sleep(3)
    return False


def publish_url(token, owner_id, url):
    with open(URL_PATH, 'w') as f:
        f.write(url)
    ok = bot_call(token, 'setChatMenuButton', {
        'chat_id': owner_id,
        'menu_button': {'type': 'web_app', 'text': 'Status', 'web_app': {'url': url}}})
    print(f"status page at {url} (menu button {'set' if ok else 'NOT set'})", flush=True)


def retract_url(token, owner_id):
    try:
        os.remove(URL_PATH)
    except OSError:
        pass
    bot_call(token, 'setChatMenuButton', {'chat_id': owner_id, 'menu_button': {'type': 'commands'}})


def wait_for_dns(host, stop, tries=36):
    """A new quick-tunnel name takes about a minute to exist. Announcing it earlier makes
    clients remember 'no such host'. Asks a public resolver so this machine's cache stays clean."""
    query = f"https://1.1.1.1/dns-query?name={urllib.parse.quote(host)}&type=A"
    for _ in range(tries):
        try:
            req = urllib.request.Request(query, headers={'accept': 'application/dns-json'})
            with urllib.request.urlopen(req, timeout=8) as resp:
                if json.loads(resp.read().decode()).get('Answer'):
                    return True
        except Exception:
            pass
        if stop.wait(5):
            return False
    return False


def run_tunnel(token, owner_id, stop):
    binary = shutil.which('cloudflared') or os.path.expanduser('~/.local/bin/cloudflared')
    while not stop.is_set():
        if not os.path.exists(binary):
            sys.stderr.write("cloudflared not found: the page is local only\n")
            return
        proc = subprocess.Popen([binary, 'tunnel', '--no-autoupdate', '--protocol', 'http2',
                                 '--url', f'http://127.0.0.1:{PORT}'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        run_tunnel.proc = proc
        url, published = None, False
        for line in proc.stderr:
            if published:
                continue
            m = TUNNEL_RE.search(line)
            if m:
                url = m.group(0)
            # the address only works once a connection to Cloudflare is registered
            if url and 'Registered tunnel connection' in line:
                published = True
                if wait_for_dns(url[len('https://'):], stop):
                    publish_url(token, owner_id, url)
                else:
                    sys.stderr.write("tunnel name never appeared in DNS, restarting the tunnel\n")
                    proc.terminate()
        proc.wait()
        if not stop.is_set():
            sys.stderr.write("tunnel stopped, restarting in 10 s\n")
            stop.wait(10)


def main():
    token, owner_id = sender.load_credentials()
    Handler.token, Handler.owner_id = token, owner_id
    httpd = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    stop = threading.Event()

    def shutdown(*_):
        stop.set()
        proc = getattr(run_tunnel, 'proc', None)
        if proc and proc.poll() is None:
            proc.terminate()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if '--no-tunnel' not in sys.argv:
        threading.Thread(target=run_tunnel, args=(token, owner_id, stop), daemon=True).start()
        threading.Thread(target=keep_pinned, args=(token, owner_id, stop), daemon=True).start()
    try:
        httpd.serve_forever()
    finally:
        if '--no-tunnel' not in sys.argv:
            retract_url(token, owner_id)


if __name__ == '__main__':
    main()
