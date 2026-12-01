"""Emergency hotline: Telegram commands handled by the listener itself.

These work even when the Claude desktop app (or any agent session) is hung or
closed, because the tg-bridge listener runs as its own systemd user service.

Commands (only from the authorized user):
  /help                  list commands
  /status                memory, load, heaviest processes, builds/pushes running
  /stop                  stop runaway work (Gradle, git push/pack, adb screenrecord)
                         and halt Claude: while the halt hook is installed, every
                         Claude Code tool call is blocked until /resume. Without
                         the hook it says so and only the builds are stopped
  /resume                lift the halt so Claude can work again
  /killapp               force-quit a hung Claude desktop app
  /ask [project] <msg>   ask for help, read-only. Uses Claude Code (continuing a
                         fork of the project's latest conversation) when its CLI
                         is signed in, otherwise agy in plan mode.
                         project = a folder under ~/Projects (default website)
  /do [project] <msg>    like /ask, but agy may edit files and run
                         commands in that project (accept-edits mode)
"""

import glob
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time

def _projects_dir():
    for d in ('~/Projects', '~/projects'):
        d = os.path.expanduser(d)
        if os.path.isdir(d):
            return d
    return os.path.expanduser('~/Projects')


def _default_project(projects_dir):
    for name in ('website',):
        if os.path.isdir(os.path.join(projects_dir, name)):
            return name
    return ''


def find_claude_bin():
    """The Claude Code CLI: on PATH, in ~/.local/bin, or the newest copy the desktop app keeps
    under ~/.config/Claude/claude-code/<version>/<hash>/claude."""
    found = shutil.which('claude')
    if found:
        return found
    local = os.path.expanduser('~/.local/bin/claude')
    if os.path.exists(local):
        return local
    copies = [p for p in glob.glob(os.path.expanduser('~/.config/Claude/claude-code/*/*/claude'))
              if os.access(p, os.X_OK)]
    return max(copies, key=os.path.getmtime) if copies else None


PROJECTS_DIR = _projects_dir()
DEFAULT_PROJECT = _default_project(PROJECTS_DIR)
ASK_TIMEOUT_S = 15 * 60
TG_LIMIT = 3900

AGY_BIN = os.path.expanduser('~/.local/bin/agy')
COMMANDS = ('/help', '/status', '/stop', '/resume', '/killapp', '/ask', '/do')

# While this file exists, a Claude Code PreToolUse hook (src/halt-hook.sh, installed in
# ~/.claude/settings.json) blocks every tool call, so agents cannot restart what /stop killed.
# The hook is installed by the owner; this tool never edits Claude Code settings.
HALT_FILE = os.path.expanduser('~/.local/share/tg-bridge/HALT')
HOOK_SCRIPT = os.path.expanduser('~/.local/share/tg-bridge/halt-hook.sh')
USER_SETTINGS = [os.path.expanduser('~/.claude/settings.json'),
                 os.path.expanduser('~/.claude/settings.local.json'),
                 '/etc/claude-code/managed-settings.json']


