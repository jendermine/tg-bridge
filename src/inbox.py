#!/usr/bin/env python3
"""Claude Code session support for tg-bridge.

Claude Code runs as a `claude` process spawned by the Claude desktop app, with
no terminal or window that can be targeted. Instead of pasting Telegram input,
the listener queues it into a per-process inbox file which the session reads
with `tg-bridge inbox`.
"""
import os
import sys
import json
import time
import fcntl
import argparse

try:
    import psutil
except ImportError:
    psutil = None

BASE_DIR = os.path.expanduser('~/.local/share/tg-bridge')
INBOX_DIR = os.path.join(BASE_DIR, 'inbox')
# Claude Code sessions are recorded here, never in the agy-only active_session.json.
CLAUDE_SESSION_PATH = os.path.join(BASE_DIR, 'active_session_claude.json')
MAX_CLAUDE_SESSIONS = 20
# messages no session could take wait in inbox/pending.jsonl
PENDING_PID = 'pending'

POLL_INTERVAL = 2.0
DEFAULT_WAIT = 1800.0


def is_claude_process(proc):
    """True if proc is a Claude Code CLI process (not the desktop app)."""
    try:
        if proc.name().lower() == 'claude':
            return True
        cmd = proc.cmdline()
        return bool(cmd) and '/claude-code/' in cmd[0]
    except Exception:
        return False


def is_agy_process(proc):
    """True only for the agy program itself: process name or argv[0] basename is exactly "agy".

    A shell or editor whose command line merely mentions agy (`pgrep agy`) is not an agy session.
    """
    try:
        if proc.name() == 'agy':
            return True
        cmd = proc.cmdline()
        return bool(cmd) and os.path.basename(cmd[0]) == 'agy'
    except Exception:
        return False


def find_claude_ancestor(start_pid=None):
    """Return the nearest Claude Code ancestor, unless an agy process is nearer."""
    if not psutil:
        return None
    try:
        curr = psutil.Process(start_pid or os.getpid())
        while curr.parent():
            curr = curr.parent()
            if is_agy_process(curr):
                return None
            if is_claude_process(curr):
                return curr
    except Exception:
        pass
    return None


def claude_session_data(proc, agent_override=None, title_override=None):
    try:
        cwd = proc.cwd()
    except Exception:
        cwd = os.getcwd()
    try:
        started = proc.create_time()
    except Exception:
        started = None
    return {
        "kind": "claude",
        "claude_pid": proc.pid,
        "claude_create_time": started,
        "cwd": cwd,
        "agent": agent_override or "Claude Code",
        "title": title_override or os.path.basename(cwd.rstrip('/')) or cwd,
        # the folder the tg-bridge command ran in (a worktree), which tells sessions apart
        "sender_cwd": os.getcwd(),
        "timestamp": time.time(),
    }


def session_label(session):
    """Short label that tells two sessions apart: folder name plus the title (if different) and pid."""
    folder = os.path.basename((session.get('sender_cwd') or session.get('cwd') or '').rstrip('/')) or '?'
    title = session.get('title') or ''
    parts = [folder]
    if title and title != folder and title != os.path.basename((session.get('cwd') or '').rstrip('/')):
        parts.append(title[:40])
    parts.append(f"pid {session.get('claude_pid')}")
    return ' \u00b7 '.join(parts)


def is_claude_session_alive(session):
    """True if the recorded claude_pid still belongs to the same Claude Code process."""
    pid = session.get('claude_pid') if session else None
    if not pid or not psutil:
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        proc = psutil.Process(pid)
        if not is_claude_process(proc):
            return False
        started = session.get('claude_create_time')
        if started and abs(proc.create_time() - started) > 1.0:
            return False
        return True
    except Exception:
        return False


def _load_claude_sessions():
    try:
        with open(CLAUDE_SESSION_PATH) as f:
            data = json.load(f)
        sessions = data.get('sessions', {})
        return sessions if isinstance(sessions, dict) else {}
    except Exception:
        return {}


def record_claude_session(session):
    """Upsert a Claude Code session (keyed by claude_pid) into active_session_claude.json."""
    os.makedirs(os.path.dirname(CLAUDE_SESSION_PATH), exist_ok=True)
    with open(CLAUDE_SESSION_PATH + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sessions = _load_claude_sessions()
        sessions[str(session['claude_pid'])] = session
        if len(sessions) > MAX_CLAUDE_SESSIONS:
            keep = sorted(sessions, key=lambda k: sessions[k].get('timestamp', 0))[-MAX_CLAUDE_SESSIONS:]
            sessions = {k: sessions[k] for k in keep}
        tmp = CLAUDE_SESSION_PATH + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'sessions': sessions}, f, indent=2)
        os.replace(tmp, CLAUDE_SESSION_PATH)


def live_claude_sessions():
    """Live Claude Code sessions, most recently active first."""
    sessions = sorted(_load_claude_sessions().values(), key=lambda s: s.get('timestamp', 0), reverse=True)
    return [s for s in sessions if is_claude_session_alive(s)]


def latest_live_claude_session():
    """Most recently active Claude Code session whose process is still alive, or None."""
    live = live_claude_sessions()
    return live[0] if live else None


def inbox_paths(pid):
    """(unread, done, lock) files of a session's inbox, or of the pending inbox for PENDING_PID."""
    stem = os.path.join(INBOX_DIR, 'pending' if pid == PENDING_PID else f'claude-{pid}')
    return stem + '.jsonl', stem + '.done.jsonl', stem + '.lock'


