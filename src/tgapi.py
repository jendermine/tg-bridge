"""Telegram Bot API client shared by the listener, sender and status page.

Every call goes through Python's urllib, never through a subprocess, so the bot
token never appears in a command line (`ps`, `/proc/<pid>/cmdline`). Files are
sent as multipart form data built here, and every form value is sent as plain
text: a caption that starts with "@" or "<" is just text.
"""
import json
import os
import re
import stat
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request

CRED_PATH = os.path.expanduser('~/Documents/tg.txt')
API = "https://api.telegram.org"
MAX_DOWNLOAD = 20 * 1024 * 1024  # the Bot API serves files up to 20 MB


def load_credentials(path=None):
    path = path or CRED_PATH
    if not os.path.exists(path):
        sys.stderr.write(f"Credentials file {path} not found.\n")
        sys.exit(1)
    with open(path, 'r') as f:
        lines = [line.strip() for line in f if line.strip()]
    token = lines[0]
    user_id = None
    for line in lines[1:]:
        if 'id:' in line:
            user_id = int(line.split('id:')[1].strip())
            break
    if not user_id:
        sys.stderr.write("User ID not found in credentials file.\n")
        sys.exit(1)
    return token, user_id


def warn_if_credentials_readable(path=None):
    """One log line when the credentials file can be read by group or others. Never changes it."""
    path = path or CRED_PATH
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        sys.stderr.write(f"Warning: {path} is readable by other users (mode {stat.S_IMODE(mode):o}). "
                         f"Run: chmod 600 {path}\n")
        return True
    return False


def _redact(text, token):
    return text.replace(token, '<token>') if token else text


def _encode_multipart(fields, files):
    boundary = uuid.uuid4().hex
    out = []
    for name, value in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        out.append(str(value).encode('utf-8'))
        out.append(b'\r\n')
    for name, path in files.items():
        filename = re.sub(r'["\r\n\\]', '_', os.path.basename(path)) or 'file'
        with open(path, 'rb') as f:
            content = f.read()
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                   f'Content-Type: application/octet-stream\r\n\r\n'.encode('utf-8'))
        out.append(content)
        out.append(b'\r\n')
    out.append(f'--{boundary}--\r\n'.encode())
    return b''.join(out), f'multipart/form-data; boundary={boundary}'


def call(token, method, params=None, files=None, timeout=15, raise_http=False):
    """POST one Bot API method. Returns the decoded JSON reply, or None on a network error.

    params values that are dicts or lists are JSON encoded (reply_markup, reaction).
    files maps a field name to a local path and turns the request into multipart.
    With raise_http, an HTTP error (4xx/5xx) is raised as urllib.error.HTTPError.
    """
    fields = {}
    for k, v in (params or {}).items():
        if v is None:
            continue
        if isinstance(v, (dict, list)):
            v = json.dumps(v)
        elif isinstance(v, bool):
            v = 'true' if v else 'false'
        fields[k] = v
    if files:
        data, ctype = _encode_multipart(fields, files)
    else:
        data, ctype = urllib.parse.urlencode(fields).encode(), 'application/x-www-form-urlencoded'
    req = urllib.request.Request(f"{API}/bot{token}/{method}", data=data, headers={'Content-Type': ctype})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if raise_http:
            raise
        try:
            desc = json.loads(e.read().decode()).get('description', '')
        except Exception:
            desc = ''
        sys.stderr.write(f"Telegram {method} refused ({e.code}): {_redact(desc, token)[:120]}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"Telegram {method} failed: {type(e).__name__}\n")
        return None


def safe_filename(name, fallback='file'):
    """A plain file name: letters, digits, dot, dash, underscore; no leading dot; at most 80 chars."""
    name = os.path.basename(name or '')
    name = re.sub(r'[^A-Za-z0-9._-]+', '_', name).lstrip('._')
    if len(name) > 80:
        stem, ext = os.path.splitext(name)
        name = stem[:80 - len(ext[:12])] + ext[:12]
    return name or fallback


def download(token, file_id, dest_dir, name_hint=None, max_bytes=MAX_DOWNLOAD):
    """Download a Telegram file into dest_dir. Returns (path, None) or (None, reason).

    The file is written with mode 0600 (never executable), under a generated name, and the
    download stops at max_bytes.
    """
    info = call(token, 'getFile', {'file_id': file_id})
    if not info or not info.get('ok'):
        return None, "Telegram would not hand out the file (over 20 MB, or expired)"
    remote = info['result'].get('file_path') or ''
    size = info['result'].get('file_size') or 0
    if size and size > max_bytes:
        return None, f"the file is {size // (1024 * 1024)} MB, over the {max_bytes // (1024 * 1024)} MB limit"
    os.makedirs(dest_dir, exist_ok=True)
    ext = os.path.splitext(remote)[1]
    base = safe_filename(name_hint or os.path.basename(remote) or 'file')
    if ext and not os.path.splitext(base)[1]:
        base += safe_filename(ext, '')
    local = os.path.join(dest_dir, f"{time.strftime('%Y%m%d-%H%M%S')}_{file_id[-8:]}_{base}")
    local = os.path.join(dest_dir, safe_filename(os.path.basename(local)))
    req = urllib.request.Request(f"{API}/file/bot{token}/{remote}")
    try:
        fd = os.open(local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as e:
        return None, f"could not save it ({type(e).__name__})"
    written = 0
    try:
        with os.fdopen(fd, 'wb') as f, urllib.request.urlopen(req, timeout=60) as resp:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError('too large')
                f.write(chunk)
    except Exception as e:
        try:
            os.remove(local)
        except OSError:
            pass
        reason = 'it is over the size limit' if isinstance(e, ValueError) else f"the download failed ({type(e).__name__})"
        sys.stderr.write(f"Download of a Telegram file failed: {type(e).__name__}\n")
        return None, reason
    return local, None