def _settings_have_hook(path):
    """True if this Claude Code settings file runs halt-hook.sh as a PreToolUse hook for all tools."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    for group in ((data.get('hooks') or {}).get('PreToolUse') or []):
        if not isinstance(group, dict):
            continue
        if group.get('matcher', '*') not in ('*', '', None):
            continue
        for hook in group.get('hooks') or []:
            if isinstance(hook, dict) and 'halt-hook' in str(hook.get('command', '')):
                return True
    return False


def halt_hook_installed(paths=None):
    """The settings files that install the halt hook for every session (user or managed level)."""
    return [p for p in (paths or USER_SETTINGS) if _settings_have_hook(p)]


HOOK_HOWTO = ('To make /stop halt Claude, add a PreToolUse hook with matcher "*" that runs '
              '~/.local/share/tg-bridge/halt-hook.sh to ~/.claude/settings.json (the README has the '
              'exact lines). Only the owner does that.')

# Context for agy, which has none of the Claude conversation.
_AGY_PREAMBLE = (
    "You are answering through an emergency Telegram hotline on jen's Linux PC, because the "
    "Claude desktop app may be frozen or closed. Working directory: {cwd}. For context on "
    "recent work, look at `git log --oneline -15` and `git status` there. Be brief: the reply "
    "is read on a phone.\n\nMessage: ")


def is_hotline(text):
    if not text:
        return False
    word = text.strip().split(maxsplit=1)[0].lower()
    word = word.split('@', 1)[0]  # /status@botname
    return word in COMMANDS


def _run(cmd, timeout=10):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (out.stdout or '') + (out.stderr or '')
    except Exception as e:
        return f'({e})'


def _escape(text):
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _pre(text):
    return f'<pre>{_escape(text.strip())[:TG_LIMIT]}</pre>'


# Process patterns considered "runaway work" for /stop.
_STOP_PATTERNS = [
    # Patterns are matched against full command lines (pgrep -f) and anchored on the program
    # itself, so shells or editors that merely mention these words are left alone.
    ('Gradle daemons', 'java .*org\\.gradle\\.launcher\\.daemon\\.bootstrap\\.GradleDaemon'),
    ('Gradle wrapper', 'java .*org\\.gradle\\.wrapper\\.GradleWrapperMain'),
    ('Kotlin daemons', 'java .*KotlinCompileDaemon'),
    ('git push', '^(/usr/bin/)?git( -[cC] [^ ]+)* push( |$)'),
    ('git pack/send', '^/usr/libexec/git-core/git[ -](pack-objects|send-pack|remote-https)'),
    ('adb screenrecord', '^(adb|/[^ ]*/adb) .*screenrecord|^screenrecord'),
]


def _pids(pattern):
    out = _run(['pgrep', '-f', pattern])
    me = os.getpid()
    return [int(p) for p in out.split() if p.isdigit() and int(p) != me]


def cmd_status():
    mem = _run(['free', '-h']).splitlines()
    load = open('/proc/loadavg').read().split()[:3]
    top = _run(['ps', '-eo', 'pid,rss,etime,comm', '--sort=-rss']).splitlines()[:9]
    lines = ['Load: ' + ' '.join(load)]
    lines += mem[:2]
    lines.append('')
    lines.append('Top memory (RSS KB):')
    lines += top
    busy = []
    for label, pattern in _STOP_PATTERNS:
        n = len(_pids(pattern))
        if n:
            busy.append(f'{label}: {n}')
    lines.append('')
    lines.append('Running work: ' + (', '.join(busy) if busy else 'none'))
    hook = bool(halt_hook_installed())
    if os.path.exists(HALT_FILE):
        lines.append('Claude halted: ' + ('YES (send /resume)' if hook
                                           else 'halt file set, but the hook is NOT installed'))
    else:
        lines.append('Claude halted: no' + ('' if hook else ' (halt hook not installed)'))
    app = len(_pids('claude-desktop'))
    lines.append(f'Claude desktop processes: {app}')
    return _pre('\n'.join(lines))


def cmd_resume():
    if not os.path.exists(HALT_FILE):
        return 'Claude was not halted.'
    os.remove(HALT_FILE)
    return 'Halt lifted. Claude can use its tools again.'


def cmd_stop():
    # Halt first, so nothing can be relaunched while we kill.
    os.makedirs(os.path.dirname(HALT_FILE), exist_ok=True)
    with open(HALT_FILE, 'w') as f:
        f.write(time.strftime('%Y-%m-%d %H:%M:%S') + '\n')
    stopped = []
    for label, pattern in _STOP_PATTERNS:
        pids = _pids(pattern)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if pids:
            stopped.append(f'{label} ({len(pids)})')
    time.sleep(3)
    killed = []
    for label, pattern in _STOP_PATTERNS:
        for pid in _pids(pattern):
            try:
                os.kill(pid, signal.SIGKILL)
                killed.append(str(pid))
            except ProcessLookupError:
                pass
    msg = 'Stopped: ' + (', '.join(stopped) if stopped else 'nothing was running')
    if killed:
        msg += f'\nForce-killed (ignored SIGTERM): {", ".join(killed)}'
    if halt_hook_installed():
        msg += '\nClaude is HALTED: all its tool calls are blocked. Send /resume when ready.'
    else:
        msg += ('\nClaude is NOT halted: the halt hook is not installed in any Claude Code settings '
                'file, so sessions keep working. ' + HOOK_HOWTO)
    return _escape(msg)


def cmd_killapp():
    pids = _pids('claude-desktop')
    if not pids:
        return 'Claude desktop is not running.'
    _run(['pkill', '-TERM', '-f', 'claude-desktop'])
    time.sleep(4)
    left = _pids('claude-desktop')
    if left:
        _run(['pkill', '-KILL', '-f', 'claude-desktop'])
    return (f'Claude desktop closed ({len(pids)} processes'
            + (', force-killed' if left else '') + '). Reopen it when ready.')


def _run_agent(cmd, cwd):
    try:
        out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                             timeout=ASK_TIMEOUT_S,
                             env={**os.environ, 'TG_BRIDGE_HOTLINE': '1'})
        return (out.stdout or '').strip() or (out.stderr or '').strip() or '(no output)'
    except subprocess.TimeoutExpired:
        return f'(timed out after {ASK_TIMEOUT_S // 60} min)'
    except Exception as e:
        return f'(failed to run {os.path.basename(cmd[0])}: {e})'


def _ask_worker(token, chat_id, reply_to, project, prompt, send, allow_edits=False):
    cwd = os.path.join(PROJECTS_DIR, project)
    started = time.time()
    text = None
    who = 'Claude'
    claude_bin = find_claude_bin()
    if not allow_edits and claude_bin:
        text = _run_agent([claude_bin, '-c', '--fork-session', '-p', prompt], cwd)
        if 'Not logged in' in text or text.startswith('(failed'):
            text = None
    if text is None:
        who = 'agy' + (' (edits allowed)' if allow_edits else '')
        if not os.path.exists(AGY_BIN):
            text = 'Neither a signed-in Claude Code CLI nor agy is available.'
        else:
            text = _run_agent([AGY_BIN, '-p', _AGY_PREAMBLE.format(cwd=cwd) + prompt,
                               '--mode', 'accept-edits' if allow_edits else 'plan',
                               '--add-dir', cwd,
                               '--print-timeout', f'{ASK_TIMEOUT_S - 30}s'], cwd)
    took = int(time.time() - started)
    header = f'<b>{who} ({_escape(project)}, {took}s):</b>\n'
    body = _escape(text)
    chunks = [body[i:i + TG_LIMIT] for i in range(0, len(body), TG_LIMIT)] or ['']
    for i, chunk in enumerate(chunks):
        send(token, chat_id, (header if i == 0 else '') + chunk,
             reply_to_message_id=reply_to if i == 0 else None)


def cmd_ask(args, token, chat_id, reply_to, send, allow_edits=False):
    parts = args.split(maxsplit=1)
    project = DEFAULT_PROJECT
    # a project is a plain folder name under PROJECTS_DIR, never a path
    if (parts and len(parts) > 1 and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', parts[0])
            and os.path.isdir(os.path.join(PROJECTS_DIR, parts[0]))):
        project, args = parts[0], parts[1]
    prompt = args.strip()
    if not prompt:
        return 'Usage: /ask [project] your message'
    if not project or not os.path.isdir(os.path.join(PROJECTS_DIR, project)):
        return _escape(f'No project folder to work in: give a folder name under {PROJECTS_DIR} first.')
    threading.Thread(target=_ask_worker,
                     args=(token, chat_id, reply_to, project, prompt, send, allow_edits),
                     daemon=True).start()
    if allow_edits:
        return f'Working on it in {_escape(project)} (agy, edits allowed). Reply comes here.'
    return f'Looking into it in {_escape(project)} (read-only). Reply comes here.'



def handle(text, token, chat_id, reply_to, send):
    """Returns the immediate reply text for a hotline command."""
    head, _, rest = text.strip().partition(' ')
    cmd = head.lower().split('@', 1)[0]
    if cmd == '/help':
        return _pre(__doc__.split('Commands', 1)[1])
    if cmd == '/status':
        return cmd_status()
    if cmd == '/stop':
        return cmd_stop()
    if cmd == '/resume':
        return cmd_resume()
    if cmd == '/killapp':
        return cmd_killapp()
    if cmd == '/ask':
        return cmd_ask(rest, token, chat_id, reply_to, send)
    if cmd == '/do':
        return cmd_ask(rest, token, chat_id, reply_to, send, allow_edits=True)
    return None