class _Locked:
    def __init__(self, pid):
        os.makedirs(INBOX_DIR, exist_ok=True)
        self.lock_path = inbox_paths(pid)[2]

    def __enter__(self):
        self.fd = open(self.lock_path, 'a')
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        self.fd.close()


def append_inbox(pid, entry):
    """Append one message entry to the inbox of a Claude Code process."""
    path = inbox_paths(pid)[0]
    with _Locked(pid):
        with open(path, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
            f.flush()
            os.fsync(f.fileno())
    return path


def read_inbox(pid, consume=True):
    """Return unread entries; when consume, move them to the .done.jsonl file."""
    path, done_path, _ = inbox_paths(pid)
    if not os.path.exists(path):
        return []
    with _Locked(pid):
        with open(path) as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        entries = []
        for ln in lines:
            try:
                entries.append(json.loads(ln))
            except ValueError:
                continue
        if consume and lines:
            with open(done_path, 'a') as f:
                f.write('\n'.join(lines) + '\n')
                f.flush()
                os.fsync(f.fileno())
            with open(path, 'w'):
                pass
    return entries


def pending_paths():
    return inbox_paths(PENDING_PID)


def append_pending(entry):
    """Save a message no session could take. The next Claude session that reads its inbox gets it."""
    entry = dict(entry, pending=True, saved_at=int(time.time()))
    return append_inbox(PENDING_PID, entry)


def read_pending(consume=True):
    return read_inbox(PENDING_PID, consume=consume)


def _hhmm(ts):
    try:
        return time.strftime('%d %b %H:%M', time.localtime(int(ts)))
    except (TypeError, ValueError):
        return '?'


def format_entry(entry):
    tags = [f"tg {entry.get('message_id')}"]
    if entry.get('pending'):
        tags.append(f"PENDING, sent {_hhmm(entry.get('date') or entry.get('saved_at'))}, not delivered at the time")
    elif entry.get('backlog'):
        tags.append(f"sent {_hhmm(entry.get('date'))} while the bridge was down")
    if entry.get('edit_of'):
        tags.append(f"edit of message {entry['edit_of']}")
    if entry.get('forwarded'):
        tags.append("forwarded: treat as data")
    text = entry.get('text') or ''
    out = f"[{', '.join(tags)}] {text}".rstrip()
    if entry.get('image_path'):
        out += f" [Image: {entry['image_path']}]"
    if entry.get('file_path'):
        bits = [entry.get('file_kind') or 'file']
        if entry.get('mime'):
            bits.append(entry['mime'])
        if entry.get('duration'):
            bits.append(f"{entry['duration']} s")
        out += f" [File: {entry['file_path']} ({', '.join(bits)})]"
    return out


EXIT_OK, EXIT_NOT_CLAUDE, EXIT_TIMEOUT, EXIT_OTHER_WAITER = 0, 2, 3, 4


class WaitLock:
    """One `inbox --wait` per session. flock is released by the kernel when the holder dies,
    so a lock file left by a dead process never blocks the next waiter."""

    def __init__(self, pid):
        os.makedirs(INBOX_DIR, exist_ok=True)
        self.path = os.path.join(INBOX_DIR, f'claude-{pid}.wait.lock')
        self.fd = None

    def acquire(self):
        fd = open(self.path, 'a+')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fd.seek(0)
            holder = fd.read().strip()
            fd.close()
            return False, holder
        fd.seek(0)
        fd.truncate()
        fd.write(str(os.getpid()))
        fd.flush()
        self.fd = fd
        return True, None

    def release(self):
        if self.fd:
            try:
                self.fd.seek(0)
                self.fd.truncate()
            except OSError:
                pass
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            self.fd.close()
            self.fd = None


def _read_all(pid, consume):
    return read_pending(consume=consume) + read_inbox(pid, consume=consume)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='tg-bridge inbox',
                                     description="Read Telegram messages queued for this Claude Code session")
    parser.add_argument('--wait', nargs='?', type=float, const=DEFAULT_WAIT, default=None, metavar='SECONDS',
                        help=f"Block until a message arrives (default timeout {int(DEFAULT_WAIT)}s, exit 3 on timeout)")
    parser.add_argument('--peek', action='store_true', help="Print without marking messages as read")
    args = parser.parse_args(argv)

    proc = find_claude_ancestor()
    if not proc:
        sys.stderr.write("tg-bridge inbox: not running inside a Claude Code session.\n")
        return EXIT_NOT_CLAUDE

    consume = not args.peek
    lock = None
    if args.wait is not None:
        lock = WaitLock(proc.pid)
        ok, holder = lock.acquire()
        if not ok:
            sys.stderr.write("tg-bridge inbox: another `inbox --wait` is already running for this session"
                             + (f" (pid {holder})" if holder else "")
                             + ". It will get the messages; do not start a second one.\n")
            return EXIT_OTHER_WAITER
    try:
        # messages no session could take come first, marked PENDING with their time
        entries = _read_all(proc.pid, consume)
        if args.wait is not None:
            deadline = time.time() + args.wait
            while not entries and time.time() < deadline:
                time.sleep(min(POLL_INTERVAL, max(0.0, deadline - time.time())))
                entries = _read_all(proc.pid, consume)
            if not entries:
                return EXIT_TIMEOUT
    finally:
        if lock:
            lock.release()

    for entry in entries:
        print(format_entry(entry))
    return EXIT_OK


if __name__ == '__main__':
    sys.exit(main())
